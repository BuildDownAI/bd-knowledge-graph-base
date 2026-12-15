"""cards.build_cards over a tiny fixture graph.
Run: PYTHONPATH=. ./.venv/bin/python tests/test_cards.py
"""
import os
import tempfile
from kg_ingest.iris import DEFAULT_NAMESPACE as _DNS, NAMESPACE as _NS
from kg_ingest.cards import build_cards, SNIPPET_CHARS
from kg_query.queries import LEARNING_SNIPPET_CHARS, strip_learning_header
from kg_query.store import RdflibStore

# Realistic learnings comment body (AII-1722 style): marker + metadata + ## Outcome + ## Findings.
# The first 400 characters land inside the ## Outcome section, before ## Findings, so kg:fix
# contains only boilerplate; the lesson text is only in kg:detail.
_DETAIL_BODY = (
    "AII-1722 build-down learnings - pass an explicit reviewer selection"
    " in every post-push review test\n"
    "**Feature:** pass-an-explicit-reviewer-selection-in-every-post-push-review-test\n"
    "**Driven by:** AII-1722\n"
    "**PRs implemented by:** #101\n"
    "**Planned by:** AII-1710\n"
    "\n"
    "## Outcome\n"
    "Merged PR #101 (sha: abc1234def5678abc1234def5678abc1234def56), review approved.\n"
    "Run AII-1722-impl/1: completed, 4 turns. Reviewer: test-reviewer.\n"
    "\n"
    "## Findings\n"
    "Always pass an explicit reviewer in post-push review tests.\n"
    "Without an explicit reviewer override, the system picks randomly.\n"
    "This breaks test reproducibility across multiple runs.\n"
)
_FIX_BODY = _DETAIL_BODY[:400]  # ends inside ## Outcome, before ## Findings

FIXTURE_RAW = """
@prefix kg: <https://example.org/kg/onto#> .
@prefix dcterms: <http://purl.org/dc/terms/> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
<https://example.org/kg/resource/graph/spine> {
  <https://example.org/kg/resource/issue/PROJ-259> a kg:Issue ;
    dcterms:title "Dispatch dedup has no TTL" ;
    kg:label "bug" ;
    kg:label "Ready for Review" ;
    kg:description "A torn-down issue can never be re-dispatched." .
  <https://example.org/kg/resource/topic/dedup> a kg:Topic ; skos:prefLabel "dedup" .
  <https://example.org/kg/resource/comment/PROJ-259/0> a kg:Learning ;
    dcterms:title "PROJ-259 build-up learnings - dedup TTL" ;
    kg:fix "Add a TTL so torn-down issues can be re-dispatched." ;
    kg:tagged <https://example.org/kg/resource/topic/dedup> .
  <https://example.org/kg/resource/adr/0001> a kg:Decision ;
    dcterms:title "Use rdflib backend" ;
    kg:detail "Chosen for zero-infra local dev." .
  <https://example.org/kg/resource/comment/PROJ-259/1> a kg:Learning ;
    dcterms:title "Untagged learning with no fix" .
  <https://example.org/kg/resource/issue/PROJ-260> a kg:Issue ;
    dcterms:title "Untagged issue" ;
    kg:description "No tags on this one." .
}
"""
FIXTURE = FIXTURE_RAW.replace(_DNS, _NS)

