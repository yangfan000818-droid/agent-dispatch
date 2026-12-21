from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Optional

from . import reporting, rounds, state as store, workspace, worktree


DECISIONS = ("accepted", "changes_requested", "blocked")


def _validate_decision(decision: Any) -> str:
    if decision not in DECISIONS:
        raise SystemExit(f"Invalid --decision {decision!r}; expected one of {'|'.join(DECISIONS)}.")
    return decision


def _validate_evidence(evidence: Any) -> list[str]:
    if not isinstance(evidence, (list, tuple)) or not evidence:
        raise SystemExit("Finalization requires at least one non-empty --evidence entry.")
    items: list[str] = []
    for item in evidence:
        if not isinstance(item, str) or not item.strip():
            raise SystemExit("Finalization --evidence entries must be non-empty strings.")
        redacted = store.redact_secrets(item)
        if not redacted.strip():
            raise SystemExit("Finalization --evidence entries must be non-empty strings.")
        items.append(redacted)
    return items


def _unverified_items(review: dict) -> Optional[list[dict]]:
    checks = review.get("dod_checks")
    if not isinstance(checks, list):
        return None
    return [
        {
            "index": index,
            "criterion": store.redact_secrets(str(check.get("criterion", ""))),
            "status": "UNVERIFIED",
            "evidence": store.redact_secrets(str(check.get("evidence", ""))),
        }
        for index, check in enumerate(checks, 1)
        if isinstance(check, dict) and check.get("status") == "UNVERIFIED"
    ]


def _review_state(task: dict, task_dir: Path) -> dict:
    records = task.get("rounds") if isinstance(task.get("rounds"), list) else []
    record = rounds.current_checks(records)[1]
    if not record:
        return {"record": None, "review": None, "unverified": [], "available": True, "error": ""}
    number = record.get("round")
    if record.get("status") != "completed" or record.get("schema_valid") is not True:
        return {
            "record": record, "review": None, "unverified": None, "available": False,
            "error": f"review R{number} is not completed and schema-valid",
        }
    warnings: list[str] = []
    review = reporting._read_review(record, task_dir, warnings)
    if review is None:
        detail = "; ".join(warnings) or "review artifact unavailable or corrupt"
        return {
            "record": record, "review": None, "unverified": None, "available": False,
            "error": f"review R{number}: {detail}",
        }
    return {
        "record": record, "review": review, "unverified": _unverified_items(review),
        "available": True, "error": "",
    }


def _validate_resolve(raw: Any, state: dict) -> list[int]:
    if not isinstance(raw, (list, tuple)):
        raise SystemExit("Invalid --resolve values; expected a list of 1-based dod_checks indices.")
    if not raw:
        return []
    record = state["record"]
    if record is None:
        raise SystemExit("Cannot --resolve without a current independent review round.")
    if not state["available"]:
        raise SystemExit(f"Cannot --resolve on {state['error']}.")
    checks = state["review"].get("dod_checks")
    if not isinstance(checks, list):
        raise SystemExit(f"Cannot --resolve on review R{record.get('round')}: invalid dod_checks.")
    resolved: list[int] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            raise SystemExit(f"Invalid --resolve index {value!r}; expected a 1-based integer.")
        if value < 1 or value > len(checks):
            raise SystemExit(
                f"--resolve index {value} is out of range 1..{len(checks)} for review R{record.get('round')}."
            )
        check = checks[value - 1]
        if not isinstance(check, dict) or check.get("status") != "UNVERIFIED":
            status = check.get("status") if isinstance(check, dict) else None
            raise SystemExit(
                f"--resolve index {value} is not an UNVERIFIED dod_checks item for review "
                f"R{record.get('round')} (status={status!r})."
            )
        resolved.append(value)
    return sorted(set(resolved))


