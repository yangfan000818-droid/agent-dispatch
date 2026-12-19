from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

VALID_REVIEW_VERDICTS = ("PASS", "REQUEST_CHANGES", "BLOCKED")
VALID_DOD_STATUSES = ("PASS", "FAIL", "UNVERIFIED")
VALID_FINDING_SEVERITIES = ("critical", "high", "medium", "low")


MAX_NDJSON_FRAME_BYTES = 2 * 1024 * 1024


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def iter_ndjson(path: Path) -> Iterator[Dict[str, Any]]:
    """Read strict UTF-8 JSON objects, splitting only on the LF byte."""
    with path.open("rb") as stream:
        frame_number = 0
        while True:
            frame = stream.readline(MAX_NDJSON_FRAME_BYTES + 1)
            if not frame:
                return
            frame_number += 1
            if len(frame.removesuffix(b"\n")) > MAX_NDJSON_FRAME_BYTES:
                raise ValueError(f"NDJSON frame {frame_number} exceeds {MAX_NDJSON_FRAME_BYTES} bytes")
            if not frame.strip(b" \t\r\n"):
                continue
            try:
                event = json.loads(frame.decode("utf-8"), parse_constant=_invalid_constant)
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"invalid NDJSON frame {frame_number}") from exc
            if not isinstance(event, dict):
                raise ValueError(f"NDJSON frame {frame_number} is not an object")
            yield event


