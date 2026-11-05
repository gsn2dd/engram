"""
Night shift prunes (path_memory/prune.py): fold templated log families per week,
archive (never delete) the originals, refuse when the recall canary loses an answer.

Uses the database; the embedding and noun classifier are stubbed, so no model
call and no key. Fixtures live in the prune-test project and are removed after.
"""
import hashlib
import importlib
import math
import os
import re
import unittest

from path_memory import evidence, prune

HAVE_DB = bool(os.environ.get("DB_NAME"))
PROJECT = "prune-test"
FAMILIES = [{"name": "Nightly digest", "pattern": r"^Nightly digest -- "}]


def _bow(dim):
    """Bag-of-words embedding: texts that share words are near each other."""
    def embed(text):
        v = [0.0] * dim
        v[0] = 0.2
        for tok in re.findall(r"[a-z0-9]+", (text or "").lower()):
            v[1 + int(hashlib.md5(tok.encode()).hexdigest(), 16) % (dim - 1)] += 1.0
        n = math.sqrt(sum(x * x for x in v))
        return [x / n for x in v]
    return embed


def _hash(dim):
    """Unrelated texts land far apart; a fold is NOT near its members."""
    def embed(text):
        # Ordinary rows share a small common component, so they all sit slightly
        # closer to each other than to a fold, which points away from it. No
        # cosine ties: the fold ranks LAST for every probe, deterministically.
        v = [0.0] * dim
        if "Weekly fold" in (text or ""):
            v[dim - 1], v[dim - 2] = 1.0, -1.0
            return v
        h = int(hashlib.md5((text or "").encode()).hexdigest(), 16)
        v[h % (dim - 2)] = 1.0
        v[dim - 2] = 0.3
        return v
    return embed


