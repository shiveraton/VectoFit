import csv, hashlib, json
from collections import Counter
from pathlib import Path

root = Path("debug_outputs/annotations_original")
out = Path("debug_outputs/annotation_comparison")
out.mkdir(exist_ok=True)
snapshot = json.loads((root / "snapshot.json").read_text())
for name, expected in snapshot["sha256"].items():
    assert hashlib.sha256((root / name).read_bytes()).hexdigest() == expected, name


def read(name):
    with (root / name).open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    result = {r["sample_id"]: r for r in rows}
    assert len(result) == len(rows), name
    return result


reps, a, b = [
    read(n) for n in ["repetitions.csv", "annotator_01.csv", "annotator_02.csv"]
]
assert set(reps) == set(a) == set(b)
for sid, row in reps.items():
    assert all(a[sid][k] == b[sid][k] == v for k, v in row.items()), sid
fields = ["left_grade", "right_grade", "target", "left_direction", "right_direction"]


def metric(ids, field, binary=False):
    valid = (
        {"good", "bad"}
        if binary
        else (
            {"good", "bad", "borderline", "unassessable"}
            if field == "target"
            else (
                {"aligned", "deviated", "borderline", "unassessable"}
                if field.endswith("grade")
                else {"none", "valgus", "varus"}
            )
        )
    )
    pairs = [
        (a[s][field], b[s][field])
        for s in ids
        if a[s]["rating_status"] == b[s]["rating_status"] == "rated"
        and a[s][field] in valid
        and b[s][field] in valid
    ]
    n = len(pairs)
    ca, cb = Counter(x for x, y in pairs), Counter(y for x, y in pairs)
    agreed = sum(x == y for x, y in pairs)
    pe = sum(ca[c] * cb[c] for c in valid) / n**2 if n else None
    return dict(
        paired=n,
        excluded=len(ids) - n,
        agreed=agreed,
        disagreed=n - agreed,
        agreement_percent=100 * agreed / n if n else None,
        cohens_kappa=(agreed / n - pe) / (1 - pe) if n and pe < 1 else None,
        A_counts=dict(ca),
        B_counts=dict(cb),
        confusion_matrix={
            x: {y: sum(p == x and q == y for p, q in pairs) for y in sorted(valid)}
            for x in sorted(valid)
        },
    )


report = dict(
    dataset_id=snapshot["dataset_id"],
    A="annotator_01",
    B="annotator_02",
    repetitions=len(reps),
    input_hashes_verified=True,
    method="Latest exported ratings; unweighted Cohen kappa; missing/cleared/invalid values excluded per metric. Binary target excludes borderline/unassessable. Original files unchanged.",
    rating_status={
        label: dict(Counter(r["rating_status"] for r in data.values()))
        for label, data in [("A", a), ("B", b)]
    },
    rubrics={
        label: dict(Counter(r["rubric_version"] for r in data.values()))
        for label, data in [("A", a), ("B", b)]
    },
    overall={f: metric(reps, f) for f in fields},
)
report["overall"]["binary_target"] = metric(reps, "target", True)
report["by_source"] = {
    source: {
        f: metric([s for s, r in reps.items() if r["source"] == source], f)
        for f in fields
    }
    for source in sorted({r["source"] for r in reps.values()})
}
rows = []
for sid, rep in reps.items():
    diffs = [f for f in fields if a[sid][f] != b[sid][f]]
    incomplete = any(
        r["rating_status"] != "rated"
        or r["target"] not in {"good", "bad", "borderline", "unassessable"}
        for r in [a[sid], b[sid]]
    )
    if not diffs and not incomplete:
        continue
    row = {
        **rep,
        "different_fields": ";".join(diffs),
        "overall_disagreement": a[sid]["target"] != b[sid]["target"],
        "requires_completion": incomplete,
    }
    for label, data in [("A", a), ("B", b)]:
        for f in [
            "rating_status",
            *fields,
            "notes",
            "rubric_version",
            "annotation_json",
        ]:
            row[label + "_" + f] = data[sid][f]
    row.update(
        final_left_grade="",
        final_right_grade="",
        final_target="",
        adjudicator="",
        decision_reason="",
        decision_date="",
    )
    rows.append(row)
report["review_rows"] = len(rows)
report["overall_target_disagreement_rows"] = sum(
    r["overall_disagreement"] for r in rows
)
(out / "agreement_summary.json").write_text(
    json.dumps(report, indent=2) + "\n", encoding="utf-8"
)
with (out / "disagreements.csv").open("w", newline="", encoding="utf-8-sig") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)
from sklearn.metrics import cohen_kappa_score

for field in fields:
    valid = (
        {"good", "bad", "borderline", "unassessable"}
        if field == "target"
        else (
            {"aligned", "deviated", "borderline", "unassessable"}
            if field.endswith("grade")
            else {"none", "valgus", "varus"}
        )
    )
    ids = [
        s
        for s in reps
        if a[s]["rating_status"] == b[s]["rating_status"] == "rated"
        and a[s][field] in valid
        and b[s][field] in valid
    ]
    if report["overall"][field]["cohens_kappa"] is not None:
        assert (
            abs(
                cohen_kappa_score(
                    [a[s][field] for s in ids], [b[s][field] for s in ids]
                )
                - report["overall"][field]["cohens_kappa"]
            )
            < 1e-10
        )
print(json.dumps(report, indent=2))
