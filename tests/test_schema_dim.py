"""
Vector size on first boot (path_memory/schema_dim.py).

schema.sql makes vector(768) columns; Titan V2 (bedrock) writes 1024. A fresh
bedrock brain used to fail every write. Now:
  * an EMPTY brain is resized to ENGRAM_EMBED_DIM, HNSW indexes included;
  * a brain WITH DATA at another size is refused with a plain message and
    left exactly as it was.

Each case builds its own throwaway database from schema.sql (needs CREATEDB,
like tests/conftest.py) and drops it afterwards.
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE_DB = bool(os.environ.get("DB_NAME"))
VECTOR_INDEXES = {"memories_embedding_idx", "memory_perspectives_embedding_idx",
                  "collapse_keys_centroid_idx", "topics_centroid_idx"}


def _connect(dbname):
    import psycopg2
    return psycopg2.connect(
        dbname=dbname, user=os.environ.get("DB_USER", "pathuser"),
        password=os.environ.get("DB_PASS", "pathpass"),
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(os.environ.get("DB_PORT", 5432)))


def _vec(dim):
    return "[" + ",".join(["0.01"] * dim) + "]"


@unittest.skipUnless(HAVE_DB, "needs a reachable engram database")
class TestSchemaDim(unittest.TestCase):
    def setUp(self):
        self.name = f"engram_dimtest_{os.getpid()}_{self._testMethodName[-12:]}".lower()
        try:
            self.boot = _connect(os.environ["DB_NAME"])
            self.boot.autocommit = True
            self.boot.cursor().execute(f'CREATE DATABASE "{self.name}"')
        except Exception as exc:
            self.skipTest(f"cannot create a throwaway database: {exc}")
        self.conn = _connect(self.name)
        with self.conn, self.conn.cursor() as cur, open(os.path.join(ROOT, "schema.sql")) as fh:
            cur.execute(fh.read())

    def tearDown(self):
        self.conn.close()
        self.boot.cursor().execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
        self.boot.close()

    def _dims(self):
        from path_memory.schema_dim import vector_columns
        cur = self.conn.cursor()
        out = {f"{t}.{c}": d for t, c, d in vector_columns(cur)}
        self.conn.rollback()
        return out

    def _hnsw(self):
        cur = self.conn.cursor()
        cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname='public' "
                    "AND indexdef ILIKE '%USING hnsw%'")
        out = {r[0] for r in cur.fetchall()}
        self.conn.rollback()
        return out

    def test_schema_sql_starts_at_768(self):
        dims = self._dims()
        self.assertIn("memories.embedding", dims)
        self.assertEqual(set(dims.values()), {768})

    def test_empty_brain_is_created_at_the_configured_dim(self):
        from path_memory.schema_dim import ensure_dim
        out = ensure_dim(1024, conn=self.conn)
        self.assertEqual(out["status"], "resized")
        dims = self._dims()
        self.assertEqual(set(dims.values()), {1024}, dims)
        self.assertTrue(VECTOR_INDEXES <= self._hnsw(), "HNSW indexes rebuilt at the new size")
        cur = self.conn.cursor()
        cur.execute("INSERT INTO memories (subject, body, embedding) VALUES ('t','t',%s)",
                    (_vec(1024),))
        self.conn.commit()
        # Second boot: same size, nothing to do.
        self.assertEqual(ensure_dim(1024, conn=self.conn)["status"], "ok")
        # schema.sql re-applied on every start must not undo it.
        with self.conn, self.conn.cursor() as cur, open(os.path.join(ROOT, "schema.sql")) as fh:
            cur.execute(fh.read())
        self.assertEqual(set(self._dims().values()), {1024})

    def test_brain_with_data_at_another_dim_is_refused_and_untouched(self):
        from path_memory.schema_dim import ensure_dim, DimensionMismatch
        cur = self.conn.cursor()
        cur.execute("INSERT INTO memories (subject, body, embedding) VALUES ('t','t',%s)",
                    (_vec(768),))
        self.conn.commit()
        with self.assertRaises(DimensionMismatch) as ctx:
            ensure_dim(1024, conn=self.conn)
        msg = str(ctx.exception)
        self.assertIn("ENGRAM_EMBED_DIM=768", msg, "says what to set")
        self.assertIn("NEW brain", msg, "says the other way out")
        self.assertIn("memories", msg)
        self.assertEqual(set(self._dims().values()), {768}, "never altered")
        cur = self.conn.cursor()
        cur.execute("SELECT count(*) FROM memories")
        self.assertEqual(cur.fetchone()[0], 1)
        self.conn.rollback()

    def test_brain_with_data_at_the_same_dim_is_fine(self):
        from path_memory.schema_dim import ensure_dim
        cur = self.conn.cursor()
        cur.execute("INSERT INTO memories (subject, body, embedding) VALUES ('t','t',%s)",
                    (_vec(768),))
        self.conn.commit()
        self.assertEqual(ensure_dim(768, conn=self.conn)["status"], "ok")

    def test_hand_resized_brain_upgrades_its_empty_columns(self):
        # The pre-0.6.0 workaround for bedrock was a manual
        # `ALTER TABLE memories ALTER COLUMN embedding TYPE vector(1024)`. Such a
        # brain holds 1024-d data in memories, correct for bedrock, while the
        # other vector columns are still 768 and empty. It must start (the
        # empty columns are resized), not be refused with "set
        # ENGRAM_EMBED_DIM=768", which would be wrong for it.
        from path_memory.schema_dim import ensure_dim
        cur = self.conn.cursor()
        cur.execute("ALTER TABLE memories ALTER COLUMN embedding TYPE vector(1024)")
        cur.execute("INSERT INTO memories (subject, body, embedding) VALUES ('t','t',%s)",
                    (_vec(1024),))
        self.conn.commit()
        out = ensure_dim(1024, conn=self.conn)
        self.assertEqual(out["status"], "resized")
        self.assertFalse(any(c.startswith("memories.embedding") for c in out["columns"]))
        self.assertEqual(set(self._dims().values()), {1024}, self._dims())
        cur = self.conn.cursor()
        cur.execute("SELECT count(*) FROM memories WHERE embedding IS NOT NULL")
        self.assertEqual(cur.fetchone()[0], 1, "data kept")
        self.conn.rollback()

    def test_data_at_another_dim_is_refused_even_if_some_columns_match(self):
        from path_memory.schema_dim import ensure_dim, DimensionMismatch
        cur = self.conn.cursor()
        cur.execute("ALTER TABLE topics ALTER COLUMN centroid TYPE vector(1024)")
        cur.execute("INSERT INTO memories (subject, body, embedding) VALUES ('t','t',%s)",
                    (_vec(768),))
        self.conn.commit()
        before = self._dims()
        with self.assertRaises(DimensionMismatch) as ctx:
            ensure_dim(1024, conn=self.conn)
        self.assertIn("ENGRAM_EMBED_DIM=768", str(ctx.exception))
        self.assertEqual(self._dims(), before, "nothing altered on refusal")


if __name__ == "__main__":
    unittest.main()
