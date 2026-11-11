"""
MCP server tools (mcp_server.py).

1. Every tool is registered BEFORE the server starts. `mcp.run()` blocks, so a
   tool defined below the `if __name__ == "__main__":` block is never registered
   on a live server, even though importing the module (as a test does) registers
   it fine. open_loops / close_loop sat there from 2026-08-16 to 0.6.0. Checked
   on the source, because an import cannot see the bug.
2. recall(exclude_ids=...): what the conversation was already shown is left out
   and the slots go to unseen memories.
3. think(): an agent's tentative idea is stored as a thought, linked to what
   prompted it, and always recalled as `inferred`.
4. supersede() with an id that does not exist returns ok false with an error
   (it used to return ok for 999999 and write nothing).

2 and 3 use the database but stub the embedding, so they need no API key.
"""
import ast
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE_DB = bool(os.environ.get("DB_NAME"))
PROJECT = "mcp-tools-test"


def _is_main_guard(node):
    return (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__")


def _is_tool(fn):
    for d in fn.decorator_list:
        if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool":
            return True
    return False


class TestToolsRegisteredBeforeRun(unittest.TestCase):
    def test_no_tool_below_the_main_block(self):
        tree = ast.parse(open(os.path.join(ROOT, "mcp_server.py")).read())
        seen_main = False
        late = []
        for node in tree.body:
            if _is_main_guard(node):
                seen_main = True
            elif seen_main and isinstance(node, ast.FunctionDef) and _is_tool(node):
                late.append(node.name)
        self.assertTrue(seen_main)
        self.assertEqual(late, [], f"tools defined after mcp.run() never register: {late}")

    def test_expected_tools_exist(self):
        tree = ast.parse(open(os.path.join(ROOT, "mcp_server.py")).read())
        names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef) and _is_tool(n)}
        for want in ("remember", "recall", "supersede", "open_loops", "close_loop", "think"):
            self.assertIn(want, names)


def _vec(i, dim):
    v = [0.0] * dim
    v[0] = 1.0
    v[1 + (i % (dim - 1))] = 0.05 * (i + 1)
    return "[" + ",".join(str(x) for x in v) + "]"


@unittest.skipUnless(HAVE_DB, "needs a reachable engram database")
class TestRecallAndThink(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib
        from path_memory.db import get_conn
        cls.rmod = importlib.import_module("path_memory.recall")
        cls.mmod = importlib.import_module("path_memory.memory")
        cls.srv = importlib.import_module("mcp_server")
        cls.conn = get_conn()
        cur = cls.conn.cursor()
        cur.execute("""SELECT format_type(atttypid, atttypmod) FROM pg_attribute
                       WHERE attrelid='memories'::regclass AND attname='embedding'""")
        cls.dim = int(cur.fetchone()[0].split("(")[1].rstrip(")"))
        cur.execute("INSERT INTO projects (slug, display_name) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    (PROJECT, PROJECT))
        cls.ids = []
        for i in range(4):
            cur.execute("INSERT INTO memories (subject, body, project, embedding) VALUES (%s,%s,%s,%s)"
                        " RETURNING id", (f"mcp note {i}", f"body {i}", PROJECT, _vec(i, cls.dim)))
            cls.ids.append(cur.fetchone()[0])
        cls.conn.commit()
        stub = lambda q: [1.0] + [0.0] * (cls.dim - 1)
        cls._orig = (cls.rmod.embed_one, cls.mmod.embed_one,
                     cls.mmod.assert_brain_compatible, cls.mmod.active_model)
        cls.rmod.embed_one = stub
        cls.mmod.embed_one = stub
        cls.mmod.assert_brain_compatible = lambda cur: None
        cls.mmod.active_model = lambda: "test-stub"

    @classmethod
    def tearDownClass(cls):
        (cls.rmod.embed_one, cls.mmod.embed_one,
         cls.mmod.assert_brain_compatible, cls.mmod.active_model) = cls._orig
        cls.conn.rollback()
        cur = cls.conn.cursor()
        cur.execute("SELECT id FROM memories WHERE project = %s", (PROJECT,))
        ids = [r[0] for r in cur.fetchall()]
        cur.execute("DELETE FROM memory_links WHERE from_id = ANY(%s) OR to_id = ANY(%s)", (ids, ids))
        cur.execute("DELETE FROM memories WHERE project = %s", (PROJECT,))
        cur.execute("DELETE FROM projects WHERE slug = %s", (PROJECT,))
        cls.conn.commit()
        cls.conn.close()

    def test_exclude_ids_drops_already_shown_and_refills(self):
        first = self.srv.recall("anything", project=PROJECT, limit=2)
        shown = [r["id"] for r in first]
        self.assertEqual(len(shown), 2)
        second = self.srv.recall("anything", project=PROJECT, limit=2, exclude_ids=shown)
        again = [r["id"] for r in second]
        self.assertEqual(len(again), 2, "freed slots are refilled")
        self.assertFalse(set(again) & set(shown))

    def test_think_is_stored_as_an_inferred_thought(self):
        out = self.srv.think("Maybe notes 0 and 1 describe the same bug. Unsure.",
                             about_ids=self.ids[:2], project=PROJECT, revisit="a repro of either")
        cur = self.conn.cursor()
        cur.execute("SELECT node_type, derived_from, metadata_json, subject FROM memories WHERE id=%s",
                    (out["id"],))
        node_type, derived, meta, subject = cur.fetchone()
        self.conn.rollback()
        self.assertEqual(node_type, "thought")
        self.assertIsNone(derived, "not derived_from: a thought is not a summary of its sources")
        self.assertEqual(sorted(meta["about"]), sorted(self.ids[:2]))
        self.assertEqual(meta["status"], "open")
        self.assertTrue(subject.startswith("THOUGHT: "))
        got = {r["id"]: r for r in self.srv.recall("anything", project=PROJECT, limit=10)}
        self.assertIn(out["id"], got)
        self.assertEqual(got[out["id"]]["evidence"], "inferred")
        self.assertIn("agent thought", got[out["id"]]["evidence_why"])

    def test_supersede_nonexistent_id_is_an_error(self):
        cur = self.conn.cursor()
        cur.execute("SELECT coalesce(max(id), 0) + 999999 FROM memories")
        ghost = cur.fetchone()[0]
        self.conn.rollback()
        for old, new in ((ghost, self.ids[0]), (self.ids[0], ghost), (self.ids[0], self.ids[0])):
            out = self.srv.supersede(old, new)
            self.assertFalse(out["ok"], f"supersede({old}, {new}) must not report success")
            self.assertTrue(out["error"])
        with self.assertRaises(ValueError):
            self.mmod.Memory.supersede(ghost, self.ids[0])
        cur.execute("SELECT superseded_by FROM memories WHERE id=%s", (self.ids[0],))
        self.assertIsNone(cur.fetchone()[0], "a failed supersede writes nothing")
        self.conn.rollback()

    def test_supersede_real_ids_still_works(self):
        out = self.srv.supersede(self.ids[3], self.ids[2])
        self.assertEqual(out, {"ok": True, "superseded": self.ids[3], "by": self.ids[2]})
        cur = self.conn.cursor()
        cur.execute("SELECT superseded_by FROM memories WHERE id=%s", (self.ids[3],))
        self.assertEqual(cur.fetchone()[0], self.ids[2])
        self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
