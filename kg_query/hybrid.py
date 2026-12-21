"""Hybrid search — fuse the lexical `kg_search` and the semantic
`kg_semantic_search` with Reciprocal Rank Fusion (RRF), so one query is robust to
phrasing: it finds nodes by keyword AND by meaning in a single call.

Exact identifiers (issue keys, SCREAMING_SNAKE flags) get a dominant boost so
codes lead — vector similarity blurs exact tokens. Degrades to lexical-only
(`degraded=true`) when the embeddings sidecar is absent; never raises.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import queries, semantic

RRF_K = 60
_BOOST = 1.0  # dominant vs any RRF sum (~0.03) — exact identifiers lead
HALF_LIFE_DAYS = 90  # a dated result loses half of its remaining weight (down to 0.5) per half-life
# issue key (PROJ-123) or SCREAMING_SNAKE flag (GITHUB_WEBHOOK_SECRET);
# deliberately not bare acronyms like TTL / API / PR.
_EXACT_RE = re.compile(r"\b[A-Z]{2,}-\d+\b|\b[A-Z0-9]+_[A-Z0-9_]+\b")


def _rrf(rank: int) -> float:
    """Reciprocal-rank contribution for a 0-based rank."""
    return 1.0 / (RRF_K + rank + 1)


_DATE_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})"
    r"(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?)?"
    r"\s*(Z|[+-]\d{2}(?::?\d{2})?)?$")


def _parse_date(s) -> datetime | None:
    """Parse an ISO-8601 date/datetime to an aware datetime; None if it does not parse.

    Done by hand because Python 3.10's `fromisoformat` refuses `Z`, `+0000` and odd
    fraction lengths. A date with no offset is taken as UTC.
    """
    m = _DATE_RE.match(str(s).strip()) if s else None
    if not m:
        return None
    y, mo, d, h, mi, sec, frac, off = m.groups()
    try:
        tz = timezone.utc
        if off and off != "Z":
            digits = off[1:].replace(":", "")
            delta = timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or 0))
            tz = timezone(delta if off[0] == "+" else -delta)
        micro = int((frac or "0")[:6].ljust(6, "0"))
        return datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0),
                        int(sec or 0), micro, tzinfo=tz)
    except ValueError:
        return None


def recency_weight(date, now: datetime) -> float:
    """1.0 for no/unparsable date; else 0.5 + 0.5 * 2**(-age_days / HALF_LIFE_DAYS).
    `now` must be timezone-aware. Future dates count as age 0."""
    d = _parse_date(date)
    if d is None:
        return 1.0
    age_days = max(0.0, (now - d).total_seconds() / 86400)
    return 0.5 + 0.5 * 2 ** (-age_days / HALF_LIFE_DAYS)


def weighted_score(rrf: float, boost: float, date, now: datetime) -> float:
    """The boost stays outside the weight, so an exact identifier still leads."""
    return rrf * recency_weight(date, now) + boost


def hybrid_search(store, query: str, limit: int = 10,
                  npz_path: Path | None = None,
                  now: datetime | None = None) -> dict:
    if npz_path is None:
        npz_path = semantic.resolve_npz()
    lex = queries.kg_search(store, query, limit)
    sem = semantic.semantic_search(query, limit, npz_path=npz_path)
    degraded = "error" in sem

    fused: dict[str, dict] = {}
    boosts: dict[str, float] = {}

    def _add(item: dict, source: str, rank: int) -> None:
        iri = item.get("iri")
        if not iri:
            return
        rec = fused.get(iri)
        if rec is None:
            rec = fused[iri] = {"iri": iri, "type": None,
                                "title": item.get("title", ""),
                                "snippet": "", "score": 0.0, "matched_by": []}
        rec["score"] += _rrf(rank)
        if source not in rec["matched_by"]:
            rec["matched_by"].append(source)
        if item.get("type") and not rec["type"]:
            rec["type"] = item["type"]
        # snippet: semantic's `snippet` preferred, lexical's `fix` as fallback
        snip = item.get("snippet") or item.get("fix") or ""
        if snip and not rec["snippet"]:
            rec["snippet"] = snip

    # Process semantic first so its type+snippet win the merge (lexical only fills
    # gaps — see _add); RRF ranks are per-list, so processing order never affects
    # scores.
    for i, item in enumerate(sem.get("results", [])):
        _add(item, "semantic", i)
    for i, item in enumerate(lex.get("results", [])):
        _add(item, "lexical", i)

    # exact-identifier boost: if the query names an ID/flag and a result's iri or
    # title contains it as a WHOLE token (word-boundary anchored — so "PROJ-12" does
    # not boost "PROJ-120"), lift it above RRF ties.
    tokens = [re.escape(t.upper()) for t in _EXACT_RE.findall(query)]
    if tokens:
        pat = re.compile(r"\b(?:" + "|".join(tokens) + r")\b")
        for rec in fused.values():
            if pat.search((rec["iri"] + " " + rec["title"]).upper()):
                boosts[rec["iri"]] = _BOOST

    # recency only reorders the candidates the two legs returned; sort, then cut
    now = now or datetime.now(timezone.utc)
    dates = queries.node_dates(store, list(fused))
    for iri, r in fused.items():
        r["score"] = weighted_score(r["score"], boosts.get(iri, 0.0), dates.get(iri), now)
    out = sorted(fused.values(), key=lambda r: (-r["score"], r["iri"]))[:limit]
    for r in out:
        r["matched_by"] = sorted(r["matched_by"])
        r["score"] = round(r["score"], 4)
    return {"query": query, "count": len(out), "degraded": degraded, "results": out}
