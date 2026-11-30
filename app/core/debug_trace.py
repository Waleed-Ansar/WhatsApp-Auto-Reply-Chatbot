"""Per-request debug traces for the admin-only /debug chat command.

Every /ask request records what happened: each tool the agent called (with its
arguments, result and timing), each RTD Hub API call (status, message, reason),
each project lookup, and any error with its cause. Traces live in memory only:
the last few per chat and a short list of recent failures across all chats.
They are lost on restart and are never shown to clients.
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler

TRACES_PER_CHAT = 5
RECENT_FAILURES = 20
MAX_CHATS = 500
VALUE_CHARS = 300

_SGT = timezone(timedelta(hours=8))


def _short(value: Any, limit: int = VALUE_CHARS) -> str:
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            text = str(value)
    else:
        text = str(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


@dataclass
class Step:
    kind: str          # tool | api | db | llm | error
    name: str
    detail: str = ""
    ok: bool = True
    ms: Optional[int] = None


@dataclass
class RequestTrace:
    chat_id: str
    query: str
    started_at: float = field(default_factory=time.time)
    steps: list[Step] = field(default_factory=list)
    answer: str = ""
    outcome: str = "running"   # ok | fallback | error | running
    error: str = ""
    duration_ms: Optional[int] = None

    def add(self, kind: str, name: str, detail: str = "", ok: bool = True, ms: Optional[int] = None) -> None:
        self.steps.append(Step(kind, name, detail, ok, ms))

    @property
    def has_problem(self) -> bool:
        return self.outcome in ("fallback", "error") or any(not s.ok for s in self.steps)


_current: ContextVar[Optional[RequestTrace]] = ContextVar("current_debug_trace", default=None)
_lock = threading.Lock()
_by_chat: dict[str, deque[RequestTrace]] = {}
_failures: deque[RequestTrace] = deque(maxlen=RECENT_FAILURES)


def start_trace(chat_id: str, query: str):
    """Begin a trace for this request. Returns (trace, token)."""
    trace = RequestTrace(chat_id=chat_id, query=query)
    return trace, _current.set(trace)


def finish_trace(trace: RequestTrace, token) -> None:
    trace.duration_ms = int((time.time() - trace.started_at) * 1000)
    if trace.outcome == "running":
        trace.outcome = "ok"
    _current.reset(token)
    with _lock:
        if trace.chat_id not in _by_chat and len(_by_chat) >= MAX_CHATS:
            _by_chat.pop(next(iter(_by_chat)))
        _by_chat.setdefault(trace.chat_id, deque(maxlen=TRACES_PER_CHAT)).append(trace)
        if trace.has_problem:
            _failures.append(trace)


def record(kind: str, name: str, detail: Any = "", ok: bool = True, ms: Optional[int] = None) -> None:
    """Add a step to the current request's trace. Does nothing outside a request."""
    trace = _current.get()
    if trace is not None:
        trace.add(kind, name, _short(detail), ok, ms)


def record_exception(where: str, exc: BaseException) -> None:
    frames = traceback.extract_tb(exc.__traceback__)[-2:]
    location = " <- ".join(f"{f.filename.rsplit('/', 1)[-1].rsplit(chr(92), 1)[-1]}:{f.lineno}" for f in reversed(frames))
    record("error", where, f"{type(exc).__name__}: {exc} [{location}]", ok=False)


def last_trace(chat_id: str, skip_debug: bool = True) -> Optional[RequestTrace]:
    with _lock:
        traces = list(_by_chat.get(chat_id, ()))
    for trace in reversed(traces):
        if not (skip_debug and trace.query.strip().lower().startswith("/debug")):
            return trace
    return None


def recent_failures(limit: int = 10) -> list[RequestTrace]:
    with _lock:
        return list(_failures)[-limit:][::-1]


class TraceCallbackHandler(AsyncCallbackHandler):
    """Records the agent's tool calls and model errors into the current trace."""

    def __init__(self) -> None:
        self._starts: dict[UUID, tuple[str, str, float]] = {}

    async def on_tool_start(self, serialized, input_str, *, run_id, inputs=None, **kwargs) -> None:
        name = (serialized or {}).get("name") or kwargs.get("name") or "tool"
        self._starts[run_id] = (name, _short(inputs if inputs is not None else input_str, 200), time.time())

    async def on_tool_end(self, output, *, run_id, **kwargs) -> None:
        name, args, started = self._starts.pop(run_id, ("tool", "", time.time()))
        content = getattr(output, "content", output)
        parsed = content
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except ValueError:
                parsed = content
        ok = True
        if isinstance(parsed, dict):
            ok = parsed.get("success") is not False and parsed.get("status") != "error"
        record("tool", name, f"args={args} -> {_short(content)}", ok, int((time.time() - started) * 1000))

    async def on_tool_error(self, error, *, run_id, **kwargs) -> None:
        name, args, started = self._starts.pop(run_id, ("tool", "", time.time()))
        record("tool", name, f"args={args} -> {type(error).__name__}: {error}", False, int((time.time() - started) * 1000))

    async def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        record("llm", "model call failed", f"{type(error).__name__}: {error}", ok=False)


# ----------------------------------------------------------------------
# Report formatting (plain text for WhatsApp)
# ----------------------------------------------------------------------

def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, _SGT).strftime("%d %b %H:%M:%S")


def _outcome_label(trace: RequestTrace) -> str:
    if trace.outcome == "ok" and any(not s.ok for s in trace.steps):
        return "REPLIED, BUT A CALL FAILED"
    return {"ok": "OK", "fallback": "FALLBACK REPLY SENT", "error": "ERROR"}.get(
        trace.outcome, trace.outcome.upper()
    )


def format_trace(trace: RequestTrace, max_chars: int = 3500) -> str:
    lines = [
        f"DEBUG for {trace.chat_id}",
        f"Time: {_when(trace.started_at)} SGT, took {(trace.duration_ms or 0) / 1000:.1f}s",
        f"Message: {_short(trace.query, 200)}",
        f"Outcome: {_outcome_label(trace)}",
    ]
    if trace.error:
        lines.append(f"Error: {trace.error}")
    lines.append("")
    if not trace.steps:
        lines.append("No tools or API calls were made.")
    for i, s in enumerate(trace.steps, 1):
        mark = "OK" if s.ok else "FAIL"
        ms = f" {s.ms}ms" if s.ms is not None else ""
        lines.append(f"{i}. [{s.kind} {mark}{ms}] {s.name}")
        if s.detail:
            lines.append(f"   {s.detail}")
    if trace.answer:
        lines += ["", f"Reply sent: {_short(trace.answer, 300)}"]
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars - 20] + "\n...(cut)"


def format_failures(traces: list[RequestTrace], max_chars: int = 3500) -> str:
    if not traces:
        return "DEBUG: no failed requests since the last restart."
    lines = [f"DEBUG: last {len(traces)} failed requests (newest first)", ""]
    for t in traces:
        failed = [s for s in t.steps if not s.ok]
        cause = t.error or (f"{failed[0].name}: {failed[0].detail}" if failed else "no usable reply")
        lines.append(f"{_when(t.started_at)} | {t.chat_id} | {_outcome_label(t)}")
        lines.append(f"   Message: {_short(t.query, 80)}")
        lines.append(f"   Cause: {_short(cause, 220)}")
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars - 20] + "\n...(cut)"


DEBUG_HELP = (
    "Debug commands:\n"
    "/debug  - details of your last message\n"
    "/debug <chat id>  - details of that chat's last message\n"
    "/debug errors  - recent failed requests from all chats"
)
