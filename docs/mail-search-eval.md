# Hybrid mail search evaluation (LIAM-362)

**Recommendation — adopt BGE-M3 for an optional self-hosted search path.** On this small
bilingual set it raises mean recall at five by 64 percentage points over repeated full-text
search. All twelve exact lookups still put the right message first. Qwen also improves recall
but takes more CPU time and memory here. Keep the existing matcher as the default wherever a
local model is unavailable. This evaluation changes no application code or schema.

## Measurements

Two runs, each on a fresh PostgreSQL 16.16 cluster with pgvector 0.8.2, on Linux x86-64.
The local model ran alongside the database and probe, using PyTorch 2.8.0 CPU, four intra-op
threads and float32. Each model had its own process. The API, workers and chat model were
absent. Check available memory under concurrent sync and chat load before enabling this on a
small machine.

| Search | Meaning recall@5 | Meaning MRR@5 | Names at 1 | Addresses at 1 | Numbers at 1 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Improved full text | 33.3% | 0.444 | 4/4 | 4/4 | 4/4 |
| Full text + BGE-M3 | 97.2% | 0.956 | 4/4 | 4/4 | 4/4 |
| Full text + Qwen3-Embedding-0.6B | 91.7% | 0.944 | 4/4 | 4/4 | 4/4 |

Both runs gave the same scores. Full text found every expected message for 4 of the 18
meaning queries. BGE-M3 did so for 17, missing one of two results for “utility costs”.
Qwen did so for 16, falling short on “utility costs” and “Nebenkosten”. Neither excluded
copy appeared in any result list.

| Search | Index s per 1,000 | Median ms | p95 ms | Peak model process MiB | Database bytes per mail |
| --- | ---: | ---: | ---: | ---: | ---: |
| Improved full text | 0.36–0.39 | 4.82–4.85 | 5.91–5.97 | None | 4,383 |
| Full text + BGE-M3 | +47.77–49.93 | 56.81–62.18 | 64.89–71.54 | 2,015–2,020 | +5,718 |
| Full text + Qwen3-Embedding-0.6B | +91.69–95.76 | 116.42–117.64 | 132.34–133.90 | 3,780 | +5,718 |

The ranges span both runs. A plus sign means **additional** time or storage above
the mail table. Full text includes inserting and committing all 1,000 rows with their generated
columns and indexes. Hybrid adds embedding in batches of 16, local HTTP, serialization and
committing a separate table keyed by message ID. Database bytes are the change in
`pg_total_relation_size` divided by 1,000, including indexes, TOAST and page slack. Model
files, WAL, model startup, schema setup and analysis are excluded. Peak RSS includes the
inference runtime and model loading. It excludes PostgreSQL and the probe client.

Each latency covers a complete serial query after one warm-up pass, including all lexical
searches, plus query embedding, exact cosine scan and fusion for hybrid. Median and p95 pool
three passes of 30 queries per method. There is no chat generation time. The probe checks
that each pass reproduces its warm-up rankings.

## What was compared

- The [fixture](../tools/probes/mail_search.json) has 24 hand-written messages, 974 background
  messages made from 12 templates with different reference numbers, and two copies of a
  relevant mail in another account and in trash. The first 12 messages represent older imports.
  All rows get indexed. Only the selected account's verified inbox mail is eligible for either
  ranking. Returning either excluded ID fails the run.
- The 18 meaning queries include German, English and cross-language matches. Some expect two
  messages. For example, “utility costs” should find both the power statement and the German
  heating bill. The 12 exact cases include similar names and near-identical codes. Recall is
  the fraction of unique expected IDs in the first five, averaged equally across queries.
  MRR averages the reciprocal rank of the first correct result, zero for a miss at five.
  The probe reports incomplete cases and any exact hits lost relative to full text by
  one-based query position.
