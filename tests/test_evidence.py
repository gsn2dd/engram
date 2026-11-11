"""
Seen vs inferred on every recall result (path_memory/evidence.py).

The unit half needs nothing. The recall half uses the database but stubs the
query embedding, so it costs nothing and needs no API key. Fixtures live in an
evidence-test-* project and are removed afterwards.
"""
import os
import unittest

from path_memory import evidence
from path_memory.evidence import SEEN, INFERRED, classify

HAVE_DB = bool(os.environ.get("DB_NAME"))
PROJECT = "evidence-test"


class TestClassify(unittest.TestCase):
    def test_raw_transcript_is_seen(self):
        self.assertEqual(classify({"tier": "transcript", "subject": "user: hi"})[0], SEEN)

    def test_source_pointer_is_seen(self):
        self.assertEqual(classify({"subject": "x", "source_links": [{"url": "u"}]})[0], SEEN)
        self.assertEqual(classify({"subject": "x", "source_uri": "file:///a"})[0], SEEN)
        self.assertEqual(classify({"subject": "x", "exchange_id": "e1"})[0], SEEN)

    def test_derived_and_dream_output_are_inferred(self):
        self.assertEqual(classify({"subject": "x", "derived_from": [1, 2]})[0], INFERRED)
        self.assertEqual(classify({"subject": "x", "origin": "recycle"})[0], INFERRED)
        self.assertEqual(classify({"subject": "x", "source_system": "dream"})[0], INFERRED)
        self.assertEqual(classify({"subject": "x", "tier": "insight"})[0], INFERRED)

    def test_summary_shapes_are_inferred(self):
        for s in ("Session summary: 2026-08-08T15", "Topic summary: writer",
                  "Weekly fold: LIVE-FLAG 2026-W31", "weekly summary of x"):
            self.assertEqual(classify({"subject": s})[0], INFERRED, s)
        self.assertEqual(classify({"subject": "x", "node_type": "diary"})[0], INFERRED)

    def test_agent_thought_is_inferred_and_says_so(self):
        ev, why = classify({"node_type": "thought", "source_uri": "file:///x"})
        self.assertEqual(ev, INFERRED)
        self.assertIn("agent thought", why)

    def test_inferred_wins_over_a_source_link(self):
        # A summary that carries its members' links is still a gist.
        row = {"subject": "Topic summary: a", "source_links": [{"url": "u"}]}
        self.assertEqual(classify(row)[0], INFERRED)

    def test_word_digest_in_an_ordinary_note_is_not_inferred(self):
        self.assertEqual(classify({"subject": "Fixed the digest email bug"})[0], SEEN)

    def test_plain_note_is_seen_with_honest_reason(self):
        ev, why = classify({"subject": "DECISION: use X"})
        self.assertEqual(ev, SEEN)
        self.assertIn("no source link", why)

    def test_local_rules(self):
        row = {"subject": "Nightly monitoring digest -- 2026-07-25"}
        self.assertEqual(classify(row)[0], SEEN)
        self.assertEqual(classify(row, extra_subject_patterns=[r"^Nightly monitoring digest"])[0],
                         INFERRED)
        self.assertEqual(classify({"subject": "a", "node_type": "rollup"},
                                  extra_node_types=["rollup"])[0], INFERRED)

    def test_env_rule(self):
        os.environ["ENGRAM_INFERRED_SUBJECT_RE"] = r"^AUTO "
        try:
            self.assertEqual(classify({"subject": "AUTO report"})[0], INFERRED)
        finally:
            del os.environ["ENGRAM_INFERRED_SUBJECT_RE"]


def _vec(i, dim):
    v = [0.0] * dim
    v[0] = 1.0
    v[1 + (i % (dim - 1))] = 0.05 * (i + 1)
    return "[" + ",".join(str(x) for x in v) + "]"


@unittest.skipUnless(HAVE_DB, "needs a reachable engram database")
class TestRecallCarriesEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from path_memory.db import get_conn
        import importlib
        rmod = importlib.import_module("path_memory.recall")
        cls.rmod = rmod
        cls.conn = get_conn()
        cur = cls.conn.cursor()
        cur.execute("""SELECT format_type(atttypid, atttypmod) FROM pg_attribute
                       WHERE attrelid='memories'::regclass AND attname='embedding'""")
        cls.dim = int(cur.fetchone()[0].split("(")[1].rstrip(")"))
        cur.execute("INSERT INTO projects (slug, display_name) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    (PROJECT, PROJECT))
        rows = [
            ("seen note with link", {"source_uri": "file:///tmp/a.txt"}),
            ("raw exchange", {"tier": "transcript", "exchange_id": "evtest-1"}),
            ("Topic summary: evidence-test", {"origin": "recycle", "tier": "insight"}),
        ]
        cls.ids = {}
        for i, (subj, extra) in enumerate(rows):
            cols = ["subject", "body", "project", "embedding"] + list(extra)
            vals = [subj, f"body {i}", PROJECT, _vec(i, cls.dim)] + list(extra.values())
            cur.execute(f"INSERT INTO memories ({','.join(cols)}) VALUES ({','.join(['%s']*len(cols))})"
                        " RETURNING id", vals)
            cls.ids[subj] = cur.fetchone()[0]
        cls.conn.commit()
        cls._orig_embed = rmod.embed_one
        rmod.embed_one = lambda q: [1.0] + [0.0] * (cls.dim - 1)

    @classmethod
    def tearDownClass(cls):
        cls.rmod.embed_one = cls._orig_embed
        cls.conn.rollback()
        cur = cls.conn.cursor()
        cur.execute("DELETE FROM memory_links WHERE from_id = ANY(%s) OR to_id = ANY(%s)",
                    (list(cls.ids.values()), list(cls.ids.values())))
        cur.execute("DELETE FROM memories WHERE project = %s", (PROJECT,))
        cur.execute("DELETE FROM projects WHERE slug = %s", (PROJECT,))
        cls.conn.commit()
        cls.conn.close()

    def test_every_result_has_evidence(self):
        res = self.rmod.recall("anything", project=PROJECT, limit=10,
                               increment_weight=False, policy={"perspectives": False})
        got = {r["subject"]: r.get("evidence") for r in res}
        self.assertEqual(got.get("seen note with link"), SEEN)
        self.assertEqual(got.get("raw exchange"), SEEN)
        self.assertEqual(got.get("Topic summary: evidence-test"), INFERRED)
        for r in res:
            self.assertIn(r["evidence"], (SEEN, INFERRED))
            self.assertTrue(r.get("evidence_why"))


if __name__ == "__main__":
    unittest.main()
