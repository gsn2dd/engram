"""
NIGHT SHIFT PROMOTES — a lesson repeated 3+ times becomes a DRAFT rule.

Raw memories are the fast learner; standing rules (behaviour specs, skill
steps) are the slow one. A correction that has to be given a third time is a
rule nobody wrote down. This step finds those and writes DRAFTS to a proposals
file for a human to approve. It never edits a live spec.

How a repeat is found (embedding similarity, no model call):

  * SEEDS are lesson-shaped memories: subjects starting CORRECTION / FEEDBACK /
    RULE / LESSON / PREFERENCE / PRINCIPLE / IMPERATIVE, or node_type
    feedback / rule / lesson / correction.
  * Each seed's neighbours are counted as repeats when close enough. The bar is
    LOWER between two lesson memories (both already say "this is a lesson")
    than between a lesson and a raw transcript exchange (which shares topic far
    more often than it repeats a lesson). Measured on a real brain with Titan
    v2: unrelated lesson pairs median 0.13, 99th pct 0.43; a real paraphrased
    repeat 0.59.
  * Derived rows (summaries, folds) never count: a summary repeating a lesson
    is the brain quoting itself.
  * A cluster needs >= min_repeats members on >= min_days distinct days, so one
    conversation logged three ways is not "said three times".
  * Seeds whose repeat sets overlap merge into one cluster.

Then, per cluster:

  * COVERED: if any member is close to a rule already in the live specs
    (spec_dir/*.md, numbered rules), it is listed as already covered, not drafted.
  * DRAFT: one bounded model call words it as a behaviour rule or a skill step,
    or says it is a one-off FACT correction (not a rule) — those are listed but
    not drafted. Without a model (budget 0 / no key) a deterministic draft is
    written from the seed's subject, marked as such.

Every draft cites its source memory ids. The output file is regenerated each
run and carries a marker line; the tool refuses to overwrite any file that does
not carry it, so it cannot clobber a live spec even if pointed at one.
"""
import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .db import get_conn

MARKER = "<!-- engram night-shift proposals: regenerated each run; never a live spec -->"
SEED_SUBJECT_RE = os.environ.get(
    "ENGRAM_PROMOTE_SEED_RE",
    r"^\s*(correction|feedback|rule|lesson|preference|principle|standing rule|imperative)\M")
SEED_NODE_TYPES = ("feedback", "rule", "lesson", "correction")
LESSON_SIM = float(os.environ.get("ENGRAM_PROMOTE_LESSON_SIM", "0.55"))
RAW_SIM = float(os.environ.get("ENGRAM_PROMOTE_RAW_SIM", "0.62"))
SPEC_SIM = float(os.environ.get("ENGRAM_PROMOTE_SPEC_SIM", "0.55"))
MODEL = os.environ.get("ENGRAM_PROMOTE_MODEL", "claude-haiku-4-5-20251001")

_SEED_WHERE = """(m.subject ~* %(seed_re)s OR m.node_type = ANY(%(seed_nt)s))"""
_REAL = """NOT m.archived AND m.embedding IS NOT NULL
           AND m.origin IS DISTINCT FROM 'recycle'
           AND coalesce(m.source_system,'') <> 'dream'
           AND m.derived_from IS NULL"""


def find_clusters(cur, min_repeats: int = 3, min_days: int = 2, neighbours: int = 30,
                  project: Optional[str] = None) -> List[Dict]:
    """Read-only. Returns clusters of repeated lessons."""
    q = {"seed_re": SEED_SUBJECT_RE, "seed_nt": list(SEED_NODE_TYPES)}
    proj = ""
    if project:
        proj = " AND m.project = %(project)s"; q["project"] = project
    cur.execute(f"""SELECT m.id FROM memories m
                    WHERE {_REAL} AND m.tier IS DISTINCT FROM 'transcript'
                      AND {_SEED_WHERE}{proj} ORDER BY m.id""", q)
    seeds = [r[0] for r in cur.fetchall()]
    seed_set = set(seeds)
    sets: Dict[int, Dict[int, float]] = {}
    for sid in seeds:
        cur.execute(
            f"""SELECT m.id, m.tier, (m.subject ~* %(seed_re)s OR m.node_type = ANY(%(seed_nt)s)),
                       1 - (m.embedding <=> s.embedding)
                FROM memories m, memories s
                WHERE s.id = %(sid)s AND m.id <> s.id AND {_REAL}
                ORDER BY m.embedding <=> s.embedding LIMIT %(k)s""",
            dict(q, sid=sid, k=neighbours))
        members = {sid: 1.0}
        for mid, tier, is_lesson, cos in cur.fetchall():
            bar = LESSON_SIM if (is_lesson or mid in seed_set) else RAW_SIM
            if cos >= bar:
                members[mid] = round(float(cos), 3)
        if len(members) >= 2:
            sets[sid] = members

    # Union seeds whose repeat sets overlap.
    parent = {s: s for s in sets}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]; x = parent[x]
        return x
    owner: Dict[int, int] = {}
    for sid, mem in sets.items():
        for mid in mem:
            if mid in owner:
                parent[find(sid)] = find(owner[mid])
            else:
                owner[mid] = sid
    merged: Dict[int, Dict] = {}
    for sid, mem in sets.items():
        root = find(sid)
        c = merged.setdefault(root, {"seeds": set(), "members": {}})
        c["seeds"].add(sid)
        for mid, cos in mem.items():
            c["members"][mid] = max(cos, c["members"].get(mid, 0))

    clusters = []
    for c in merged.values():
        ids = sorted(c["members"])
        cur.execute("""SELECT id, created_at, tier, subject, left(body, 600) FROM memories
                       WHERE id = ANY(%s) ORDER BY created_at""", (ids,))
        rows = cur.fetchall()
        days = {r[1].date() for r in rows}
        if len(rows) < min_repeats or len(days) < min_days:
            continue
        clusters.append({
            "seeds": sorted(c["seeds"]), "ids": [r[0] for r in rows], "days": len(days),
            "first": min(days), "last": max(days),
            "items": [{"id": r[0], "date": str(r[1].date()), "tier": r[2], "subject": r[3],
                       "body": r[4], "cos": c["members"][r[0]]} for r in rows],
        })
    clusters.sort(key=lambda c: (-len(c["ids"]), c["seeds"][0]))
    return clusters


