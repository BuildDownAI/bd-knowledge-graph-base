"""PR cache (KGB-67): no default cap, details fetched only for new/changed/open PRs.

Warm vs cold run on the same fake gh data, bad cache files, the cache file written
by `cli.main` (also when the run fails), and a failed PR left out of the cache.

Run: PYTHONPATH=. ./.venv/bin/python tests/test_pr_cache.py
Dual-namespace gate (KGB-6):
  KG_NAMESPACE=https://kg.acme.test/ PYTHONPATH=. ./.venv/bin/python tests/test_pr_cache.py
"""
import contextlib
import gzip
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import XSD

sys.path.insert(0, str(Path(__file__).parent))
from test_spine_pr_comments import _make_fixture_repo, _with_fake_gh  # noqa: E402

import kg_ingest.spine as spine  # noqa: E402
from kg_ingest import iris  # noqa: E402
from kg_ingest.spine import PRCommentsIncomplete, add_spine  # noqa: E402

spine._RETRY_DELAYS = (0, 0, 0)
SLUG = "test-org/repo"
DCT_CREATED = URIRef("http://purl.org/dc/terms/created")

_FAKE_GH = r'''#!/usr/bin/env python3
import json, re, sys
state_file = {state!r}
call_log = {call_log!r}
state = json.load(open(state_file))
args = sys.argv[1:]
if args[:1] == ["api"] and "--jq" in args:
    print("main"); sys.exit(0)
if args[:2] == ["api", "graphql"]:
    q = next(a[6:] for a in args if a.startswith("query="))
    nums = [int(m.group(1)) for m in re.finditer(r"pr(\d+): pullRequest", q)]
    with open(call_log, "a") as f:
        f.write(json.dumps(nums) + "\n")
    data = {{}}
    for n in nums:
        if n in state.get("fail", []):
            data["pr%d" % n] = None
            continue
        data["pr%d" % n] = {{
            "comments": {{"totalCount": 1, "nodes": [{{"databaseId": 2000 + n,
                "body": "comment on %d v%s" % (n, state.get("rev", 1)),
                "author": {{"login": "bob", "__typename": "User"}},
                "createdAt": "2026-01-01T00:00:00Z"}}]}},
            "reviews": {{"totalCount": 0, "nodes": []}},
            "reviewThreads": {{"totalCount": 1, "nodes": [{{"isResolved": False,
                "isOutdated": False, "comments": {{"totalCount": 1, "nodes": [{{
                "databaseId": 1000 + n, "body": "please fix this thing",
                "author": {{"login": "rev", "__typename": "User"}},
                "createdAt": "2026-01-01T00:00:00Z", "commit": {{"oid": "abc"}},
                "originalCommit": {{"oid": "abc"}}, "path": "a.py", "line": 3,
                "originalLine": 3}}]}}}}]}},
        }}
    print(json.dumps({{"data": {{"repository": data}}}})); sys.exit(0)
if args[:2] == ["api", "--paginate"] and "/pulls" in args[2]:
    print(json.dumps(state["prs"])); sys.exit(0)
print("fake gh: unhandled " + " ".join(args), file=sys.stderr); sys.exit(1)
'''


def _pr(n, state="closed", updated="2026-01-01T00:00:00Z", created="2025-12-01T00:00:00Z"):
    item = {"number": n, "title": f"PR {n}", "user": {"login": "alice"}, "state": state,
            "merged_at": None if state == "open" else "2026-01-01T00:00:00Z",
            "merge_commit_sha": None, "body": "", "base": {"ref": "main"},
            "updated_at": updated}
    if created:
        item["created_at"] = created
    return item


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.repo = _make_fixture_repo(tmp)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.state = tmp / "state.json"
        self.calls = tmp / "calls.log"
        self.calls.write_text("")
        gh = self.bin / "gh"
        gh.write_text(_FAKE_GH.format(state=str(self.state), call_log=str(self.calls)))
        gh.chmod(0o755)

    def set(self, prs, **kw):
        self.state.write_text(json.dumps({"prs": prs, **kw}))

    def fetched(self) -> list[int]:
        out: list[int] = []
        for line in self.calls.read_text().splitlines():
            out += json.loads(line)
        return out

    def reset_calls(self):
        self.calls.write_text("")

    def spine(self, cache=None, **kw):
        g = Graph()
        with _with_fake_gh(self.bin), contextlib.redirect_stdout(io.StringIO()):
            stats = add_spine(g, self.repo, SLUG, max_commits=None, pr_cache=cache, **kw)
        return g, stats


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def _triples(g):
    return set(g)


def test_no_default_cap_and_pages(env):
    env.set([_pr(n) for n in range(1, 251)])
    g, stats = env.spine()
    assert stats["prs_ingested"] == 250, stats
    assert stats["pr_pages_fetched"] == 3, stats
    assert "prs_omitted_reason" not in stats
    assert stats["pr_cap"] is None
    json.dumps(stats)  # source-results.json must stay serialisable
    print("PASS: no default cap, 250 PRs in one joined array -> 3 pages")