def parse_json_robust(
    raw: str,
    required_keys: Optional[Tuple[str, ...]] = None,
    strict_required: bool = False,
) -> Optional[Any]:
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if strict_required and required_keys and not (
            isinstance(parsed, dict) and set(required_keys).issubset(parsed)
        ):
            return None
        return parsed
    except (ValueError, RecursionError):
        pass

    fenced_candidates: List[Any] = []
    for fence_pat in (
        r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```",
        r"```(?:json)?\s*\n(.*?)```",
    ):
        for match in re.finditer(fence_pat, text, flags=re.DOTALL | re.IGNORECASE):
            block = match.group(1).strip()
            if not block:
                continue
            try:
                fenced_candidates.append(json.loads(block))
            except (ValueError, RecursionError):
                pass
        if fenced_candidates:
            break

    inline_candidates: List[Any] = []
    scan_text = (text[:65_536] + "\n" + text[-262_144:]) if len(text) > 512_000 else text
    decoder = json.JSONDecoder()
    open_chars = "{" if required_keys else "{["
    max_decode_attempts = 2000

    def _scan_inline(segment: str) -> int:
        idx = 0
        n = len(segment)
        failed_decodes = 0
        while idx < n and failed_decodes < max_decode_attempts:
            ch = segment[idx]
            if ch in open_chars:
                try:
                    obj, end = decoder.raw_decode(segment, idx)
                    inline_candidates.append(obj)
                    idx = end
                    continue
                except (ValueError, RecursionError):
                    failed_decodes += 1
            idx += 1
        return idx

    stopped_at = _scan_inline(scan_text)
    if stopped_at < len(scan_text):
        tail_start = max(stopped_at, len(scan_text) - 65_536)
        _scan_inline(scan_text[tail_start:])

    fenced_dicts = [obj for obj in fenced_candidates if isinstance(obj, dict)]
    inline_dicts = [obj for obj in inline_candidates if isinstance(obj, dict)]

    if required_keys:
        req_set = set(required_keys)
        for pool in (fenced_dicts, inline_dicts):
            for obj in reversed(pool):
                if req_set.issubset(obj.keys()):
                    return obj

        if strict_required:
            return None

        best_obj: Optional[Dict[str, Any]] = None
        best_score = 0
        # Evaluate inline first then fenced so fenced wins ties via >=.
        for obj in inline_dicts + fenced_dicts:
            score = len(req_set & set(obj.keys()))
            if score >= best_score and score > 0:
                best_score = score
                best_obj = obj
        if best_obj is not None:
            return best_obj

    if fenced_dicts:
        return fenced_dicts[-1]
    if inline_dicts:
        return inline_dicts[-1]
    if fenced_candidates:
        return fenced_candidates[-1]
    if inline_candidates:
        return inline_candidates[-1]
    return None


def normalize_review_payload(obj: Any) -> Any:
    if not isinstance(obj, dict):
        return obj
    findings = obj.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if not isinstance(item, dict) or "line" not in item:
                continue
            line_val = item["line"]
            if line_val is None:
                item["line"] = ""
            elif isinstance(line_val, int) and not isinstance(line_val, bool):
                item["line"] = str(line_val)
    return obj


def check_review_consistency(obj: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(obj, dict):
        return []
    warnings: List[str] = []
    verdict = obj.get("verdict")
    findings = obj.get("findings") if isinstance(obj.get("findings"), list) else []
    dod_checks = obj.get("dod_checks") if isinstance(obj.get("dod_checks"), list) else []

    if isinstance(obj.get("summary"), str) and not obj["summary"].strip():
        warnings.append("review_evidence_missing: empty summary")
    if not dod_checks:
        warnings.append("review_evidence_missing: empty dod_checks")
    empty_evidence = sum(
        1 for check in dod_checks
        if isinstance(check, dict) and isinstance(check.get("evidence"), str) and not check["evidence"].strip()
    )
    if empty_evidence:
        warnings.append(f"review_evidence_missing: {empty_evidence} dod_checks item(s) with empty evidence")

    if verdict == "PASS":
        bad_findings = [
            f for f in findings
            if isinstance(f, dict) and f.get("severity") in ("critical", "high")
        ]
        if bad_findings:
            warnings.append(
                f"verdict_inconsistency: verdict=PASS despite {len(bad_findings)} critical/high finding(s)"
            )
        failed_dods = [
            d for d in dod_checks
            if isinstance(d, dict) and d.get("status") == "FAIL"
        ]
        if failed_dods:
            warnings.append(
                f"verdict_inconsistency: verdict=PASS despite {len(failed_dods)} FAIL dod_checks item(s)"
            )
        unverified_dods = [
            d for d in dod_checks
            if isinstance(d, dict) and d.get("status") == "UNVERIFIED"
        ]
        if unverified_dods:
            warnings.append(
                f"verdict_advisory: verdict=PASS with {len(unverified_dods)} UNVERIFIED dod_checks item(s)"
            )
        medium_findings = [
            f for f in findings
            if isinstance(f, dict) and f.get("severity") == "medium"
        ]
        if medium_findings:
            warnings.append(
                f"verdict_advisory: verdict=PASS with {len(medium_findings)} medium finding(s)"
            )
    elif verdict == "REQUEST_CHANGES":
        failed_dods = [
            d for d in dod_checks
            if isinstance(d, dict) and d.get("status") == "FAIL"
        ]
        if not findings and not failed_dods:
            warnings.append(
                "verdict_inconsistency: verdict=REQUEST_CHANGES despite 0 findings and 0 FAIL dod_checks item(s)"
            )
        elif not failed_dods and findings:
            dict_findings = [f for f in findings if isinstance(f, dict)]
            if dict_findings and len(dict_findings) == len(findings) and all(
                f.get("severity") == "low" for f in dict_findings
            ):
                warnings.append(
                    f"verdict_advisory: verdict=REQUEST_CHANGES with only {len(dict_findings)} low-severity finding(s) and 0 FAIL dod_checks"
                )
    return warnings


def _unknown_keys(obj: Dict[str, Any], allowed: Tuple[str, ...], path: str = "") -> List[str]:
    prefix = f"{path}." if path else ""
    return [f"unknown key: {prefix}{key}" for key in obj if key not in allowed]


def validate_review_payload(obj: Any) -> Tuple[bool, List[str]]:
    if not isinstance(obj, dict):
        return False, ["review payload is not a JSON object"]
    required = ("verdict", "summary", "dod_checks", "findings", "verification")
    errors = _unknown_keys(obj, required)
    for key in required:
        if key not in obj:
            errors.append(f"missing required key: {key}")
    verdict = obj.get("verdict")
    if verdict not in VALID_REVIEW_VERDICTS:
        errors.append(f"invalid verdict: {verdict!r}")
    if "summary" in obj and not isinstance(obj.get("summary"), str):
        errors.append("summary must be a string")
    dod_checks = obj.get("dod_checks")
    if "dod_checks" in obj:
        if not isinstance(dod_checks, list):
            errors.append("dod_checks must be a list")
        else:
            for i, item in enumerate(dod_checks):
                if not isinstance(item, dict):
                    errors.append(f"dod_checks[{i}] must be an object")
                    continue
                errors.extend(_unknown_keys(item, ("criterion", "status", "evidence"), f"dod_checks[{i}]"))
                if not isinstance(item.get("criterion"), str):
                    errors.append(f"dod_checks[{i}].criterion must be a string")
                if item.get("status") not in VALID_DOD_STATUSES:
                    errors.append(f"dod_checks[{i}].status invalid: {item.get('status')!r}")
                if not isinstance(item.get("evidence"), str):
                    errors.append(f"dod_checks[{i}].evidence must be a string")
    findings = obj.get("findings")
    if "findings" in obj:
        if not isinstance(findings, list):
            errors.append("findings must be a list")
        else:
            for i, item in enumerate(findings):
                if not isinstance(item, dict):
                    errors.append(f"findings[{i}] must be an object")
                    continue
                fields = ("file", "line", "issue", "suggestion")
                errors.extend(_unknown_keys(item, ("severity", *fields), f"findings[{i}]"))
                if item.get("severity") not in VALID_FINDING_SEVERITIES:
                    errors.append(f"findings[{i}].severity invalid: {item.get('severity')!r}")
                for fk in fields:
                    if not isinstance(item.get(fk), str):
                        errors.append(f"findings[{i}].{fk} must be a string")
    verification = obj.get("verification")
    if "verification" in obj:
        if not isinstance(verification, dict):
            errors.append("verification must be an object")
        else:
            errors.extend(_unknown_keys(verification, ("commands_run", "notes"), "verification"))
            cmds = verification.get("commands_run")
            if not isinstance(cmds, list) or any(not isinstance(c, str) for c in cmds):
                errors.append("verification.commands_run must be a list of strings")
            if not isinstance(verification.get("notes"), str):
                errors.append("verification.notes must be a string")
    return (len(errors) == 0), errors


