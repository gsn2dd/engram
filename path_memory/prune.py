"""
NIGHT SHIFT PRUNES — fold templated log families into one memory per week.

Forgetting helps a memory generalise. A brain that writes the same shape of
note on a timer ("Session summary: <hour>", a nightly digest, a sweep that logs
every flag it saw change) fills its curated tier with near-duplicates that
crowd real answers out of every recall. This step folds each FAMILY-WEEK of
such rows into ONE weekly memory and archives the originals.

Rules, in order of importance:

  * NEVER DELETE. Originals are set archived=true and stay readable by id; the
    fold lists every id in derived_from (and in its body). Recall stops
    ranking them; nothing is lost from storage.
  * DRY-RUN BY DEFAULT. `run()` only reports unless apply=True.
  * GATED. Before anything is archived, a fixed recall canary is run BEFORE
    and AFTER. If any canary answer is lost, nothing is archived:
      - general probes: real curated memories (the `pm bench --health`
        population) that are NOT being folded. Each must still be found in the
        top-k once the originals are excluded.
      - family probes: a sample of the rows being folded, probed by their own
        subject. After folding, the original OR the fold covering it must be in
        the top-k. Without folds (dry-run) these can only be counted, not
        passed, and are reported as "awaiting fold".
    On --apply the folds are written first (new rows, labelled inferred), the
    gate is run with the originals excluded via recall(exclude_ids=...), and
    only on PASS are the originals archived. On FAIL the new folds themselves
    are archived (not deleted) and the originals are untouched.
  * Only rows OLDER than `older_than_days` (default 14), never the transcript
    tier, never a previous fold.

The fold body is DETERMINISTIC (no model call): a header plus one line per
original — id, date, subject and the start of its body. A gist that a model
wrote would be one more thing that can drift; a list cannot.

FAMILIES are data, not code. The engine ships only the shapes it writes itself
(see DEFAULT_FAMILIES); a brain adds its own via a JSON file:

    [{"name": "Nightly digest", "pattern": "^Nightly digest"},
     {"name": "Topic summary", "pattern": "^Topic summary: ", "superseded_only": true}]

`pattern` is a PostgreSQL case-insensitive regex (~*) on the subject.
`superseded_only` folds only rows that already have a replacement — used for
chained summaries, where the live head must stay as it is.
"""
import argparse
import json
import os
import random
import sys
from datetime import date
from typing import Dict, List, Optional

from .db import get_conn

DEFAULT_FAMILIES = [
    {"name": "Session summary", "pattern": r"^Session summary: "},
    {"name": "Topic summary", "pattern": r"^Topic summary: ", "superseded_only": True},
]
FOLD_PREFIX = "Weekly fold: "
OLDER_THAN_DAYS = int(os.environ.get("ENGRAM_PRUNE_OLDER_THAN_DAYS", "14"))
MIN_GROUP = int(os.environ.get("ENGRAM_PRUNE_MIN_GROUP", "3"))
LINE_CHARS = 220
BODY_CAP = 30000


def load_families(path: Optional[str] = None) -> List[Dict]:
    path = path or os.environ.get("ENGRAM_PRUNE_FAMILIES_FILE")
    if not path:
        return list(DEFAULT_FAMILIES)
    with open(path) as fh:
        fams = json.load(fh)
    for f in fams:
        if not f.get("name") or not f.get("pattern"):
            raise ValueError(f"family needs name and pattern: {f!r}")
    return fams


def find_groups(cur, families: List[Dict], older_than_days: int = OLDER_THAN_DAYS,
                min_group: int = MIN_GROUP) -> List[Dict]:
    """Family-week groups eligible for folding. Read-only."""
    groups = []
    claimed: set = set()   # a row matching two families goes to the first only
    for fam in families:
        extra = " AND superseded_by IS NOT NULL" if fam.get("superseded_only") else ""
        cur.execute(
            f"""SELECT date_trunc('week', created_at)::date AS wk, project,
                       array_agg(id ORDER BY created_at, id)
                FROM memories
                WHERE NOT archived
                  AND subject ~* %s
                  AND subject NOT ILIKE %s
                  AND tier IS DISTINCT FROM 'transcript'
                  AND created_at < now() - (%s || ' days')::interval{extra}
                GROUP BY 1, 2 ORDER BY 1, 2""",
            (fam["pattern"], FOLD_PREFIX + "%", str(older_than_days)))
        for wk, project, ids in cur.fetchall():
            ids = [i for i in ids if i not in claimed]
            if len(ids) < min_group:
                continue
            claimed.update(ids)
            groups.append({"family": fam["name"], "week": wk, "project": project, "ids": ids})
    return groups


