"""Tracker ingester — Linear issues as a THIRD spine source (runbook §2.7).

A company's tracker holds work for many repos; we ingest only the team(s) bound
to this repo in sources.yml. Two layers, same as the rest of the graph:

  * SPINE  (deterministic, from the Linear API) -> kg:Issue / kg:Project nodes,
    their status/labels/branch, and the issue<->issue graph (parent, blocks,
    related). Idempotent on Linear's stable identifiers (e.g. PROJ-123).
  * SEMANTIC (provenanced) -> a Learning or Decision node for each substantive
    comment (the "build-up / build-down learnings" and human decision rationale
    are the gold here), each wasDerivedFrom its Issue and wasGeneratedBy the run.

The loop to code is closed on BOTH ends: the spine reference-scanner already
emits `<pr|commit> kg:references <issue/PROJ-NNN>` when a PR/commit mentions the
key; here we flesh out that same node and add its tracker edges.

Auth: LINEAR_API_KEY in the environment (a Linear personal API key). No key ->
the ingester raises, so a tracker run never silently produces an empty graph.
"""
from __future__ import annotations

import os
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

import requests
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF, RDFS, SKOS, XSD, Namespace

from . import iris, normalize, sources

KG = iris.KG
PROV = Namespace("http://www.w3.org/ns/prov#")
DCTERMS = Namespace("http://purl.org/dc/terms/")

LINEAR_URL = "https://api.linear.app/graphql"

# A comment is treated as a Learning when it carries a build-up/down learnings
# marker; as a Decision when it is substantial human rationale; else skipped.
_LEARNING_MARKERS = (
    "ai-implement-build-up-learnings",
    "ai-implement-build-down-learnings",
    "build-down-learnings",
    "build-up-learnings",
    "ai-implement-kg-refresh-learnings",
)
_DECISION_MIN_CHARS = 400

# PR review content classification (KGB-47)
_CODEX_REVIEW_MARKERS = frozenset([
    "codex-code-review-finding:v1",
    "codex-review-receipt:v1",
    "codex-review-state:v1",
])
_AII_REVIEW_FINDING_MARKER = "<!-- ai-implement review-finding:v1 -->"
_AII_REVIEW_BODY_MARKER = "<!-- ai-implement native-review -->"
_REVIEW_APPROVAL_RE = re.compile(
    r"^(lgtm|👍|looks good to me|thanks?!?|thank you!?|:thumbsup:|✅|shipit|:ship:|:\+1:)[\s!.,]*$",
    re.IGNORECASE,
)
_SMOKE_JUMPER_HEADING = "## \U0001f525 Smoke-Jumper Report"
# "AI Planning:" is always treated as a planning-note heading on the tracker
# path (injected by _add_issue). comment_headings: in sources.yml adds extras.
_BUILTIN_PLANNING_HEADING = "AI Planning:"

# Linear workflow-STATE labels the orchestrator uses to drive the pipeline
# (the AI-Implement pipeline lifecycle: AI-Implement -> AI-Planning -> Plan-Complete -> AI-Working ->
# Ready for Review). These are process state, not subject matter — they swamp
# the real topics, so we keep them as kg:label literals but do NOT promote them
# to kg:tagged topics. Edit this set to tune what counts as "process noise".
_LIFECYCLE_LABELS = {
    "ai-implement", "ai-planning", "ai-working",
    "plan-complete", "ready for review",
}

# The issue selection, once. The live query is built from it, and the
# tracker-data (file) path reports any record that lacks one of these fields,
# so the pipeline's proxy and this ingest cannot drift apart silently (KGA-8).
ISSUE_FIELDS: tuple[str, ...] = (
    "identifier",
    "title",
    "description",
    "branchName",
    "state { name type }",
    "labels { nodes { name } }",
    "project { name }",
    "parent { identifier }",
    "comments(first: 50) { nodes { body user { name } } }",
    "relations { nodes { type relatedIssue { identifier } } }",
)

# Top-level key of each selection, e.g. "comments" for "comments(first: 50) { ... }".
ISSUE_FIELD_NAMES: tuple[str, ...] = tuple(
    f.split("(")[0].split(" ")[0] for f in ISSUE_FIELDS
)