def test_explicit_cap_and_skip(env):
    env.set([_pr(n) for n in range(1, 11)])
    _, stats = env.spine(max_prs=4)
    assert stats["prs_ingested"] == 4 and "capped at 4" in stats["prs_omitted_reason"], stats
    assert sorted(set(env.fetched())) == [1, 2, 3, 4]
    env.reset_calls()
    _, stats = env.spine(max_prs=0)
    assert stats["prs"] == 0 and env.fetched() == []
    assert "pr_details_fetched" not in stats
    print("PASS: explicit cap and max_prs=0")


def test_created_date(env):
    env.set([_pr(1), _pr(2, created=None)])
    g, _ = env.spine()
    p1, p2 = iris.pr(SLUG, 1), iris.pr(SLUG, 2)
    assert (p1, DCT_CREATED, Literal("2025-12-01T00:00:00Z", datatype=XSD.dateTime)) in g
    assert (p2, DCT_CREATED, None) not in g
    print("PASS: dcterms:created present only with created_at")


def test_warm_run_same_graph_no_graphql(env):
    env.set([_pr(n) for n in range(1, 8)])
    cache: dict = {}
    cold_g, cold = env.spine(cache)
    assert cold["pr_details_fetched"] == 7 and cold["pr_details_cached"] == 0, cold
    assert cache[SLUG][3]["detail"]["thread_states"] == {1003: "open"}
    path = env.tmp / "c.json.gz"
    spine.save_pr_cache(path, cache)
    with gzip.open(path, "rt") as f:
        raw = json.load(f)
    assert raw["version"] == spine._PR_CACHE_VERSION
    assert raw["repos"][SLUG]["3"]["detail"]["thread_states"] == {"1003": "open"}

    env.reset_calls()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        loaded = spine.load_pr_cache(path)
    assert "KG_PR_CACHE: loaded 7 PRs" in out.getvalue()
    assert loaded[SLUG][3]["detail"]["thread_states"] == {1003: "open"}
    warm_g, warm = env.spine(loaded)
    assert env.fetched() == [], "warm run must make no GraphQL detail call"
    assert warm["pr_details_fetched"] == 0 and warm["pr_details_cached"] == 7, warm
    assert _triples(warm_g) == _triples(cold_g)
    # And the graph equals a run with no cache at all.
    plain_g, _ = env.spine()
    assert _triples(plain_g) == _triples(warm_g)
    print("PASS: warm run: no GraphQL call, same triples as cold and no-cache run")


def test_changed_open_missing_are_fetched(env):
    prs = [_pr(n) for n in range(1, 6)]
    env.set(prs)
    cache: dict = {}
    env.spine(cache)
    env.reset_calls()
    prs[1]["updated_at"] = "2026-02-01T00:00:00Z"            # changed
    prs[2] = _pr(3, state="open")                            # open
    del cache[SLUG][5]                                       # missing from cache
    env.set(prs, rev=2)
    g, stats = env.spine(cache)
    assert sorted(env.fetched()) == [2, 3, 5], env.fetched()
    assert stats["pr_details_fetched"] == 3 and stats["pr_details_cached"] == 2, stats
    assert cache[SLUG][2]["updated_at"] == "2026-02-01T00:00:00Z"
    assert "comment on 2 v2" in cache[SLUG][2]["detail"]["comments"][0]["body"]
    assert "comment on 1 v1" in cache[SLUG][1]["detail"]["comments"][0]["body"]
    print("PASS: changed, open and missing PRs are fetched; others cached")


def test_cache_keyed_by_repo(env):
    env.set([_pr(1)])
    cache = {"other/repo": {1: {"updated_at": "2026-01-01T00:00:00Z",
                                "detail": {"comments": [], "review_comments": [],
                                           "reviews": [], "thread_states": {}}}}}
    _, stats = env.spine(cache)
    assert stats["pr_details_fetched"] == 1 and "other/repo" in cache and SLUG in cache
    print("PASS: cache entries are per repo")


def test_cap_keeps_other_entries(env):
    env.set([_pr(n) for n in range(1, 6)])
    cache: dict = {}
    env.spine(cache)
    env.spine(cache, max_prs=2)
    assert sorted(cache[SLUG]) == [1, 2, 3, 4, 5]
    print("PASS: a cap keeps cached entries outside the cap")