def test_cards():
    with tempfile.NamedTemporaryFile("w", suffix=".trig", delete=False) as f:
        f.write(FIXTURE)
        path = f.name
    try:
        cards = build_cards(RdflibStore(path))
    finally:
        os.unlink(path)
    types = {c["type"] for c in cards}
    assert types == {"Learning", "Decision", "Issue"}, types
    assert len(cards) == 5, len(cards)
    learning = next(c for c in cards
                     if c["type"] == "Learning" and "dedup TTL" in c["title"])
    assert "dedup" in learning["card_text"].lower(), learning["card_text"]
    assert "TTL" in learning["card_text"], learning["card_text"]
    issue = next(c for c in cards
                  if c["type"] == "Issue" and c["title"] == "Dispatch dedup has no TTL")
    assert "dedup" in issue["card_text"].lower(), issue["card_text"]
    # Non-lifecycle kg:label is embedded; lifecycle label is filtered out.
    assert "bug" in issue["card_text"].lower(), issue["card_text"]
    assert "ready for review" not in issue["card_text"].lower(), issue["card_text"]

    # Regression: nodes with NO kg:tagged (and, for the Learning, no kg:fix
    # either) must not crash the GROUP_CONCAT/SAMPLE aggregation, and must
    # produce a card_text that is exactly the title (no trailing empty lines
    # for absent tags/snippet).
    untagged_learning = next(c for c in cards
                              if c["type"] == "Learning"
                              and c["title"] == "Untagged learning with no fix")
    assert untagged_learning["card_text"] == untagged_learning["title"], \
        untagged_learning["card_text"]
    assert untagged_learning["snippet"] == ""

    untagged_issue = next(c for c in cards
                           if c["type"] == "Issue" and c["title"] == "Untagged issue")
    assert "dedup" not in untagged_issue["card_text"].lower(), untagged_issue["card_text"]
    assert "No tags on this one." in untagged_issue["card_text"]

    # AC3: Learning allows up to LEARNING_SNIPPET_CHARS; all others keep SNIPPET_CHARS.
    assert all(len(c["snippet"]) <= LEARNING_SNIPPET_CHARS
               for c in cards if c["type"] == "Learning")
    assert all(len(c["snippet"]) <= SNIPPET_CHARS
               for c in cards if c["type"] != "Learning")
    assert cards == sorted(cards, key=lambda c: c["iri"]), "must be IRI-sorted"
    print(f"PASS: build_cards -> {len(cards)} cards {types}")


