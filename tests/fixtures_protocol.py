from __future__ import annotations

import json


SESSION_ID = "ses_fixture"
MODEL = "fixture-model"
MESSAGE = "Fixture complete"
UNICODE_MESSAGE = "First line\u2028second line\u2029next paragraph"
ERROR = "Fixture failed"
USAGE = {"input_tokens": 17, "output_tokens": 5}
OPENCODE_USAGE = {"input": 17, "output": 5, "reasoning": 0, "cache": {"read": 2, "write": 0}}


def _ndjson(*events: dict) -> bytes:
    return b"".join((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8") for event in events)


def _samples(start: dict, progress: dict, terminal: dict, failure: dict, *, final_message=None) -> dict[str, bytes]:
    prefix = _ndjson(start, progress)
    ending = _ndjson(terminal)
    success = prefix + (_ndjson(final_message) if final_message else b"") + ending
    return {
        "success": success,
        "error": _ndjson(start, failure),
        "missing_terminal": prefix,
        "truncated": prefix + ending[:-2],
        "unicode": success.replace(MESSAGE.encode("utf-8"), UNICODE_MESSAGE.encode("utf-8")),
    }


SAMPLES = {
    "claude": _samples(
        {"type": "system", "subtype": "init", "session_id": SESSION_ID, "model": MODEL},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": MESSAGE}]}},
        {
            "type": "result", "subtype": "success", "is_error": False, "result": MESSAGE,
            "usage": USAGE, "modelUsage": {MODEL: {"inputTokens": 17, "outputTokens": 5}},
        },
        {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": ERROR},
    ),
    "codex": _samples(
        {"type": "thread.started", "thread_id": SESSION_ID, "model": MODEL},
        {"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "Working"}},
        {"type": "turn.completed", "usage": USAGE},
        {"type": "turn.failed", "error": {"message": ERROR}},
        final_message={"type": "item.completed", "item": {"type": "agent_message", "text": MESSAGE}},
    ),
    "agy": _samples(
        {"event": "init", "conversation_id": SESSION_ID, "init": {"model": MODEL}},
        {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": MESSAGE}},
        {"event": "result", "result": {"status": "SUCCESS", "response": MESSAGE, "usage": USAGE}},
        {"event": "result", "result": {"status": "ERROR", "error": ERROR}},
    ),
    "opencode": _samples(
        {"type": "step_start", "sessionID": SESSION_ID, "part": {"messageID": "msg_1"}},
        {"type": "text", "sessionID": SESSION_ID, "part": {"messageID": "msg_1", "text": MESSAGE}},
        {"type": "step_finish", "sessionID": SESSION_ID, "part": {
            "messageID": "msg_1", "reason": "stop", "cost": 0.01, "tokens": OPENCODE_USAGE,
        }},
        {"type": "error", "sessionID": SESSION_ID, "error": {"type": "provider.invalid-request", "message": ERROR}},
    ),
    "pi": _samples(
        {"type": "session", "id": SESSION_ID},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse",
                                            "content": [{"type": "text", "text": "Working"}]}},
        {"type": "agent_settled", "aborted": False},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": ERROR}},
        final_message={"type": "message_end", "message": {
            "role": "assistant", "model": MODEL, "usage": USAGE, "stopReason": "stop",
            "content": [{"type": "thinking", "thinking": "ignored"}, {"type": "text", "text": MESSAGE}],
        }},
    ),
}