@unittest.skipUnless(HAVE_DB, "needs a reachable engram database")
class TestPrune(unittest.TestCase):
    def setUp(self):
        from path_memory.db import get_conn
        self.rmod = importlib.import_module("path_memory.recall")
        self.mmod = importlib.import_module("path_memory.memory")
        self.conn = get_conn()
        cur = self.cur = self.conn.cursor()
        cur.execute("""SELECT format_type(atttypid, atttypmod) FROM pg_attribute
                       WHERE attrelid='memories'::regclass AND attname='embedding'""")
        self.dim = int(cur.fetchone()[0].split("(")[1].rstrip(")"))
        self._saved = (self.rmod.embed_one, self.mmod.embed_one, self.mmod.classify_noun,
                       self.mmod.assert_brain_compatible, self.mmod.active_model)
        self.mmod.classify_noun = lambda *a, **k: "thing"
        self.mmod.assert_brain_compatible = lambda cur: None
        self.mmod.active_model = lambda: "test-stub"
        self._use(_bow(self.dim))
        cur.execute("INSERT INTO projects (slug, display_name) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    (PROJECT, PROJECT))
        self.family, self.general = [], []
        topics = ["harbour crane", "orchard frost", "viaduct paint", "glacier melt"]
        for i, t in enumerate(topics):
            self.family.append(self._row(
                f"Nightly digest -- {t} report {i}", f"The {t} numbers for night {i}.",
                "date_trunc('week', now() - interval '35 days') + interval '1 day' + %s * interval '1 hour'",
                i))
        for t in ["lighthouse keeper rota changes", "brewery license renewal steps",
                  "falcon nest camera wiring"]:
            self.general.append(self._row(f"DECISION about {t}", f"We decided on {t}.",
                                          "now() - interval '40 days'", None))
        self.recent = self._row("Nightly digest -- recent one", "fresh", "now() - interval '3 days'", None)
        self.raw = self._row("Nightly digest -- raw transcript copy", "raw",
                             "date_trunc('week', now() - interval '35 days') + interval '2 days'", None,
                             tier="transcript")
        self.conn.commit()

    def _use(self, embed):
        self.rmod.embed_one = embed
        self.mmod.embed_one = embed

    def _row(self, subject, body, created_sql, arg, tier="curated"):
        vec = self.rmod.embed_one(f" — {subject}\n\n{body}")
        params = [subject, body, PROJECT, tier, "[" + ",".join(map(str, vec)) + "]"]
        if arg is not None:
            params.append(arg)
        self.cur.execute(
            f"""INSERT INTO memories (subject, body, project, tier, embedding, created_at)
                VALUES (%s,%s,%s,%s,%s, {created_sql}) RETURNING id""", params)
        return self.cur.fetchone()[0]

    def tearDown(self):
        (self.rmod.embed_one, self.mmod.embed_one, self.mmod.classify_noun,
         self.mmod.assert_brain_compatible, self.mmod.active_model) = self._saved
        self.conn.rollback()
        self.cur.execute("SELECT id FROM memories WHERE project = %s", (PROJECT,))
        ids = [r[0] for r in self.cur.fetchall()]
        self.cur.execute("DELETE FROM memory_links WHERE from_id = ANY(%s) OR to_id = ANY(%s)", (ids, ids))
        self.cur.execute("DELETE FROM memory_projects WHERE memory_id = ANY(%s)", (ids,))
        self.cur.execute("DELETE FROM memories WHERE id = ANY(%s)", (ids,))
        self.cur.execute("DELETE FROM projects WHERE slug = %s", (PROJECT,))
        self.conn.commit()
        self.conn.close()

    def _state(self):
        self.conn.rollback()
        self.cur.execute("SELECT id, archived FROM memories WHERE project = %s", (PROJECT,))
        return dict(self.cur.fetchall())

    def _run(self, **kw):
        return prune.run(FAMILIES, n_general=10, n_family=10, **kw)

    def test_exclude_ids_hides_rows_from_recall(self):
        subj = "DECISION about lighthouse keeper rota changes"
        hit = [r["id"] for r in self.rmod.recall(subj, limit=3, increment_weight=False)]
        self.assertIn(self.general[0], hit)
        hit = [r["id"] for r in self.rmod.recall(subj, limit=3, increment_weight=False,
                                                 exclude_ids=[self.general[0]])]
        self.assertNotIn(self.general[0], hit)

    def test_dry_run_counts_and_changes_nothing(self):
        before = self._state()
        rep = self._run()
        self.assertEqual(rep["mode"], "dry-run")
        self.assertEqual(rep["groups"], 1)
        self.assertEqual(rep["originals"], 4)
        self.assertEqual(rep["verdict"], "PASS")
        self.assertEqual(rep["gate"]["general_lost"], [])
        self.assertTrue(rep["gate"]["family_awaiting_fold"])
        self.assertEqual(self._state(), before)          # nothing written, nothing archived

    def test_count_mode_used_by_the_dreaming_pass_is_free_and_read_only(self):
        before = self._state()
        calls = []
        self._use(lambda t: calls.append(t) or [1.0] + [0.0] * (self.dim - 1))
        rep = self._run(gate=False)
        self.assertEqual((rep["verdict"], rep["originals"]), ("UNGATED", 4))
        self.assertEqual(calls, [])                       # no embedding call at all
        self.assertEqual(self._state(), before)

    def test_apply_folds_week_archives_originals_never_deletes(self):
        before = self._state()
        rep = self._run(apply=True)
        self.assertEqual(rep["verdict"], "PASS", rep.get("gate"))
        after = self._state()
        self.assertTrue(set(before) <= set(after))       # nothing deleted
        self.assertEqual(len(after), len(before) + 1)    # one fold for the one family-week
        for i in self.family:
            self.assertTrue(after[i], "original should be archived")
        for i in self.general + [self.recent, self.raw]:
            self.assertFalse(after[i], "only old family rows may be archived")
        fid = rep["folds_written"][0]
        self.cur.execute("""SELECT subject, body, derived_from, origin, tier, source_system, archived
                            FROM memories WHERE id = %s""", (fid,))
        subj, body, derived, origin, tier, ss, archived = self.cur.fetchone()
        self.assertFalse(archived)
        self.assertEqual(sorted(derived), sorted(self.family))
        self.assertTrue(subj.startswith("Weekly fold: Nightly digest"))
        for i in self.family:
            self.assertIn(f"[{i}]", body)
        row = {"subject": subj, "derived_from": derived, "origin": origin, "tier": tier,
               "source_system": ss}
        self.assertEqual(evidence.classify(row)[0], evidence.INFERRED)
        # Idempotent: the week is folded, so there is nothing left to do.
        self.assertEqual(self._run()["verdict"], "NOTHING TO DO")

    def test_apply_refuses_when_canary_answer_is_lost(self):
        # Re-embed fixtures with an embedding under which a fold is far from its
        # members, and demand the exact answer at rank 1: the family probe is lost.
        self._use(_hash(self.dim))
        self.cur.execute("SELECT id, subject, body FROM memories WHERE project = %s", (PROJECT,))
        for mid, s, b in self.cur.fetchall():
            vec = self.rmod.embed_one(s)      # the probe text itself: found at rank 1 before
            self.cur.execute("UPDATE memories SET embedding = %s WHERE id = %s",
                             ("[" + ",".join(map(str, vec)) + "]", mid))
        self.conn.commit()
        before = self._state()
        rep = self._run(apply=True, topk=1)
        self.assertEqual(rep["verdict"], "FAIL")
        self.assertTrue(rep["gate"]["family_lost"])
        self.assertIn("refused", rep)
        after = self._state()
        for i in before:
            self.assertEqual(after[i], before[i], "originals must be untouched on refusal")
        for fid in rep["folds_written"]:
            self.assertTrue(after[fid], "our own fold is archived, not deleted, on refusal")


if __name__ == "__main__":
    unittest.main()