def test_learning_detail_snippet():
    """Learning cards use kg:detail (stripped) when present; fallbacks work correctly."""
    trig = (
        f"@prefix kg: <{_NS}onto#> .\n"
        f"@prefix dcterms: <http://purl.org/dc/terms/> .\n"
        f"@prefix skos: <http://www.w3.org/2004/02/skos/core#> .\n"
        f"<{_NS}resource/graph/spine> {{\n"
        # AC1/AC2: Learning with both kg:fix (header only) and kg:detail (full body).
        f'  <{_NS}resource/comment/AII-1722/0> a kg:Learning ;\n'
        f'    dcterms:title "AII-1722 reviewer selection learnings" ;\n'
        f'    kg:fix """{_FIX_BODY}""" ;\n'
        f'    kg:detail """{_DETAIL_BODY}""" .\n'
        # AC4: spine.py path — only kg:fix, no header; plain lesson text.
        f'  <{_NS}resource/comment/AII-1722/1> a kg:Learning ;\n'
        f'    dcterms:title "Fix-only learning" ;\n'
        f'    kg:fix "Always use explicit reviewer." .\n'
        # AC5: kg:detail with no recognizable header — keeps original text.
        f'  <{_NS}resource/comment/AII-1722/2> a kg:Learning ;\n'
        f'    dcterms:title "No-header learning" ;\n'
        f'    kg:detail "Direct lesson content, no header." .\n'
        # AC6: neither kg:fix nor kg:detail.
        f'  <{_NS}resource/comment/AII-1722/3> a kg:Learning ;\n'
        f'    dcterms:title "Empty learning" .\n'
        # AC7: Decision card — must be byte-for-byte unchanged.
        f'  <{_NS}resource/adr/9001> a kg:Decision ;\n'
        f'    dcterms:title "Use rdflib backend" ;\n'
        f'    kg:detail "Chosen for zero-infra local dev." .\n'
        f"}}\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".trig", delete=False) as f:
        f.write(trig)
        path = f.name
    try:
        cards = build_cards(RdflibStore(path))
    finally:
        os.unlink(path)

    detail_card = next(c for c in cards if "AII-1722 reviewer" in c["title"])
    fix_card = next(c for c in cards if c["title"] == "Fix-only learning")
    no_header_card = next(c for c in cards if c["title"] == "No-header learning")
    empty_card = next(c for c in cards if c["title"] == "Empty learning")
    decision_card = next(c for c in cards if c["type"] == "Decision")

    # AC1: snippet starts after the header — first content line is ## Findings.
    assert detail_card["snippet"].startswith("## Findings"), \
        f"Expected snippet to start with '## Findings', got: {detail_card['snippet'][:120]!r}"

    # AC2: no header boilerplate in card_text.
    for forbidden in ("**Feature:**", "**Driven by:**", "**PRs implemented by:**",
                      "**Planned by:**", "## Outcome"):
        assert forbidden not in detail_card["card_text"], \
            f"Forbidden header {forbidden!r} found in card_text"

    # AC3: snippet lengths.
    for c in cards:
        if c["type"] == "Learning":
            assert len(c["snippet"]) <= LEARNING_SNIPPET_CHARS, \
                f"Learning snippet too long: {len(c['snippet'])}"
        else:
            assert len(c["snippet"]) <= SNIPPET_CHARS, \
                f"{c['type']} snippet too long: {len(c['snippet'])}"

    # AC4: fix-only (spine.py path) — no crash, snippet is the fix text (no header to strip).
    assert fix_card["snippet"] == "Always use explicit reviewer.", fix_card["snippet"]

    # AC5: no header → original text preserved.
    assert no_header_card["snippet"] == "Direct lesson content, no header.", \
        no_header_card["snippet"]

    # AC6: neither fix nor detail → title only, empty snippet.
    assert empty_card["snippet"] == "", empty_card["snippet"]
    assert empty_card["card_text"] == empty_card["title"], empty_card["card_text"]

    # AC7: Decision card format unchanged.
    assert decision_card["snippet"] == "Chosen for zero-infra local dev."
    assert len(decision_card["snippet"]) <= SNIPPET_CHARS

    print(f"PASS: test_learning_detail_snippet -> {len(cards)} cards")


def test_strip_learning_header():
    """Unit tests for strip_learning_header edge cases."""
    # Typical learnings header stripped, leaving ## Findings content.
    body = (
        "PROJ-1 build-down learnings - some feature\n"
        "**Feature:** some-feature\n"
        "**Driven by:** PROJ-1\n"
        "\n"
        "## Outcome\n"
        "Merged: #42\n"
        "\n"
        "## Findings\n"
        "The lesson is here.\n"
    )
    result = strip_learning_header(body)
    assert result.startswith("## Findings"), repr(result)
    assert "**Feature:**" not in result
    assert "## Outcome" not in result
    assert "Merged: #42" not in result

    # ## Outcome as last section (no following ##): everything after it is stripped.
    # The whole body is boilerplate, so the fallback returns the original body stripped.
    body_no_next = (
        "learnings note\n"
        "**Driven by:** X\n"
        "\n"
        "## Outcome\n"
        "Merged: #1\n"
    )
    result2 = strip_learning_header(body_no_next)
    # Nothing survives stripping → original body returned (non-empty fallback).
    assert result2 == body_no_next.strip()

    # No header at all → returns body unchanged.
    plain = "Just a plain lesson with no header lines."
    assert strip_learning_header(plain) == plain

    # Fully-header body → returns original body (non-empty fallback).
    all_header = "learnings marker\n**Feature:** x\n**Driven by:** y\n"
    assert strip_learning_header(all_header) == all_header.strip()

    # **Outcome:** bold inline line is stripped (distinct from ## Outcome section).
    with_outcome_line = (
        "learnings\n"
        "**Outcome:** shipped\n"
        "\n"
        "Lesson text here.\n"
    )
    result3 = strip_learning_header(with_outcome_line)
    assert "**Outcome:**" not in result3
    assert "Lesson text" in result3

    print("PASS: test_strip_learning_header")


if __name__ == "__main__":
    test_cards()
    test_learning_detail_snippet()
    test_strip_learning_header()
