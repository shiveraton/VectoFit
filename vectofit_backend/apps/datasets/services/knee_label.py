from typing import Mapping

def knee_target(annotation: Mapping[str, Mapping[str, str | None]]) -> str:
    if not isinstance(annotation, Mapping):
        return "incomplete"
    grades = []
    for side in ("left", "right"):
        knee = annotation.get(side)
        if not isinstance(knee, Mapping):
            return "incomplete"
        grade = knee.get("grade")
        if not isinstance(grade, str) or grade not in {"aligned", "borderline", "deviated", "unassessable"}:
            return "incomplete"
        grades.append(grade)
    if "deviated" in grades:
        return "bad"
    if "unassessable" in grades:
        return "unassessable"
    if "borderline" in grades:
        return "borderline"
    return "good"


def knee_label_evidence(sample, use_adjudication=True):
    records = list(_latest_by_annotator(sample).values())
    targets = {
        knee_target(record.annotation)
        for record in records
        if record.annotation is not None
    }
    target = None
    if len(targets) > 1:
        target = "disputed"
    elif targets:
        target = targets.pop()
    adjudication = getattr(sample, "knee_adjudication", None) if use_adjudication else None
    decision = None
    if adjudication is not None:
        current_ids = sorted(record.pk for record in records)
        valid = current_ids == sorted(adjudication.source_record_ids)
        decision = {
            "id": adjudication.pk,
            "annotation": adjudication.annotation,
            "adjudicator": adjudication.adjudicator,
            "decision_date": adjudication.decision_date.isoformat(),
            "source_record_ids": adjudication.source_record_ids,
            "import_sha256": adjudication.import_sha256,
            "status": "current" if valid else "stale",
        }
        target = knee_target(adjudication.annotation) if valid else "stale_adjudication"
    return {
        "adjudication": decision,
        "target": target,
        "annotations": [
            {
                "id": record.pk,
                "annotator_id": record.annotator_id,
                "created_at": record.created_at.isoformat(),
                "annotation": record.annotation,
                "rubric_version": record.rubric_version,
            }
            for record in records
        ],
    }


def final_knee_target(sample):
    return knee_label_evidence(sample)["target"]


def _latest_by_annotator(sample):
    latest_by_annotator = {}
    prefetched = getattr(sample, "prefetched_knee_annotation_records", None)
    if prefetched is None:
        cached = getattr(sample, "_prefetched_objects_cache", {}).get("knee_annotation_records")
        if cached is not None:
            prefetched = sorted(cached, key=lambda record: (record.created_at, record.pk), reverse=True)
    records = (
        prefetched
        if prefetched is not None
        else sample.knee_annotation_records.select_related("annotator").order_by(
            "annotator_id", "-created_at", "-id"
        )
    )
    for record in records:
        if record.annotator_id not in latest_by_annotator:
            latest_by_annotator[record.annotator_id] = record
    return latest_by_annotator


def latest_annotator_ids(sample):
    return [
        annotator_id
        for annotator_id in _latest_by_annotator(sample)
        if annotator_id is not None
    ]
