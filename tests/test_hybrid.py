"""Hybrid search fuses lexical + semantic (RRF), boosts exact IDs, and degrades
to lexical-only when the vector index is missing. Vector arm gated on fastembed.
Run: PYTHONPATH=. ./.venv/bin/python tests/test_hybrid.py
"""
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fastembed  # noqa: F401  # presence-check import; result captured in HAVE flag above
    HAVE = True
except ImportError:
    HAVE = False

from kg_query import hybrid, semantic
from kg_query.store import RdflibStore, get_store
from kg_ingest.iris import DEFAULT_NAMESPACE as _DNS, NAMESPACE as _NS
from kg_ingest.embed import build_embeddings

FIXTURE_RAW = """
@prefix kg: <https://example.org/kg/onto#> .
@prefix dcterms: <http://purl.org/dc/terms/> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
<https://example.org/kg/resource/graph/spine> {
  <https://example.org/kg/resource/comment/PROJ-259/0> a kg:Learning ;
    dcterms:title "Dispatch dedup has no TTL - a torn-down issue can never be re-dispatched" ;
    kg:fix "Add a TTL so a torn-down issue can be re-dispatched." ;
    kg:tagged <https://example.org/kg/resource/topic/dedup> .
  <https://example.org/kg/resource/topic/dedup> a kg:Topic ; skos:prefLabel "dedup" .
  <https://example.org/kg/resource/comment/PROJ-222/0> a kg:Learning ;
    dcterms:title "Auto-merge child PRs into feature branches" ;
    kg:fix "Recursively merge completed child PRs up the feature tree." ;
    kg:tagged <https://example.org/kg/resource/topic/branching> .
  <https://example.org/kg/resource/topic/branching> a kg:Topic ; skos:prefLabel "branching" .
  <https://example.org/kg/resource/issue/PROJ-260> a kg:Issue ;
    dcterms:title "Widget rendering glitch in the admin dashboard" ;
    kg:label "widget" ;
    kg:description "Widgets flicker on load." .
}
"""
FIXTURE = FIXTURE_RAW.replace(_DNS, _NS)


def _fixture_store():
    d = tempfile.mkdtemp()
    Path(d, "g.trig").write_text(FIXTURE)
    return RdflibStore(os.path.join(d, "g.trig")), Path(d)


def test_get_store_data_dir():
    """get_store() with KG_DATA_DIR loads graph.trig from that directory (AC2 graph side)."""
    d = tempfile.mkdtemp()
    Path(d, "graph.trig").write_text(FIXTURE)
    saved = {k: os.environ.pop(k, None) for k in ("KG_TRIG", "KG_DATA_DIR")}
    os.environ["KG_DATA_DIR"] = d
    try:
        store = get_store()
        rows = store.select("SELECT * WHERE { ?s ?p ?o } LIMIT 1")
        assert rows, f"expected at least one row from get_store() with KG_DATA_DIR={d}"
        print("PASS: KG_DATA_DIR -> graph.trig loaded by get_store()")
    finally:
        os.environ.pop("KG_DATA_DIR", None)
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def test_get_store_kg_trig_wins():
    """KG_TRIG overrides KG_DATA_DIR when resolving the graph file (AC4)."""
    d_trig = tempfile.mkdtemp()
    Path(d_trig, "graph.trig").write_text(FIXTURE)
    d_data = tempfile.mkdtemp()  # intentionally empty — raises if get_store() reads it
    saved = {k: os.environ.pop(k, None) for k in ("KG_TRIG", "KG_DATA_DIR")}
    os.environ["KG_TRIG"] = str(Path(d_trig) / "graph.trig")
    os.environ["KG_DATA_DIR"] = d_data
    try:
        store = get_store()
        rows = store.select("SELECT * WHERE { ?s ?p ?o } LIMIT 1")
        assert rows, "expected at least one row; get_store() should have used KG_TRIG"
        print("PASS: KG_TRIG beats KG_DATA_DIR in get_store()")
    finally:
        os.environ.pop("KG_TRIG", None)
        os.environ.pop("KG_DATA_DIR", None)
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def test_hybrid_npz_from_env():
    """hybrid_search with no npz_path arg respects KG_NPZ env var via resolve_npz()."""
    store, _ = _fixture_store()
    semantic._index = None
    saved = {k: os.environ.pop(k, None) for k in ("KG_NPZ", "KG_DATA_DIR")}
    os.environ["KG_NPZ"] = "/nonexistent/env-driven.npz"
    try:
        r = hybrid.hybrid_search(store, "dedup")  # no npz_path — resolved from env
        assert r["degraded"] is True, r
        assert r["results"], r
    finally:
        os.environ.pop("KG_NPZ", None)
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    print("PASS: hybrid_search default respects KG_NPZ env var")


def test_degraded_lexical_only():
    store, _ = _fixture_store()
    semantic._index = None
    r = hybrid.hybrid_search(store, "dedup", npz_path=Path("/nonexistent/x.npz"))
    assert r["degraded"] is True, r
    assert r["results"], r
    assert any("PROJ-259" in x["iri"] for x in r["results"]), r
    assert all(x["matched_by"] == ["lexical"] for x in r["results"]), r
    print("PASS: missing sidecar -> degraded lexical-only")