@pytest.mark.parametrize("kind", ["missing", "corrupt", "version", "malformed", "notjson"])
def test_bad_cache_ignored(env, kind):
    path = env.tmp / "bad.json.gz"
    if kind == "corrupt":
        path.write_bytes(b"not gzip at all")
    elif kind == "version":
        path.write_bytes(gzip.compress(json.dumps(
            {"version": spine._PR_CACHE_VERSION + 1, "repos": {}}).encode()))
    elif kind == "malformed":
        path.write_bytes(gzip.compress(json.dumps(
            {"version": spine._PR_CACHE_VERSION,
             "repos": {SLUG: {"1": {"updated_at": "x"}}}}).encode()))
    elif kind == "notjson":
        path.write_bytes(gzip.compress(b"[1, 2"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cache = spine.load_pr_cache(path)
    assert cache == {}
    assert "KG_PR_CACHE: ignored (" in out.getvalue(), out.getvalue()
    env.set([_pr(n) for n in range(1, 4)])
    _, stats = env.spine(cache)
    assert stats["pr_details_fetched"] == 3 and stats["pr_details_cached"] == 0
    print(f"PASS: {kind} cache ignored, all details fetched")


def _run_main(env, cache_path, extra=()):
    from kg_ingest import cli
    out_dir = env.tmp / "out"
    out_dir.mkdir(exist_ok=True)
    buf = io.StringIO()
    err = None
    with _with_fake_gh(env.bin), \
            patch.object(cli, "OUT_DIR", out_dir), \
            patch.object(cli, "SNAP_DIR", out_dir / "snap"), \
            patch("kg_ingest.snapshot.write_snapshot", return_value={"part_files": 0}), \
            contextlib.redirect_stdout(buf):
        try:
            rc = cli.main(["--repo", str(env.repo), "--repo-slug", SLUG,
                           "--pr-cache", str(cache_path), *extra])
        except Exception as exc:  # the run may fail; the cache file must exist anyway
            rc, err = None, exc
    return rc, err, buf.getvalue(), out_dir.parent / "ai-output" / "pr-cache.json.gz"


def _read(path):
    with gzip.open(path, "rt") as f:
        return json.load(f)["repos"].get(SLUG, {})


def test_cache_file_written_and_failed_pr_left_out(env):
    env.set([_pr(n) for n in range(1, 4)])
    missing = env.tmp / "nope.json.gz"
    rc, err, out, written = _run_main(env, missing)
    assert "KG_PR_CACHE: ignored" in out
    assert written.exists(), (rc, err, out[-500:])
    assert sorted(_read(written)) == ["1", "2", "3"]

    # Second run: PR 2 changed and its fetch fails (null alias); the old entry must go.
    prs = [_pr(1), _pr(2, updated="2026-03-01T00:00:00Z"), _pr(3)]
    env.set(prs, fail=[2])
    env.reset_calls()
    written.replace(env.tmp / "prev.json.gz")
    rc, err, out, written = _run_main(env, env.tmp / "prev.json.gz")
    assert "KG_PR_CACHE: loaded 3 PRs" in out
    assert env.fetched() == [2]
    assert rc == 1 or isinstance(err, PRCommentsIncomplete) or "INCOMPLETE" in out, (rc, err)
    assert sorted(_read(written)) == ["1", "3"], "failed PR must be left out, old entry too"
    print("PASS: pr-cache.json.gz written (also on failure); failed PR left out")


def test_cache_written_without_pr_cache_flag(env):
    env.set([_pr(1), _pr(2)])
    from kg_ingest import cli
    out_dir = env.tmp / "out"
    out_dir.mkdir(exist_ok=True)
    with _with_fake_gh(env.bin), \
            patch.object(cli, "OUT_DIR", out_dir), \
            patch.object(cli, "SNAP_DIR", out_dir / "snap"), \
            patch("kg_ingest.snapshot.write_snapshot", return_value={"part_files": 0}), \
            contextlib.redirect_stdout(io.StringIO()):
        cli.main(["--repo", str(env.repo), "--repo-slug", SLUG])
    written = out_dir.parent / "ai-output" / "pr-cache.json.gz"
    assert written.exists() and sorted(_read(written)) == ["1", "2"]
    print("PASS: cache written with no --pr-cache")


def test_cache_written_when_run_raises(env):
    env.set([_pr(1), _pr(2)])
    real = spine.add_spine

    def boom(g, path, slug, **kw):
        real(g, path, slug, **kw)
        raise RuntimeError("later failure")

    with patch.object(spine, "add_spine", boom):
        rc, err, out, written = _run_main(env, env.tmp / "none.json.gz")
    assert written.exists() and sorted(_read(written)) == ["1", "2"]
    print("PASS: cache kept when the run raises after fetching")


def test_pr_node_keys_pinned():
    """Changing the detail dict must come with a _PR_CACHE_VERSION bump."""
    detail = spine._map_pr_node({}, 1)
    assert sorted(detail) == ["comments", "review_comments", "reviews", "thread_states"]
    assert spine._PR_CACHE_VERSION == 1
    print("PASS: _map_pr_node keys pinned to cache version 1")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-s", "-p", "no:cacheprovider"]))
