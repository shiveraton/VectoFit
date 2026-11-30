import numpy as np

from .fppa import FPPA_CUTOFF_DEG, SIDES


def movement_features(trace, bottom):
    length = len(trace["left"])
    if len(trace["right"]) != length or not 0 <= bottom < length:
        raise ValueError("Invalid movement frame alignment")
    sides = {}
    for side in SIDES:
        values = np.asarray([np.nan if v is None else v for v in trace[side]], dtype=float)
        if np.isinf(values).any() or np.isfinite(values).sum() < 3:
            raise ValueError(f"Invalid {side} movement trajectory")
        valid = values[np.isfinite(values)]
        start_values = values[: max(1, length // 5)]
        start_values = start_values[np.isfinite(start_values)]
        start = float(np.median(start_values)) if len(start_values) else np.nan
        descent = values[:bottom]
        ascent = values[bottom + 1 :]
        descent = descent[np.isfinite(descent)]
        ascent = ascent[np.isfinite(ascent)]
        sides[side] = {
            "inward_peak": float(np.max(valid)),
            "inward_fraction": float(np.mean(valid > FPPA_CUTOFF_DEG)),
            "relative_inward_peak": float(np.max(valid) - start),
            "ascent_minus_descent": (
                float(np.median(ascent) - np.median(descent))
                if len(ascent) and len(descent) else np.nan
            ),
        }
    features = {}
    for name in sides["left"]:
        values = [sides[side][name] for side in SIDES]
        pooled = {
            "min": min(values), "max": max(values),
            "difference": abs(values[0] - values[1]),
        } if np.isfinite(values).all() else dict.fromkeys(("min", "max", "difference"), np.nan)
        for stat, value in pooled.items():
            features[f"movement_{name}_{stat}"] = float(value) if np.isfinite(value) else None
    return features
