"""
Rotation bridge (path_memory/bridge.py), on SYNTHETIC data: two "embedding
spaces" of different sizes related by a hidden linear map plus noise. No
database, no provider, no real memories.
"""
import os
import tempfile
import unittest

try:
    import numpy as np
    from path_memory import bridge
except ImportError:                       # numpy is optional: only the bridge needs it
    raise unittest.SkipTest("numpy not installed (pip install numpy to use path_memory.bridge)")


def _spaces(n=2000, d_old=96, d_new=128, noise=0.05, seed=1):
    rng = np.random.default_rng(seed)
    # Clustered "topics" so neighbourhoods mean something, as in a real corpus.
    centres = rng.normal(size=(40, d_old))
    X = centres[rng.integers(0, 40, n)] + 0.6 * rng.normal(size=(n, d_old))
    M = rng.normal(size=(d_old, d_new)) / np.sqrt(d_old)
    Y = X @ M + noise * rng.normal(size=(n, d_new)) * np.linalg.norm(X @ M, axis=1, keepdims=True) / np.sqrt(d_new)
    return X, Y


class TestBridge(unittest.TestCase):
    def test_recovers_a_linear_map_from_a_few_hundred_pairs(self):
        X, Y = _spaces()
        W, rep = bridge.fit_and_evaluate(X, Y, n_train=300, n_test=500, method="lstsq")
        self.assertEqual(W.shape, (96, 128))
        self.assertGreater(rep["self@10"], 0.9, rep)
        self.assertGreater(rep["overlap@10"], 0.6, rep)
        # The control must collapse: if shuffled pairs scored well the metric would be broken.
        self.assertLess(rep["control_shuffled"]["self@10"], 0.1, rep)

    def test_procrustes_runs_with_different_dims_and_has_orthonormal_rows(self):
        X, Y = _spaces()
        W = bridge.fit(X[:300], Y[:300], method="procrustes")
        self.assertTrue(np.allclose(W @ W.T, np.eye(96), atol=1e-6))

    def test_no_map_without_pairs_signal(self):
        rng = np.random.default_rng(3)
        X, Y = rng.normal(size=(1200, 64)), rng.normal(size=(1200, 80))   # unrelated spaces
        _, rep = bridge.fit_and_evaluate(X, Y, n_train=300, n_test=500)
        self.assertLess(rep["self@10"], 0.1, rep)

    def test_save_load_round_trip(self):
        X, Y = _spaces(n=600)
        W = bridge.fit(X[:300], Y[:300])
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "map.npz")
            bridge.save(path, W, {"old_model": "a", "new_model": "b"})
            W2, meta = bridge.load(path)
        self.assertEqual(meta["new_model"], "b")
        self.assertTrue(np.allclose(bridge.apply(W, X[:5]), bridge.apply(W2, X[:5]), atol=1e-5))

    def test_too_few_pairs_is_an_error(self):
        X, Y = _spaces(n=100)
        with self.assertRaises(ValueError):
            bridge.fit_and_evaluate(X, Y, n_train=300, n_test=50)


if __name__ == "__main__":
    unittest.main()