_ISSUES_QUERY = """
query($team: String!, $after: String) {
  issues(first: 100, after: $after,
         filter: { team: { key: { eq: $team } } }) {
    pageInfo { hasNextPage endCursor }
    nodes {
      %s
    }
  }
}
""" % "\n      ".join(ISSUE_FIELDS)


def _bind(g: Graph) -> None:
    g.bind("kg", KG)
    g.bind("kgr", iris.KGR)
    g.bind("prov", PROV)
    g.bind("dcterms", DCTERMS)
    g.bind("skos", SKOS)


def _run_node(g: Graph, run_id: str, pipeline_ver: str) -> URIRef:
    r = URIRef(f"{iris.KGR}run/{run_id}")
    g.add((r, RDF.type, KG.ExtractionRun))
    g.add((r, KG.pipelineVer, Literal(pipeline_ver)))
    g.add((r, KG.model, Literal("deterministic-tracker")))
    g.add((r, KG.promptHash, Literal("n/a-deterministic")))
    g.add((r, KG.notes, Literal("Phase-1 deterministic Linear ingest (§2.7)")))
    return r


def _post(query: str, variables: dict, api_key: str) -> dict:
    resp = requests.post(
        LINEAR_URL, json={"query": query, "variables": variables},
        headers={"Authorization": api_key, "Content-Type": "application/json"},
        timeout=45,
    )
    resp.raise_for_status()
    payload = resp.json()
    if "errors" in payload:
        raise RuntimeError(f"Linear GraphQL error: {payload['errors']}")
    return payload["data"]


def _fetch_team_issues(team: str, api_key: str) -> list[dict]:
    out, after = [], None
    while True:
        data = _post(_ISSUES_QUERY, {"team": team, "after": after}, api_key)
        conn = data["issues"]
        out.extend(conn["nodes"])
        if not conn["pageInfo"]["hasNextPage"]:
            return out
        after = conn["pageInfo"]["endCursor"]


def _topic(g: Graph, tag: str) -> URIRef:
    t = iris.topic(tag)
    g.add((t, RDF.type, KG.Topic))
    g.add((t, SKOS.prefLabel, Literal(tag)))
    return t


# ZWJ (U+200D), VS-16 (U+FE0F), combining enclosing keycap (U+20E3)
_EMOJI_JOINERS = frozenset(["‍", "️", "⃣"])


def _is_emoji_token(s: str) -> bool:
    """Return True if the token consists only of emoji/symbol codepoints."""
    return bool(s) and all(
        unicodedata.category(c) in ("So", "Sk", "Sm", "Mn") or c in _EMOJI_JOINERS
        for c in s
    )


def _first_line(body: str) -> str:
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        # Skip whole-line HTML comments (e.g. orchestrator markers like <!-- ai-implement post-push ... -->)
        if s.startswith("<!--") and s.endswith("-->"):
            continue
        if s.startswith("#"):
            text = s.lstrip("#").strip()
            if not text:
                continue
            # Skip bare one-word headings (Summary, Approach, Checklist, etc.)
            # Emoji-only tokens don't count as words.
            words = [w for w in text.split() if not _is_emoji_token(w)]
            if len(words) <= 1:
                continue
            return text
        return s
    return ""


def _classify(body: str, *, headings: tuple = (), is_bot: bool = False) -> str | None:
    # A learning marker only counts on the FIRST line — the bd-build-up/down
    # skills lead the comment with `# ai-implement-build-{up,down}-learnings`.
    # Matching the marker anywhere in the body over-catches planning/summary
    # comments that merely mention it (keeps _classify aligned with _comment_title).
    # Use the raw first line (not _first_line) so the marker is detected even when
    # _first_line skips it (a one-word heading like `# ai-implement-build-up-learnings`).
    raw_first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    raw_first_lower = raw_first.lstrip("#").strip().lower()
    if any(m in raw_first_lower for m in _LEARNING_MARKERS):
        return "learning"
    if raw_first.startswith(_SMOKE_JUMPER_HEADING):
        return "verification"
    # Planning note: first line starts with any heading in the caller-supplied list.
    # "AI Planning:" is injected by _add_issue; _classify itself has no built-in default
    # so existing callers without headings retain the old Decision behaviour.
    if headings and any(raw_first.startswith(h) for h in headings):
        return "planning_note"
    # Implementation note: bot-only — first substantive line contains
    # "Implementation Summary", or body opens with "## Summary" followed by
    # an "## Approach" or "## Test plan" heading (the two-path rule from KGB-24
    # planning: _first_line skips bare one-word headings like "## Summary").
    if is_bot:
        fl = _first_line(body)
        if "Implementation Summary" in fl:
            return "implementation_note"
        stripped = body.lstrip()
        if stripped.startswith("## Summary") and re.search(
            r"^## (Approach|Test plan)", body, re.MULTILINE
        ):
            return "implementation_note"
    # Decision: substantial human comment only — bots never produce Decision nodes.
    if not is_bot and len(body.strip()) >= _DECISION_MIN_CHARS:
        return "decision"
    return None


