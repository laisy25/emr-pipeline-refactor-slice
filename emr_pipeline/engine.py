"""Stateful, idempotent execution of the emr_pipeline slice."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .parsers import parse_csv, parse_fhir, parse_hl7
from .util import (
    DEFAULT_AUTHORITY,
    DEFAULT_SALT,
    SOURCE_PRIORITY,
    canonical_json,
    iso_now,
    observation_id,
    parse_date,
    recency_key,
    sha256_bytes,
    sha256_text,
)

SCHEMA_VERSION = "1.0"
PIPELINE_VERSION = "1.0.0"
INPUT_SUFFIXES = {".hl7", ".json", ".csv"}
OUTPUT_FILES = ("patients.jsonl", "encounters.jsonl", "observations.jsonl", "quarantine.jsonl")


def load_config(path: Path | None) -> dict:
    config = {"pseudonym_salt": DEFAULT_SALT, "default_authority": DEFAULT_AUTHORITY}
    if path is not None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("config must be a JSON object")
        for key in config:
            if key in raw:
                value = raw[key]
                if not isinstance(value, str) or not value:
                    raise ValueError(f"config.{key} must be a non-empty string")
                config[key] = value
    return config


def config_digest(config: dict) -> str:
    return sha256_text(canonical_json(config))


def list_inputs(input_dir: Path) -> list[tuple[str, Path]]:
    files = []
    for path in input_dir.rglob("*"):
        if path.is_file() and path.suffix.lower() in INPUT_SUFFIXES:
            files.append((path.relative_to(input_dir).as_posix(), path))
    files.sort(key=lambda item: item[0])
    return files


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_file(
    path: Path,
    rel: str,
    *,
    config: dict,
    deid: bool,
) -> dict:
    suffix = path.suffix.lower()
    kwargs = {
        "salt": config["pseudonym_salt"],
        "default_authority": config["default_authority"],
        "deid": deid,
    }
    if suffix == ".hl7":
        return parse_hl7(path, rel, **kwargs)
    if suffix == ".json":
        return parse_fhir(path, rel, **kwargs)
    return parse_csv(path, rel, **kwargs)


def _safe_source_record(value: str, deid: bool, salt: str) -> str:
    if not deid or value.startswith("sha:"):
        return value
    return "sha:" + sha256_text(f"{salt}|{value}")[:16]


def _q(
    event_or_file: str,
    event_or_record: str,
    record_type: str,
    reason: str,
    *,
    deid: bool,
    salt: str,
) -> dict:
    return {
        "source_file": event_or_file,
        "source_record": _safe_source_record(event_or_record, deid, salt),
        "record_type": record_type,
        "reason": reason,
    }


def _newest(events: list[tuple[dict, str]]) -> tuple[dict, str]:
    return max(events, key=lambda item: recency_key(item[0], item[1]))


def _patient_record(
    events: list[tuple[dict, str]],
    *,
    deid: bool,
) -> dict:
    ordered = sorted(events, key=lambda item: recency_key(item[0], item[1]))
    sources = sorted({event["source"] for event, _ in ordered})
    last_updated = max(event["last_updated"] for event, _ in ordered)
    merged: dict = {"patient_id": ordered[0][0]["patient_id"], "sex": "unknown",
                    "birth_date": None, "last_updated": last_updated, "sources": sources}
    if not deid:
        first = ordered[0][0]
        merged.update(
            {
                "mrn": first.get("mrn"),
                "assigning_authority": first.get("assigning_authority"),
                "family_name": None,
                "given_name": None,
                "address": None,
                "phone": None,
                "email": None,
            }
        )
    for event, _ in ordered:
        for key in (
            "family_name", "given_name", "birth_date", "sex", "address", "phone", "email"
        ):
            if key not in event:
                continue
            value = event.get(key)
            if value not in (None, ""):
                merged[key] = value
        if event.get("sex"):
            merged["sex"] = event["sex"]
    return merged


def _encounter_record(
    events: list[tuple[dict, str]],
    *,
    deid: bool,
) -> dict:
    ordered = sorted(events, key=lambda item: recency_key(item[0], item[1]))
    sources = sorted({event["source"] for event, _ in ordered})
    last_updated = max(event["last_updated"] for event, _ in ordered)
    first = ordered[0][0]
    merged: dict = {
        "encounter_id": first["encounter_id"],
        "patient_id": first["patient_id"],
        "admit_time": None,
        "discharge_time": None,
        "department": None,
        "status": None,
        "last_updated": last_updated,
        "sources": sources,
    }
    if not deid:
        merged["source_encounter_id"] = first.get("source_encounter_id")
    for event, _ in ordered:
        if event.get("admit_time"):
            merged["admit_time"] = event["admit_time"]
        if "discharge_time" in event:
            merged["discharge_time"] = event.get("discharge_time")
        if event.get("department"):
            merged["department"] = event["department"]
        if event.get("status"):
            merged["status"] = event["status"]
        if not deid and event.get("source_encounter_id"):
            merged["source_encounter_id"] = event["source_encounter_id"]
    if not merged["admit_time"]:
        merged["admit_time"] = last_updated
    return merged


def _observation_record(
    events: list[tuple[dict, str]],
    *,
    deid: bool,
    salt: str,
    patient_id: str,
) -> dict:
    ordered = sorted(events, key=lambda item: recency_key(item[0], item[1]))
    sources = sorted({event["source"] for event, _ in ordered})
    last_updated = max(event["last_updated"] for event, _ in ordered)
    first = ordered[0][0]
    merged: dict = {
        "observation_id": observation_id(
            salt, first["encounter_id"], first["code"], first["effective_time"]
        ),
        "patient_id": patient_id,
        "encounter_id": first["encounter_id"],
        "code": first["code"],
        "display": None,
        "value": None,
        "unit": None,
        "effective_time": first["effective_time"],
        "status": None,
        "last_updated": last_updated,
        "sources": sources,
    }
    for event, _ in ordered:
        if event.get("display"):
            merged["display"] = event["display"]
        if "value" in event:
            merged["value"] = event.get("value")
        if event.get("unit"):
            merged["unit"] = event["unit"]
        if event.get("status"):
            merged["status"] = event["status"]
    return merged


def materialize(
    files_state: dict,
    *,
    config: dict,
    deid: bool,
    parse_quarantine: list[dict] | None = None,
) -> dict:
    events: list[tuple[dict, str]] = []
    for rel in sorted(files_state):
        for event in files_state[rel].get("events", []):
            events.append((event, rel))

    salt = config["pseudonym_salt"]
    quarantine: list[dict] = list(parse_quarantine or [])

    fhir_patient_map: dict[str, str] = {}
    fhir_encounter_map: dict[str, str] = {}
    for event, rel in sorted(
        events, key=lambda item: recency_key(item[0], item[1])
    ):
        if event["kind"] == "patient" and event.get("fhir_key"):
            fhir_patient_map[event["fhir_key"]] = event["patient_id"]
        elif event["kind"] == "encounter" and event.get("fhir_key"):
            fhir_encounter_map[event["fhir_key"]] = event["encounter_id"]

    patient_events: dict[str, list[tuple[dict, str]]] = {}
    encounter_events: dict[str, list[tuple[dict, str]]] = {}
    observation_events: dict[str, list[tuple[dict, str]]] = {}
    encounter_patient: dict[str, str] = {}

    for event, rel in events:
        if event["kind"] == "patient":
            patient_events.setdefault(event["patient_id"], []).append((event, rel))
        elif event["kind"] == "encounter":
            patient_id = event.get("patient_id")
            if not patient_id and event.get("patient_fhir_key"):
                patient_id = fhir_patient_map.get(event["patient_fhir_key"])
            if not patient_id:
                quarantine.append(
                    _q(
                        event["source_file"], event["source_record"], "encounter",
                        "unresolved_patient", deid=deid, salt=salt,
                    )
                )
                continue
            event["patient_id"] = patient_id
            encounter_events.setdefault(event["encounter_id"], []).append((event, rel))
        else:
            observation_events.setdefault(event["code"], []).append((event, rel))

    patients = {
        pid: _patient_record(items, deid=deid)
        for pid, items in patient_events.items()
    }
    encounters = {
        eid: _encounter_record(items, deid=deid)
        for eid, items in encounter_events.items()
    }
    for eid, record in encounters.items():
        encounter_patient[eid] = record["patient_id"]

    observations: dict[str, dict] = {}
    for code, items in observation_events.items():
        for event, rel in items:
            enc_id = event.get("encounter_id")
            if not enc_id and event.get("encounter_fhir_key"):
                enc_id = fhir_encounter_map.get(event["encounter_fhir_key"])
            if not enc_id or enc_id not in encounters:
                quarantine.append(
                    _q(
                        event["source_file"], event["source_record"], "observation",
                        "unresolved_encounter", deid=deid, salt=salt,
                    )
                )
                continue
            event["encounter_id"] = enc_id
            event["patient_id"] = encounter_patient[enc_id]
            obs_id = observation_id(salt, enc_id, code, event["effective_time"])
            observations.setdefault(obs_id, []).append((event, rel))

    # Re-group observations by their logical id so cross-source duplicates merge.
    grouped_observations: dict[str, list[tuple[dict, str]]] = {}
    for obs_id, items in observations.items():
        grouped_observations[obs_id] = items

    final_observations: dict[str, dict] = {}
    for obs_id, items in grouped_observations.items():
        record = _observation_record(
            items,
            deid=deid,
            salt=salt,
            patient_id=items[0][0].get("patient_id", ""),
        )
        if record.get("status") == "retracted":
            continue
        final_observations[obs_id] = record

    quarantine.sort(
        key=lambda item: (
            item.get("source_file", ""),
            item.get("source_record", ""),
            item.get("reason", ""),
            item.get("record_type", ""),
        )
    )
    return {
        "patients": patients,
        "encounters": encounters,
        "observations": final_observations,
        "quarantine": quarantine,
    }


def _jsonl_bytes(records: list[dict]) -> bytes:
    lines = [
        json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        for record in records
    ]
    return ("".join(line + "\n" for line in lines)).encode("utf-8")


def run(
    *,
    input_dir: Path,
    out_dir: Path,
    state_dir: Path,
    config_path: Path | None,
    deid: bool,
    fail_after: int | None,
) -> int:
    started_dt = datetime.now(timezone.utc).replace(microsecond=0)
    started = iso_now(started_dt)
    config = load_config(config_path)
    cfg_digest = config_digest(config)
    salt = config["pseudonym_salt"]
    salt_digest = sha256_text(salt)

    if not input_dir.is_dir():
        raise ValueError(f"input directory does not exist: {input_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / "state.json"

    current_inputs = list_inputs(input_dir)
    current_hashes = {rel: file_sha256(path) for rel, path in current_inputs}

    state: dict | None = None
    if state_path.exists():
        try:
            candidate = json.loads(state_path.read_text(encoding="utf-8"))
            if (
                isinstance(candidate, dict)
                and candidate.get("schema_version") == SCHEMA_VERSION
                and candidate.get("pipeline_version") == PIPELINE_VERSION
                and candidate.get("deid") is deid
                and candidate.get("config_digest") == cfg_digest
                and candidate.get("salt_digest") == salt_digest
                and isinstance(candidate.get("files"), dict)
            ):
                state = candidate
        except (OSError, json.JSONDecodeError):
            state = None

    state_was_used = state is not None
    mode = "fresh"
    files_state: dict[str, dict] = {}
    if state is not None:
        old = state["files"]
        old_paths = set(old)
        current_paths = set(current_hashes)
        removed = old_paths - current_paths
        changed = {
            rel for rel in current_paths & old_paths
            if old[rel].get("sha256") != current_hashes[rel]
        }
        if removed or changed:
            mode = "rebuild"
            files_state = {}
        else:
            mode = "incremental" if current_paths - old_paths else "reused"
            files_state = {rel: item for rel, item in old.items() if rel in current_paths}
    else:
        mode = "fresh"

    files_to_process = [
        (rel, path) for rel, path in current_inputs if rel not in files_state
    ]
    processed_now: set[str] = set()

    for index, (rel, path) in enumerate(files_to_process):
        parsed = parse_file(path, rel, config=config, deid=deid)
        files_state[rel] = {
            "sha256": current_hashes[rel],
            "size": path.stat().st_size,
            "events": parsed["events"],
            "quarantine": parsed["quarantine"],
        }
        processed_now.add(rel)
        if fail_after is not None and len(processed_now) >= fail_after:
            _write_state(
                state_path,
                files_state=files_state,
                deid=deid,
                config_digest=cfg_digest,
                salt_digest=salt_digest,
            )
            return 75

    if fail_after is not None:
        _write_state(
            state_path,
            files_state=files_state,
            deid=deid,
            config_digest=cfg_digest,
            salt_digest=salt_digest,
        )
        return 75

    parse_quarantine: list[dict] = []
    for rel in sorted(files_state):
        parse_quarantine.extend(files_state[rel].get("quarantine", []))

    materialized = materialize(
        files_state, config=config, deid=deid, parse_quarantine=parse_quarantine
    )
    patients = sorted(materialized["patients"].values(), key=lambda item: item["patient_id"])
    encounters = sorted(
        materialized["encounters"].values(), key=lambda item: item["encounter_id"]
    )
    observations = sorted(
        materialized["observations"].values(),
        key=lambda item: (
            item["encounter_id"], item["effective_time"], item["code"], item["observation_id"]
        ),
    )
    quarantine = materialized["quarantine"]

    outputs: dict[str, bytes] = {
        "patients.jsonl": _jsonl_bytes(patients),
        "encounters.jsonl": _jsonl_bytes(encounters),
        "observations.jsonl": _jsonl_bytes(observations),
        "quarantine.jsonl": _jsonl_bytes(quarantine),
    }
    for name, payload in outputs.items():
        _atomic_write(out_dir / name, payload)

    finished_dt = datetime.now(timezone.utc)
    started_text = started
    finished_text = iso_now(finished_dt)
    duration_ms = max(0, int((finished_dt - started_dt).total_seconds() * 1000))

    outputs_manifest = []
    for name in OUTPUT_FILES:
        payload = outputs[name]
        count = {
            "patients.jsonl": len(patients),
            "encounters.jsonl": len(encounters),
            "observations.jsonl": len(observations),
            "quarantine.jsonl": len(quarantine),
        }[name]
        outputs_manifest.append(
            {"path": name, "sha256": sha256_bytes(payload), "count": count}
        )

    inputs_manifest = []
    for rel, _ in current_inputs:
        status = "processed" if rel in processed_now else "reused"
        inputs_manifest.append(
            {
                "path": rel,
                "size": files_state[rel]["size"],
                "sha256": current_hashes[rel],
                "status": status,
            }
        )

    run_id = sha256_text(
        canonical_json(
            {
                "inputs": [(item["path"], item["sha256"]) for item in inputs_manifest],
                "config_digest": cfg_digest,
                "deid": deid,
                "pipeline_version": PIPELINE_VERSION,
            }
        )
    )

    reason_counts: dict[str, int] = {}
    for item in quarantine:
        reason_counts[item["reason"]] = reason_counts.get(item["reason"], 0) + 1

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "run_id": run_id,
        "started_at": started_text,
        "finished_at": finished_text,
        "duration_ms": duration_ms,
        "deid": deid,
        "config_digest": cfg_digest,
        "inputs": inputs_manifest,
        "outputs": outputs_manifest,
        "counts": {
            "patients": len(patients),
            "encounters": len(encounters),
            "observations": len(observations),
            "quarantined": len(quarantine),
        },
        "quarantine_reasons": dict(sorted(reason_counts.items())),
        "resume": {
            "mode": mode,
            "files_processed": len(processed_now),
            "files_reused": len(current_inputs) - len(processed_now),
        },
    }
    _atomic_write(
        out_dir / "manifest.json",
        (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
            "utf-8"
        ),
    )

    _write_state(
        state_path,
        files_state=files_state,
        deid=deid,
        config_digest=cfg_digest,
        salt_digest=salt_digest,
    )

    print(
        "emr-pipeline: "
        f"patients={len(patients)} encounters={len(encounters)} "
        f"observations={len(observations)} quarantined={len(quarantine)} mode={mode}"
    )
    return 0


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    try:
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    finally:
        if os.path.exists(handle.name):
            os.unlink(handle.name)


def _write_state(
    state_path: Path,
    *,
    files_state: dict,
    deid: bool,
    config_digest: str,
    salt_digest: str,
) -> None:
    state = {
        "schema_version": SCHEMA_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "deid": deid,
        "config_digest": config_digest,
        "salt_digest": salt_digest,
        "files": {rel: files_state[rel] for rel in sorted(files_state)},
    }
    _atomic_write(
        state_path,
        (json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
            "utf-8"
        ),
    )