- The baseline calls the current [mail list matcher](../packages/py/db/src/db/accessors/mail_message.py)
  on the original query and two fixed paraphrases per meaning query. These stand in for chat
  rewrites so all methods see the same terms. Exact cases use the original alone. Each list
  contains up to 20 results in the app's date order.
- The [local endpoint](../tools/probes/mail_embeddings.py) uses the dense first token for
  [BGE-M3](https://huggingface.co/BAAI/bge-m3) (MIT) and the last token with left padding
  for [Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) (Apache 2.0).
  Only Qwen queries get a retrieval instruction. Both normalize 1,024 dimensions. Each
  message uses its subject and first 1,000 body characters, capped together at 512 tokens.
  Only the original query is embedded. The scoped exact scan returns up to 20 IDs.
- Reciprocal rank fusion sums `1 / (60 + rank)` from rank one, once per ID per list.
  First combine lexical lists, then combine the top 20 lexical results with the vector list.
  First appearance breaks ties, giving the lexical list priority at equal scores.

The set is small, the messages short and the background repetitive. Hand-written rewrites
can miss synonyms a chat model would find. A single additional two-result miss moves mean
recall materially. The experiment gives no latency bound for a large archive. An exact scan
must visit more vectors as the eligible mailbox grows.

## Deployment boundaries

- In a future implementation, intersect active accounts with caller grants and the requested
  account and folder **before** limiting either branch. Apply identical visibility and other
  hard filters to both. Keep bulk action selection on the existing deterministic matcher.
  Preserve exact lookups via lexical search if a larger evaluation shows any regressions.
- Bind vectors to the live message ID, content version and model revision. Invalidate on
  text changes, merge or model change. Delete vectors and queued work in the same transaction
  as message or account removal. Recheck account membership and content version before a
  worker stores its result so an old job cannot resurrect a deletion. Cover historical mail
  with a throttled backfill. Missing or stale vectors leave full-text hits eligible.
- Keep Studio and installations without a trusted local model or extension on full text.
  Never send mail to a cloud embedding fallback. Upgrade the packaged pgvector 0.8.0 before
  enabling vector work. Require at least [0.8.2](https://www.postgresql.org/about/news/pgvector-082-released-3245)
  for the index-build fix for CVE-2026-3172. The probe builds no approximate vector index.

## Reproduce

Run from the repository root as an unprivileged user on Linux x86-64. Put PostgreSQL 16
`initdb` and `pg_ctl` on PATH with `pg_trgm` and pgvector installed for that server. Use a
short checkout path for the Unix socket. The [probe](../tools/probes/mail_search.py) creates
and removes a private cluster in the working directory. It ignores app database settings.
Use an external cache for the two pinned model snapshots. Only the first command downloads
model files. Inference uses cached files offline through a loopback-only OpenAI-compatible
embeddings endpoint. If either model is unavailable, stop and mark it unmeasured.

```bash
HF_HUB_DISABLE_XET=1 HF_HUB_DOWNLOAD_TIMEOUT=120 bash tools/uv.sh run --no-project \
  --python 3.12 --with huggingface-hub==0.36.2 python tools/probes/mail_embeddings.py --download

PYTHONPATH=packages/py/db/src bash tools/uv.sh run --no-project --python 3.12 \
  --with sqlmodel==0.0.49 --with 'sqlalchemy[asyncio]==2.1.8' --with asyncpg==0.32.0 --with pgvector==0.5.1 \
  --with 'torch @ https://download.pytorch.org/whl/cpu/torch-2.8.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl' \
  --with transformers==4.57.6 --with sentencepiece python tools/probes/mail_search.py

bash tools/uv.sh run --no-project --python 3.12 --with pytest --with pytest-asyncio \
  python -m pytest -p no:cacheprovider -q tests/test_mail_search_probe.py
```

For a lexical-only check, omit the torch, transformers and sentencepiece dependencies and
pass `--baseline-only` to the probe. It then requires only PostgreSQL and pg_trgm on the
server. All extra Python dependencies above are confined to the evaluation.
