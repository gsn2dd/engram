"""
Make the brain's vector columns match the embedding size this process will write.

schema.sql creates every vector column as vector(768), the Gemini/OpenAI size.
Amazon Titan V2 (ENGRAM_EMBED_PROVIDER=bedrock) has no 768 option, so a bedrock
brain is 1024-dim (see embed.py). Before this check nothing resized anything: a
fresh bedrock container came up with 768 columns and every write failed with
"expected 768 dimensions, not 1024". Found running the 0.6.0 plugin inside
real Hermes on a test box; our own AMI image had been built by hand and hid it.

The rule, run by entrypoint.sh after schema.sql on every start:

  * every vector column already matches ENGRAM_EMBED_DIM  -> nothing to do;
  * every column that differs is in an EMPTY table      -> resize those columns
    to ENGRAM_EMBED_DIM; Postgres rebuilds their HNSW indexes with them (a new
    brain; or one hand-resized before 0.6.0, whose memories are already right);
  * a column that differs is in a table HOLDING DATA     -> refuse to start,
    change nothing, with a plain message saying what to do.

It never alters a column that holds data. Changing dimension there means
re-embedding every memory, which is a decision for a person, not a boot script.

    python3 -m path_memory.schema_dim          # check / fix; exit 2 on refusal
"""
import sys
from typing import Dict, List, Tuple

from path_memory.db import get_conn


class DimensionMismatch(RuntimeError):
    pass


def vector_columns(cur) -> List[Tuple[str, str, int]]:
    """(table, column, dim) for every vector column in the public schema.

    Found from the catalogue rather than a hard-coded list, so a vector column
    added later is covered without anyone remembering to add it here."""
    cur.execute("""
        SELECT c.relname, a.attname, a.atttypmod
          FROM pg_attribute a
          JOIN pg_class c     ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind = 'r'
           AND a.attnum > 0 AND NOT a.attisdropped
           AND a.atttypid = 'vector'::regtype
         ORDER BY c.relname, a.attname""")
    return [(t, col, int(mod)) for t, col, mod in cur.fetchall()]


def _row_counts(cur, tables) -> Dict[str, int]:
    out = {}
    for t in sorted(set(tables)):
        cur.execute(f'SELECT count(*) FROM (SELECT 1 FROM "{t}" LIMIT 1) s')
        out[t] = cur.fetchone()[0]
    return out


def ensure_dim(dim: int, conn=None) -> dict:
    """Bring an empty brain to `dim`; refuse (DimensionMismatch) on one with data.

    Returns {"dim", "status": "ok" | "resized", "columns": [...]}."""
    own = conn is None
    conn = conn or get_conn()
    try:
        cur = conn.cursor()
        cols = vector_columns(cur)
        wrong = [(t, c, d) for t, c, d in cols if d != dim]
        if not wrong:
            conn.rollback()
            return {"dim": dim, "status": "ok", "columns": []}

        # Lock first, then count: nothing can be written between "it is empty"
        # and the ALTER.
        tables = sorted({t for t, _, _ in cols} | {"memories"})
        cur.execute("SELECT to_regclass('public.memories')")
        if cur.fetchone()[0] is None:
            tables.remove("memories")
        cur.execute("LOCK TABLE " + ", ".join(f'"{t}"' for t in tables)
                    + " IN ACCESS EXCLUSIVE MODE")
        counts = _row_counts(cur, tables)
        # Refuse only if a WRONG-sized column sits in a table holding data.
        # Columns already at `dim` may hold data: a brain hand-resized before
        # 0.6.0 (memories.embedding ALTERed to 1024 for bedrock) has 1024 data
        # in memories and its other, still empty, columns at 768. Resizing
        # those empty columns is safe; refusing would block its upgrade and
        # tell it to set the wrong size.
        holding = {t: counts[t] for t in {t for t, _, _ in wrong} if counts.get(t)}
        if holding:
            conn.rollback()
            sizes = sorted({d for t, _, d in wrong if t in holding})
            have = sizes[0] if len(sizes) == 1 else sizes
            raise DimensionMismatch(
                f"This brain's vectors are {have}-dimensional, but ENGRAM_EMBED_DIM "
                f"is {dim}, and the brain already holds data (in: "
                f"{', '.join(sorted(holding))}). Engram will not resize a brain "
                f"with data, because every stored vector would have to be "
                f"re-embedded.\n"
                f"What to do: either set ENGRAM_EMBED_DIM={have} with the "
                f"embedding provider this brain was built with (see the "
                f"embedding_model column), or start a NEW brain (an empty data "
                f"volume) for the {dim}-dimensional provider. The bedrock provider "
                f"(Titan V2) needs 256, 512 or 1024; gemini and openai default "
                f"to 768.")
        for t, c, _ in wrong:
            # Empty table: the cast has no rows to convert, and Postgres
            # rebuilds the column's HNSW index at the new size.
            cur.execute(f'ALTER TABLE "{t}" ALTER COLUMN "{c}" TYPE vector({int(dim)})')
        conn.commit()
        return {"dim": dim, "status": "resized",
                "columns": [f"{t}.{c} {d}->{dim}" for t, c, d in wrong]}
    finally:
        if own:
            conn.close()


def main() -> int:
    from path_memory import embed
    try:
        out = ensure_dim(embed.DIM)
    except DimensionMismatch as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2
    if out["status"] == "resized":
        print(f"[engram] empty vector columns set to {out['dim']} dimensions "
              f"({', '.join(out['columns'])})")
    else:
        print(f"[engram] vector columns match ENGRAM_EMBED_DIM={out['dim']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
