"""Small, hand-checkable statistics."""

from __future__ import annotations

import math


def wilson(x: int, n: int, z: float = 1.96) -> tuple[float, float, float]:
    """Share x/n with its Wilson 95% range. Better than +/- 1.96*SE when n is small or the share is near 0 or 1.

    Derivation: solve |p_hat - p| = z * sqrt(p(1-p)/n) for p. The two roots are the range.
    """
    if n == 0:
        return (math.nan, math.nan, math.nan)
    p = x / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (p, max(0.0, centre - half), min(1.0, centre + half))
