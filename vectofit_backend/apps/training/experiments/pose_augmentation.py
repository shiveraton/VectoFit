from copy import deepcopy

import numpy as np
from scipy.optimize import brentq

from apps.analytics.services import fppa


def pixel_frames(frames, width, height):
    result = []
    for frame in frames:
        landmarks = {}
        for side in fppa.SIDES:
            for joint in ("hip", "knee", "ankle"):
                name = f"{side}_{joint}"
                point = fppa._point(frame, name, width, height)
                if point is None or point[1] < 0.5:
                    raise ValueError("Synthesis requires visible hip, knee and ankle throughout")
                landmarks[name] = {"x": float(point[0][0]), "y": float(point[0][1]), "visibility": point[1]}
        result.append({"landmarks": landmarks, "source_width": width, "source_height": height})
    return result


def warp_aligned(frames, exponent, mirror=False):
    result = deepcopy(frames)
    positions = np.linspace(0, 1, len(frames)) ** exponent * (len(frames) - 1)
    for name in frames[0]["landmarks"]:
        for coordinate in ("x", "y", "visibility"):
            values = [frame["landmarks"][name][coordinate] for frame in frames]
            warped = np.interp(positions, np.arange(len(frames)), values)
            for frame, value in zip(result, warped):
                frame["landmarks"][name][coordinate] = float(value)
    if mirror:
        for frame in result:
            original = deepcopy(frame["landmarks"])
            for side, opposite in (("left", "right"), ("right", "left")):
                for joint in ("hip", "knee", "ankle"):
                    point = deepcopy(original[f"{opposite}_{joint}"])
                    point["x"] = frame["source_width"] - point["x"]
                    frame["landmarks"][f"{side}_{joint}"] = point
    return result


def valgus_variant(frames, bottom, sides, peak_degrees):
    if not 0 < bottom < len(frames) - 1:
        raise ValueError("Synthesis requires descent and ascent")
    result = deepcopy(frames)
    for index, frame in enumerate(result):
        phase = index / bottom if index <= bottom else (len(frames) - 1 - index) / (len(frames) - 1 - bottom)
        envelope = np.sin(phase * np.pi / 2) ** 2
        points = frame["landmarks"]
        center = (points["left_hip"]["x"] + points["right_hip"]["x"]) / 2
        hip_width = abs(points["left_hip"]["x"] - points["right_hip"]["x"])
        for side in sides:
            hip, knee, ankle = [points[f"{side}_{joint}"] for joint in ("hip", "knee", "ankle")]
            if hip_width < 1 or ankle["y"] == hip["y"]:
                raise ValueError("Degenerate synthesis geometry")
            inward = np.sign(center - hip["x"])
            line = hip["x"] + (ankle["x"] - hip["x"]) * (knee["y"] - hip["y"]) / (ankle["y"] - hip["y"])
            original_x = knee["x"]

            def residual(offset):
                knee["x"] = line + inward * offset
                angle = fppa._signed_fppa(frame, side, frame["source_width"], frame["source_height"])
                return angle - peak_degrees

            offset = brentq(residual, 0, hip_width * 0.75)
            target_x = line + inward * offset
            knee["x"] = float(original_x + envelope * (target_x - original_x))
    return result


def balanced_training_indices(real_indices, labels, variants):
    real_indices = np.asarray(real_indices, dtype=int)
    allowed = set(real_indices.tolist())
    bad = [i for i, row in enumerate(variants) if row["parent_index"] in allowed and row["label"] == 0]
    good = [i for i, row in enumerate(variants) if row["parent_index"] in allowed and row["label"] == 1]
    bad_count = int(np.sum(labels[real_indices] == 0)) + len(bad)
    good_count = int(np.sum(labels[real_indices] == 1))
    needed = bad_count - good_count
    if needed < 0 or len(good) < needed:
        raise ValueError("Synthetic aligned pool cannot balance this training partition")
    if needed:
        positions = np.linspace(0, len(good) - 1, needed, dtype=int)
        good = [good[i] for i in positions]
    else:
        good = []
    return bad + good