def test_lexical_only_hit_has_type():
    store, _ = _fixture_store()
    semantic._index = None
    r = hybrid.hybrid_search(store, "dedup", npz_path=Path("/nonexistent/x.npz"))
    assert r["degraded"] is True, r
    lexical_hits = [x for x in r["results"] if x["matched_by"] == ["lexical"]]
    assert lexical_hits, f"expected lexical-only hits, got: {r['results']}"
    assert all(x["type"] is not None for x in lexical_hits), \
        f"lexical-only hits must have non-null type: {lexical_hits}"
    hit = next(x for x in lexical_hits if "PROJ-259" in x["iri"])
    assert hit["type"] == "Learning", f"expected type=Learning, got: {hit['type']}"
    print(f"PASS: lexical-only hit carries type={hit['type']!r}")


def test_paraphrase_via_semantic():
    store, d = _fixture_store()
    build_embeddings(store, out_dir=d)
    semantic._index = None
    r = hybrid.hybrid_search(store, "how do we stop re-dispatching a torn-down issue",
                             limit=5, npz_path=d / "embeddings.npz")
    assert r["degraded"] is False, r
    top = r["results"][0]
    assert "dedup" in (top["title"] + (top.get("snippet") or "")).lower(), top
    assert "semantic" in top["matched_by"], top
    # scores descending
    assert all(r["results"][i]["score"] >= r["results"][i + 1]["score"]
               for i in range(len(r["results"]) - 1)), r
    print(f"PASS: paraphrase surfaces dedup via {top['matched_by']}")


def test_exact_id_boost():
    store, d = _fixture_store()
    build_embeddings(store, out_dir=d)
    semantic._index = None
    r = hybrid.hybrid_search(store, "PROJ-260", limit=5, npz_path=d / "embeddings.npz")
    assert r["results"], r
    assert "PROJ-260" in r["results"][0]["iri"], r["results"][0]
    print("PASS: exact issue-key ranked first")


def test_partial_id_no_false_boost():
    # "PROJ-26" is a valid-looking key token but NOT a whole-token match for
    # "PROJ-260" — the boost must not fire (no result gets the dominant +1.0).
    store, d = _fixture_store()
    build_embeddings(store, out_dir=d)
    semantic._index = None
    r = hybrid.hybrid_search(store, "PROJ-26", limit=5, npz_path=d / "embeddings.npz")
    assert all(x["score"] < 1.0 for x in r["results"]), r
    print("PASS: partial issue-key does not false-boost PROJ-260")


NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def _days_ago(n):
    return (NOW - timedelta(days=n)).isoformat()


def test_recency_weight_values():
    assert hybrid.recency_weight(None, NOW) == 1.0
    assert hybrid.recency_weight("", NOW) == 1.0
    assert hybrid.recency_weight("garbage", NOW) == 1.0
    assert hybrid.recency_weight("2026-13-45", NOW) == 1.0
    assert abs(hybrid.recency_weight(NOW.isoformat(), NOW) - 1.0) < 1e-9
    assert abs(hybrid.recency_weight(_days_ago(90), NOW) - 0.75) < 1e-9
    assert abs(hybrid.recency_weight(_days_ago(3650), NOW) - 0.5) < 0.001
    assert hybrid.recency_weight(_days_ago(3650), NOW) >= 0.5
    assert hybrid.recency_weight(_days_ago(-30), NOW) == 1.0  # future: floored
    print("PASS: recency_weight values")


def test_recency_weight_date_formats():
    for d in ("2026-02-01T00:00:00Z", "2026-02-01T00:00:00+00:00",
              "2026-02-01T00:00:00+0000", "2026-02-01T00:00:00", "2026-02-01T00:00:00.5Z",
              "2026-02-01"):
        w = hybrid.recency_weight(d, NOW)
        assert 0.5 < w < 0.75, (d, w)
    # offsets shift the instant: 17:00-07:00 is 00:00Z next day
    a = hybrid.recency_weight("2026-01-31T17:00:00-07:00", NOW)
    b = hybrid.recency_weight("2026-02-01T00:00:00Z", NOW)
    assert abs(a - b) < 1e-9, (a, b)
    print("PASS: Z / offsets / naive parse without TypeError")


class _Patched:
    """Swap the two legs and the date lookup for fakes (no embeddings, no graph)."""

    def __init__(self, sem, lex, dates):
        self.sem, self.lex, self.dates = sem, lex, dates
        self.date_calls = []

    def __enter__(self):
        self._orig = (semantic.semantic_search, hybrid.queries.kg_search,
                      hybrid.queries.node_dates)
        semantic.semantic_search = lambda q, n, npz_path=None: {"results": self.sem}
        hybrid.queries.kg_search = lambda st, q, n: {"results": self.lex}

        def nd(st, iris):
            self.date_calls.append(list(iris))
            return {i: d for i, d in self.dates.items() if i in iris}
        hybrid.queries.node_dates = nd
        return self

    def __exit__(self, *a):
        (semantic.semantic_search, hybrid.queries.kg_search,
         hybrid.queries.node_dates) = self._orig


