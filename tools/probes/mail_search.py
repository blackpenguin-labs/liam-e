"""Measure the current mail matcher and two optional CPU hybrids on synthetic data only."""

import argparse
import asyncio
import json
import random
import statistics
import subprocess
import sys
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

SIZE = 1000
DEPTH = 20
K = 5
EXCLUDED = {"outside", "trash", "unverified"}


def fuse(*rankings: list[str]) -> list[str]:
    """RRF with one vote per list and stable ties in first-seen order."""
    scores = defaultdict(float)
    for ranking in rankings:
        for rank, key in enumerate(dict.fromkeys(ranking), 1):
            scores[key] += 1 / (60 + rank)
    return sorted(scores, key=scores.get, reverse=True)[:DEPTH]


def score(expected: list[str], ranking: list[str]) -> dict:
    top = ranking[:K]
    hits = set(expected).intersection(top)
    return dict(recall=len(hits) / len(set(expected)),
                rr=next((1 / rank for rank, key in enumerate(top, 1) if key in hits), 0))


def corpus():
    data = json.loads(Path(__file__).with_suffix(".json").read_text())
    rows = data["messages"]
    languages = {r["id"]: r["lang"] for r in rows}
    for q in data["queries"]:
        if q["kind"] == "meaning":
            q["same"] = [key for key in q["expected"] if languages[key] == q["lang"]]
            q["cross"] = [key for key in q["expected"] if languages[key] != q["lang"]]
    for i in range(SIZE - len(rows) - len(EXCLUDED)):
        subject, body = data["background"][i % len(data["background"])]
        rows.append(dict(id=f"extra-{i}", subject=subject, body=f"{body} #{100000+i}"))
    rows.extend([dict(rows[0], id="outside", account="other"), dict(rows[0], id="trash", folder="TRASH"),
                 dict(rows[0], id="unverified", unverified=True)])
    random.Random(504).shuffle(rows)
    messages = [
        dict(id=row["id"], provider_uid=row["id"], account_id=row.get("account", "personal"),
             folder=row.get("folder", "INBOX"), subject=row["subject"], body_text=row["body"],
             sender=row.get("sender", ""), sender_address=row.get("address", "news@example.test"),
             unverified_connector=row.get("unverified", False),
             internal_date=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=i), backfilled=i < 12)
        for i, row in enumerate(rows)
    ]
    return messages, data["queries"]


@contextmanager
def cluster():
    """Only our own fresh database, with a private Unix socket and no TCP listener."""
    with TemporaryDirectory(dir=".", prefix="mail-probe-") as directory:
        path = str(Path(directory).resolve())
        subprocess.run(["initdb", "-D", path, "-U", "postgres", "--locale=C.UTF-8", "-A", "trust"],
                       check=True, stdout=subprocess.DEVNULL)
        ctl = ["pg_ctl", "-D", path, "-w"]
        subprocess.run([*ctl, "-l", "server.log", "-o", "-h '' -k .", "start"],
                       check=True, cwd=path, stdout=subprocess.DEVNULL)
        try:
            yield path
        finally:
            subprocess.run([*ctl, "-m", "fast", "stop"], check=True, stdout=subprocess.DEVNULL)


def scoped(ids):
    if EXCLUDED.intersection(ids):
        raise ValueError("Scope violation")
    return ids


async def measure(queries, search, baseline=None):
    """Warm each case once, then time three complete passes including any rewrites."""
    rankings = [await search(q) for q in queries]
    samples = []
    for _ in range(3):
        for q, ranking in zip(queries, rankings):
            start = perf_counter()
            result = await search(q)
            samples.append((perf_counter() - start) * 1000)
            if result != ranking:
                raise ValueError("Unstable ranking")
    groups = defaultdict(list)
    incomplete = []
    lost = []
    demoted = []
    for i, (q, ranking) in enumerate(zip(queries, rankings)):
        metrics = score(q["expected"], scoped(ranking))
        groups[q["kind"]].append(metrics)
        if q["kind"] == "meaning":
            for group in ("same", "cross"):
                if q[group]:
                    groups[group].append(score(q[group], ranking))
        if metrics["recall"] < 1:
            incomplete.append(i + 1)
        if baseline is not None and q["kind"] != "meaning":
            if set(q["expected"]).intersection(baseline[i][:K]).difference(ranking[:K]):
                lost.append(i + 1)
            if baseline[i][:1] == q["expected"] and ranking[:1] != q["expected"]:
                demoted.append(i + 1)
    summary = {kind: dict(queries=len(group), first=sum(s["rr"] == 1 for s in group),
                          recall=round(statistics.mean(s["recall"] for s in group), 4),
                          rr=round(statistics.mean(s["rr"] for s in group), 4))
               for kind, group in groups.items()}
    return rankings, dict(scores=summary, incomplete_cases=incomplete, lost_exact_cases=lost,
                          lost_first_cases=demoted,
                          median_ms=round(statistics.median(samples), 2),
                          p95_ms=round(statistics.quantiles(samples, n=100, method="inclusive")[94], 2))