def _iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def fold_text(cur, group: Dict) -> Dict:
    """Subject + deterministic body for one family-week."""
    cur.execute("""SELECT id, created_at, subject, body FROM memories
                   WHERE id = ANY(%s) ORDER BY created_at, id""", (group["ids"],))
    rows = cur.fetchall()
    first, last = rows[0][1].date(), rows[-1][1].date()
    subject = f"{FOLD_PREFIX}{group['family']} {_iso_week(group['week'])} ({len(rows)} entries)"
    head = (f"Weekly fold of {len(rows)} '{group['family']}' entries from the week of "
            f"{group['week']} ({first} to {last}). Folded by the night shift; the originals are "
            f"ARCHIVED, not deleted (ids in derived_from). This is a list of what was logged, "
            f"not a quote of any one entry.\n\n")
    lines, size, shown = [], len(head), 0
    for mid, created, subj, body in rows:
        snippet = " ".join((body or "").split())[:LINE_CHARS]
        line = f"- [{mid}] {created.date()} {subj} — {snippet}"
        if size + len(line) + 1 > BODY_CAP:
            break
        lines.append(line); size += len(line) + 1; shown += 1
    if shown < len(rows):
        lines.append(f"- ... and {len(rows) - shown} more (see derived_from)")
    return {"subject": subject, "body": head + "\n".join(lines)}


# --------------------------------------------------------------------- gate --

def _canary_probes(cur, exclude: set, n_general: int, n_family: int, family_ids: List[int],
                   seed: int) -> Dict[str, List]:
    # General population = pm bench --health's: curated rows with a real subject.
    cur.execute("""SELECT id, subject FROM memories
                   WHERE embedding IS NOT NULL AND NOT archived
                     AND subject IS NOT NULL AND length(subject) > 20
                     AND subject !~ '^[a-z]+://' AND tier = 'curated'
                   ORDER BY id""")
    pool = [r for r in cur.fetchall() if r[0] not in exclude]
    rng = random.Random(seed)
    general = rng.sample(pool, min(n_general, len(pool)))
    fam = rng.sample(sorted(family_ids), min(n_family, len(family_ids)))
    cur.execute("SELECT id, subject FROM memories WHERE id = ANY(%s) AND embedding IS NOT NULL",
                (fam,))
    return {"general": general, "family": cur.fetchall()}


def run_gate(probes: Dict[str, List], originals: List[int], folds: Dict[int, int],
             topk: int = 10, tiers=None) -> Dict:
    """BEFORE = recall as it is (folds hidden); AFTER = originals hidden, folds visible.

    folds: original id -> fold id that covers it (empty in a dry run).
    An answer is LOST if it was found before and neither it nor its fold is found after.
    """
    import importlib
    rmod = importlib.import_module("path_memory.recall")
    cache: Dict[str, list] = {}
    real_embed = rmod.embed_one

    def cached(q):
        if q not in cache:
            cache[q] = real_embed(q)
        return cache[q]

    fold_ids = sorted(set(folds.values()))
    rmod.embed_one = cached
    try:
        def ids_for(q, exclude):
            return [r["id"] for r in rmod.recall(q, limit=topk, tiers=tiers,
                                                 increment_weight=False, exclude_ids=exclude)]
        out = {"general_lost": [], "family_lost": [], "family_awaiting_fold": [],
               "general_n": 0, "family_n": 0, "general_found_before": 0, "family_found_before": 0}
        for kind in ("general", "family"):
            for mid, subj in probes[kind]:
                out[f"{kind}_n"] += 1
                before = ids_for(subj, fold_ids)
                if mid not in before:
                    continue        # the canary never found it; nothing to lose
                out[f"{kind}_found_before"] += 1
                after = ids_for(subj, originals)
                target = {mid, folds.get(mid)} - {None}
                if target & set(after):
                    continue
                if kind == "family" and mid not in folds:
                    out["family_awaiting_fold"].append(mid)
                else:
                    out[f"{kind}_lost"].append(mid)
    finally:
        rmod.embed_one = real_embed
    out["verdict"] = "PASS" if not (out["general_lost"] or out["family_lost"]) else "FAIL"
    return out


# ---------------------------------------------------------------------- run --

