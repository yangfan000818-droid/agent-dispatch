"""Append-only business observations, independent of dispatch rounds and acceptance."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import re
import sys
from typing import Optional

from . import state


SOURCES = ("human", "main_session")
RESULTS = ("confirmed", "failed", "inconclusive", "retracted")
MAX_NOTES = 64
NORMAL_LIMIT = 50
MAX_INPUT_BYTES = 32768
SUMMARY_LIMIT = 200
EVIDENCE_LIMIT = 400
MALFORMED = "manual_notes_malformed"


def _timestamp(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-5][0-9])",
        value,
    ):
        raise ValueError("Expected an ISO timestamp with a timezone, e.g. 2026-12-31T02:10:00Z.")
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return observed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise ValueError("Invalid observation timestamp.") from None


def _text(value: str, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > limit:
        raise ValueError(f"{label} must be a nonempty single line of at most {limit} characters.")
    return value


def _ref(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[\w.-]{1,32}=(?:[\w.:/-]{1,96}|\[REDACTED\])", value):
        raise ValueError("Each ref must be a short key=value tag.")
    return value


def _payload(data: dict, latest: int) -> dict:
    """Validate the note fields while preserving the submitted text verbatim."""
    anchor = data.get("anchor_round")
    if type(anchor) is not int or not 0 <= anchor <= latest:
        raise ValueError(f"Round must be between 0 and {latest}.")
    subject = data.get("subject")
    if not isinstance(subject, str) or not re.fullmatch(r"\w[\w./-]{0,63}", subject):
        raise ValueError("Use a short --subject identifier, e.g. h5.telemetry.response.")
    if data.get("source") not in SOURCES or data.get("result") not in RESULTS:
        raise ValueError("Invalid note source or result.")
    target = data.get("supersedes")
    if target is not None and (not isinstance(target, str) or not re.fullmatch(r"n[1-9][0-9]?", target)):
        raise ValueError("Expected a note ID such as n1 for --supersedes.")
    if data["result"] == "retracted" and target is None:
        raise ValueError("A retraction requires --supersedes.")
    evidence = data.get("evidence", [])
    refs = data.get("refs", [])
    if not isinstance(evidence, list) or len(evidence) > 8 or (not evidence and data["result"] != "retracted"):
        raise ValueError("Supply 1–8 evidence items (optional for retractions).")
    if not isinstance(refs, list) or len(refs) > 8:
        raise ValueError("Supply at most 8 refs.")
    return {
        "anchor_round": anchor, "subject": subject, "source": data["source"], "result": data["result"],
        "summary": _text(data.get("summary"), "summary", SUMMARY_LIMIT),
        "evidence": [_text(item, "evidence", EVIDENCE_LIMIT) for item in evidence],
        "refs": [_ref(item) for item in refs], "supersedes": target,
    }


def history(task: dict) -> tuple[list[dict], bool]:
    """Project only validated public fields. A broken note must never hide the task."""
    raw = task.get("manual_notes", [])
    if not isinstance(raw, list):
        return [], True
    malformed = len(raw) > MAX_NOTES
    latest = len(task["rounds"])
    valid: dict[str, dict] = {}
    keys = set()
    for number, item in enumerate(raw[:MAX_NOTES], 1):
        note_id = f"n{number}"
        try:
            if not isinstance(item, dict) or item.get("id") != note_id:
                raise ValueError
            fields = _payload(item, latest)
            if item.keys() != fields.keys() | {"id", "created_at", "observed_at", "idempotency_key_sha256"}:
                raise ValueError
            created = _timestamp(item.get("created_at"))
            observed = _timestamp(item.get("observed_at"))
            digest = item.get("idempotency_key_sha256")
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                                       or digest in keys):
                raise ValueError
            if fields["supersedes"]:
                original = valid.get(fields["supersedes"])
                if (not original or original["currency"] in ("superseded", "retracted")
                        or original["anchor_round"] != fields["anchor_round"] or original["subject"] != fields["subject"]):
                    raise ValueError
                original["currency"] = "superseded"
        except ValueError:
            malformed = True
            continue
        if digest:
            keys.add(digest)
        currency = "current" if fields["anchor_round"] == latest else "prior_round"
        if fields["result"] == "retracted":
            currency = "retracted"
        valid[note_id] = dict(fields, id=note_id, observed_at=observed, created_at=created, currency=currency)
    return list(valid.values()), malformed


def summary(records: list[dict], latest: int) -> Optional[dict]:
    """Summarize the newest annotated round, keeping unrelated checks independent."""
    if not records:
        return None
    anchor = max(note["anchor_round"] for note in records)
    group = [note for note in records if note["anchor_round"] == anchor]
    active = [note for note in group if note["currency"] in ("current", "prior_round")]
    counts = Counter(note["result"] for note in active)
    subjects: dict[str, set[str]] = {}
    for note in active:
        subjects.setdefault(note["subject"], set()).add(note["result"])
    if any(len(results) > 1 for results in subjects.values()):
        status = "conflicting"
    elif len(counts) > 1:
        status = "mixed"
    else:
        status = next(iter(counts), "retracted")
    sources = {note["source"] for note in active} or {group[-1]["source"]}
    return {
        "status": status, "currency": "current" if anchor == latest else "prior_round",
        "anchor_round": anchor, "source": next(iter(sources)) if len(sources) == 1 else "mixed",
        "active_count": len(active), "total_count": len(records), "counts": dict(counts),
        "observed_at": group[-1]["observed_at"], "created_at": group[-1]["created_at"],
    }


def _unique_fields(pairs: list[tuple]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Repeated JSON field.")
    return data


def _input(args: argparse.Namespace) -> dict:
    fields = ("subject", "summary", "evidence", "refs", "idempotency_key")
    data = {key: getattr(args, key) for key in fields if getattr(args, key) is not None}
    if args.from_json:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("Note input exceeds 32 KiB.")
        try:
            extra = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise ValueError("Expected a UTF-8 JSON object on stdin.") from None
        if not isinstance(extra, dict) or extra.keys() - set(fields) or extra.keys() & data.keys():
            raise ValueError("Expected a JSON object without unknown or repeated note fields.")
        data.update(extra)
    return data


def _append(task: dict, args: argparse.Namespace, data: dict) -> tuple[dict, bool]:
    records, malformed = history(task)
    if malformed:
        raise ValueError(MALFORMED)
    latest = len(task["rounds"])
    original = next((note for note in records if note["id"] == args.supersedes), None)
    if args.supersedes is not None and not original:
        raise ValueError("Unknown --supersedes note ID.")
    anchor = args.round
    if original:
        if ((anchor is not None and anchor != original["anchor_round"])
                or data.get("subject", original["subject"]) != original["subject"]):
            raise ValueError("Corrections must keep the original round and subject.")
        anchor = original["anchor_round"]
        data["subject"] = original["subject"]
    fields = _payload(dict(data, anchor_round=latest if anchor is None else anchor,
                           source=args.source, result=args.result, supersedes=args.supersedes), latest)
    observed = _timestamp(args.observed_at) if args.observed_at is not None else None
    digest = None
    if "idempotency_key" in data:
        key = data["idempotency_key"]
        if not isinstance(key, str) or not key.strip() or not key.isprintable() or len(key) > 128:
            raise ValueError("Expected a nonempty idempotency key of at most 128 characters.")
        digest = hashlib.sha256(key.encode()).hexdigest()
        for raw, saved in zip(task.get("manual_notes", []), records):
            if raw.get("idempotency_key_sha256") == digest:
                if (any(saved[k] != v for k, v in fields.items())
                        or (observed is not None and saved["observed_at"] != observed)):
                    raise ValueError("idempotency_conflict")
                return saved, True
    if original and original["currency"] in ("retracted", "superseded"):
        raise ValueError("Only active notes can be corrected or retracted.")
    if len(records) >= MAX_NOTES or (not original and len(records) >= NORMAL_LIMIT):
        raise ValueError("Business note limit reached.")
    created = state.utc_now()
    note = dict(fields, id=f"n{len(records) + 1}", created_at=created, observed_at=observed or created)
    task.setdefault("manual_notes", []).append(dict(note, idempotency_key_sha256=digest))
    state.save_state(task, touch_updated_at=False)
    return note, False


def cmd_note(args: argparse.Namespace) -> None:
    state.check_recursion_guard(args.allow_nested)
    session_id = state.main_session_id(args.session)
    try:
        data = _input(args)
        with state.task_lock(args.task_id):
            task = state.load_state(args.task_id)
            state.require_task_owner(task, session_id)
            if any(record["status"] == "running" for record in task["rounds"]):
                raise SystemExit("Task has an unfinished running round. Wait or reconcile before recording a note.")
            note, replayed = _append(task, args, data)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print(json.dumps({"task_id": args.task_id, "id": note["id"], "anchor_round": note["anchor_round"],
                      "result": note["result"], "replayed": replayed}, ensure_ascii=False, indent=2))
