import numpy as np

from . import fppa

FEATURE_SCHEMA_VERSION = "knee_geometry_v1"


def pose_measurements(raw, bottom, relative=False):
    frames = [
        entry if "landmarks" in entry else {"landmarks": entry}
        for entry in raw
        if isinstance(entry, dict)
    ]
    names = [
        f"{side}_{joint}" for side in fppa.SIDES for joint in ("hip", "knee", "ankle")
    ]
    measures = [
        "knee_ankle_width_ratio",
        "ankle_hip_width_ratio",
        *[
            f"{side}_{measure}"
            for side in fppa.SIDES
            for measure in ("knee_ankle_offset", "knee_legline_offset")
        ],
    ]
    traces = {name: [] for name in measures}
    visibility = []
    valid = []
    geometry_valid = []
    lengths = {side: [] for side in fppa.SIDES}
    for frame in frames:
        width = int(frame.get("source_width") or 1280)
        height = int(frame.get("source_height") or 720)
        points = {name: fppa._point(frame, name, width, height) for name in names}
        visible = all(p is not None and p[1] >= 0.5 for p in points.values())
        visibility.append(
            min((p[1] if p is not None else 0.0) for p in points.values())
        )
        valid.append(visible)
        values = {}
        if visible:
            p = {name: item[0] for name, item in points.items()}
            hip_width = abs(p["left_hip"][0] - p["right_hip"][0])
            ankle_width = abs(p["left_ankle"][0] - p["right_ankle"][0])
            knee_width = abs(p["left_knee"][0] - p["right_knee"][0])
            if hip_width < 1 or ankle_width < 1:
                geometry_valid.append(False)
                for trace in traces.values():
                    trace.append(None)
                continue
            center = (p["left_hip"][0] + p["right_hip"][0]) / 2
            values["knee_ankle_width_ratio"] = knee_width / ankle_width
            values["ankle_hip_width_ratio"] = ankle_width / hip_width
            for side in fppa.SIDES:
                hip, knee, ankle = (
                    p[f"{side}_{joint}"] for joint in ("hip", "knee", "ankle")
                )
                inward = np.sign(center - hip[0])
                line_x = (
                    hip[0]
                    + (ankle[0] - hip[0]) * (knee[1] - hip[1]) / (ankle[1] - hip[1])
                    if ankle[1] != hip[1]
                    else hip[0]
                )
                values[f"{side}_knee_ankle_offset"] = (
                    (knee[0] - ankle[0]) * inward / hip_width
                )
                values[f"{side}_knee_legline_offset"] = (
                    (knee[0] - line_x) * inward / hip_width
                )
                lengths[side].append(float(np.linalg.norm(knee - ankle)))
        geometry_valid.append(bool(values))
        for name, trace in traces.items():
            trace.append(values.get(name))
    if not valid or bottom < 0 or bottom >= len(frames) or not valid[bottom]:
        raise ValueError("Frozen bottom frame is invalid")
    features = {}
    for name, trace in traces.items():
        values = np.asarray([v for v in trace if v is not None])
        summaries = {
            "bottom": trace[bottom],
            "median": np.median(values) if len(values) else None,
            "p10": np.percentile(values, 10) if len(values) else None,
            "p90": np.percentile(values, 90) if len(values) else None,
        }
        for suffix, value in summaries.items():
            features[f"{name}_{suffix}"] = float(value) if value is not None else None
        if relative:
            initial = [v for v in trace[: max(1, len(trace) // 5)] if v is not None]
            start = float(np.median(initial)) if initial else None
            dynamic = {
                "start": start,
                "bottom_change": (
                    trace[bottom] - start
                    if start is not None and trace[bottom] is not None
                    else None
                ),
                "p10_change": (
                    np.percentile(values, 10) - start
                    if start is not None and len(values)
                    else None
                ),
                "p90_change": (
                    np.percentile(values, 90) - start
                    if start is not None and len(values)
                    else None
                ),
                "range": (
                    np.percentile(values, 90) - np.percentile(values, 10)
                    if len(values)
                    else None
                ),
            }
            for suffix, value in dynamic.items():
                features[f"relative_{name}_{suffix}"] = (
                    float(value) if value is not None else None
                )
    quality = {
        "frame_count": len(frames),
        "invalid_frame_fraction": 1 - float(np.mean(valid)),
        "unusable_geometry_fraction": 1 - float(np.mean(geometry_valid)),
        "median_min_visibility": float(np.median(visibility)),
        "p10_min_visibility": float(np.percentile(visibility, 10)),
    }
    for side, values in lengths.items():
        quality[f"{side}_shank_length_cv"] = (
            float(np.std(values) / np.mean(values))
            if values and np.mean(values) > 0
            else None
        )
    return features, quality


def motion_features(trace):
    result = {}
    for side in fppa.SIDES:
        values = np.asarray([v for v in trace[side] if v is not None], dtype=float)
        if len(values) < 3 or not np.isfinite(values).all():
            raise ValueError(f"Invalid {side} trajectory")
        start = float(np.median(values[: max(1, len(values) // 5)]))
        for name, value in {
            "median": np.median(values),
            "p10": np.percentile(values, 10),
            "p90": np.percentile(values, 90),
            "std": np.std(values),
            "start": start,
            "relative_p10": np.percentile(values - start, 10),
            "relative_p90": np.percentile(values - start, 90),
            "mean_absolute_change": np.mean(np.abs(np.diff(values))),
        }.items():
            result[f"{side}_{name}"] = float(value)
    paired = np.asarray(
        [
            [left, right]
            for left, right in zip(trace["left"], trace["right"])
            if left is not None and right is not None
        ]
    )
    result["median_asymmetry"] = float(np.median(np.abs(paired[:, 0] - paired[:, 1])))
    return result


def feature_matrices(rows):
    sets = {"geometry": [], "combined": [], "symmetric": []}
    for row in rows:
        geometry = {**row["baseline"], **row["geometry"]}
        sets["geometry"].append(geometry)
        sets["combined"].append({**geometry, **row["motion"]})
        symmetric = {}
        for suffix in ("bottom", "median"):
            for name in ("knee_ankle_width_ratio", "ankle_hip_width_ratio"):
                symmetric[f"{name}_{suffix}"] = row["geometry"][f"{name}_{suffix}"]
            for name in ("knee_ankle_offset", "knee_legline_offset"):
                values = [
                    row["geometry"][f"{side}_{name}_{suffix}"]
                    for side in ("left", "right")
                ]
                pooled = (
                    {
                        "min": min(values),
                        "max": max(values),
                        "absolute_max": max(abs(v) for v in values),
                        "difference": abs(values[0] - values[1]),
                    }
                    if all(v is not None for v in values)
                    else dict.fromkeys(("min", "max", "absolute_max", "difference"))
                )
                for stat, value in pooled.items():
                    symmetric[f"{name}_{suffix}_{stat}"] = value
        sets["symmetric"].append(symmetric)
        for name in ("fresh_geometry", "full_pose", "full_pose_compact"):
            if name in row:
                sets.setdefault(name, []).append({**row["baseline"], **row[name]})
    return {
        name: {
            "columns": sorted(values[0]),
            "X": np.asarray(
                [[row[c] for c in sorted(values[0])] for row in values], dtype=float
            ),
        }
        for name, values in sets.items()
    }


GEOMETRY_FEATURES = tuple(
    sorted(
        f"{measure}_{suffix}"
        for measure in (
            "knee_ankle_width_ratio",
            "ankle_hip_width_ratio",
            "left_knee_ankle_offset",
            "right_knee_ankle_offset",
            "left_knee_legline_offset",
            "right_knee_legline_offset",
        )
        for suffix in ("bottom", "median", "p10", "p90")
    )
)
MOTION_FEATURES = tuple(
    sorted(
        [
            f"{side}_{measure}"
            for side in fppa.SIDES
            for measure in (
                "median",
                "p10",
                "p90",
                "std",
                "start",
                "relative_p10",
                "relative_p90",
                "mean_absolute_change",
            )
        ]
        + ["median_asymmetry"]
    )
)
_PROFILE_TEMPLATE = {
    "baseline": dict.fromkeys(fppa.M1_FEATURES, 1.0),
    "geometry": dict.fromkeys(GEOMETRY_FEATURES, 1.0),
    "motion": dict.fromkeys(MOTION_FEATURES, 1.0),
}
PROFILE_COLUMNS = {
    name: tuple(matrix["columns"])
    for name, matrix in feature_matrices([_PROFILE_TEMPLATE]).items()
}
FEATURE_ORDER = tuple(sorted(set().union(*PROFILE_COLUMNS.values())))


def extract_geometry_features(
    frames, *, frame_width, frame_height, native_fps, sample_step=1
):
    baseline, metadata = fppa.extract_fppa_features(
        frames,
        frame_width=frame_width,
        frame_height=frame_height,
        native_fps=native_fps,
        sample_step=sample_step,
        include_trace=True,
    )
    if not metadata.get("valid") or baseline is None:
        return None, metadata
    sized_frames = [
        (
            {"source_width": frame_width, "source_height": frame_height, **entry}
            if "landmarks" in entry
            else {
                "source_width": frame_width,
                "source_height": frame_height,
                "landmarks": entry,
            }
        )
        for entry in frames
    ]
    geometry, quality = pose_measurements(sized_frames, metadata["bottom_offset"])
    profiles = feature_matrices(
        [
            {
                "baseline": baseline,
                "geometry": geometry,
                "motion": motion_features(metadata["trace"]),
            }
        ]
    )
    values = {
        name: (float(value) if np.isfinite(value) else None)
        for profile in profiles.values()
        for name, value in zip(profile["columns"], profile["X"][0])
    }
    metadata.pop("trace", None)
    return values, {**metadata, "geometry_quality": quality}
