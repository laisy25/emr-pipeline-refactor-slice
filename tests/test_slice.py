"""Executable acceptance-style tests for the EMR pipeline slice."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.fixtures import write_basic_corpus

REPO_ROOT = Path(__file__).resolve().parents[1]
SALT = "emr-pipeline-local-v1"


def run_cli(input_dir: Path, out_dir: Path, state_dir: Path, *extra: str):
    return subprocess.run(
        [
            sys.executable, "-m", "emr_pipeline", "run",
            "--input", str(input_dir), "--out", str(out_dir),
            "--state", str(state_dir), *extra,
        ],
        cwd=REPO_ROOT, text=True, capture_output=True,
    )


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def scan_tree(root: Path) -> str:
    chunks = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


class PipelineSliceTests(unittest.TestCase):
    def test_merge_across_formats_and_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_basic_corpus(root / "input")
            result = run_cli(root / "input", root / "out", root / "state")
            self.assertEqual(result.returncode, 0, result.stderr)

            patients = read_jsonl(root / "out" / "patients.jsonl")
            encounters = read_jsonl(root / "out" / "encounters.jsonl")
            observations = read_jsonl(root / "out" / "observations.jsonl")
            self.assertEqual(len(patients), 1)
            self.assertEqual(patients[0]["mrn"], "MRN-001")
            self.assertEqual(patients[0]["family_name"], "Smith")
            self.assertEqual(patients[0]["birth_date"], "1980-01-02")
            self.assertEqual(patients[0]["email"], "jane@example.test")
            self.assertEqual(patients[0]["sources"], ["csv", "fhir", "hl7"])
            self.assertEqual(len(encounters), 1)
            self.assertEqual(encounters[0]["status"], "admitted")
            self.assertEqual(encounters[0]["department"], "Emergency")
            self.assertEqual(encounters[0]["source_encounter_id"], "V1001")
            self.assertEqual(encounters[0]["sources"], ["fhir", "hl7"])
            self.assertEqual(len(observations), 2)
            heart = [item for item in observations if item["code"] == "8867-4"][0]
            self.assertEqual(heart["value"], 75)
            self.assertEqual(heart["status"], "corrected")
            self.assertEqual(heart["sources"], ["fhir", "hl7"])

            from emr_pipeline.util import encounter_id, observation_id, patient_id

            pat = patient_id(SALT, "HOSP", "MRN-001")
            enc = encounter_id(SALT, "HOSP", "V1001")
            obs = observation_id(SALT, enc, "8867-4", "2026-01-01T09:25:00Z")
            self.assertEqual(patients[0]["patient_id"], pat)
            self.assertEqual(encounters[0]["encounter_id"], enc)
            self.assertEqual(heart["observation_id"], obs)

            manifest = json.loads((root / "out" / "manifest.json").read_text())
            self.assertEqual(manifest["counts"], {
                "patients": 1, "encounters": 1, "observations": 2, "quarantined": 0,
            })
            self.assertEqual(manifest["resume"]["mode"], "fresh")

    def test_hl7_escaping_correction_and_retraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir = root / "input"
            input_dir.mkdir()

            def msh(msg_id: str, timestamp: str) -> list[str]:
                return ["MSH", "^~\\&", "LAB", "HOSP", "EMR", "HOSP", timestamp, "",
                        "ADT^A08", msg_id, "P", "2.5"]

            pid = ["PID", "1", "", "MRN-9^^^HOSP", "", "O\\S\\Brien^Pat", "",
                   "19700101", "F"]
            pv1 = ["PV1"] + [""] * 50
            pv1[3] = "Ward^Unit"
            pv1[19] = "VISIT-9"
            pv1[44] = "20260101080000"

            def obx(status: str, value: str, effective: str) -> list[str]:
                segment = ["OBX"] + [""] * 20
                segment[3] = "8867-4^Heart rate"
                segment[5] = value
                segment[6] = "/min"
                segment[11] = status
                segment[14] = effective
                return segment

            messages = []
            for msg_id, ts, status, value in [
                ("M1", "20260101090000", "F", "70"),
                ("M2", "20260101100000", "C", "72"),
                ("M3", "20260101110000", "X", ""),
                ("M4", "20260101120000", "F", "74"),
            ]:
                segments = [msh(msg_id, ts), pid, pv1]
                if status:
                    segments.append(obx(status, value, "20260101083000"))
                messages.append("\r".join("|".join(seg) for seg in segments))
            (input_dir / "messages.hl7").write_text("\r".join(messages), encoding="utf-8")

            result = run_cli(input_dir, root / "out", root / "state")
            self.assertEqual(result.returncode, 0, result.stderr)
            patients = read_jsonl(root / "out" / "patients.jsonl")
            self.assertEqual(patients[0]["family_name"], "O^Brien")
            self.assertEqual(patients[0]["given_name"], "Pat")
            observations = read_jsonl(root / "out" / "observations.jsonl")
            self.assertEqual(len(observations), 1)
            self.assertEqual(observations[0]["value"], 74)
            self.assertEqual(observations[0]["status"], "final")
            self.assertEqual(observations[0]["sources"], ["hl7"])

    def test_fhir_references_retraction_and_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir = root / "input"
            input_dir.mkdir()

            patient = {
                "resourceType": "Patient", "id": "p1",
                "identifier": [{"system": "HOSP", "value": "MRN-77"}],
                "name": [{"family": "Doe", "given": ["Pat"]}],
                "birthDate": "1975-03-04", "gender": "male",
            }
            encounter = {
                "resourceType": "Encounter", "id": "e1",
                "identifier": [{"system": "HOSP", "value": "E-77"}],
                "status": "finished", "subject": {"reference": "Patient/p1"},
                "period": {"start": "2026-01-02T08:00:00Z",
                           "end": "2026-01-02T12:00:00Z"},
            }
            good_obs = {
                "resourceType": "Observation", "id": "o1", "status": "amended",
                "code": {"coding": [{"code": "2339-0", "display": "Glucose"}]},
                "valueQuantity": {"value": 5.1, "unit": "mmol/L"},
                "effectiveDateTime": "2026-01-02T08:30:00Z",
                "encounter": {"reference": "Encounter/e1"},
            }
            bad_obs = {
                "resourceType": "Observation", "id": "o2", "status": "final",
                "code": {"coding": [{"code": "2339-0"}]},
                "valueQuantity": {"value": 5.5, "unit": "mmol/L"},
                "effectiveDateTime": "2026-01-02T08:30:00Z",
                "encounter": {"reference": "Encounter/missing"},
            }
            retracted = {
                "resourceType": "Observation", "id": "o3", "status": "entered-in-error",
                "code": {"coding": [{"code": "4548-4"}]},
                "valueQuantity": {"value": 7.0, "unit": "%"},
                "effectiveDateTime": "2026-01-02T09:00:00Z",
                "encounter": {"reference": "Encounter/e1"},
            }
            bundle = {
                "resourceType": "Bundle", "type": "collection",
                "timestamp": "2026-01-02T13:00:00Z",
                "entry": [{"resource": good_obs}, {"resource": retracted},
                          {"resource": encounter}, {"resource": patient},
                          {"resource": bad_obs}],
            }
            (input_dir / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")

            result = run_cli(input_dir, root / "out", root / "state")
            self.assertEqual(result.returncode, 0, result.stderr)
            encounters = read_jsonl(root / "out" / "encounters.jsonl")
            observations = read_jsonl(root / "out" / "observations.jsonl")
            quarantine = read_jsonl(root / "out" / "quarantine.jsonl")
            self.assertEqual(len(encounters), 1)
            self.assertEqual(encounters[0]["status"], "discharged")
            self.assertEqual(len(observations), 1)
            self.assertEqual(observations[0]["value"], 5.1)
            self.assertEqual(observations[0]["status"], "corrected")
            reasons = sorted(item["reason"] for item in quarantine)
            self.assertEqual(reasons, ["unresolved_encounter"])

    def test_csv_quirks_and_row_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir = root / "input"
            input_dir.mkdir()
            (input_dir / "patients.csv").write_text(
                "\ufeffmrn,assigning_authority,family_name,given_name,birth_date,"
                "sex,updated_at,address,phone,email\r\n"
                'MRN-5,HOSP,"Smith, Jr.",Ann,1985-06-07,F,'
                '2026-01-03T00:00:00Z,"1 Main St, Apt 2",555-0199,a@example.test\r\n'
                "MRN-6,HOSP,Bad,Row,not-a-date,F,2026-01-03T00:00:00Z,,,\r\n",
                encoding="utf-8",
            )
            (input_dir / "observations.csv").write_text(
                "observation_id,encounter_id,assigning_authority,code,value,"
                "effective_time,status,updated_at\r\n"
                "o1,V-5,HOSP,1234-5,7,2026-01-03T00:00:00Z,final,"
                "2026-01-03T00:00:00Z\r\n"
                "o2,V-5,HOSP,1234-6,,2026-01-03T00:00:00Z,final,"
                "2026-01-03T00:00:00Z\r\n",
                encoding="utf-8",
            )
            (input_dir / "unknown.csv").write_text("a,b,c\n1,2,3\n", encoding="utf-8")

            result = run_cli(input_dir, root / "out", root / "state")
            self.assertEqual(result.returncode, 0, result.stderr)
            patients = read_jsonl(root / "out" / "patients.jsonl")
            quarantine = read_jsonl(root / "out" / "quarantine.jsonl")
            self.assertEqual(len(patients), 1)
            self.assertEqual(patients[0]["family_name"], "Smith, Jr.")
            reasons = sorted(item["reason"] for item in quarantine)
            self.assertEqual(
                reasons,
                ["invalid_date", "missing_value", "unknown_csv_schema",
                 "unresolved_encounter"],
            )

    def test_deid_removes_direct_identifiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_basic_corpus(root / "input")
            result = run_cli(root / "input", root / "out", root / "state", "--deid")
            self.assertEqual(result.returncode, 0, result.stderr)
            patients = read_jsonl(root / "out" / "patients.jsonl")
            self.assertEqual(patients[0]["birth_date"], "1980")
            self.assertNotIn("mrn", patients[0])
            self.assertNotIn("family_name", patients[0])
            text = scan_tree(root / "out") + scan_tree(root / "state")
            for sentinel in ("MRN-001", "Smith", "Jane", "555-0100",
                             "jane@example.test", "12 Main St", "1980-01-02"):
                self.assertNotIn(sentinel, text)

    def test_idempotent_and_incremental(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir = root / "input"
            write_basic_corpus(input_dir)
            (input_dir / "03_csv" / "observations.csv").unlink()
            result = run_cli(input_dir, root / "out", root / "state")
            self.assertEqual(result.returncode, 0, result.stderr)
            first = {name: (root / "out" / name).read_bytes()
                     for name in ("patients.jsonl", "encounters.jsonl",
                                  "observations.jsonl", "quarantine.jsonl")}

            write_basic_corpus(input_dir)
            result = run_cli(input_dir, root / "out", root / "state")
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads((root / "out" / "manifest.json").read_text())
            self.assertEqual(manifest["resume"]["mode"], "incremental")
            self.assertEqual(manifest["resume"]["files_processed"], 1)

            result = run_cli(input_dir, root / "out", root / "state")
            self.assertEqual(result.returncode, 0, result.stderr)
            second = {name: (root / "out" / name).read_bytes()
                      for name in ("patients.jsonl", "encounters.jsonl",
                                   "observations.jsonl", "quarantine.jsonl")}
            self.assertEqual(first["patients.jsonl"], second["patients.jsonl"])
            self.assertEqual(first["encounters.jsonl"], second["encounters.jsonl"])

    def test_fail_after_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_basic_corpus(root / "input")
            staged = run_cli(
                root / "input", root / "staged_out", root / "staged_state"
            )
            self.assertEqual(staged.returncode, 0, staged.stderr)

            crashed = run_cli(
                root / "input", root / "out", root / "state", "--fail-after", "1"
            )
            self.assertEqual(crashed.returncode, 75)
            self.assertFalse((root / "out" / "patients.jsonl").exists())
            self.assertTrue((root / "state" / "state.json").exists())

            resumed = run_cli(root / "input", root / "out", root / "state")
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            for name in ("patients.jsonl", "encounters.jsonl", "observations.jsonl"):
                self.assertEqual(
                    (root / "staged_out" / name).read_bytes(),
                    (root / "out" / name).read_bytes(),
                )

    def test_performance_linear_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir = root / "input"
            input_dir.mkdir()
            encounter_rows = [
                "observation_id,encounter_id,assigning_authority,code,value,"
                "effective_time,status,updated_at"
            ]
            for index in range(8000):
                encounter_rows.append(
                    f"o{index},V-BIG,HOSP,CODE-{index % 40},{index % 200},"
                    f"2026-02-01T{index // 3600:02d}:{(index // 60) % 60:02d}:"
                    f"{index % 60:02d}Z,final,2026-02-01T00:00:00Z"
                )
            (input_dir / "observations.csv").write_text(
                "\n".join(encounter_rows) + "\n", encoding="utf-8"
            )
            patients = [
                "mrn,assigning_authority,family_name,given_name,birth_date,sex,updated_at"
            ]
            patients.append("MRN-BIG,HOSP,Big,Patient,1990-01-01,F,2026-02-01T00:00:00Z")
            (input_dir / "patients.csv").write_text(
                "\n".join(patients) + "\n", encoding="utf-8"
            )
            encounter = [
                "encounter_id,mrn,assigning_authority,admit_time,status,updated_at"
            ]
            encounter.append(
                "V-BIG,MRN-BIG,HOSP,2026-02-01T00:00:00Z,admitted,2026-02-01T00:00:00Z"
            )
            (input_dir / "encounters.csv").write_text(
                "\n".join(encounter) + "\n", encoding="utf-8"
            )
            started = time.monotonic()
            result = run_cli(input_dir, root / "out", root / "state")
            elapsed = time.monotonic() - started
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(elapsed, 30.0)
            observations = read_jsonl(root / "out" / "observations.jsonl")
            self.assertEqual(len(observations), 8000)


if __name__ == "__main__":
    unittest.main()
