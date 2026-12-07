"""JSON transport for the scripting API: ScriptApi::scriptBatch(request) -> JSON text.

Why: the text replies of dbus-send/qdbus cannot carry a value with a newline (subtitles,
notes, title XML), lose types, and cost one process start per call. scriptBatch takes many
calls in one D-Bus call and answers in one line of JSON.

Request: ``{"calls": [{"method": "scriptX", "args": [...]}, ...], "label": "...",
"stop_on_error": true}``. The text is ASCII only (``ensure_ascii``), so it passes any
command line and console code page. A request longer than ``ARGV_LIMIT`` goes in a file,
sent as ``@<path>``.

Reply: ``{"ok": bool, "results": [{"index", "method", "ok", "value" | "error", "arg"?}],
"rolled_back": bool}`` or ``{"ok": false, "error": "..."}`` for a request that could not be read.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Iterable

# Windows CreateProcess holds 32 767 characters for the whole command line
ARGV_LIMIT = 30000


class BatchCallError(RuntimeError):
    """One call in a batch failed (unknown method, wrong argument, exception in Kdenlive)."""

    def __init__(self, method: str, error: str, arg: int | None = None):
        where = f" (argument {arg})" if arg is not None else ""
        super().__init__(f"{method}{where}: {error}")
        self.method, self.error, self.arg = method, error, arg


def ref(index: int, *, key: str | None = None, item: int | None = None) -> dict:
    """Argument that takes the result of call ``index`` of the same batch (``key`` of a map,
    ``item`` of a list, -1 = last). A call referring to a failed call fails with the reason."""
    r: dict[str, Any] = {"$ref": int(index)}
    if key is not None:
        r["key"] = key
    if item is not None:
        r["index"] = int(item)
    return r


def _call_entry(call: Any) -> dict:
    """(method, args), (method, args, expect) or {"method", "args", "expect"} -> request entry."""
    if isinstance(call, dict):
        entry = {"method": call["method"], "args": [_plain(a) for a in call.get("args", [])]}
        if call.get("expect") is not None:
            entry["expect"] = call["expect"]
        return entry
    method, args, *rest = call
    entry = {"method": method, "args": [_plain(a) for a in args]}
    if rest and rest[0] is not None:
        entry["expect"] = rest[0]
    return entry


def encode_request(calls: Iterable[Any], label: str | None = None, stop_on_error: bool = True) -> str:
    """One-line ASCII JSON for scriptBatch. A call is (method, args), (method, args, expect) or a dict
    {"method", "args", "expect"}. expect: {"equals": v} (an object matches as a subset, "25" == 25),
    {"not": [v, ...]}, optionally with "key" or "index" to check a part of the result."""
    body: dict[str, Any] = {"calls": [_call_entry(c) for c in calls]}
    if label:
        body["label"] = label
    if not stop_on_error:
        body["stop_on_error"] = False
    return json.dumps(body, ensure_ascii=True, separators=(",", ":"))


def _plain(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def argument_for(text: str) -> tuple[str, str | None]:
    """The command-line argument for a request, and the temp file to delete afterwards (or None)."""
    if len(text) <= ARGV_LIMIT:
        return text, None
    fd, path = tempfile.mkstemp(prefix="kdenlive_batch_", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return "@" + path.replace("\\", "/"), path


def reply_text(stdout: str) -> str:
    """The JSON line out of qdbus output (the line itself) or dbus-send --print-reply output
    (``string "<json>"``; the reply is one ASCII line, so no unescaping is needed)."""
    text = stdout.strip()
    at = text.find('string "')
    if at >= 0 and text.startswith("method return"):
        body = text[at + len('string "'):].rstrip()
        return body[:-1] if body.endswith('"') else body
    return text


def decode_reply(text: str) -> dict:
    """Parse the reply; a reply that is not JSON raises ValueError with the text."""
    try:
        reply = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"scriptBatch reply is not JSON: {text[:200]!r}") from exc
    if not isinstance(reply, dict):
        raise ValueError(f"scriptBatch reply is not an object: {text[:200]!r}")
    return reply


class BatchResult(list):
    """The results of a batch, one dict per call that ran: {"index", "method", "ok", "value" | "error",
    "arg"?}. ``ok``: every call succeeded; ``rolled_back``: a failed labelled batch was undone;
    ``error``: the reason when the request itself could not be read."""

    def __init__(self, reply: dict):
        super().__init__(reply.get("results") or [])
        self.ok = bool(reply.get("ok"))
        self.rolled_back = bool(reply.get("rolled_back"))
        self.error = reply.get("error")

    def values(self) -> list:
        """The values of all calls; BatchCallError at the first failed one."""
        out = []
        for r in self:
            if not r.get("ok"):
                raise BatchCallError(str(r.get("method")), str(r.get("error", "failed")), r.get("arg"))
            out.append(r.get("value"))
        return out


def single_value(reply: dict, method: str) -> Any:
    """Value of the only call in a reply, or BatchCallError."""
    results = reply.get("results") or []
    if not results:
        raise BatchCallError(method, str(reply.get("error", "no result")))
    r = results[0]
    if not r.get("ok"):
        raise BatchCallError(method, str(r.get("error", "failed")), r.get("arg"))
    return r.get("value")


def legacy_shape(value: Any, top: bool = True) -> Any:
    """The shape the dbus-send text parser gave, so existing callers keep working.

    A bare boolean stays a bool; any other scalar becomes a string ("5", "true" inside
    containers); lists and dicts keep their structure with converted members; void is "".
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return value if top else ("true" if value else "false")
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    if isinstance(value, list):
        return [legacy_shape(v, False) for v in value]
    if isinstance(value, dict):
        return {str(k): legacy_shape(v, False) for k, v in value.items()}
    return value
