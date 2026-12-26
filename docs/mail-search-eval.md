# Hybrid mail search evaluation (#504)

**Recommendation — postpone hybrid search.** With bilingual rewrites, full text reaches
86.1% mean recall in the top five. Both hybrids reach 100%, but the
newest exact match drops from first place in 8 of 12 lookups with BGE-M3 and 6 of 12
with Qwen. Neither meets the exact-hit requirement. Keep full text for now. If revisiting
this, test BGE-M3 first on a larger set with a way to preserve exact matches. It ran
faster on CPU and used less memory for the same recall. This probe changes no product behavior.

## Measurements

Two runs on fresh PostgreSQL 16.16 clusters with pgvector 0.8.2 on Linux x86-64 gave
identical scores and rank-one losses. No excluded message appeared in either search branch.
The local model ran alongside the database and probe, using PyTorch 2.8.0 CPU, four intra-op
threads and float32. Each model had its own process. The API, workers and chat model were
absent. Check available memory under concurrent sync and chat load before enabling this on a
small machine.

| Search | Meaning recall@5 (18) | Same-language recall@5 (13) | Cross-language recall@5 (12) | Meaning MRR@5 |
| --- | ---: | ---: | ---: | ---: |
| Improved full text | 86.1% | 84.6% | 83.3% | 0.917 |
| Full text + BGE-M3 | 100% | 100% | 100% | 0.972 |
| Full text + Qwen3-Embedding-0.6B | 100% | 100% | 100% | 1.000 |

Full text recovered 11 of 13 same-language and 10 of 12 cross-language targets. It missed
one message each for “utility costs”, “Verspätungen im Fernverkehr”, “Paket abholen” and
“Hotelübernachtung”. The electricity statement ranked 48th by date for “electricity”,
outside the 20-row limit. Both hybrids recovered all four. Overall recall weights queries equally,
so a single missing result counts more for a one-target query than for a two-target query.

| Search | Names at 1 | Addresses at 1 | Numbers at 1 | All exact at 5 |
| --- | ---: | ---: | ---: | ---: |
| Improved full text | 4/4 | 4/4 | 4/4 | 12/12 |
| Full text + BGE-M3 | 1/4 | 0/4 | 3/4 | 12/12 |
| Full text + Qwen3-Embedding-0.6B | 1/4 | 2/4 | 3/4 | 12/12 |

Every exact target stayed in the top five. Rank fusion can promote an older message when
it also appears in the vector list. For example, both hybrids demoted the latest message
for booking code `LX-83152` behind the earlier seat confirmation. Embeddings use subject
and body only, so they also miss sender information available to full text.

| Search | Index s per 1,000 | Median ms | p95 ms | Peak model process MiB | Database bytes per mail |
| --- | ---: | ---: | ---: | ---: | ---: |
| Improved full text | 0.33–0.34 | 7.65–7.70 | 8.83–8.89 | None | 4,301 |
| Full text + BGE-M3 | +45.20–45.22 | 55.01–55.02 | 60.01–60.54 | 2,033 | +5,710 |
| Full text + Qwen3-Embedding-0.6B | +85.96–87.00 | 107.93–113.35 | 126.16–142.81 | 3,780 | +5,710 |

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

- The [fixture](../tools/probes/mail_search.json) has 34 hand-written messages, 963 background
  messages made from 12 numbered templates and three copies of a relevant mail in another
  account, in trash and from an unverified connector. All rows get indexed. The probe checks
  both branches before fusion and fails if an excluded ID appears.
- A deterministic shuffle (seed 504) assigns dates before insertion. Expected results occur
  in every quarter of the date range. The oldest 12 rows are backfilled background mail. The
  [mail list matcher](../packages/py/db/src/db/accessors/mail_message.py) still takes the
  newest 20 matches per search, so frequent words can push a relevant message out of view.
- For each meaning query the matcher searches the original text, then two German and two
  English paraphrases in that order. The same fixed rewrites stand in for chat in all three
  methods. Some use words from the target messages, so the baseline measures what well-chosen
  rewrites can achieve. It does not measure a chat model's ability to generate them.
- Recall@5 is the fraction of unique expected IDs in the first five, averaged equally across
  queries. MRR@5 averages the reciprocal rank of the first correct result, zero for a miss.
  For the language breakdown, split the expected IDs by whether their language matches
  the query, keeping the ranking unchanged. Seven queries count in both groups. For example,
  “utility costs” expects an English electricity statement and a German heating bill.
- Exact queries use the original alone and ask for the most recent matching message. Each
  name, address and number occurs in two eligible messages. The probe requires at least
  two lexical hits per case and reports rank-one losses separately from misses at five.
  Case numbers are one-based positions in the fixture.
- The [local endpoint](../tools/probes/mail_embeddings.py) uses the dense first token for
  [BGE-M3](https://huggingface.co/BAAI/bge-m3) (MIT) and the last token with left padding
  for [Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) (Apache 2.0).
  Qwen queries use the [pinned model card's Transformers format](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B/blob/97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3/README.md)
  `Instruct: Given a search query, retrieve relevant emails\nQuery:{query}` with a newline
  and no space after `Query:`. Documents and BGE inputs have no instruction.
  Both normalize 1,024 dimensions. Each message uses its subject and first 1,000 body
  characters, capped together at 512 tokens.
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
  Test routing exact lookups to full text before considering adoption.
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
  --with transformers==4.57.6 --with sentencepiece==0.2.1 python tools/probes/mail_search.py

bash tools/uv.sh run --no-project --python 3.12 --with pytest==9.2.0 --with pytest-asyncio==1.5.0 \
  python -m pytest -p no:cacheprovider -q tests/test_mail_search_probe.py
```

For a lexical-only check, omit the torch, transformers and sentencepiece dependencies and
pass `--baseline-only` to the probe. It then requires only PostgreSQL and pg_trgm on the
server. All extra Python dependencies above are confined to the evaluation.
