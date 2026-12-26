"""Offline checks for the synthetic mail search evaluation."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/probes"))
import mail_embeddings
import mail_search as probe
sys.path.pop(0)


def test_rrf_agreement_ties_and_repeated_ids():
    # Two rank-two votes beat one rank-one vote. Equal scores keep lexical order.
    assert probe.fuse(["a", "shared", "a"], ["b", "shared"]) == ["shared", "a", "b"]
    assert probe.fuse(["a", "b"], ["b", "a"]) == ["a", "b"]
    assert probe.fuse([], ["a", "b", "b"]) == ["a", "b"]
    assert probe.fuse([], []) == []


def test_recall_counts_unique_expected_ids_and_rr_uses_first_hit_within_cutoff():
    assert probe.score(["a", "b"], ["x", "a", "a", "y", "z", "b"]) == {"recall": .5, "rr": .5}
    assert probe.score(["a"], ["x"] * 5 + ["a"]) == {"recall": 0, "rr": 0}
    assert probe.score(["a"], []) == {"recall": 0, "rr": 0}


def test_corpus_is_repeatable_and_all_expected_mail_is_in_scope():
    rows, queries = probe.corpus()
    assert (rows, queries) == probe.corpus()
    assert len({m["id"] for m in rows}) == len(rows) == probe.SIZE
    visible = {m["id"] for m in rows if m["account_id"] == "personal" and m["folder"] == "INBOX"}
    assert {m["id"] for m in rows} - visible == {"outside", "trash"}
    assert {q["kind"] for q in queries} == {"meaning", "name", "address", "number"}
    for query in queries:
        assert query["expected"] and set(query["expected"]) <= visible
        assert bool(query.get("rewrites")) == (query["kind"] == "meaning")


def test_measure_flags_each_lost_exact_hit_and_rejects_out_of_scope_results():
    queries = [{"kind": "name", "expected": ["a"]}, {"kind": "number", "expected": ["b"]}]

    async def search(q):
        return ["b"]

    _, stats = asyncio.run(probe.measure(queries, search, [["a"], ["b"]]))
    assert stats["incomplete_cases"] == [1]
    assert stats["lost_exact_cases"] == [1]

    async def leaked(q):
        return ["outside"]

    with pytest.raises(ValueError, match="Scope violation"):
        asyncio.run(probe.measure(queries, leaked))


def test_missing_dependency_stops_before_next_model(monkeypatch):
    calls = []

    def unavailable(model, name, **options):
        calls.append(model)
        raise OSError()

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=unavailable))
    with pytest.raises(SystemExit, match="not measured"):
        mail_embeddings.download()
    assert calls == [mail_embeddings.BGE]