def _hit(iri, title="t"):
    return {"iri": iri, "title": title, "type": "Learning", "snippet": "s"}


def _run(sem, lex, dates, query="plain words", limit=10):
    with _Patched(sem, lex, dates) as p:
        r = hybrid.hybrid_search(None, query, limit=limit, npz_path=Path("/x"), now=NOW)
    return r, p


def test_newer_ranks_first_on_equal_rrf():
    # both are rank 0 in one leg -> identical RRF; "a-old" sorts first by IRI
    r, p = _run([_hit("http://x/a-old")], [_hit("http://x/b-new")],
                {"http://x/a-old": _days_ago(700), "http://x/b-new": _days_ago(1)})
    assert [x["iri"] for x in r["results"]] == ["http://x/b-new", "http://x/a-old"], r
    assert len(p.date_calls) == 1, p.date_calls
    print("PASS: newer first on equal RRF, one date query")


def test_tie_orders_by_iri():
    r, _ = _run([_hit("http://x/b")], [_hit("http://x/a")], {})
    assert [x["iri"] for x in r["results"]] == ["http://x/a", "http://x/b"], r
    print("PASS: ties order by IRI")


def test_old_exact_key_still_leads():
    old = "http://x/issue/PROJ-9"
    r, _ = _run([_hit("http://x/new"), _hit(old, "PROJ-9 old")], [],
                {old: _days_ago(5000), "http://x/new": _days_ago(0)}, query="PROJ-9")
    assert r["results"][0]["iri"] == old, r
    # boost unweighted: 1.0 + rrf*~0.5
    assert abs(r["results"][0]["score"] - (1.0 + hybrid._rrf(1) * 0.5)) < 1e-3, r
    print("PASS: old exact issue key leads")


def test_undated_keeps_rrf_score():
    r, _ = _run([_hit("http://x/doc")], [], {"http://x/doc": "not a date"})
    assert r["results"][0]["score"] == round(hybrid._rrf(0), 4), r
    r, _ = _run([_hit("http://x/doc")], [], {})
    assert r["results"][0]["score"] == round(hybrid._rrf(0), 4), r
    print("PASS: undated / unparsable keeps its RRF score")


def test_cut_after_weighting_and_no_dates_query_when_empty():
    # rank-0 old item vs rank-1 new item: weighting flips them, then limit=1 keeps the new one
    r, _ = _run([_hit("http://x/old"), _hit("http://x/new")], [],
                {"http://x/old": _days_ago(5000), "http://x/new": _days_ago(0)}, limit=1)
    assert [x["iri"] for x in r["results"]] == ["http://x/new"], r
    r, p = _run([], [], {})
    assert r["results"] == [] and p.date_calls == [[]], p.date_calls
    print("PASS: sort then cut to limit")


def test_node_dates_created_first_over_mergedat():
    d = tempfile.mkdtemp()
    Path(d, "g.trig").write_text("""
@prefix kg: <%sonto#> .
@prefix dcterms: <http://purl.org/dc/terms/> .
<%sresource/graph/g> {
  <%sresource/a> dcterms:created "2020-01-01T00:00:00Z" ; kg:mergedAt "2026-01-01T00:00:00Z" ;
          dcterms:modified "2026-05-05T00:00:00Z" .
  <%sresource/b> kg:mergedAt "2025-01-01T00:00:00Z" .
  <%sresource/c> dcterms:modified "2026-05-05T00:00:00Z" .
}
""" % (_NS, _NS, _NS, _NS, _NS))
    store = RdflibStore(os.path.join(d, "g.trig"))
    base = _NS + "resource/"
    got = hybrid.queries.node_dates(store, [base + "a", base + "b", base + "c"])
    assert got == {base + "a": "2020-01-01T00:00:00Z", base + "b": "2025-01-01T00:00:00Z"}, got
    assert hybrid.queries.node_dates(store, []) == {}
    print("PASS: node_dates created first, mergedAt fallback, never modified")


def main():
    test_recency_weight_values()
    test_recency_weight_date_formats()
    test_newer_ranks_first_on_equal_rrf()
    test_tie_orders_by_iri()
    test_old_exact_key_still_leads()
    test_undated_keeps_rrf_score()
    test_cut_after_weighting_and_no_dates_query_when_empty()
    test_node_dates_created_first_over_mergedat()
    test_get_store_data_dir()
    test_get_store_kg_trig_wins()
    test_hybrid_npz_from_env()
    test_degraded_lexical_only()
    test_lexical_only_hit_has_type()
    if not HAVE:
        print("SKIP: fastembed not installed — vector arm not exercised")
        return
    test_paraphrase_via_semantic()
    test_exact_id_boost()
    test_partial_id_no_false_boost()
    print("\nall hybrid tests passed")


if __name__ == "__main__":
    main()