def _normalize_evidence(raw: Any) -> list[str]:
    return [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []


def _normalize_resolved(raw: Any) -> list[int]:
    if not isinstance(raw, list):
        return []
    return sorted({item for item in raw if isinstance(item, int) and not isinstance(item, bool)})


def _normalize_unverified(raw: Any) -> Optional[list[dict]]:
    if raw is None or not isinstance(raw, list):
        return None
    items = []
    for item in raw:
        if (isinstance(item, dict) and isinstance(item.get("index"), int)
                and not isinstance(item.get("index"), bool) and item["index"] >= 1):
            items.append({
                "index": item["index"],
                "criterion": item.get("criterion", ""),
                "status": "UNVERIFIED",
                "evidence": item.get("evidence", ""),
            })
    return items


def _filter_unresolved(items: Optional[list[dict]], resolved: set[int]) -> Optional[list[dict]]:
    if items is None:
        return None
    return [dict(item) for item in items if item["index"] not in resolved]


def _effective_resolved(saved: list[int], source: Optional[list[dict]]) -> list[int]:
    if source is None:
        return []
    known = {item["index"] for item in source}
    return [item for item in saved if item in known]


def summary(
    task: dict,
    task_dir: Path,
    *,
    current: Optional[dict] = None,
    refresh: bool = False,
) -> dict:
    """Describe the latest final decision, supplemental evidence, unresolved items and history.

    Reads only saved metadata unless ``refresh`` is set; refreshing re-reads the review artifact.
    """
    raw_records = task.get("finalizations")
    records = [item for item in raw_records if isinstance(item, dict)] if isinstance(raw_records, list) else []
    latest = records[-1] if records else None
    rounds_list = task.get("rounds") if isinstance(task.get("rounds"), list) else []
    total_rounds = len(rounds_list)
    round_matches = latest is not None and latest.get("round") == total_rounds

    freshness: Optional[str]
    if latest is None:
        freshness = None
    elif not round_matches:
        freshness = "stale"
    elif not refresh:
        freshness = "not_checked"
    elif current is None:
        freshness = "unknown"
    else:
        live_digest = worktree.observation_digest(current)
        saved_digest = latest.get("observation_sha256")
        if not isinstance(live_digest, str) or not isinstance(saved_digest, str) or not saved_digest:
            freshness = "unknown"
        elif live_digest == saved_digest:
            freshness = "fresh"
        else:
            freshness = "stale"

    saved_resolved = _normalize_resolved(latest.get("resolved")) if latest else []
    evidence = _normalize_evidence(latest.get("evidence")) if latest else []
    stored_unverified = _normalize_unverified(latest.get("unverified")) if latest else []
    source = stored_unverified
    if refresh:
        live = _review_state(task, task_dir)
        # Legacy review files have no digest. A replacement check can reuse an index.
        if freshness == "fresh" and (not live["available"] or live["unverified"] != stored_unverified):
            freshness = "unknown"
        if live["available"]:
            source = live["unverified"]
    usable = freshness in ("fresh", "not_checked")
    resolved = _effective_resolved(saved_resolved, source) if usable else []
    unresolved = _filter_unresolved(source, set(resolved))

    history = []
    for index, record in enumerate(records):
        entry = dict(record)
        if record.get("round") != total_rounds:
            entry["freshness"] = "stale"
        elif index != len(records) - 1:
            entry["freshness"] = "superseded"
        else:
            entry["freshness"] = freshness
        history.append(entry)

    return {
        "round": latest.get("round") if latest else None,
        "decision": latest.get("decision") if latest else None,
        "evidence": evidence,
        "resolved": resolved,
        "created_at": latest.get("created_at") if latest else None,
        "observation_sha256": latest.get("observation_sha256") if latest else None,
        "freshness": freshness,
        "unresolved": unresolved,
        "unresolved_indices": (
            [item["index"] for item in unresolved] if isinstance(unresolved, list) else None
        ),
        "history": history,
        "latest": dict(latest) if latest else None,
    }


def unverified_cleared(summary_info: Optional[dict]) -> bool:
    """Whether the current valid finalization resolved every recorded UNVERIFIED item."""
    if not summary_info or summary_info.get("freshness") in (None, "stale", "unknown"):
        return False
    latest = summary_info.get("latest") or {}
    stored = latest.get("unverified")
    return isinstance(stored, list) and bool(stored) and summary_info.get("unresolved") == []


def cmd_finalize(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    decision = _validate_decision(getattr(args, "decision", None))
    evidence = _validate_evidence(getattr(args, "evidence", None))
    raw_resolve = getattr(args, "resolve", None)
    if raw_resolve is None:
        raw_resolve = []
    session_id = store.main_session_id(getattr(args, "session", None))

    with store.task_lock(args.task_id):
        task = store.load_state(args.task_id)
        owner = task.get("main_session_id")
        if owner and owner != session_id:
            raise SystemExit("Task does not belong to this main session.")
        if any(isinstance(record, dict) and record.get("status") == "running"
               for record in task["rounds"]):
            raise SystemExit("Task has an unfinished running round; inspect it before finalizing.")
        existing = task.get("finalizations")
        if existing is None:
            existing = []
        if not isinstance(existing, list):
            raise SystemExit("Invalid task finalizations metadata.")
        task_dir = store.task_dir_for(task["task_id"])
        review_state = _review_state(task, task_dir)
        resolved = _validate_resolve(raw_resolve, review_state)
        unverified = review_state["unverified"] if review_state["available"] else None
        cwd = store.ensure_cwd_exists(task)
        with store._workspace_write_guards(task, cwd):
            current = workspace.observe_workspace(cwd)
            digest = worktree.observation_digest(current)
            if digest is None:
                raise SystemExit("Cannot finalize: live workspace observation is incomplete (no fingerprint).")
            round_number = len(task["rounds"])
            inherited_evidence: list[str] = []
            inherited_resolved: list[int] = []
            if existing and isinstance(existing[-1], dict):
                previous = existing[-1]
                if (previous.get("round") == round_number
                        and previous.get("observation_sha256") == digest
                        and previous.get("unverified") == unverified):
                    inherited_evidence = [
                        store.redact_secrets(item) for item in _normalize_evidence(previous.get("evidence"))
                    ]
                    inherited_resolved = _effective_resolved(
                        _normalize_resolved(previous.get("resolved")), unverified,
                    )
            record = {
                "round": round_number,
                "decision": decision,
                "evidence": inherited_evidence + list(evidence),
                "resolved": sorted(set(inherited_resolved) | set(resolved)),
                "unverified": unverified,
                "created_at": store.utc_now(),
                "observation_sha256": digest,
            }
            task["finalizations"] = existing + [record]
            store.save_state(task)
    reporting.emit({"task_id": task["task_id"], **record})