async def benchmark(engine, models):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from db.accessors import mail_message
    from db.models.mail_message import MailMessage

    rows, queries = corpus()
    session = async_sessionmaker(engine, expire_on_commit=False)

    async def lexical(q):
        results = []
        terms = [q["query"]]
        for rewrites in q.get("rewrites", {}).values():
            terms.extend(rewrites)
        for term in terms:
            found = await mail_message.list_page(query=term, account_ids=["personal"], folder="INBOX",
                                                 chat_only=True, limit=DEPTH)
            results.append(scoped([row.id for row in found]))
        return fuse(*results)

    async with engine.begin() as conn:
        version = await conn.scalar(text("SHOW server_version"))
        await conn.execute(text("CREATE EXTENSION pg_trgm"))
        await conn.run_sync(MailMessage.__table__.create)
    size = text("SELECT pg_total_relation_size('mail_message')")
    async with engine.begin() as conn:
        empty = await conn.scalar(size)
    start = perf_counter()
    async with session.begin() as db:
        db.add_all(MailMessage(**row) for row in rows)
    elapsed = perf_counter() - start
    async with engine.begin() as conn:
        await conn.execute(text("ANALYZE mail_message"))
        storage = await conn.scalar(size) - empty
    with patch.object(mail_message, "get_session_maker", return_value=session):
        baseline, stats = await measure(queries, lexical)
        if any(len(ids) < 2 for q, ids in zip(queries, baseline) if q["kind"] != "meaning"):
            raise ValueError("Exact lookups need competing lexical hits")
        print(json.dumps(dict(method="full-text", postgres=version, index_s=round(elapsed, 3),
                              bytes_per_mail=storage / SIZE, **stats)), flush=True)
        for model in models:
            await hybrid(engine, model, rows, queries, lexical, baseline)


async def hybrid(engine, model, rows, queries, lexical, baseline):
    from sqlalchemy import text
    from mail_embeddings import endpoint

    size = text("SELECT pg_total_relation_size('probe_vectors')")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        version = await conn.scalar(text("SELECT extversion FROM pg_extension WHERE extname='vector'"))
        if tuple(map(int, version.split("."))) < (0, 8, 2):
            raise ValueError("Need pgvector >= 0.8.2")
        await conn.execute(text("CREATE TABLE probe_vectors (id text PRIMARY KEY, embedding vector(1024))"))
        empty = await conn.scalar(size)
    with endpoint(model) as embed:
        embed(["Warm up"])
        start = perf_counter()
        async with engine.begin() as conn:
            for batch in batched(rows, 16):
                vectors = embed([r["subject"] + "\n" + r["body_text"][:1000] for r in batch])
                await conn.execute(text("INSERT INTO probe_vectors VALUES (:id, CAST(:v AS vector))"),
                                   [dict(id=r["id"], v=json.dumps(v)) for r, v in zip(batch, vectors, strict=True)])
        elapsed = perf_counter() - start
        async with engine.begin() as conn:
            await conn.execute(text("ANALYZE probe_vectors"))
            storage = await conn.scalar(size) - empty

        async def search(q):
            words = await lexical(q)
            vector, = embed([q["query"]], query=True)
            async with engine.connect() as conn:
                ids = await conn.scalars(text("""
                    SELECT m.id FROM mail_message m JOIN probe_vectors v USING (id)
                    WHERE m.account_id = 'personal' AND m.folder = 'INBOX' AND NOT m.unverified_connector
                    ORDER BY v.embedding <=> CAST(:v AS vector), m.id LIMIT :depth
                """), dict(v=json.dumps(vector), depth=DEPTH))
            return fuse(words, scoped(list(ids)))

        _, stats = await measure(queries, search, baseline)
        print(json.dumps(dict(method=model, pgvector=version, extra_index_s=round(elapsed, 3),
                              extra_bytes_per_mail=storage / SIZE, **stats)), flush=True)
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE probe_vectors"))


async def run(path, models):
    from sqlalchemy.ext.asyncio import create_async_engine

    # The accessor normally imports settings that read .env. This process supplies its own session.
    sys.modules["env.db"] = SimpleNamespace(env=None)
    engine = create_async_engine("postgresql+asyncpg://postgres@/postgres", connect_args={"host": path},
                                 hide_parameters=True)
    try:
        await benchmark(engine, models)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    from mail_embeddings import REVISIONS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()
    with cluster() as socket:
        asyncio.run(run(socket, () if args.baseline_only else REVISIONS))