# ------------------------------------------------------------- live specs --

def read_spec_rules(spec_dir: Optional[str]) -> List[Dict]:
    """Numbered rules ("1. **...**") from the live spec files. Read-only."""
    if not spec_dir:
        return []
    rules = []
    for path in sorted(glob.glob(os.path.join(spec_dir, "*.md"))):
        name = os.path.basename(path)
        if name.upper().startswith("PROPOSED"):
            continue
        text = open(path).read()
        for m in re.finditer(r"^(\d+)\.\s+(.+(?:\n {2,}.+)*)", text, flags=re.M):
            rules.append({"spec": name, "n": int(m.group(1)),
                          "text": " ".join(m.group(2).split())})
    return rules


def mark_covered(cur, clusters: List[Dict], rules: List[Dict], embed=None) -> None:
    if not rules or not clusters:
        return
    if embed is None:
        from .embed import embed_one as embed
    for r in rules:
        r["vec"] = "[" + ",".join(str(x) for x in embed(r["text"])) + "]"
    for c in clusters:
        best = None
        for r in rules:
            cur.execute("""SELECT max(1 - (embedding <=> %s::vector)) FROM memories
                           WHERE id = ANY(%s)""", (r["vec"], c["seeds"]))
            sim = cur.fetchone()[0] or 0
            if sim >= SPEC_SIM and (best is None or sim > best[0]):
                best = (sim, r)
        if best:
            c["covered_by"] = f"{best[1]['spec']} rule {best[1]['n']} (cos {best[0]:.2f})"


# ------------------------------------------------------------------ draft --

PROMPT = """Below are memories from an assistant's notebook that look like the same lesson or correction
given by its user on several occasions. Decide:

- RULE: a standing behaviour rule for the assistant (how to act every time this comes up), or
- STEP: a step to add to a scripted procedure/skill, or
- FACT: a one-off correction of a fact (a number, an id, what a thing is) — not a behaviour rule, or
- NOISE: the memories are not actually the same lesson.

Reply as JSON only: {{"kind": "RULE|STEP|FACT|NOISE", "text": "<one or two plain sentences, imperative, for RULE/STEP>", "target": "<which spec or skill it belongs in, short>"}}

Memories:
{items}"""


def draft(cluster: Dict, budget: List[int]) -> Dict:
    items = "\n\n".join(f"[{i['id']}] {i['date']} ({i['tier']}) {i['subject']}\n{(i['body'] or '')[:400]}"
                        for i in cluster["items"][:8])
    if budget[0] > 0:
        budget[0] -= 1
        try:
            from anthropic import Anthropic
            from .llm import create_message, complete_text
            client = None
            if os.environ.get("ANTHROPIC_API_KEY"):
                client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
            msg = create_message(client, model=MODEL, max_tokens=300,
                                 messages=[{"role": "user", "content": PROMPT.format(items=items)}])
            text = complete_text(msg, what="promote draft", quiet=True)
            if text:
                m = re.search(r"\{.*\}", text, flags=re.S)
                d = json.loads(m.group(0)) if m else {}
                if d.get("kind") in ("RULE", "STEP", "FACT", "NOISE"):
                    d["by"] = "model"
                    return d
        except Exception as exc:
            print(f"[promote] draft call failed: {exc.__class__.__name__}", file=sys.stderr)
    seed = next(i for i in cluster["items"] if i["id"] == cluster["seeds"][0])
    return {"kind": "RULE", "text": seed["subject"], "target": "?", "by": "deterministic (no model)"}


# ------------------------------------------------------------------ write --

