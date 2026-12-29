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
    visible = {m["id"] for m in rows if m["account_id"] == "personal" and m["folder"] == "INBOX"
               and not m["unverified_connector"]}
    assert {m["id"] for m in rows} - visible == {"outside", "trash", "unverified"}
    assert {q["kind"] for q in queries} == {"meaning", "name", "address", "number"}
    targets = {key for q in queries for key in q["expected"]}
    by_date = sorted(rows, key=lambda row: row["internal_date"])
    quarter = probe.SIZE // 4
    for i in range(0, probe.SIZE, quarter):
        assert targets.intersection(m["id"] for m in by_date[i:i + quarter])
    for query in queries:
        assert query["expected"] and set(query["expected"]) <= visible
        assert bool(query.get("rewrites")) == (query["kind"] == "meaning")
        if query["kind"] == "meaning":
            assert set(query["rewrites"]) == {"de", "en"}
            assert all(len(terms) == 2 for terms in query["rewrites"].values())
            assert set(query["same"]).isdisjoint(query["cross"])
            assert set(query["same"] + query["cross"]) == set(query["expected"])
        else:
            matches = [m["id"] for m in by_date if m["id"] in visible and any(
                query["query"] in m[field] for field in ("sender", "sender_address", "subject", "body_text")
            )]
            assert len(matches) >= 2
            assert matches[-1:] == query["expected"]


def test_language_scores_split_mixed_targets_without_filtering_the_ranking():
    _, queries = probe.corpus()
    query = next(q for q in queries if q["query"] == "Nebenkosten")

    async def search(q):
        return ["other", "power"]

    _, stats = asyncio.run(probe.measure([query], search))
    scores = stats["scores"]
    assert scores["meaning"]["recall"] == .5
    assert scores["same"]["recall"] == 0
    assert scores["cross"] == {"queries": 1, "first": 0, "recall": 1, "rr": .5}


def test_rrf_can_demote_an_exact_hit_without_losing_it_at_five():
    baseline = ["latest", "older"]

    async def search(q):
        return probe.fuse(baseline, ["older"])

    _, stats = asyncio.run(probe.measure([{"kind": "name", "expected": ["latest"]}], search, [baseline]))
    assert stats["scores"]["name"]["first"] == 0
    assert stats["lost_first_cases"] == [1]
    assert stats["lost_exact_cases"] == []


def test_measure_flags_only_exact_hits_previously_found():
    queries = [{"kind": "name", "expected": ["a"]}, {"kind": "number", "expected": ["b"]}]

    async def search(q):
        return ["b"]

    _, stats = asyncio.run(probe.measure(queries, search, [["other", "a"], ["b"]]))
    assert stats["incomplete_cases"] == [1]
    assert stats["lost_exact_cases"] == [1]
    assert stats["lost_first_cases"] == []


@pytest.mark.parametrize("excluded", ["outside", "trash", "unverified"])
def test_measure_rejects_out_of_scope_results(excluded):
    async def leaked(q):
        return [excluded]

    with pytest.raises(ValueError, match="Scope violation"):
        asyncio.run(probe.measure([{"kind": "name", "expected": ["a"]}], leaked))


def test_missing_dependency_stops_before_next_model(monkeypatch):
    calls = []

    def unavailable(model, name, **options):
        calls.append(model)
        raise OSError()

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=unavailable))
    with pytest.raises(SystemExit, match="not measured"):
        mail_embeddings.download()
    assert calls == [mail_embeddings.BGE]
