"""Synthetic fixtures for the EMR pipeline slice tests."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_basic_corpus(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)

    msh = ["MSH", "^~\\&", "LAB", "HOSP", "EMR", "HOSP", "20260101100000", "",
           "ADT^A01", "MSG1", "P", "2.5"]
    evn = ["EVN", "A01", "20260101100000"]
    pid = ["PID", "1", "", "MRN-001^^^HOSP", "", "Smith^Jane", "",
           "19800102", "F", "", "", "12 Main St^Apt 1^Springfield^IL^62701^USA",
           "", "555-0100"]
    pv1 = ["PV1"] + [""] * 50
    pv1[2] = "I"
    pv1[3] = "ED^Emergency"
    pv1[19] = "V1001"
    pv1[44] = "20260101093000"
    obx = ["OBX"] + [""] * 20
    obx[3] = "8867-4^Heart rate"
    obx[5] = "72"
    obx[6] = "/min"
    obx[11] = "F"
    obx[14] = "20260101092500"
    hl7 = "\r".join("|".join(segment) for segment in (msh, evn, pid, pv1, obx))
    _write(root / "01_hl7" / "a.hl7", hl7)

    bundle = {
        "resourceType": "Bundle",
        "type": "collection",
        "timestamp": "2026-01-01T10:05:00Z",
        "entry": [
            {
                "resource": {
                    "resourceType": "Patient",
                    "id": "fhir-p1",
                    "identifier": [{"system": "HOSP", "value": "MRN-001"}],
                    "name": [{"family": "Smith", "given": ["Jane"]}],
                    "birthDate": "1980-01-02",
                    "gender": "female",
                    "meta": {"lastUpdated": "2026-01-01T10:05:00Z"},
                }
            },
            {
                "resource": {
                    "resourceType": "Encounter",
                    "id": "fhir-e1",
                    "identifier": [{"system": "HOSP", "value": "V1001"}],
                    "status": "in-progress",
                    "period": {"start": "2026-01-01T09:30:00Z"},
                    "subject": {"reference": "Patient/fhir-p1"},
                    "location": [{"location": {"display": "Emergency"}}],
                    "meta": {"lastUpdated": "2026-01-01T10:06:00Z"},
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "fhir-o1",
                    "status": "amended",
                    "code": {
                        "text": "Heart rate",
                        "coding": [{"system": "http://loinc.org", "code": "8867-4",
                                    "display": "Heart rate"}],
                    },
                    "valueQuantity": {"value": 75, "unit": "/min"},
                    "effectiveDateTime": "2026-01-01T09:25:00+00:00",
                    "encounter": {"reference": "Encounter/fhir-e1"},
                    "meta": {"lastUpdated": "2026-01-01T10:11:00Z"},
                }
            },
        ],
    }
    _write(root / "02_fhir" / "b.json", json.dumps(bundle))

    patient_rows = [
        ["mrn", "assigning_authority", "family_name", "given_name", "birth_date",
         "sex", "updated_at", "address", "phone", "email"],
        ["MRN-001", "HOSP", "Smith", "Jane", "1980-01-02", "F",
         "2025-12-31T00:00:00Z", "12 Main St, Apt 1, Springfield, IL 62701", "555-0100",
         "jane@example.test"],
    ]
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerows(patient_rows)
    _write(root / "03_csv" / "patients.csv", "\ufeff" + buffer.getvalue())

    observation_rows = [
        ["observation_id", "encounter_id", "assigning_authority", "code", "display",
         "value", "unit", "effective_time", "status", "updated_at"],
        ["lab-1", "V1001", "HOSP", "2345-7", "Glucose", "5.2", "mg/dL",
         "2026-01-01T10:20:00Z", "final", "2026-01-01T10:20:00Z"],
    ]
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerows(observation_rows)
    _write(root / "03_csv" / "observations.csv", buffer.getvalue())
