"""Shared helpers for the synthetic EMR pipeline slice.

Only the Python standard library is used so the pipeline can run in an
offline container with no package installation step.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import date, datetime, timedelta, timezone

SOURCE_PRIORITY = {"csv": 1, "hl7": 2, "fhir": 3}
DEFAULT_SALT = "emr-pipeline-local-v1"
DEFAULT_AUTHORITY = "UNKNOWN"

_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_COMPACT_DATE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_SLASH_DATE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
_HL7_TS = re.compile(
    r"^(\d{4})(\d{2})(\d{2})(?:(\d{2})(\d{2})?(\d{2})?)?(?:\.(\d{1,6}))?"
    r"(?:([+-])(\d{2})(\d{2}))?$"
)
_ISO_TS = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?"
    r"(?:\.(\d{1,6}))?)?(?:([+-])(\d{2}):?(\d{2})|Z)?$"
)


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hmac_id(salt: str, material: str, prefix: str) -> str:
    digest = hmac.new(salt.encode("utf-8"), material.encode("utf-8"), hashlib.sha256)
    return f"{prefix}_{digest.hexdigest()[:16]}"


def patient_id(salt: str, authority: str, mrn: str) -> str:
    return hmac_id(salt, f"{authority}|{mrn}", "pat")


def encounter_id(salt: str, authority: str, source_id: str) -> str:
    return hmac_id(salt, f"{authority}|{source_id}", "enc")


def observation_id(salt: str, enc_id: str, code: str, effective_time: str) -> str:
    return hmac_id(salt, f"{enc_id}|{code}|{effective_time}", "obs")


def fhir_key(resource_id: str) -> str:
    return hashlib.sha256(resource_id.encode("utf-8")).hexdigest()[:32]


def _offset(tz_sign: str | None, hours: str | None, minutes: str | None) -> timezone:
    if not tz_sign or hours is None:
        return timezone.utc
    delta_minutes = int(hours) * 60 + int(minutes or "0")
    if tz_sign == "-":
        delta_minutes = -delta_minutes
    return timezone.utc if delta_minutes == 0 else timezone(
        timedelta(minutes=delta_minutes)
    )


def parse_timestamp(value: str | None) -> str | None:
    """Normalise an HL7 or ISO timestamp to UTC second precision.

    Naive values are interpreted as UTC. Returns ``None`` when the input is
    empty or cannot be parsed.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None

    match = _HL7_TS.match(text)
    if match:
        year, month, day, hour, minute, second, fraction, sign, off_h, off_m = (
            match.groups()
        )
        if hour is None:
            hour, minute, second = "00", "00", "00"
        elif minute is None:
            minute, second = "00", "00"
        elif second is None:
            second = "00"
        try:
            dt = datetime(
                int(year), int(month), int(day), int(hour), int(minute), int(second),
                tzinfo=_offset(sign, off_h, off_m),
            )
        except ValueError:
            return None
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    match = _ISO_TS.match(text)
    if match:
        year, month, day, hour, minute, second, fraction, sign, off_h, off_m = (
            match.groups()
        )
        if hour is None:
            hour, minute, second = "00", "00", "00"
        elif minute is None:
            minute, second = "00", "00"
        elif second is None:
            second = "00"
        try:
            dt = datetime(
                int(year), int(month), int(day), int(hour), int(minute), int(second),
                tzinfo=_offset(sign, off_h, off_m),
            )
        except ValueError:
            return None
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return None


def parse_date(value: str | None) -> str | None:
    """Normalise a date to ``YYYY-MM-DD``; return None when invalid."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    for pattern, order in (
        (_ISO_DATE, ("y", "m", "d")),
        (_COMPACT_DATE, ("y", "m", "d")),
        (_SLASH_DATE, ("m", "d", "y")),
    ):
        match = pattern.match(text)
        if match:
            parts = dict(zip(order, match.groups()))
            try:
                return date(
                    int(parts["y"]), int(parts["m"]), int(parts["d"])
                ).isoformat()
            except ValueError:
                return None
    return None


def birth_year(birth: str | None) -> str | None:
    if not birth:
        return None
    return birth[:4]


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso_now(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def recency_key(event: dict, source_file: str) -> tuple:
    """Deterministic 'newest wins' ordering key for a record."""
    return (
        event.get("last_updated") or "",
        SOURCE_PRIORITY.get(event.get("source", "csv"), 0),
        source_file,
        str(event.get("source_record", "")),
    )


def clean_text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def clean_number(value: object) -> object:
    """Return an int/float when the text is numeric, otherwise the string."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    text = clean_text(value)
    if not text:
        return ""
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", text):
        return float(text)
    return text