def _strip_markup(text: str) -> str:
    """Return approximate plain text by removing markdown/HTML markup."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"`[^`]+`", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*{1,3}|_{1,3}", "", text)
    return text.strip()


def _reviewer_kind(author_login: str, body: str) -> str:
    """Return reviewer kind: 'codex', 'claude', 'ai-implement', 'human', 'other-bot'."""
    ll = author_login.lower()
    if ll == "chatgpt-codex-connector[bot]" or any(m in body for m in _CODEX_REVIEW_MARKERS):
        return "codex"
    if ll == "claude[bot]":
        return "claude"
    if ll == "github-actions[bot]" and (
        "<!-- claude-review-verdict" in body or "claude review" in body.lower()
    ):
        return "claude"
    if _AII_REVIEW_FINDING_MARKER in body or _AII_REVIEW_BODY_MARKER in body:
        return "ai-implement"
    is_bot = ll.endswith("[bot]") or ll.endswith("-bot") or "bot]" in ll
    return "other-bot" if is_bot else "human"


def _extract_severity(body: str, reviewer_kind: str, review_state: str = "") -> str:
    """Extract severity label from body given reviewer kind."""
    if reviewer_kind == "codex":
        m = re.search(r"\b(P0|P1|P2)\b", body)
        return m.group(1) if m else "unknown"
    if reviewer_kind == "claude":
        if "\U0001f534" in body:   # 🔴
            return "blocking"
        if "\U0001f7e1" in body:   # 🟡
            return "warning"
        m = re.search(r"severity[:\s]+(\w+)", body, re.IGNORECASE)
        return m.group(1).lower() if m else "unknown"
    if reviewer_kind == "ai-implement":
        bl = body.lower()
        if "[blocking]" in bl:
            return "blocking"
        if "[medium]" in bl:
            return "medium"
        if "[minor]" in bl:
            return "minor"
        return "unknown"
    if reviewer_kind == "human" and review_state == "CHANGES_REQUESTED":
        return "changes_requested"
    return "unknown"


def should_keep_review_item(
    body: str,
    author_login: str,
    is_review_body: bool,
    review_state: str = "",
) -> tuple[bool, str, str]:
    """Decide whether to keep a PR review item (inline comment or review body).

    Returns (keep, reviewer_kind, severity).

    Rules (KGB-47):
    - Inline comment: keep when stripped text >= 20 chars, or body has a known bot marker.
    - Review body: keep when stripped text >= 20 chars, state is CHANGES_REQUESTED, or known marker.
    - Drop approval-only text (LGTM, 👍, etc.) in all cases.
    - Drop AI-Implement status=start progress lines.
    - Conversation comments keep the existing _classify_pr_comment rules (not handled here).
    """
    reviewer_kind = _reviewer_kind(author_login, body)
    severity = _extract_severity(body, reviewer_kind, review_state)

    if "<!-- ai-implement post-push status=start" in body:
        return False, reviewer_kind, severity

    plain = _strip_markup(body).strip()
    if _REVIEW_APPROVAL_RE.match(plain):
        return False, reviewer_kind, severity

    has_marker = (
        any(m in body for m in _CODEX_REVIEW_MARKERS)
        or _AII_REVIEW_FINDING_MARKER in body
        or _AII_REVIEW_BODY_MARKER in body
        or "<!-- claude-review-verdict" in body
    )

    if is_review_body:
        keep = len(plain) >= 20 or review_state == "CHANGES_REQUESTED" or has_marker
    else:
        keep = len(plain) >= 20 or has_marker

    return keep, reviewer_kind, severity


def _classify_pr_comment(body: str, author_login: str) -> str | None:
    """Classify a GitHub PR comment for ingest.

    Bot authors (login ends with '[bot]' or is 'ai-implement-orchestrator-bot')
    can be learning or verification but never decision.
    """
    # Use raw first line for learning-marker detection so the marker is found even
    # when _first_line would skip it (e.g. `# ai-implement-kg-refresh-learnings`).
    raw_first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    raw_first_lower = raw_first.lstrip("#").strip().lower()
    if any(m in raw_first_lower for m in _LEARNING_MARKERS):
        return "learning"
    # Verification: smoke-jumper report heading or embedded verdict markers.
    # Exclude status=start progress lines — those are in-progress signals, not reports.
    if raw_first.startswith(_SMOKE_JUMPER_HEADING):
        return "verification"
    if "<!-- claude-review-verdict" in body:
        return "verification"
    if ("<!-- ai-implement post-push" in body
            and "<!-- ai-implement post-push status=start" not in body):
        return "verification"
    # Decision: substantial human comment only
    login_lower = author_login.lower()
    is_bot = login_lower.endswith("[bot]") or login_lower == "ai-implement-orchestrator-bot"
    if not is_bot and len(body.strip()) >= _DECISION_MIN_CHARS:
        return "decision"
    return None


def _comment_title(ident: str, issue_title: str, body: str, kind: str) -> str:
    """Readable, key-prefixed title so kg_search surfaces the right comment.

    Build-up/down learning comments lead with a marker heading that makes a poor
    title on its own; replace it with "<KEY> build-{up,down} learnings — <issue>".
    Verification comments with an HTML orchestrator marker get "<ident> review: <first
    substantive line>" so the title is never just the HTML comment itself.
    """
    raw_first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    raw_first_lower = raw_first.lstrip("#").strip().lower()
    if kind == "learning" and any(m in raw_first_lower for m in _LEARNING_MARKERS):
        phase = ("build-down learnings" if "build-down" in raw_first_lower
                 else "build-up learnings" if "build-up" in raw_first_lower
                 else "learnings")
        tail = f" — {issue_title}" if issue_title else ""
        return f"{ident} {phase}{tail}"
    if kind == "verification" and (
        "<!-- ai-implement post-push" in body or "<!-- claude-review-verdict" in body
    ):
        fl = _first_line(body)
        return f"{ident} review: {fl}" if fl else f"{ident} review"
    if kind == "implementation_note":
        return f"{ident} implementation summary"
    fl = _first_line(body)
    return f"{ident}: {fl}" if fl else f"{ident} note"


def _is_bot_user(name: str, bot_users: set[str]) -> bool:
    """Return True when a Linear user name looks like a bot."""
    nl = name.lower()
    return nl in bot_users or nl.endswith("bot")


def _created_literal(value: Any) -> Literal | None:
    """Parse an ISO-8601 date into a UTC ``YYYY-MM-DDTHH:MM:SSZ`` xsd:dateTime literal.

    Accepts ``Z``, ``+00:00`` and ``+0000`` (Jira) offsets; python 3.10's
    ``fromisoformat`` refuses ``Z`` and ``+0000``. A date with no offset is read as
    UTC. Fractional seconds are dropped. Empty or unparsable input gives None, so a
    bad date never fails the ingest or reaches the store as an invalid dateTime.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    v = re.sub(r"(\.\d+)(?=Z|[+-]\d{2}:?\d{2}$|$)", "", value.strip())
    v = re.sub(r"Z$", "+00:00", v)
    v = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", v)
    try:
        dt = datetime.fromisoformat(v)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        out = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError):
        return None
    return Literal(out, datatype=XSD.dateTime, normalize=False)


