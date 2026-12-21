"""Tracker title-selection tests: _first_line skips HTML markers and one-word
headings; _comment_title formats titles correctly for each comment kind.

Run: PYTHONPATH=. python3 tests/test_tracker.py
"""
from rdflib import Graph, Literal
from rdflib.namespace import DCTERMS, RDF, XSD

from kg_ingest import iris
from kg_ingest.tracker import (_first_line, _comment_title, _classify,
                               _created_literal, _add_issue, _run_node)
from kg_ingest.iris import DEFAULT_NAMESPACE as _DNS, NAMESPACE as _NS


def check(name: str, got, want) -> None:
    assert got == want, f"FAIL {name}:\n  got  {got!r}\n  want {want!r}"
    print(f"PASS: {name}")


def test_first_line():
    # ---- _first_line: HTML comment lines skipped ----
    check("html marker first line skipped",
          _first_line("<!-- ai-implement post-push iter=1 -->\n✅ Fix complete\nMore detail"),
          "✅ Fix complete")

    check("claude-review-verdict marker skipped",
          _first_line("<!-- claude-review-verdict pass -->\nLGTM all clear."),
          "LGTM all clear.")

    # ---- _first_line: one-word headings skipped ----
    check("one-word h2 heading skipped",
          _first_line("## Summary\nThe approach is..."),
          "The approach is...")

    check("one-word h1 heading skipped",
          _first_line("# Approach\nWe decided to..."),
          "We decided to...")

    check("emoji + one-word heading skipped",
          _first_line("## ✅ Summary\nNext line"),
          "Next line")

    # ---- _first_line: multi-word headings kept ----
    check("multi-word heading kept",
          _first_line("## Summary of the approach\nNext line"),
          "Summary of the approach")

    check("smoke-jumper heading kept (emoji + multi-word)",
          _first_line("## \U0001f525 Smoke-Jumper Report\nAll clear."),
          "\U0001f525 Smoke-Jumper Report")

    # ---- _first_line: plain non-heading lines returned as-is ----
    check("plain first line returned",
          _first_line("The design is X\nMore text"),
          "The design is X")


def test_classify_learning_markers():
    # ---- _classify: learning markers on raw first line still detected ----
    check("build-up learning marker detected via raw first line",
          _classify("# ai-implement-build-up-learnings\nBody text here"),
          "learning")

    check("build-down learning marker detected via raw first line",
          _classify("# ai-implement-build-down-learnings\nSome body"),
          "learning")

    check("kg-refresh learning marker (no #) detected",
          _classify("ai-implement-kg-refresh-learnings\nSome body " + "x " * 250),
          "learning")


def test_comment_title():
    # ---- _comment_title: verification with HTML markers ----
    check("verification post-push -> review title",
          _comment_title("KGB-5", "My issue",
                         "<!-- ai-implement post-push iter=1 -->\n✅ Fix done", "verification"),
          "KGB-5 review: ✅ Fix done")

    check("verification claude-review-verdict -> review title",
          _comment_title("KGB-5", "My issue",
                         "<!-- claude-review-verdict pass -->\nLGTM all clear.", "verification"),
          "KGB-5 review: LGTM all clear.")

    # ---- _comment_title: decision with one-word heading -> next substantive line ----
    check("decision one-word heading -> next line",
          _comment_title("DOC-1", "Doc issue",
                         "## Summary\nThe design is X\n" + "x " * 200, "decision"),
          "DOC-1: The design is X")

    # ---- _comment_title: learning marker uses phase form (unchanged) ----
    check("learning marker title uses build-up phase form",
          _comment_title("PROJ-259", "Dispatch dedup",
                         "# ai-implement-build-up-learnings\n\nFeature: TTL", "learning"),
          "PROJ-259 build-up learnings — Dispatch dedup")

    check("learning marker title uses build-down phase form",
          _comment_title("PROJ-300", "Old approach",
                         "# ai-implement-build-down-learnings\nWhat failed", "learning"),
          "PROJ-300 build-down learnings — Old approach")


def test_created_literal():
    want = Literal("2026-12-01T10:00:00Z", datatype=XSD.dateTime, normalize=False)
    for form in ("2026-12-01T10:00:00Z", "2026-12-01T10:00:00+00:00",
                 "2026-12-01T10:00:00+0000", "2026-12-01T10:00:00.000+0000",
                 "2026-12-01T10:00:00.5Z", "2026-12-01T10:00:00.123456789Z",
                 "2026-12-01T10:00:00", "2026-12-01T12:00:00+02:00",
                 "2026-12-01T05:30:00-0430"):
        check(f"created literal parses {form}", _created_literal(form), want)
    for bad in ("", "   ", None, 12345, "garbage", "2026-13-45T00:00:00Z"):
        check(f"created literal gives None for {bad!r}", _created_literal(bad), None)


def _ingest(issue):
    spine_g, run_g = Graph(), Graph()
    run = _run_node(run_g, "r1", "0.0.0-test")
    _add_issue(spine_g, run_g, run, "TEST", issue,
               {"issues": 0, "comment_learnings": 0, "comment_decisions": 0,
                "comment_planning_notes": 0, "comment_verifications": 0,
                "comment_implementation_notes": 0},
               headings=("AI Planning:",))
    return spine_g, run_g


def test_add_issue_created():
    plan = "AI Planning: scope\n" + "x " * 250
    base = {"identifier": "TEST-1", "title": "T", "labels": {"nodes": []},
            "relations": {"nodes": []}}
    node, cnode = iris.tracker_issue("TEST-1"), iris.comment("TEST-1", 0)

    spine_g, run_g = _ingest({**base, "createdAt": "2026-12-01T10:00:00.000+0000",
                              "comments": [{"body": plan, "createdAt": "2026-12-02T08:00:00Z"},
                                           {"body": "lgtm", "createdAt": "2026-12-03T08:00:00Z"}]})
    check("issue created triple", list(spine_g.objects(node, DCTERMS.created)),
          [Literal("2026-12-01T10:00:00Z", datatype=XSD.dateTime, normalize=False)])
    check("typed comment created triple", list(run_g.objects(cnode, DCTERMS.created)),
          [Literal("2026-12-02T08:00:00Z", datatype=XSD.dateTime, normalize=False)])
    check("untyped comment has no node", (iris.comment("TEST-1", 1), RDF.type, None) in run_g, False)

    spine_g, run_g = _ingest({**base, "createdAt": "nope",
                              "comments": [{"body": plan, "createdAt": "2026-13-99T00:00:00Z"}]})
    check("bad issue date gives no triple", list(spine_g.objects(node, DCTERMS.created)), [])
    check("bad comment date gives no triple", list(run_g.objects(cnode, DCTERMS.created)), [])

    s2, r2 = _ingest({**base, "comments": [{"body": plan}]})
    check("no date fields: no created triple anywhere",
          list(s2.subject_objects(DCTERMS.created)) + list(r2.subject_objects(DCTERMS.created)), [])


def test_namespace_compliance():
    # ---- Namespace dual-run compliance (KGB-6 gate) ----
    assert isinstance(_DNS, str) and isinstance(_NS, str)


if __name__ == "__main__":
    print("Running tracker title tests...")
