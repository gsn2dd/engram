"""
SEEN vs INFERRED — what kind of evidence a recalled memory is.

People who study a word list (bed, rest, awake, tired, dream...) will later
"remember" the word *sleep* with confidence, though it was never on the list.
It is the gist of the list. A brain with a dreaming pass does the same thing on
purpose: topic summaries, session summaries and weekly folds are gists. They
are useful, and they are not quotes.

So every recall result carries one of two labels:

  seen      the memory IS the thing, or points straight at it: a raw ingested
            item (a transcript exchange), a row with a source link / source URI
            / exchange id, or a first-hand note written at the time.
  inferred  the memory was COMPUTED from other memories: anything with a
            derived_from set, the dreaming pass's own output (origin='recycle',
            source_system='dream'), and summary-shaped rows (session / topic /
            weekly / period summaries, digests, diaries, perspectives).

A caller must never present an inferred item as a quote; an answer should say
which kind it rests on. The label is DERIVED from columns the schema already
has, never stored, so it cannot drift from the row it describes and it needs no
migration.

Inferred is checked FIRST. A summary that happens to carry a source link is
still a summary: the link says where its members came from, not that the gist
was observed.

A first-hand note with no source link is labelled `seen` with the reason
"first-hand note, no source link", not `inferred`: it was not computed from
other memories, which is the false-memory route this label exists to flag. The
reason travels with the label so a caller can be stricter if it wants to be.

A brain can add its own summary-shaped families (e.g. a nightly digest whose
subject always starts the same way) with `extra_subject_patterns` /
`extra_node_types`, or via ENGRAM_INFERRED_SUBJECT_RE (one regex).
"""
import os
import re
from typing import Any, Dict, Iterable, Optional, Tuple

SEEN = "seen"
INFERRED = "inferred"

# node_type values that are summary-shaped by construction.
INFERRED_NODE_TYPES = frozenset({
    "summary", "digest", "session_summary", "topic_summary", "weekly_summary",
    "period_summary", "diary", "insight", "perspective", "gist", "fold",
})

# Subjects the engine itself writes for derived rows, plus the generic shapes.
# Anchored at the start on purpose: "digest" or "summary" ANYWHERE would label
# an ordinary note ("fixed the digest email") as a gist.
_INFERRED_SUBJECT = re.compile(
    r"^\s*(?:(?:session|topic|weekly|period|daily|monthly)\s+(?:summary|fold|digest)\b"
    r"|weekly fold\b)",
    re.IGNORECASE,
)

# Tiers that are raw ingested material (stored as received).
RAW_TIERS = frozenset({"transcript", "raw", "capture"})


def _env_pattern() -> Optional[re.Pattern]:
    pat = os.environ.get("ENGRAM_INFERRED_SUBJECT_RE", "").strip()
    return re.compile(pat, re.IGNORECASE) if pat else None


def _nonempty(v: Any) -> bool:
    if v is None:
        return False
    if isinstance(v, (list, tuple, dict, set, str)):
        return len(v) > 0
    return True


def classify(row: Dict[str, Any],
             extra_subject_patterns: Iterable[str] = (),
             extra_node_types: Iterable[str] = ()) -> Tuple[str, str]:
    """Return (evidence, why) for one memory row (a dict with column names).

    Missing keys are treated as NULL, so it works on a partial row too.
    """
    g = row.get
    node_type = (g("node_type") or "").strip().lower()
    subject = g("subject") or ""

    # ---- inferred: computed from other memories ----
    # An agent's own tentative idea (the MCP `think` tool): never a fact, and
    # said so in plain words, before the generic derived_from reason.
    if node_type == "thought":
        return INFERRED, "agent thought: unverified idea, not a fact"
    if _nonempty(g("derived_from")):
        return INFERRED, "derived_from set"
    if (g("origin") or "") == "recycle":
        return INFERRED, "dreaming-pass output (origin=recycle)"
    if (g("source_system") or "") == "dream":
        return INFERRED, "dreaming-pass output (source_system=dream)"
    if node_type and (node_type in INFERRED_NODE_TYPES
                      or node_type in {t.lower() for t in extra_node_types}):
        return INFERRED, f"summary-shaped node_type ({node_type})"
    if (g("tier") or "") == "insight":
        return INFERRED, "insight tier"
    if _INFERRED_SUBJECT.search(subject):
        return INFERRED, "summary-shaped subject"
    env = _env_pattern()
    if env and env.search(subject):
        return INFERRED, "summary-shaped subject (local rule)"
    for pat in extra_subject_patterns:
        if re.search(pat, subject, re.IGNORECASE):
            return INFERRED, "summary-shaped subject (local rule)"

    # ---- seen: the thing itself, or a pointer to it ----
    if (g("tier") or "") in RAW_TIERS:
        return SEEN, "raw ingested item"
    if _nonempty(g("source_links")):
        return SEEN, "source link"
    if _nonempty(g("source_uri")):
        return SEEN, "source uri"
    if _nonempty(g("exchange_id")):
        return SEEN, "transcript exchange"
    if node_type == "source":
        return SEEN, "source node"
    return SEEN, "first-hand note, no source link"


def label(row: Dict[str, Any], **kw) -> Dict[str, Any]:
    """Set row['evidence'] and row['evidence_why'] in place; return the row."""
    row["evidence"], row["evidence_why"] = classify(row, **kw)
    return row