def render(clusters: List[Dict], when: str) -> str:
    out = [MARKER, "# PROPOSED behaviour-spec rules and skill steps (DRAFTS)", "",
           f"Written by the night shift on {when}. NOT LIVE: nothing here is followed until a human",
           "approves it and the rule is copied into the real spec by hand. Each draft is a lesson",
           "found in 3+ memories (same meaning by embedding similarity, on 2+ separate days).",
           "This file is regenerated each run; say \"approve P-<id>\" rather than editing it.", ""]
    groups = {"RULE": [], "STEP": [], "covered": [], "FACT": [], "NOISE": []}
    for c in clusters:
        key = "covered" if c.get("covered_by") else c["draft"]["kind"]
        groups[key].append(c)

    def cite(c):
        return ", ".join(f"[{i['id']}] {i['date']}" for i in c["items"])

    for kind, title in (("RULE", "Draft behaviour rules"), ("STEP", "Draft skill steps")):
        out += [f"## {title}", ""]
        if not groups[kind]:
            out += ["(none this run)", ""]
        for c in groups[kind]:
            d = c["draft"]
            out += [f"### P-{c['seeds'][0]}. {d['text']}",
                    f"- Target: {d.get('target') or '?'}",
                    f"- In {len(c['ids'])} memories on {c['days']} separate days ({c['first']} to {c['last']}): {cite(c)}",
                    f"- Lead memory: [{c['seeds'][0]}] {c['items'][[i['id'] for i in c['items']].index(c['seeds'][0])]['subject'][:160]}",
                    f"- Drafted by: {d.get('by')}", ""]
    out += ["## Already covered by a live spec (no action)", ""]
    out += [f"- P-{c['seeds'][0]} -> {c['covered_by']}: {cite(c)}" for c in groups["covered"]] or ["(none)"]
    out += ["", "## Repeated, but a fact correction or not one lesson (not drafted)", ""]
    out += [f"- P-{c['seeds'][0]} ({c['draft']['kind'].lower()}): {cite(c)}"
            for c in groups["FACT"] + groups["NOISE"]] or ["(none)"]
    return "\n".join(out) + "\n"


def write_out(path: str, text: str) -> None:
    if os.path.exists(path):
        with open(path) as fh:
            if MARKER not in fh.read(2000):
                raise SystemExit(f"[promote] refusing to overwrite {path}: it is not a proposals file "
                                 f"(no marker line) — it may be a live spec")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def run(out: Optional[str] = None, spec_dir: Optional[str] = None, budget: int = 20,
        min_repeats: int = 3, min_days: int = 2, project: Optional[str] = None,
        embed=None) -> Dict:
    conn = get_conn(); cur = conn.cursor()
    try:
        clusters = find_clusters(cur, min_repeats, min_days, project=project)
        mark_covered(cur, clusters, read_spec_rules(spec_dir), embed=embed)
        b = [budget]
        # Drafts are cached by the exact member set, so a nightly run only pays
        # for clusters that are new or have grown. Deterministic fallbacks are
        # never cached: they are retried once a model is available.
        cache_path = (out + ".cache.json") if out else None
        cache: Dict[str, Dict] = {}
        if cache_path and os.path.exists(cache_path):
            try:
                cache = json.load(open(cache_path))
            except Exception:
                cache = {}
        for c in clusters:
            key = ",".join(map(str, sorted(c["ids"])))
            if c.get("covered_by"):
                c["draft"] = {"kind": "covered"}
            elif key in cache:
                c["draft"] = cache[key]
            else:
                c["draft"] = draft(c, b)
                if c["draft"].get("by") == "model":
                    cache[key] = c["draft"]
        text = render(clusters, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
        if out:
            write_out(out, text)
            with open(cache_path, "w") as fh:
                json.dump(cache, fh, indent=1)
        kinds: Dict[str, int] = {}
        for c in clusters:
            k = "covered" if c.get("covered_by") else c["draft"]["kind"]
            kinds[k] = kinds.get(k, 0) + 1
        return {"clusters": len(clusters), "by_kind": kinds, "model_calls": budget - b[0],
                "out": out, "text": text}
    finally:
        conn.rollback(); cur.close(); conn.close()


def main(argv=None):
    p = argparse.ArgumentParser(description="Draft rules from lessons repeated 3+ times")
    p.add_argument("--out", help="proposals file to (re)write; omitted = print only")
    p.add_argument("--spec-dir", help="directory of live spec .md files (read-only)")
    p.add_argument("--budget", type=int, default=20, help="max model calls for drafting")
    p.add_argument("--min-repeats", type=int, default=3)
    p.add_argument("--min-days", type=int, default=2)
    p.add_argument("--project")
    a = p.parse_args(argv)
    r = run(a.out, a.spec_dir, a.budget, a.min_repeats, a.min_days, a.project)
    if not a.out:
        print(r["text"])
    print(f"[promote] clusters={r['clusters']} by_kind={r['by_kind']} model_calls={r['model_calls']}"
          + (f" -> {r['out']}" if r["out"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
