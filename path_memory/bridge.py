"""
ROTATION BRIDGE — carry vectors across an embedding-provider change.

Two embedding models put the same text at different coordinates, so a brain
that switches provider loses recall until everything is re-embedded, and any
query embedded by the "other" model finds nothing (one real migration scored a
recall canary 0/5 for days). If the two spaces are related by something close
to a linear map, a few hundred memories embedded BOTH ways are enough to learn
it, and the map can then:

  * answer queries from the old space against the new corpus (or vice versa)
    while a re-embed runs,
  * carry anything else that lives in the old space (a small model trained on
    old vectors, stored centroids) across without retraining.

It is a stop-gap, not a replacement for re-embedding: `evaluate` measures how
much recall it keeps, and that number decides whether it is good enough.

Methods:
  lstsq       ridge least squares, W = argmin |XW - Y|^2 + ridge |W|^2
  procrustes  orthogonal Procrustes (rows of W orthonormal; dims may differ):
              W = U V^T from the SVD of X^T Y. Preserves angles in the old space,
              needs fewer pairs, fits less.
Vectors are L2-normalised before fitting and after mapping (cosine space).

Evaluation, on held-out pairs only:
  self@k     the mapped old vector of memory i finds memory i's TRUE new vector
             in the top k of the whole new corpus
  overlap@k  |top-k(mapped) ∩ top-k(true new vector)| / k  — how much of the
             neighbourhood re-embedding would give, the map gives
A shuffled-pairs control is reported alongside, so a good-looking number can be
told apart from a lucky one.

Pairs come from wherever both vectors exist — typically a pre-migration backup
restored into a scratch database next to the live one (`pairs_from_dbs`). The
fitted map is a file; this module never writes to a brain.

Needs numpy (optional dependency: `pip install numpy`); nothing else in the
engine imports this module.
"""
import argparse
import json
import os
import sys
from typing import Dict, Optional, Tuple

import numpy as np


def _norm(a: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=np.float64)
    n = np.linalg.norm(a, axis=-1, keepdims=True)
    return a / np.where(n == 0, 1, n)


def fit(X: np.ndarray, Y: np.ndarray, method: str = "lstsq", ridge: float = 1e-2) -> np.ndarray:
    """Return W (d_old x d_new) such that norm(X @ W) ~ Y."""
    X, Y = _norm(X), _norm(Y)
    if method == "procrustes":
        U, _, Vt = np.linalg.svd(X.T @ Y, full_matrices=False)
        return U @ Vt
    if method == "lstsq":
        d = X.shape[1]
        return np.linalg.solve(X.T @ X + ridge * np.eye(d), X.T @ Y)
    raise ValueError(f"unknown method {method!r}")


def apply(W: np.ndarray, X: np.ndarray) -> np.ndarray:
    return _norm(_norm(X) @ W)


def _topk(Q: np.ndarray, C: np.ndarray, k: int) -> np.ndarray:
    S = Q @ C.T
    idx = np.argpartition(-S, kth=min(k, S.shape[1] - 1), axis=1)[:, :k]
    order = np.take_along_axis(S, idx, axis=1).argsort(axis=1)[:, ::-1]
    return np.take_along_axis(idx, order, axis=1)


def evaluate(W: np.ndarray, X_test: np.ndarray, Y_test_idx: np.ndarray, Y_corpus: np.ndarray,
             k: int = 10) -> Dict[str, float]:
    """X_test: old vectors of held-out memories; Y_test_idx: their row in Y_corpus."""
    C = _norm(Y_corpus)
    mapped = apply(W, X_test)
    top_m = _topk(mapped, C, k)
    top_t = _topk(C[Y_test_idx], C, k)
    self_hit = float(np.mean([Y_test_idx[i] in top_m[i] for i in range(len(Y_test_idx))]))
    overlap = float(np.mean([len(set(top_m[i]) & set(top_t[i])) / k for i in range(len(Y_test_idx))]))
    cos = float(np.mean(np.sum(mapped * C[Y_test_idx], axis=1)))
    return {f"self@{k}": self_hit, f"overlap@{k}": overlap, "mean_cos_to_true": cos,
            "n_test": int(len(Y_test_idx))}


