from django.conf import settings
from django.contrib.auth import get_user_model

from apps.datasets.services.knee_label import knee_label_evidence, knee_target


def resolve_label_source(source=None):
    if source is not None and not isinstance(source, dict):
        raise ValueError("Invalid training label source.")
    if source is None:
        username = settings.KNEE_TRAINING_ANNOTATOR_USERNAME.strip()
        if not username:
            return {"kind": "consensus_adjudication"}
        lookup = {"username": username}
    elif source.get("kind") == "consensus_adjudication":
        return {"kind": "consensus_adjudication"}
    elif source.get("kind") == "annotator" and source.get("annotator_id"):
        lookup = {"pk": source["annotator_id"]}
    else:
        raise ValueError("Invalid training label source.")
    user_model = get_user_model()
    try:
        user = user_model.objects.get(**lookup)
    except user_model.DoesNotExist as exc:
        raise ValueError("The configured training annotator does not exist.") from exc
    return {
        "kind": "annotator",
        "annotator_id": user.pk,
        "username": source.get("username", user.username) if source else user.username,
        "adjudication_deferred": True,
    }


def training_label_evidence(sample, source):
    isolated = source["kind"] == "annotator"
    evidence = knee_label_evidence(sample, use_adjudication=not isolated)
    if isolated:
        records = [
            r
            for r in evidence["annotations"]
            if r["annotator_id"] == source["annotator_id"]
        ]
        evidence["annotations"] = records
        evidence["target"] = knee_target(records[0]["annotation"]) if records else None
    return {**evidence, "label_source": source}
