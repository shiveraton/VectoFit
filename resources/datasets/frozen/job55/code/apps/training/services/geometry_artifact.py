import base64
import pickle

import numpy as np
from django.core import signing

from .geometry_selection import scores

ARTIFACT_PREFIX = b"VECTOFIT-GEOMETRY-V1\n"
ARTIFACT_SALT = "vectofit.geometry.model.v1"


class GeometryModel:
    def __init__(self, pipeline, selection, columns):
        self.pipeline = pipeline
        self.selection = selection
        self.columns = list(columns)
        self.n_features_in_ = len(columns)
        self.threshold = selection["threshold"]
        self.score_kind = (
            "transformed_decision_score"
            if selection["config"]["kind"] == "svm"
            else "uncalibrated_probability"
        )

    def predict_proba(self, matrix):
        good = scores(self.pipeline, matrix)
        return np.column_stack([1 - good, good])

    def predict(self, matrix):
        return (self.predict_proba(matrix)[:, 1] >= self.threshold).astype(int)


def serialize_geometry_model(model):
    payload = base64.b64encode(pickle.dumps(model, protocol=5)).decode("ascii")
    return ARTIFACT_PREFIX + signing.dumps(payload, salt=ARTIFACT_SALT).encode("ascii")


def load_geometry_model(artifact):
    try:
        payload = signing.loads(
            artifact[len(ARTIFACT_PREFIX) :].decode("ascii"), salt=ARTIFACT_SALT
        )
    except (signing.BadSignature, UnicodeDecodeError) as exc:
        raise ValueError("Geometry artifact signature is invalid.") from exc
    model = pickle.loads(base64.b64decode(payload, validate=True))
    if not isinstance(model, GeometryModel):
        raise ValueError("Invalid geometry model artifact.")
    return model