def run(families: Optional[List[Dict]] = None, apply: bool = False,
        older_than_days: int = OLDER_THAN_DAYS, n_general: int = 40, n_family: int = 40,
        seed: int = 20261105, tiers=None, gate: bool = True, topk: int = 10) -> Dict:
    families = families if families is not None else load_families()
    conn = get_conn()
    cur = conn.cursor()
    report: Dict = {"mode": "apply" if apply else "dry-run", "older_than_days": older_than_days}
    try:
        groups = find_groups(cur, families, older_than_days)
        originals = [i for g in groups for i in g["ids"]]
        by_family: Dict[str, Dict] = {}
        for g in groups:
            f = by_family.setdefault(g["family"], {"weeks": 0, "originals": 0})
            f["weeks"] += 1; f["originals"] += len(g["ids"])
        report.update(groups=len(groups), originals=len(originals),
                      folds_to_write=len(groups), by_family=by_family)
        if not groups:
            report["verdict"] = "NOTHING TO DO"
            return report
        probes = _canary_probes(cur, set(originals), n_general, n_family, originals, seed) \
            if gate else None
        conn.rollback()

        folds: Dict[int, int] = {}
        fold_ids: List[int] = []
        if apply:
            from .memory import Memory
            for g in groups:
                t = fold_text(cur, g)
                fid = Memory.save(subject=t["subject"], body=t["body"], project=g["project"],
                                  origin="recycle", tier="insight", source_system="dream",
                                  node_type="weekly_summary", perspectives=False, redact=True)
                cur.execute("""UPDATE memories SET derived_from = %s,
                                 derived_depth = 1 + (SELECT coalesce(max(derived_depth),0)
                                                       FROM memories WHERE id = ANY(%s))
                               WHERE id = %s""", (g["ids"], g["ids"], fid))
                conn.commit()
                fold_ids.append(fid)
                for i in g["ids"]:
                    folds[i] = fid
            report["folds_written"] = fold_ids

        if gate:
            report["gate"] = run_gate(probes, originals, folds, topk=topk, tiers=tiers)
            report["verdict"] = report["gate"]["verdict"]
        else:
            report["verdict"] = "UNGATED"

        if apply:
            if report["verdict"] == "PASS":
                cur.execute("UPDATE memories SET archived = true WHERE id = ANY(%s)", (originals,))
                report["archived"] = cur.rowcount
            else:
                # Refuse: leave originals live, retire our own folds (archive, never delete).
                cur.execute("UPDATE memories SET archived = true WHERE id = ANY(%s)", (fold_ids,))
                report["archived"] = 0
                report["refused"] = "canary answer lost; folds archived, originals untouched"
            conn.commit()
        return report
    finally:
        cur.close(); conn.close()


def _print(report: Dict) -> None:
    print(f"[prune] mode={report['mode']} older_than={report['older_than_days']}d "
          f"groups={report.get('groups', 0)} originals={report.get('originals', 0)} "
          f"verdict={report.get('verdict')}")
    for name, f in (report.get("by_family") or {}).items():
        print(f"  {name}: {f['originals']} rows -> {f['weeks']} weekly folds")
    g = report.get("gate")
    if g:
        print(f"  gate general: {g['general_found_before']}/{g['general_n']} found before, "
              f"lost after: {len(g['general_lost'])} {g['general_lost'][:10]}")
        print(f"  gate family:  {g['family_found_before']}/{g['family_n']} found before, "
              f"lost after: {len(g['family_lost'])} {g['family_lost'][:10]}, "
              f"awaiting fold (dry-run): {len(g['family_awaiting_fold'])}")
    if report.get("refused"):
        print(f"  REFUSED: {report['refused']}")
    if "archived" in report:
        print(f"  archived={report['archived']} folds={report.get('folds_written')}")


def main(argv=None):
    p = argparse.ArgumentParser(description="Fold templated log families into weekly memories")
    p.add_argument("--apply", action="store_true", help="write folds and archive (default: dry run)")
    p.add_argument("--families", default=None, help="JSON file of families")
    p.add_argument("--older-than-days", type=int, default=OLDER_THAN_DAYS)
    p.add_argument("--no-gate", action="store_true", help="dry-run counts only (no canary)")
    p.add_argument("--tiers", default=None, help="comma-separated tiers the canary recalls over")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if a.apply and a.no_gate:
        p.error("--apply always runs the gate")
    rep = run(load_families(a.families), apply=a.apply, older_than_days=a.older_than_days,
              gate=not a.no_gate, tiers=(a.tiers.split(",") if a.tiers else None))
    print(json.dumps(rep, default=str, indent=1)) if a.json else _print(rep)
    return 0 if rep.get("verdict") in ("PASS", "NOTHING TO DO", "UNGATED") else 1


if __name__ == "__main__":
    sys.exit(main())