def _add_issue(spine_g: Graph, run_g: Graph, run: URIRef, team: str,
               iss: dict, stats: dict, headings: tuple = (),
               bot_users: set[str] | None = None) -> None:
    ident = iss["identifier"]
    node = iris.tracker_issue(ident)
    spine_g.add((node, RDF.type, KG.Issue))
    spine_g.add((node, KG.trackerKey, Literal(ident)))
    spine_g.add((node, KG.trackerTeam, Literal(team)))
    spine_g.add((node, KG.sourceSystem, Literal(iss.get("sourceSystem") or "linear")))
    spine_g.add((node, DCTERMS.title, Literal((iss.get("title") or ident)[:400])))
    spine_g.add((node, RDFS.label, Literal(ident)))
    if iss.get("description"):
        spine_g.add((node, KG.description, Literal(iss["description"][:4000])))
    if iss.get("branchName"):
        spine_g.add((node, KG.branchName, Literal(iss["branchName"])))
    created = _created_literal(iss.get("createdAt"))
    if created is not None:
        spine_g.add((node, DCTERMS.created, created))
    st = (iss.get("state") or {})
    if st.get("name"):
        spine_g.add((node, KG.state, Literal(st["name"])))
        spine_g.add((node, KG.status, Literal(normalize.normalize_status(st["name"])
                                              or st["name"].lower())))
    # labels -> raw literal always; topic only for non-lifecycle labels
    # (so kg_neighbors(topic) finds related issues by subject, not by pipeline state)
    for lbl in (iss.get("labels") or {}).get("nodes", []):
        name = lbl.get("name")
        if name:
            spine_g.add((node, KG.label, Literal(name)))
            if name.lower() not in _LIFECYCLE_LABELS:
                spine_g.add((node, KG.tagged, _topic(spine_g, name.lower())))
    # project
    proj = (iss.get("project") or {})
    if proj.get("name"):
        pnode = iris.project(proj["name"])
        spine_g.add((pnode, RDF.type, KG.Project))
        spine_g.add((pnode, DCTERMS.title, Literal(proj["name"])))
        spine_g.add((node, KG.inProject, pnode))
    # parent -> partOf
    parent = (iss.get("parent") or {})
    if parent.get("identifier"):
        pi = iris.tracker_issue(parent["identifier"])
        spine_g.add((pi, RDF.type, KG.Issue))
        spine_g.add((node, KG.partOf, pi))
    # relations: blocks -> dependsOn (reverse), duplicate -> duplicateOf, else relatedTo
    for rel in (iss.get("relations") or {}).get("nodes", []):
        other = (rel.get("relatedIssue") or {}).get("identifier")
        if not other:
            continue
        oi = iris.tracker_issue(other)
        spine_g.add((oi, RDF.type, KG.Issue))
        rtype = (rel.get("type") or "").lower()
        if rtype == "blocks":
            spine_g.add((oi, KG.dependsOn, node))      # other depends on this
        elif rtype == "duplicate":
            spine_g.add((node, KG.duplicateOf, oi))
        else:
            spine_g.add((node, KG.relatedTo, oi))
    stats["issues"] += 1

    # ---- comments -> semantic layer (Learning / Decision / PlanningNote / Verification) ----
    label_tags = [lbl["name"].lower() for lbl in (iss.get("labels") or {}).get("nodes", [])
                  if lbl.get("name") and lbl["name"].lower() not in _LIFECYCLE_LABELS]
    _bot_users = bot_users or set()
    # comments may be a plain list (pipeline shape) or {"nodes": [...]} (GraphQL shape)
    _comments_raw = iss.get("comments") or []
    _comments = (_comments_raw.get("nodes", []) if isinstance(_comments_raw, dict)
                 else _comments_raw)
    for i, cm in enumerate(_comments):
        body = (cm.get("body") or "").strip()
        author = (cm.get("user") or {}).get("name") or ""
        is_bot = _is_bot_user(author, _bot_users) if author else False
        kind = _classify(body, headings=headings, is_bot=is_bot)
        if not kind:
            continue
        cnode = iris.comment(ident, i)
        _KIND_CLS = {
            "learning": KG.Learning,
            "decision": KG.Decision,
            "planning_note": KG.PlanningNote,
            "verification": KG.Verification,
            "implementation_note": KG.ImplementationNote,
        }
        run_g.add((cnode, RDF.type, _KIND_CLS[kind]))
        title = _comment_title(ident, iss.get("title") or "", body, kind)
        run_g.add((cnode, DCTERMS.title, Literal(title[:300], datatype=XSD.string)))
        run_g.add((cnode, KG.detail, Literal(body[:2000])))
        if kind in ("learning", "planning_note", "verification", "implementation_note"):
            run_g.add((cnode, KG.fix, Literal(body[:400])))
        cm_created = _created_literal(cm.get("createdAt"))
        if cm_created is not None:
            run_g.add((cnode, DCTERMS.created, cm_created))
        # mandatory provenance: derived from the Issue (spine), generated by run
        run_g.add((cnode, PROV.wasDerivedFrom, node))
        run_g.add((cnode, PROV.wasGeneratedBy, run))
        if author:
            person = iris.person(author)
            run_g.add((person, RDF.type, KG.Person))
            run_g.add((person, KG.login, Literal(author)))
            run_g.add((cnode, PROV.wasAttributedTo, person))
        for tag in label_tags:
            run_g.add((cnode, KG.tagged, _topic(run_g, tag)))
        stat_key = {
            "learning": "comment_learnings",
            "decision": "comment_decisions",
            "planning_note": "comment_planning_notes",
            "verification": "comment_verifications",
            "implementation_note": "comment_implementation_notes",
        }[kind]
        stats[stat_key] += 1


