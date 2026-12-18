from app.accuracy import _spearman


def test_spearman_perfect_and_random():
    pairs = [({"adj_pts": float(i)}, float(i)) for i in range(20)]
    assert _spearman(pairs) == 1.0
    rev = [({"adj_pts": float(i)}, float(19 - i)) for i in range(20)]
    assert _spearman(rev) == -1.0
    assert _spearman(pairs[:5]) is None
