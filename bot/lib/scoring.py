"""Scoring for the M1 pipeline.

score = (rank / 5) * theme_w * best_theme_match * (1 + 0.5 * region)
        * src_mult * theme_mult * recency
recency = exp(-age_h / 36)
"""

from __future__ import annotations

import math

RECENCY_TAU_HOURS = 36.0


def recency(age_hours: float) -> float:
    """Exponential decay with a 36-hour time constant."""
    return math.exp(-max(0.0, float(age_hours)) / RECENCY_TAU_HOURS)


def compute_score(
    rank: int,
    theme_weight: float,
    theme_match: float,
    region: float,
    source_mult: float,
    theme_mult: float,
    age_hours: float,
) -> float:
    """Compute an article score from source, theme and recency inputs."""
    return (
        (float(rank) / 5.0)
        * float(theme_weight)
        * float(theme_match)
        * (1.0 + 0.5 * float(region))
        * float(source_mult)
        * float(theme_mult)
        * recency(age_hours)
    )
