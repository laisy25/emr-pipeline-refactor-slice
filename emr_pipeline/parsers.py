"""Parsers for the three synthetic source formats used by the EMR task."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

from .util import (
    DEFAULT_AUTHORITY,
    birth_year,
    clean_number,
    clean_text,
    encounter_id,
    fhir_key,
    parse_date,
    parse_timestamp,
    patient_id,
    sha256_text,
)

HL7_EVENT_TYPES = {"A01", "A03", "A04", "A08", "A11", "A12", "A13"}
HL7_ENCOUNTER_REQUIRED = {"A03", "A11", "A12", "A13"}

_ESCAPE_RE = re.compile(r"\\([FSRTE])\\")
_ESCAPE_MAP = {"F": "|", "S": "^", "R": "~", "T": "&", "E": "\\"}


def _safe_record(value: str, deid: bool, salt: str) -> str:
    if not deid:
        return value
    return "sha:" + sha256_text(f"{salt}|{value}")[:16]


def _quarantine(
    *,
    source_file: str,
    source_record: str,
    record_type: str,
    reason: str,
    deid: bool,
    salt: str,
    detail: str | None = None,
) -> dict:
    item = {
        "source_file": source_file,
        "source_record": _safe_record(source_record, deid, salt),
        "record_type": record_type,
        "reason": reason,
    }
    if detail and not deid:
        item["detail"] = detail
    return item


def _unescape(text: str) -> str:
    return _ESCAPE_RE.sub(lambda m: _ESCAPE_MAP[m.group(1)], text or "")


def _first_component(text: str) -> str:
    return _unescape((text or "").split("^")[0])


def _sex(value: str) -> str | None:
    token = (value or "").strip().lower()
    mapping = {
        "": "unknown",
        "u": "unknown",
        "unknown": "unknown",
        "m": "male",
        "male": "male",
        "f": "female",
        "female": "female",
        "o": "other",
        "other": "other",
    }
    return mapping.get(token)


def _hl7_address(raw: str) -> str | None:
    if not raw:
        return None
    comps = [_unescape(part) for part in raw.split("~")[0].split("^")]
    parts = [part.strip() for part in comps if part.strip()]
    return ", ".join(parts) if parts else None


def _hl7_name(raw: str) -> tuple[str | None, str | None]:
    if not raw:
        return None, None
    comps = [_unescape(part) for part in raw.split("~")[0].split("^")]
    family = comps[0].strip() if comps else ""
    given = comps[1].strip() if len(comps) > 1 else ""
    return (family or None, given or None)


def _event_common(
    *,
    kind: str,
    source: str,
    source_file: str,
    source_record: str,
    last_updated: str,
    deid: bool,
    salt: str,
) -> dict:
    return {
        "kind": kind,
        "source": source,
        "source_file": source_file,
        "source_record": _safe_record(source_record, deid, salt),
        "last_updated": last_updated,
    }


def parse_hl7(
    path: Path,
    source_file: str,
    *,
    salt: str,
    default_authority: str,
    deid: bool,
) -> dict:
    events: list[dict] = []
    quarantine: list[dict] = []

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="<file>", record_type="file",
                reason="file_read_error", deid=deid, salt=salt, detail=str(exc),
            )
        )
        return {"events": events, "quarantine": quarantine}

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    messages: list[tuple[str, list[str]]] = []
    current: list[str] = []
    leading: list[str] = []
    for line in lines:
        if line.startswith("MSH"):
            if current:
                messages.append((current[0], current))
            current = [line]
        elif line.strip():
            if current:
                current.append(line)
            else:
                leading.append(line)
    if current:
        messages.append((current[0], current))

    if leading:
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="<leading>", record_type="hl7",
                reason="invalid_message_type", deid=deid, salt=salt,
            )
        )

    for message_index, (_, segment_lines) in enumerate(messages, start=1):
        msg_id = ""
        try:
            segments = [line.split("|") for line in segment_lines]
            msh = segments[0]
            if not msh or msh[0] != "MSH":
                raise ValueError("not an MSH message")
            msg_type = msh[8] if len(msh) > 8 else ""
            parts = msg_type.split("^")
            event_type = parts[1] if len(parts) > 1 else parts[0]
            msg_id = msh[9] if len(msh) > 9 else ""
            if not msg_id:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=f"message:{message_index}",
                        record_type="hl7", reason="missing_message_id",
                        deid=deid, salt=salt,
                    )
                )
                continue
            if event_type not in HL7_EVENT_TYPES:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=msg_id,
                        record_type="hl7", reason="unsupported_event",
                        deid=deid, salt=salt, detail=f"event={event_type}",
                    )
                )
                continue

            last_updated = parse_timestamp(msh[6] if len(msh) > 6 else None)
            if not last_updated:
                evn = next((seg for seg in segments if seg and seg[0] == "EVN"), None)
                if evn and len(evn) > 2:
                    last_updated = parse_timestamp(evn[2])
            if not last_updated:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=msg_id,
                        record_type="hl7", reason="missing_timestamp",
                        deid=deid, salt=salt,
                    )
                )
                continue

            pid = next((seg for seg in segments if seg and seg[0] == "PID"), None)
            if pid is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=msg_id,
                        record_type="hl7", reason="missing_patient",
                        deid=deid, salt=salt,
                    )
                )
                continue

            pid3 = pid[3] if len(pid) > 3 else ""
            repetition = next((part for part in pid3.split("~") if part.strip()), "")
            pid3_parts = repetition.split("^")
            mrn = _unescape(pid3_parts[0]).strip() if pid3_parts else ""
            authority = (
                _unescape(pid3_parts[3]).strip()
                if len(pid3_parts) > 3 and pid3_parts[3].strip()
                else (default_authority or DEFAULT_AUTHORITY)
            )
            if not mrn:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=msg_id,
                        record_type="hl7", reason="missing_mrn",
                        deid=deid, salt=salt,
                    )
                )
                continue

            birth_date = parse_date(pid[7] if len(pid) > 7 else None)
            if (pid[7] if len(pid) > 7 else "").strip() and not birth_date:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=msg_id,
                        record_type="hl7", reason="invalid_date",
                        deid=deid, salt=salt,
                    )
                )
                continue
            sex = _sex(pid[8] if len(pid) > 8 else "")
            if sex is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=msg_id,
                        record_type="hl7", reason="invalid_sex",
                        deid=deid, salt=salt,
                    )
                )
                continue

            family, given = _hl7_name(pid[5] if len(pid) > 5 else "")
            address = _hl7_address(pid[11] if len(pid) > 11 else "")
            phone = (
                _first_component(pid[13]) if len(pid) > 13 and pid[13] else None
            )

            pat_id = patient_id(salt, authority, mrn)
            patient_event = _event_common(
                kind="patient", source="hl7", source_file=source_file,
                source_record=msg_id, last_updated=last_updated, deid=deid, salt=salt,
            )
            patient_event.update(
                {
                    "patient_id": pat_id,
                    "sex": sex,
                    "birth_date": birth_year(birth_date) if deid else birth_date,
                }
            )
            if not deid:
                patient_event.update(
                    {
                        "mrn": mrn,
                        "assigning_authority": authority,
                        "family_name": family,
                        "given_name": given,
                        "address": address,
                        "phone": phone,
                        "email": None,
                    }
                )
            events.append(patient_event)

            pv1 = next((seg for seg in segments if seg and seg[0] == "PV1"), None)
            enc_id: str | None = None
            if pv1 is not None:
                visit = clean_text(pv1[19]) if len(pv1) > 19 else ""
                if not visit:
                    if event_type in HL7_ENCOUNTER_REQUIRED:
                        quarantine.append(
                            _quarantine(
                                source_file=source_file, source_record=msg_id,
                                record_type="hl7", reason="missing_encounter_id",
                                deid=deid, salt=salt,
                            )
                        )
                        continue
                else:
                    enc_id = encounter_id(salt, authority, visit)
                    admit = parse_timestamp(pv1[44] if len(pv1) > 44 else None)
                    discharge = parse_timestamp(pv1[45] if len(pv1) > 45 else None)
                    if event_type in {"A01", "A04", "A08"}:
                        status = "discharged" if discharge else "admitted"
                        admit = admit or last_updated
                    elif event_type == "A03":
                        status = "discharged"
                        admit = admit or last_updated
                        discharge = discharge or last_updated
                    else:
                        status = "cancelled"
                        admit = admit or last_updated
                    department = (
                        _first_component(pv1[3]) if len(pv1) > 3 and pv1[3] else None
                    )
                    encounter_event = _event_common(
                        kind="encounter", source="hl7", source_file=source_file,
                        source_record=msg_id, last_updated=last_updated,
                        deid=deid, salt=salt,
                    )
                    encounter_event.update(
                        {
                            "encounter_id": enc_id,
                            "patient_id": pat_id,
                            "admit_time": admit,
                            "discharge_time": discharge or None,
                            "department": department,
                            "status": status,
                        }
                    )
                    if not deid:
                        encounter_event["source_encounter_id"] = visit
                    events.append(encounter_event)

            obx_segments = [seg for seg in segments if seg and seg[0] == "OBX"]
            for obx_index, obx in enumerate(obx_segments, start=1):
                record_id = f"{msg_id}#{obx_index}"
                code_raw = obx[3] if len(obx) > 3 else ""
                code_parts = code_raw.split("^")
                code = _unescape(code_parts[0]).strip() if code_parts else ""
                display = (
                    _unescape(code_parts[1]).strip()
                    if len(code_parts) > 1 and code_parts[1].strip()
                    else None
                )
                if not code:
                    quarantine.append(
                        _quarantine(
                            source_file=source_file, source_record=record_id,
                            record_type="observation", reason="missing_code",
                            deid=deid, salt=salt,
                        )
                    )
                    continue
                raw_value = obx[5] if len(obx) > 5 else ""
                if "~" in raw_value:
                    quarantine.append(
                        _quarantine(
                            source_file=source_file, source_record=record_id,
                            record_type="observation", reason="unsupported_repeat",
                            deid=deid, salt=salt,
                        )
                    )
                    continue
                value = _unescape(raw_value).strip()
                unit_raw = obx[6] if len(obx) > 6 else ""
                unit = _first_component(unit_raw) or None
                obx_status = (obx[11] if len(obx) > 11 else "").strip().upper()
                if obx_status in {"", "F"}:
                    status = "final"
                elif obx_status == "C":
                    status = "corrected"
                elif obx_status == "X":
                    status = "retracted"
                else:
                    quarantine.append(
                        _quarantine(
                            source_file=source_file, source_record=record_id,
                            record_type="observation",
                            reason="unsupported_observation_status",
                            deid=deid, salt=salt,
                        )
                    )
                    continue
                effective = parse_timestamp(obx[14] if len(obx) > 14 else None)
                if not effective:
                    effective = last_updated
                if status != "retracted" and not value:
                    quarantine.append(
                        _quarantine(
                            source_file=source_file, source_record=record_id,
                            record_type="observation", reason="missing_value",
                            deid=deid, salt=salt,
                        )
                    )
                    continue
                if enc_id is None:
                    quarantine.append(
                        _quarantine(
                            source_file=source_file, source_record=record_id,
                            record_type="observation", reason="missing_encounter_id",
                            deid=deid, salt=salt,
                        )
                    )
                    continue
                observation = _event_common(
                    kind="observation", source="hl7", source_file=source_file,
                    source_record=record_id, last_updated=last_updated,
                    deid=deid, salt=salt,
                )
                observation.update(
                    {
                        "encounter_id": enc_id,
                        "code": code,
                        "display": display,
                        "value": clean_number(value) if status != "retracted" else None,
                        "unit": unit,
                        "effective_time": effective,
                        "status": status,
                    }
                )
                events.append(observation)
        except (IndexError, ValueError):
            quarantine.append(
                _quarantine(
                    source_file=source_file,
                    source_record=msg_id or f"message:{message_index}",
                    record_type="hl7", reason="malformed_message",
                    deid=deid, salt=salt,
                )
            )

    return {"events": events, "quarantine": quarantine}


def _fhir_reference(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    parts = value.split("/")
    if len(parts) < 2:
        return None
    return parts[0], parts[1]


def _fhir_name(resource: dict) -> tuple[str | None, str | None]:
    for name in resource.get("name") or []:
        if not isinstance(name, dict):
            continue
        family = clean_text(name.get("family"))
        given_list = name.get("given") or []
        given = clean_text(given_list[0]) if given_list else ""
        if family or given:
            return family or None, given or None
    return None, None


def _fhir_address(resource: dict) -> str | None:
    for address in resource.get("address") or []:
        if not isinstance(address, dict):
            continue
        lines = [clean_text(line) for line in address.get("line") or [] if clean_text(line)]
        parts = list(lines)
        for key in ("city", "state", "postalCode", "country"):
            value = clean_text(address.get(key))
            if value:
                parts.append(value)
        if parts:
            return ", ".join(parts)
    return None


def _fhir_contact(resource: dict) -> tuple[str | None, str | None]:
    phone = None
    email = None
    for telecom in resource.get("telecom") or []:
        if not isinstance(telecom, dict):
            continue
        system = clean_text(telecom.get("system")).lower()
        value = clean_text(telecom.get("value"))
        if not value:
            continue
        if system == "phone" and phone is None:
            phone = value[4:] if value.lower().startswith("tel:") else value
        elif system == "email" and email is None:
            email = value[7:] if value.lower().startswith("mailto:") else value
    return phone, email


def _fhir_gender(value: object) -> str | None:
    token = clean_text(value).lower()
    mapping = {
        "": "unknown",
        "male": "male",
        "female": "female",
        "other": "other",
        "unknown": "unknown",
    }
    return mapping.get(token)


def parse_fhir(
    path: Path,
    source_file: str,
    *,
    salt: str,
    default_authority: str,
    deid: bool,
) -> dict:
    events: list[dict] = []
    quarantine: list[dict] = []
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="<file>", record_type="fhir",
                reason="invalid_json", deid=deid, salt=salt, detail=str(exc),
            )
        )
        return {"events": events, "quarantine": quarantine}

    if not isinstance(document, dict) or document.get("resourceType") != "Bundle":
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="<file>", record_type="fhir",
                reason="invalid_bundle", deid=deid, salt=salt,
            )
        )
        return {"events": events, "quarantine": quarantine}
    entries = document.get("entry")
    if not isinstance(entries, list):
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="<file>", record_type="fhir",
                reason="invalid_bundle", deid=deid, salt=salt,
            )
        )
        return {"events": events, "quarantine": quarantine}

    bundle_timestamp = parse_timestamp(document.get("timestamp"))

    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or not isinstance(entry.get("resource"), dict):
            quarantine.append(
                _quarantine(
                    source_file=source_file, source_record=f"entry:{index}",
                    record_type="fhir", reason="invalid_entry",
                    deid=deid, salt=salt,
                )
            )
            continue
        resource = entry["resource"]
        resource_type = resource.get("resourceType")
        if resource_type not in {"Patient", "Encounter", "Observation"}:
            continue
        resource_id = clean_text(resource.get("id"))
        source_record = resource_id or f"entry:{index}"
        meta = resource.get("meta") if isinstance(resource.get("meta"), dict) else {}
        last_updated = parse_timestamp(meta.get("lastUpdated")) or bundle_timestamp
        if not last_updated:
            quarantine.append(
                _quarantine(
                    source_file=source_file, source_record=source_record,
                    record_type="fhir", reason="missing_timestamp",
                    deid=deid, salt=salt,
                )
            )
            continue

        if resource_type == "Patient":
            if not resource_id:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=f"entry:{index}",
                        record_type="patient", reason="missing_resource_id",
                        deid=deid, salt=salt,
                    )
                )
                continue
            identifier = None
            for item in resource.get("identifier") or []:
                if isinstance(item, dict) and clean_text(item.get("value")):
                    identifier = item
                    break
            if identifier is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="patient", reason="missing_mrn",
                        deid=deid, salt=salt,
                    )
                )
                continue
            mrn = clean_text(identifier.get("value"))
            authority = clean_text(identifier.get("system")) or (
                default_authority or DEFAULT_AUTHORITY
            )
            birth_raw = clean_text(resource.get("birthDate"))
            birth_date = parse_date(birth_raw) if birth_raw else None
            if birth_raw and not birth_date:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="patient", reason="invalid_date",
                        deid=deid, salt=salt,
                    )
                )
                continue
            sex = _fhir_gender(resource.get("gender"))
            if sex is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="patient", reason="invalid_sex",
                        deid=deid, salt=salt,
                    )
                )
                continue
            family, given = _fhir_name(resource)
            phone, email = _fhir_contact(resource)
            address = _fhir_address(resource)
            pat_id = patient_id(salt, authority, mrn)
            event = _event_common(
                kind="patient", source="fhir", source_file=source_file,
                source_record=source_record, last_updated=last_updated,
                deid=deid, salt=salt,
            )
            event.update(
                {
                    "patient_id": pat_id,
                    "fhir_key": fhir_key(resource_id),
                    "sex": sex,
                    "birth_date": birth_year(birth_date) if deid else birth_date,
                }
            )
            if not deid:
                event.update(
                    {
                        "mrn": mrn,
                        "assigning_authority": authority,
                        "family_name": family,
                        "given_name": given,
                        "address": address,
                        "phone": phone,
                        "email": email,
                    }
                )
            events.append(event)

        elif resource_type == "Encounter":
            if not resource_id:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=f"entry:{index}",
                        record_type="encounter", reason="missing_resource_id",
                        deid=deid, salt=salt,
                    )
                )
                continue
            subject = _fhir_reference(
                (resource.get("subject") or {}).get("reference")
                if isinstance(resource.get("subject"), dict)
                else None
            )
            if not subject or subject[0] != "Patient":
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="encounter", reason="missing_patient",
                        deid=deid, salt=salt,
                    )
                )
                continue
            period = resource.get("period") if isinstance(resource.get("period"), dict) else {}
            admit = parse_timestamp(period.get("start"))
            if not admit:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="encounter", reason="missing_start",
                        deid=deid, salt=salt,
                    )
                )
                continue
            discharge = parse_timestamp(period.get("end"))
            status_raw = clean_text(resource.get("status")).lower()
            status_map = {
                "finished": "discharged",
                "discharged": "discharged",
                "in-progress": "admitted",
                "arrived": "admitted",
                "triaged": "admitted",
                "onleave": "admitted",
                "planned": "admitted",
                "cancelled": "cancelled",
                "entered-in-error": "cancelled",
            }
            status = status_map.get(status_raw)
            if status is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="encounter", reason="unsupported_status",
                        deid=deid, salt=salt,
                    )
                )
                continue
            department = None
            locations = resource.get("location") or []
            if locations and isinstance(locations[0], dict):
                location = locations[0].get("location")
                if isinstance(location, dict):
                    department = clean_text(location.get("display")) or None
            if department is None:
                service_type = resource.get("serviceType")
                if isinstance(service_type, dict):
                    department = clean_text(service_type.get("text")) or None
            identifier = None
            for item in resource.get("identifier") or []:
                if isinstance(item, dict) and clean_text(item.get("value")):
                    identifier = item
                    break
            if identifier is not None:
                enc_source_id = clean_text(identifier.get("value"))
                enc_authority = clean_text(identifier.get("system")) or (
                    default_authority or DEFAULT_AUTHORITY
                )
            else:
                enc_source_id = resource_id
                enc_authority = "FHIR_RESOURCE"
            enc_id = encounter_id(salt, enc_authority, enc_source_id)
            event = _event_common(
                kind="encounter", source="fhir", source_file=source_file,
                source_record=source_record, last_updated=last_updated,
                deid=deid, salt=salt,
            )
            event.update(
                {
                    "encounter_id": enc_id,
                    "patient_fhir_key": fhir_key(subject[1]),
                    "fhir_key": fhir_key(resource_id),
                    "admit_time": admit,
                    "discharge_time": discharge or None,
                    "department": department,
                    "status": status,
                }
            )
            if not deid:
                event["source_encounter_id"] = enc_source_id
            events.append(event)

        else:  # Observation
            encounter_ref = _fhir_reference(
                (resource.get("encounter") or {}).get("reference")
                if isinstance(resource.get("encounter"), dict)
                else None
            )
            if not encounter_ref or encounter_ref[0] != "Encounter":
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="observation", reason="missing_encounter",
                        deid=deid, salt=salt,
                    )
                )
                continue
            code_block = resource.get("code") if isinstance(resource.get("code"), dict) else {}
            code = ""
            display = clean_text(code_block.get("text")) or None
            for coding in code_block.get("coding") or []:
                if isinstance(coding, dict) and clean_text(coding.get("code")):
                    code = clean_text(coding.get("code"))
                    if display is None:
                        display = clean_text(coding.get("display")) or None
                    break
            if not code:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="observation", reason="missing_code",
                        deid=deid, salt=salt,
                    )
                )
                continue
            quantity = resource.get("valueQuantity")
            if isinstance(quantity, dict) and quantity.get("value") is not None:
                value = quantity.get("value")
                unit = clean_text(quantity.get("unit")) or clean_text(quantity.get("code")) or None
            elif "valueString" in resource:
                value = clean_text(resource.get("valueString"))
                unit = None
            else:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="observation", reason="missing_value",
                        deid=deid, salt=salt,
                    )
                )
                continue
            effective_raw = resource.get("effectiveDateTime")
            if not effective_raw and isinstance(resource.get("effectivePeriod"), dict):
                effective_raw = resource["effectivePeriod"].get("start")
            effective = parse_timestamp(effective_raw)
            if not effective:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="observation", reason="missing_effective_time",
                        deid=deid, salt=salt,
                    )
                )
                continue
            status_raw = clean_text(resource.get("status")).lower()
            if status_raw in {"final", "preliminary"}:
                status = "final"
            elif status_raw in {"amended", "corrected"}:
                status = "corrected"
            elif status_raw in {"cancelled", "entered-in-error"}:
                status = "retracted"
            else:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=source_record,
                        record_type="observation", reason="unsupported_status",
                        deid=deid, salt=salt,
                    )
                )
                continue
            event = _event_common(
                kind="observation", source="fhir", source_file=source_file,
                source_record=source_record, last_updated=last_updated,
                deid=deid, salt=salt,
            )
            event.update(
                {
                    "encounter_fhir_key": fhir_key(encounter_ref[1]),
                    "code": code,
                    "display": display,
                    "value": value if status != "retracted" else None,
                    "unit": unit,
                    "effective_time": effective,
                    "status": status,
                }
            )
            events.append(event)

    return {"events": events, "quarantine": quarantine}


CSV_PATIENTS = {
    "mrn", "assigning_authority", "family_name", "given_name", "birth_date",
    "sex", "updated_at",
}
CSV_ENCOUNTERS = {
    "encounter_id", "mrn", "assigning_authority", "admit_time", "status",
    "updated_at",
}
CSV_OBSERVATIONS = {
    "observation_id", "encounter_id", "assigning_authority", "code", "value",
    "effective_time", "status", "updated_at",
}


def _csv_sex(value: str) -> str | None:
    return _sex(value)


def _csv_status(value: str, kind: str) -> str | None:
    token = (value or "").strip().lower()
    if kind == "encounter":
        return {
            "admitted": "admitted",
            "discharged": "discharged",
            "cancelled": "cancelled",
        }.get(token)
    return {
        "final": "final",
        "corrected": "corrected",
        "cancelled": "retracted",
    }.get(token)


def parse_csv(
    path: Path,
    source_file: str,
    *,
    salt: str,
    default_authority: str,
    deid: bool,
) -> dict:
    events: list[dict] = []
    quarantine: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="<file>", record_type="csv",
                reason="file_read_error", deid=deid, salt=salt, detail=str(exc),
            )
        )
        return {"events": events, "quarantine": quarantine}

    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="<file>", record_type="csv",
                reason="malformed_csv", deid=deid, salt=salt, detail=str(exc),
            )
        )
        return {"events": events, "quarantine": quarantine}

    header: list[str] | None = None
    data_rows: list[tuple[int, list[str]]] = []
    for row in rows:
        if not any(cell.strip() for cell in row):
            continue
        if header is None:
            header = [cell.strip() for cell in row]
        else:
            data_rows.append((len(data_rows) + 1, row))
    if header is None:
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="header", record_type="csv",
                reason="unknown_csv_schema", deid=deid, salt=salt,
            )
        )
        return {"events": events, "quarantine": quarantine}

    header_set = set(header)
    if CSV_PATIENTS.issubset(header_set):
        kind = "patient"
    elif CSV_ENCOUNTERS.issubset(header_set):
        kind = "encounter"
    elif CSV_OBSERVATIONS.issubset(header_set):
        kind = "observation"
    else:
        quarantine.append(
            _quarantine(
                source_file=source_file, source_record="header", record_type="csv",
                reason="unknown_csv_schema", deid=deid, salt=salt,
            )
        )
        return {"events": events, "quarantine": quarantine}

    for row_number, row in data_rows:
        record_id = f"row:{row_number}"
        if len(row) < len(header):
            quarantine.append(
                _quarantine(
                    source_file=source_file, source_record=record_id,
                    record_type=kind, reason="malformed_row", deid=deid, salt=salt,
                )
            )
            continue
        values = {
            header[i]: row[i].strip() for i in range(len(header))
        }
        updated = parse_timestamp(values.get("updated_at"))
        if not updated:
            quarantine.append(
                _quarantine(
                    source_file=source_file, source_record=record_id,
                    record_type=kind, reason="invalid_timestamp",
                    deid=deid, salt=salt,
                )
            )
            continue

        if kind == "patient":
            mrn = values.get("mrn", "")
            if not mrn:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="patient", reason="missing_mrn",
                        deid=deid, salt=salt,
                    )
                )
                continue
            authority = values.get("assigning_authority") or (
                default_authority or DEFAULT_AUTHORITY
            )
            birth_raw = values.get("birth_date", "")
            birth_date = parse_date(birth_raw) if birth_raw else None
            if birth_raw and not birth_date:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="patient", reason="invalid_date",
                        deid=deid, salt=salt,
                    )
                )
                continue
            sex = _csv_sex(values.get("sex", ""))
            if sex is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="patient", reason="invalid_sex",
                        deid=deid, salt=salt,
                    )
                )
                continue
            pat_id = patient_id(salt, authority, mrn)
            event = _event_common(
                kind="patient", source="csv", source_file=source_file,
                source_record=record_id, last_updated=updated, deid=deid, salt=salt,
            )
            event.update(
                {
                    "patient_id": pat_id,
                    "sex": sex,
                    "birth_date": birth_year(birth_date) if deid else birth_date,
                }
            )
            if not deid:
                event.update(
                    {
                        "mrn": mrn,
                        "assigning_authority": authority,
                        "family_name": values.get("family_name") or None,
                        "given_name": values.get("given_name") or None,
                        "address": values.get("address") or None,
                        "phone": values.get("phone") or None,
                        "email": values.get("email") or None,
                    }
                )
            events.append(event)

        elif kind == "encounter":
            source_enc_id = values.get("encounter_id", "")
            mrn = values.get("mrn", "")
            if not source_enc_id:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="encounter", reason="missing_encounter_id",
                        deid=deid, salt=salt,
                    )
                )
                continue
            if not mrn:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="encounter", reason="missing_mrn",
                        deid=deid, salt=salt,
                    )
                )
                continue
            authority = values.get("assigning_authority") or (
                default_authority or DEFAULT_AUTHORITY
            )
            admit = parse_timestamp(values.get("admit_time"))
            if not admit:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="encounter", reason="invalid_timestamp",
                        deid=deid, salt=salt,
                    )
                )
                continue
            discharge_raw = values.get("discharge_time", "")
            discharge = parse_timestamp(discharge_raw) if discharge_raw else None
            if discharge_raw and not discharge:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="encounter", reason="invalid_timestamp",
                        deid=deid, salt=salt,
                    )
                )
                continue
            status = _csv_status(values.get("status", ""), "encounter")
            if status is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="encounter", reason="unsupported_status",
                        deid=deid, salt=salt,
                    )
                )
                continue
            pat_id = patient_id(salt, authority, mrn)
            enc_id = encounter_id(salt, authority, source_enc_id)
            event = _event_common(
                kind="encounter", source="csv", source_file=source_file,
                source_record=record_id, last_updated=updated, deid=deid, salt=salt,
            )
            event.update(
                {
                    "encounter_id": enc_id,
                    "patient_id": pat_id,
                    "admit_time": admit,
                    "discharge_time": discharge or None,
                    "department": values.get("department") or None,
                    "status": status,
                }
            )
            if not deid:
                event["source_encounter_id"] = source_enc_id
            events.append(event)

        else:
            source_enc_id = values.get("encounter_id", "")
            code = values.get("code", "")
            if not source_enc_id:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="observation", reason="missing_encounter_id",
                        deid=deid, salt=salt,
                    )
                )
                continue
            if not code:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="observation", reason="missing_code",
                        deid=deid, salt=salt,
                    )
                )
                continue
            status = _csv_status(values.get("status", ""), "observation")
            if status is None:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="observation", reason="unsupported_status",
                        deid=deid, salt=salt,
                    )
                )
                continue
            value = values.get("value", "")
            if status != "retracted" and not value:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="observation", reason="missing_value",
                        deid=deid, salt=salt,
                    )
                )
                continue
            effective = parse_timestamp(values.get("effective_time"))
            if not effective:
                quarantine.append(
                    _quarantine(
                        source_file=source_file, source_record=record_id,
                        record_type="observation", reason="invalid_timestamp",
                        deid=deid, salt=salt,
                    )
                )
                continue
            authority = values.get("assigning_authority") or (
                default_authority or DEFAULT_AUTHORITY
            )
            event = _event_common(
                kind="observation", source="csv", source_file=source_file,
                source_record=record_id, last_updated=updated, deid=deid, salt=salt,
            )
            event.update(
                {
                    "encounter_id": encounter_id(salt, authority, source_enc_id),
                    "code": code,
                    "display": values.get("display") or None,
                    "value": clean_number(value) if status != "retracted" else None,
                    "unit": values.get("unit") or None,
                    "effective_time": effective,
                    "status": status,
                }
            )
            events.append(event)

    return {"events": events, "quarantine": quarantine}