def fit_and_evaluate(X: np.ndarray, Y: np.ndarray, n_train: int, n_test: int,
                     method: str = "lstsq", k: int = 10, seed: int = 0,
                     ridge: float = 1e-2) -> Tuple[np.ndarray, Dict]:
    """X[i] and Y[i] are the same memory. Y doubles as the corpus searched."""
    rng = np.random.default_rng(seed)
    perm = rng.permutation(len(X))
    if n_train + n_test > len(X):
        raise ValueError(f"need {n_train + n_test} pairs, have {len(X)}")
    tr, te = perm[:n_train], perm[n_train:n_train + n_test]
    W = fit(X[tr], Y[tr], method, ridge)
    rep = {"method": method, "n_train": int(n_train), "k": k}
    rep.update(evaluate(W, X[te], te, Y, k))
    # Control: the same fit on shuffled pairs. A map that "works" on nonsense
    # pairs would mean the metric is broken, not that the bridge is good.
    Wc = fit(X[tr], Y[rng.permutation(tr)], method, ridge)
    rep["control_shuffled"] = evaluate(Wc, X[te], te, Y, k)
    return W, rep


def save(path: str, W: np.ndarray, meta: Dict) -> None:
    np.savez_compressed(path, W=W.astype(np.float32), meta=json.dumps(meta, default=str))


def load(path: str) -> Tuple[np.ndarray, Dict]:
    z = np.load(path, allow_pickle=False)
    return z["W"].astype(np.float64), json.loads(str(z["meta"]))


# ------------------------------------------------------------------ pairs --

def _vecs(conn, model: Optional[str]):
    cur = conn.cursor()
    where = "embedding IS NOT NULL" + (" AND embedding_model = %s" if model else "")
    cur.execute(f"""SELECT id, md5(coalesce(person,'') || subject || body), embedding::text
                    FROM memories WHERE {where} ORDER BY id""", ((model,) if model else ()))
    out = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    cur.close()
    return out


def pairs_from_dbs(old_conn, new_conn, old_model: Optional[str] = None,
                   new_model: Optional[str] = None) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Memories present in both brains with UNCHANGED text. Read-only on both."""
    old, new = _vecs(old_conn, old_model), _vecs(new_conn, new_model)
    ids = [i for i in sorted(old) if i in new and old[i][0] == new[i][0]]
    X = np.array([json.loads(old[i][1]) for i in ids], dtype=np.float32)
    Y = np.array([json.loads(new[i][1]) for i in ids], dtype=np.float32)
    return np.array(ids), X, Y


def main(argv=None):
    p = argparse.ArgumentParser(description="Fit + evaluate a linear map between embedding spaces")
    p.add_argument("--old-db", required=True, help="database holding the OLD vectors (e.g. a restored backup)")
    p.add_argument("--new-db", default=os.environ.get("DB_NAME"), help="database holding the NEW vectors")
    p.add_argument("--old-model"); p.add_argument("--new-model")
    p.add_argument("--train", type=int, default=300)
    p.add_argument("--test", type=int, default=1000)
    p.add_argument("--method", choices=("lstsq", "procrustes"), default="lstsq")
    p.add_argument("--k", type=int, default=10)
    p.add_argument("--out", help="save the fitted map here (.npz)")
    a = p.parse_args(argv)
    import psycopg2

    def conn(name):
        return psycopg2.connect(dbname=name, user=os.environ.get("DB_USER", "pathuser"),
                                password=os.environ.get("DB_PASS", "pathpass"),
                                host=os.environ.get("DB_HOST", "localhost"),
                                port=int(os.environ.get("DB_PORT", 5432)))
    co, cn = conn(a.old_db), conn(a.new_db)
    ids, X, Y = pairs_from_dbs(co, cn, a.old_model, a.new_model)
    co.close(); cn.close()
    print(f"[bridge] pairs with unchanged text: {len(ids)}  old dim {X.shape[1]}  new dim {Y.shape[1]}")
    W, rep = fit_and_evaluate(X, Y, a.train, min(a.test, len(ids) - a.train), a.method, a.k)
    print(json.dumps(rep, indent=1))
    if a.out:
        save(a.out, W, dict(rep, old_model=a.old_model, new_model=a.new_model, pairs=len(ids)))
        print(f"[bridge] saved {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