def add_tracker(spine_g: Graph, run_g: Graph, repo_slug: str, run_id: str,
                pipeline_ver: str = "0.1.0", cfg: dict | None = None,
                include_secondary: bool = True,
                issues_override: list[dict] | None = None) -> dict:
    """Ingest Linear issues into spine_g (issues) + run_g (learnings).

    When issues_override is given, the list is used directly and no LINEAR_API_KEY
    is required (the live fetch is skipped). Team names are inferred from the
    identifier prefix (e.g. "AII" from "AII-489").

    Without an override, reads teams from sources.yml and fetches live via the
    Linear GraphQL API (requires LINEAR_API_KEY). Primary teams always run;
    secondary teams run when include_secondary is True.
    """
    if issues_override is None:
        api_key = os.environ.get("LINEAR_API_KEY")
        if not api_key:
            raise RuntimeError(
                "LINEAR_API_KEY not set — tracker ingest needs a Linear API key "
                "(the graph would otherwise be silently empty). `source .env` first.")
    else:
        api_key = None
    _bind(spine_g)
    _bind(run_g)
    run = _run_node(run_g, run_id, pipeline_ver)
    stats: dict[str, Any] = {"teams": [], "issues": 0, "comment_learnings": 0,
             "comment_decisions": 0, "comment_planning_notes": 0,
             "comment_verifications": 0, "comment_implementation_notes": 0}
    cfg_data = cfg or sources.load()
    # "AI Planning:" is always injected; comment_headings: in sources.yml adds extras.
    extra_headings = tuple(cfg_data.get("comment_headings") or [])
    headings = (_BUILTIN_PLANNING_HEADING,) + extra_headings
    bot_users = set(cfg_data.get("bot_users") or [])
    team_issue_pairs: list[tuple[str, dict]] = []
    team_labels: list[str] = []
    if issues_override is not None:
        teams: dict[str, list[dict]] = {}
        for iss in issues_override:
            ident = iss.get("identifier") or ""
            team = iss.get("team") or (ident.split("-")[0] if "-" in ident else "UNKNOWN")
            teams.setdefault(team, []).append(iss)
        for team, team_issues in teams.items():
            for iss in team_issues:
                team_issue_pairs.append((team, iss))
            team_labels.append(f"{team}(override):{len(team_issues)}")
        # Contract check: one line per field the file never carried, so a
        # narrower proxy shows up in the run log instead of as fewer triples.
        missing_counts: dict[str, int] = {}
        for iss in issues_override:
            for name in ISSUE_FIELD_NAMES:
                if name not in iss:
                    missing_counts[name] = missing_counts.get(name, 0) + 1
        for name in ISSUE_FIELD_NAMES:
            if name in missing_counts:
                print(f"tracker: field '{name}' missing from "
                      f"{missing_counts[name]}/{len(issues_override)} tracker-data records")
        stats["missing_fields"] = sorted(missing_counts)
    else:
        assert api_key is not None  # set in the issues_override is None branch above
        for entry in sources.trackers(cfg_data):
            if entry.get("kind") != "linear":
                continue
            tier = entry.get("tier") or "primary"
            if tier == "secondary" and not include_secondary:
                continue
            team = entry["team"]
            issues = _fetch_team_issues(team, api_key)
            for iss in issues:
                team_issue_pairs.append((team, iss))
            team_labels.append(f"{team}({tier}):{len(issues)}")
    for team, iss in team_issue_pairs:
        _add_issue(spine_g, run_g, run, team, iss, stats,
                   headings=headings, bot_users=bot_users)
    stats["teams"].extend(team_labels)
    return stats
