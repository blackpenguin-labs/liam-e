"""Private, CPU-only /v1/embeddings endpoint for mail_search.py. Loads cached weights offline."""

import json
import os
import resource
import subprocess
import sys
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer

BGE = "BAAI/bge-m3"
QWEN = "Qwen/Qwen3-Embedding-0.6B"
REVISIONS = {
    BGE: "5617a9f61b028005a4858fdac845db406aefb181",
    QWEN: "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3",
}
LOOPBACK = "127.0.0.1"


def download():
    """Fetch dependencies separately, before starting the offline evaluation."""
    from huggingface_hub import hf_hub_download

    for model, revision in REVISIONS.items():
        files = (["pytorch_model.bin", "sentencepiece.bpe.model", "special_tokens_map.json"]
                 if model == BGE else ["model.safetensors", "vocab.json", "merges.txt"])
        for name in ["config.json", "tokenizer_config.json", "tokenizer.json", *files]:
            try:
                hf_hub_download(model, name, revision=revision, token=False)
            except Exception:
                raise SystemExit(f"{model} not measured. Could not download {name}.") from None


def serve(model):
    import torch
    from transformers import AutoModel, AutoTokenizer

    torch.set_num_threads(4)
    options = dict(revision=REVISIONS[model], local_files_only=True, token=False)
    tokenizer = AutoTokenizer.from_pretrained(model, **options)
    if model == QWEN:
        tokenizer.padding_side = "left"
    encoder = AutoModel.from_pretrained(model, **options, dtype=torch.float32).cpu().eval()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        @torch.inference_mode()
        def do_POST(self):
            if self.path != "/v1/embeddings":
                return self.send_error(404)
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if payload["model"] != model:
                return self.send_error(400)
            tokens = tokenizer(payload["input"], padding=True, truncation=True, max_length=512, return_tensors="pt")
            hidden = encoder(**tokens).last_hidden_state
            pooled = hidden[:, 0] if model == BGE else hidden[:, -1]
            vectors = torch.nn.functional.normalize(pooled, dim=1).tolist()
            data = [dict(object="embedding", index=i, embedding=v) for i, v in enumerate(vectors)]
            usage = int(tokens.attention_mask.sum())
            response = dict(object="list", model=model, data=data,
                            usage=dict(prompt_tokens=usage, total_tokens=usage))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Peak-KiB", str(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
            self.end_headers()
            self.wfile.write(json.dumps(response, allow_nan=False).encode())

    with HTTPServer((LOOPBACK, 0), Handler) as server:
        print(server.server_port, flush=True)
        server.serve_forever()


@contextmanager
def endpoint(model):
    """Start one fresh Linux process per model. Never accept a URL, proxy or redirect."""
    env = dict(os.environ, HF_HUB_OFFLINE="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1", TOKENIZERS_PARALLELISM="false")
    with subprocess.Popen([sys.executable, __file__, model], stdout=subprocess.PIPE, text=True, env=env) as process:
        try:
            port = process.stdout.readline()
            if not port:
                raise SystemExit(f"{model} not measured. Could not start the offline endpoint.")
            peak = 0

            def embed(inputs, query=False):
                nonlocal peak
                if query and model == QWEN:
                    inputs = ["Instruct: Given a search query, retrieve relevant emails\nQuery: " + q for q in inputs]
                conn = HTTPConnection(LOOPBACK, int(port), timeout=120)
                try:
                    conn.request("POST", "/v1/embeddings", json.dumps(dict(model=model, input=inputs)),
                                 {"Content-Type": "application/json"})
                    response = conn.getresponse()
                    if response.status != 200:
                        raise RuntimeError("Embedding request failed")
                    peak = int(response.getheader("X-Peak-KiB"))
                    return [item["embedding"] for item in json.load(response)["data"]]
                finally:
                    conn.close()

            yield embed
            print(json.dumps(dict(model=model, peak_mib=round(peak / 1024, 1))), flush=True)
        finally:
            process.terminate()


if __name__ == "__main__":
    if sys.argv[1:] == ["--download"]:
        download()
    elif len(sys.argv) == 2 and sys.argv[1] in REVISIONS:
        serve(sys.argv[1])
    else:
        raise SystemExit("Run with --download to cache both models, then run mail_search.py.")
