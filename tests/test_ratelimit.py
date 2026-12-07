from mtx.ratelimit import SlidingWindowLimiter


def test_sliding_window() -> None:
    now = [0.0]
    lim = SlidingWindowLimiter(2, 10, clock=lambda: now[0])
    assert lim.try_acquire("a")
    assert lim.try_acquire("a")
    assert not lim.try_acquire("a")
    assert lim.try_acquire("b")
    now[0] = 10.5
    assert lim.try_acquire("a")
