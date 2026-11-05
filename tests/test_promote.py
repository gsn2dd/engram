"""
Night shift promotes (path_memory/promote.py): lessons repeated 3+ times on 2+
days become DRAFT rules in a proposals file; live specs are never touched.

Uses the database with hand-built vectors; no embedding provider, no model call
(budget 0 -> deterministic drafts). Fixtures live in promote-test, removed after.
"""
import math
import os
import tempfile
import unittest

from path_memory import promote

HAVE_DB = bool(os.environ.get("DB_NAME"))
PROJECT = "promote-test"


@unittest.skipUnless(HAVE_DB, "needs a reachable engram database")
class TestPromote(unittest.TestCase):
    def setUp(self):
        from path_memory.db import get_conn
        self.conn = get_conn()
        self.cur = self.conn.cursor()
        self.cur.execute("""SELECT format_type(atttypid, atttypmod) FROM pg_attribute
                            WHERE attrelid='memories'::regclass AND attname='embedding'""")
        self.dim = int(self.cur.fetchone()[0].split("(")[1].rstrip(")"))
        self.cur.execute("INSERT INTO projects (slug, display_name) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                         (PROJECT, PROJECT))
        self.n = 0
        # A: repeated on 3 separate days -> a draft.
        self.A = [self._add(f"CORRECTION (2026-10-0{d}): save proven scripts by default, do not ask",
                            self._member(10), f"{d} days") for d in (3, 5, 8)]
        # B: three times but all in ONE session -> not "said three times".
        self.B = [self._add("FEEDBACK: shorter replies please", self._member(20), "4 days")
                  for _ in range(3)]
        # C: only twice.
        self.C = [self._add("RULE: never print secrets", self._member(30), f"{d} days") for d in (2, 9)]
        # D: repeated 3x on 3 days, but already a live spec rule -> covered.
        self.D = [self._add("LESSON: measure before the next change", self._member(40), f"{d} days")
                  for d in (1, 6, 11)]
        # Near A but derived (a summary): never counts as a repeat.
        self.summary = self._add("Topic summary: scripts", self._member(10), "2 days", origin="recycle")
        # Transcripts near A: one under the raw bar, one over it.
        self.t_far = self._add("user: hmm", self._towards(10, 0.58), "7 days", tier="transcript")
        self.t_near = self._add("user: save the script!", self._towards(10, 0.70), "12 days",
                                tier="transcript")
        self.conn.commit()

    def _unit(self, k):
        v = [0.0] * self.dim; v[k] = 1.0; return v

    def _member(self, k):
        self.n += 1
        v = self._unit(k); v[200 + self.n] = 0.3
        n = math.sqrt(sum(x * x for x in v)); return [x / n for x in v]

    def _towards(self, k, cos_to_member):
        c = cos_to_member * math.sqrt(1.09)       # members carry 1/sqrt(1.09) along e_k
        v = [0.0] * self.dim; v[k] = c; v[400] = math.sqrt(max(0.0, 1 - c * c)); return v

    def _add(self, subject, vec, ago, tier="curated", origin="contribution"):
        self.cur.execute(
            """INSERT INTO memories (subject, body, project, tier, origin, embedding, created_at)
               VALUES (%s,%s,%s,%s,%s,%s, now() - %s::interval) RETURNING id""",
            (subject, subject + " (body)", PROJECT, tier, origin,
             "[" + ",".join(map(str, vec)) + "]", ago))
        return self.cur.fetchone()[0]

    def tearDown(self):
        self.conn.rollback()
        self.cur.execute("DELETE FROM memories WHERE project = %s", (PROJECT,))
        self.cur.execute("DELETE FROM projects WHERE slug = %s", (PROJECT,))
        self.conn.commit(); self.conn.close()

    def _clusters(self):
        return promote.find_clusters(self.cur, project=PROJECT)

    def test_repeat_on_separate_days_is_found_and_others_are_not(self):
        cl = self._clusters()
        by_seed = {c["seeds"][0]: c for c in cl}
        self.assertIn(self.A[0], by_seed)
        a = by_seed[self.A[0]]
        self.assertEqual(set(a["ids"]), set(self.A) | {self.t_near})
        self.assertNotIn(self.summary, a["ids"])        # a summary repeating a lesson is not a repeat
        self.assertNotIn(self.t_far, a["ids"])          # topic-near transcript under the raw bar
        all_ids = {i for c in cl for i in c["ids"]}
        self.assertFalse(set(self.B) & all_ids, "same-day triple is not a repeat")
        self.assertFalse(set(self.C) & all_ids, "two is not three")

    def test_writes_drafts_citing_ids_and_never_touches_live_specs(self):
        with tempfile.TemporaryDirectory() as d:
            spec = os.path.join(d, "controller.md")
            live = "# spec\n\n1. **Measure, don't guess.** D-rule text here.\n"
            open(spec, "w").write(live)
            out = os.path.join(d, "PROPOSED.md")
            embed = lambda t: self._unit(40) if "D-rule" in t else self._unit(499)
            r = promote.run(out=out, spec_dir=d, budget=0, project=PROJECT, embed=embed)
            text = open(out).read()
            self.assertEqual(open(spec).read(), live)                  # live spec untouched
            self.assertIn(promote.MARKER, text)
            self.assertIn(f"P-{self.A[0]}", text)
            for i in self.A:
                self.assertIn(f"[{i}]", text)                         # cites its sources
            self.assertIn("controller.md rule 1", text)               # D is covered, not drafted
            self.assertNotIn(f"### P-{self.D[0]}", text)
            self.assertEqual(r["by_kind"].get("covered"), 1)
            self.assertEqual(r["model_calls"], 0)
            # Regenerating over its own file is fine...
            promote.run(out=out, spec_dir=d, budget=0, project=PROJECT, embed=embed)
            # ...but it refuses to overwrite anything that is not a proposals file.
            with self.assertRaises(SystemExit):
                promote.run(out=spec, spec_dir=d, budget=0, project=PROJECT, embed=embed)
            self.assertEqual(open(spec).read(), live)

    def test_second_run_reuses_cached_drafts(self):
        calls = []
        real = promote.draft
        def fake(cluster, budget):
            calls.append(cluster["seeds"][0])
            return {"kind": "RULE", "text": "save scripts", "target": "x", "by": "model"}
        promote.draft = fake
        try:
            with tempfile.TemporaryDirectory() as d:
                out = os.path.join(d, "PROPOSED.md")
                promote.run(out=out, budget=5, project=PROJECT)
                first = len(calls)
                promote.run(out=out, budget=5, project=PROJECT)
                self.assertGreater(first, 0)
                self.assertEqual(len(calls), first)       # nothing new -> no new model call
        finally:
            promote.draft = real


if __name__ == "__main__":
    unittest.main()
