"""Per-request debug traces for the admin-only /debug chat command.

Every /ask request records what happened: each tool the agent called (with its
arguments, result and timing), each RTD Hub API call (status, message, reason),
each project lookup, and any error with its cause. Traces live in memory only:
the last few per chat and a short list of recent failures across all chats.
They are lost on restart and are never shown to clients.
"""

from __future__ import annotations

import ast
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
MAX_REPORT_CHARS = 3500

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
    detail: str = ""   # full technical detail, shown by /debug raw
    ok: bool = True
    ms: Optional[int] = None
    summary: str = ""  # one readable line for the normal report
    args_text: str = ""
    reason: str = ""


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
    # Appointment changes the booking system confirmed during this request,
    # e.g. "booked 2026-12-02 10:00 to 2026-12-02 10:30".
    confirmed_actions: list[str] = field(default_factory=list)

    def add(self, step: Step) -> None:
        self.steps.append(step)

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


def record(
    kind: str,
    name: str,
    detail: Any = "",
    ok: bool = True,
    ms: Optional[int] = None,
    summary: str = "",
    args_text: str = "",
    reason: str = "",
) -> None:
    """Add a step to the current request's trace. Does nothing outside a request."""
    trace = _current.get()
    if trace is not None:
        trace.add(Step(kind, name, _short(detail), ok, ms, summary, args_text, _short(reason, 200) if reason else ""))


def record_exception(where: str, exc: BaseException) -> None:
    frames = traceback.extract_tb(exc.__traceback__)[-2:]
    location = " <- ".join(f"{f.filename.rsplit('/', 1)[-1].rsplit(chr(92), 1)[-1]}:{f.lineno}" for f in reversed(frames))
    message = f"{type(exc).__name__}: {exc}"
    record("error", where, f"{message} [{location}]", ok=False,
           summary=_short(message, 160), reason=f"at {location}" if location else "")


def last_trace(chat_id: str, skip_debug: bool = True) -> Optional[RequestTrace]:
    with _lock:
        traces = list(_by_chat.get(chat_id, ()))
    for trace in reversed(traces):
        text = trace.query.strip().lower()
        if text.startswith("/"):
            text = "/" + text[1:].lstrip()
        if not (skip_debug and text.startswith("/debug")):
            return trace
    return None


def recent_failures(limit: int = 10) -> list[RequestTrace]:
    with _lock:
        return list(_failures)[-limit:][::-1]


# ----------------------------------------------------------------------
# Readable descriptions of tool calls
# ----------------------------------------------------------------------

TOOL_LABELS = {
    "check_slot_availability": "Check availability",
    "book_appointment": "Book appointment",
    "cancel_appointment": "Cancel appointment",
    "reschedule_appointment": "Reschedule appointment",
    "add_or_update_user_email": "Save email",
    "get_project_details": "Project lookup",
    "recall_past_conversations": "Recall past chats",
    "handle_date_time_if_not_provided": "Work out dates",
    "check_current_date_time": "Check current date and time",
    "generate_otp": "Send OTP",
    "verify_otp": "Verify OTP",
}


def _label(name: str) -> str:
    return TOOL_LABELS.get(name) or name.replace("_", " ").capitalize()


def _parse_tool_output(content: Any) -> Any:
    """Tool results arrive as a dict, a JSON string or a Python dict repr."""
    if not isinstance(content, str):
        return content
    for parse in (json.loads, ast.literal_eval):
        try:
            return parse(content)
        except (ValueError, SyntaxError):
            continue
    return content


def _to_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).strip().replace(" ", "T").replace("Z", ""))
    except ValueError:
        return None


def _clock(dt: datetime, with_period: bool = True) -> str:
    text = f"{dt.hour % 12 or 12}:{dt:%M}"
    return f"{text} {'AM' if dt.hour < 12 else 'PM'}" if with_period else text


def _day(dt: datetime) -> str:
    return f"{dt:%a} {dt.day} {dt:%b}"


def _when_range(start: Any, end: Any = None) -> str:
    s, e = _to_dt(start), _to_dt(end)
    if s is None:
        return str(start)
    if e is None:
        return f"{_day(s)}, {_clock(s)}"
    same_period = (s.hour < 12) == (e.hour < 12)
    return f"{_day(s)}, {_clock(s, not same_period)} – {_clock(e)}"


def _describe_args(name: str, args: Any) -> str:
    if not isinstance(args, dict):
        return _short(args, 120) if args else ""
    if "start_time" in args:
        return f"📅 {_when_range(args.get('start_time'), args.get('end_time'))}"
    if "cancel_time" in args or "appointment_time" in args:
        return f"📅 {_when_range(args.get('cancel_time'))}  ➜  {_when_range(args.get('appointment_time'))}"
    if "project_name" in args or "question" in args:
        parts = []
        if args.get("project_name"):
            parts.append(f"🏢 {args['project_name']}")
        if args.get("question"):
            parts.append(f"“{_short(args['question'], 90)}”")
        return " · ".join(parts)
    if "email" in args:
        return f"✉️ {args['email']}"
    if "query" in args:
        return f"🔎 “{_short(args['query'], 90)}”"
    if "otp" in args:
        return "🔑 code entered"
    shown = [f"{k}: {_short(v, 40)}" for k, v in args.items() if v not in (None, "")]
    return ", ".join(shown[:4])


def _describe_result(name: str, parsed: Any) -> tuple[str, str]:
    """Return (summary, reason) for a tool result."""
    if not isinstance(parsed, dict):
        text = _short(parsed, 140)
        return (text or "(empty result)"), ""

    if name == "get_project_details":
        project = parsed.get("project") if isinstance(parsed.get("project"), dict) else {}
        found = project.get("ProjectName")
        status = parsed.get("status") or "?"
        if status == "error" or not found:
            return _short(parsed.get("message") or f"Status: {status}", 140), ""
        mode = parsed.get("mode")
        return f"Found {found}" + (f" ({mode})" if mode else ""), ""

    message = _short(parsed.get("message") or "", 160)
    reason = parsed.get("reason")
    reason_text = "" if reason in (None, "", "invalid_input", "time_in_past") else _short(reason, 200)
    if name == "check_slot_availability" and parsed.get("success") is True:
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        free = data.get("isAvailable")
        prefix = "Free" if free else "Busy" if free is False else ""
        return (f"{prefix} · {message}" if prefix and message else prefix or message), reason_text
    if message:
        return message, reason_text
    if parsed.get("success") is False:
        return "Failed", reason_text
    shown = [f"{k}: {v}" for k, v in parsed.items() if not isinstance(v, (dict, list))]
    return _short(", ".join(shown[:5]), 140), reason_text


def _describe_appointment_action(name: str, args: dict) -> Optional[str]:
    if name == "book_appointment":
        return f"booked {args.get('start_time')} to {args.get('end_time')}"
    if name == "cancel_appointment":
        return f"cancelled {args.get('start_time')} to {args.get('end_time')}"
    if name == "reschedule_appointment":
        return f"moved from {args.get('cancel_time')} to {args.get('appointment_time')}"
    return None


class TraceCallbackHandler(AsyncCallbackHandler):
    """Records the agent's tool calls and model errors into the current trace."""

    def __init__(self) -> None:
        self._starts: dict[UUID, tuple[str, str, float, Any]] = {}

    async def on_tool_start(self, serialized, input_str, *, run_id, inputs=None, **kwargs) -> None:
        name = (serialized or {}).get("name") or kwargs.get("name") or "tool"
        raw = inputs if inputs is not None else input_str
        self._starts[run_id] = (name, _short(raw, 200), time.time(), raw)

    async def on_tool_end(self, output, *, run_id, **kwargs) -> None:
        name, args, started, raw_args = self._starts.pop(run_id, ("tool", "", time.time(), None))
        content = getattr(output, "content", output)
        parsed = _parse_tool_output(content)
        arg_dict = _parse_tool_output(raw_args)
        ok = True
        if isinstance(parsed, dict):
            ok = parsed.get("success") is not False and parsed.get("status") != "error"
            if parsed.get("success") is True:
                action = _describe_appointment_action(name, arg_dict if isinstance(arg_dict, dict) else {})
                trace = _current.get()
                if action and trace is not None:
                    trace.confirmed_actions.append(action)
        summary, reason = _describe_result(name, parsed)
        record(
            "tool", name, f"args={args} -> {_short(content)}", ok,
            int((time.time() - started) * 1000),
            summary=summary, args_text=_describe_args(name, arg_dict), reason=reason,
        )

    async def on_tool_error(self, error, *, run_id, **kwargs) -> None:
        name, args, started, raw_args = self._starts.pop(run_id, ("tool", "", time.time(), None))
        record(
            "tool", name, f"args={args} -> {type(error).__name__}: {error}", False,
            int((time.time() - started) * 1000),
            summary=f"Crashed: {type(error).__name__}",
            args_text=_describe_args(name, _parse_tool_output(raw_args)),
            reason=_short(error, 200),
        )

    async def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        record("llm", "model call failed", f"{type(error).__name__}: {error}", ok=False,
               summary=f"{type(error).__name__}: {_short(error, 140)}")


# ----------------------------------------------------------------------
# Report formatting (WhatsApp: *bold*, _italic_, plain line breaks)
# ----------------------------------------------------------------------

def _when(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, _SGT)
    return f"{dt.day} {dt:%b}, {_clock(dt)}"


def _secs(ms: Optional[int]) -> str:
    return f"{(ms or 0) / 1000:.1f}s"


_OUTCOMES = {
    "ok": ("✅", "OK"),
    "fallback": ("❌", "Sorry message sent (no proper answer)"),
    "error": ("🔥", "Crashed"),
}


def _outcome(trace: RequestTrace) -> tuple[str, str]:
    if trace.outcome == "ok" and any(not s.ok for s in trace.steps):
        return "⚠️", "Replied, but a step failed"
    return _OUTCOMES.get(trace.outcome, ("❔", trace.outcome.capitalize()))


_SUB_ICONS = {"api": "🌐", "db": "🗄️", "llm": "🤖", "error": "💥"}
_SUB_LABELS = {"api": "Calendar API", "db": "Database", "llm": "AI model", "error": "Error"}


def _sub_line(step: Step) -> list[str]:
    icon = _SUB_ICONS.get(step.kind, "•")
    label = _SUB_LABELS.get(step.kind, step.kind)
    if step.kind == "api":
        label = f"{label} {step.name.rsplit('/', 1)[-1]}"
    mark = "" if step.ok else " ❗"
    timing = f" · {_secs(step.ms)}" if step.ms is not None else ""
    lines = [f"   {icon} {label}: {step.summary or _short(step.detail, 120)}{timing}{mark}"]
    if step.reason and not step.ok:
        lines.append(f"      {step.reason}")
    return lines


def _group_steps(steps: list[Step]) -> list[tuple[Optional[Step], list[Step]]]:
    """Attach API, database and error steps to the tool call they ran inside.

    Inner steps finish before the tool that made them, so each tool owns the
    inner steps recorded since the previous tool. Leftovers stand alone.
    """
    groups: list[tuple[Optional[Step], list[Step]]] = []
    pending: list[Step] = []
    for step in steps:
        if step.kind == "tool":
            groups.append((step, pending))
            pending = []
        else:
            pending.append(step)
    if pending:
        groups.append((None, pending))
    return groups


def _fit(lines: list[str], footer: str = "") -> str:
    text = "\n".join(lines).rstrip()
    limit = MAX_REPORT_CHARS - len(footer) - 30
    if len(text) > limit:
        text = text[:limit].rsplit("\n", 1)[0] + "\n…_(cut to fit WhatsApp)_"
    return text + (f"\n\n{footer}" if footer else "")


def format_trace(trace: RequestTrace) -> str:
    icon, label = _outcome(trace)
    lines = [
        "🔍 *Debug report*",
        "",
        f"👤 {trace.chat_id}",
        f"🕒 {_when(trace.started_at)} SGT · took {_secs(trace.duration_ms)}",
        f"💬 “{_short(trace.query, 200)}”",
        "",
        f"{icon} *{label}*",
    ]
    if trace.error:
        lines.append(f"_{_short(trace.error, 300)}_")

    lines += ["", "*What happened*"]
    groups = _group_steps(trace.steps)
    if not groups:
        lines.append("Answered directly, no tools or API calls.")
    number = 0
    for tool, inner in groups:
        if tool is None:
            lines += [line for step in inner for line in _sub_line(step)]
            continue
        number += 1
        mark = "✅" if tool.ok else "❌"
        lines.append(f"{number}. {mark} *{_label(tool.name)}* · {_secs(tool.ms)}")
        if tool.args_text:
            lines.append(f"   {tool.args_text}")
        if tool.summary:
            lines.append(f"   ↪ {tool.summary}")
        if tool.reason:
            lines.append(f"   ❗ {tool.reason}")
        for step in inner:
            lines += _sub_line(step)
        lines.append("")

    if trace.answer:
        if lines[-1] != "":
            lines.append("")
        reply = trace.answer.strip()
        if len(reply) > 700:
            reply = reply[:700].rsplit("\n", 1)[0] + "\n…"
        lines += ["*Reply sent*", reply]
    return _fit(lines, "_Send /debug raw for full technical details._")


def format_trace_raw(trace: RequestTrace) -> str:
    icon, label = _outcome(trace)
    lines = [
        f"🧾 *Raw debug* · {trace.chat_id}",
        f"{_when(trace.started_at)} SGT · {_secs(trace.duration_ms)} · {icon} {label}",
        f"Message: {_short(trace.query, 200)}",
    ]
    if trace.error:
        lines.append(f"Error: {trace.error}")
    for i, s in enumerate(trace.steps, 1):
        timing = f" {s.ms}ms" if s.ms is not None else ""
        lines += ["", f"{i}. [{s.kind} {'OK' if s.ok else 'FAIL'}{timing}] {s.name}", s.detail]
    if trace.answer:
        lines += ["", f"Reply: {_short(trace.answer, 300)}"]
    return _fit(lines)


def format_failures(traces: list[RequestTrace]) -> str:
    if not traces:
        return "✅ *No problems* since the last restart."
    lines = [f"🚨 *Recent problems* · last {len(traces)}, newest first", ""]
    for i, t in enumerate(traces, 1):
        icon, label = _outcome(t)
        # The failed tool step carries the clearest reason; fall back to any.
        failed = next((s for s in t.steps if not s.ok and s.kind == "tool"), None) or next(
            (s for s in t.steps if not s.ok), None
        )
        if t.error:
            cause = t.error
        elif failed is not None:
            what = _label(failed.name) if failed.kind == "tool" else _SUB_LABELS.get(failed.kind, failed.kind)
            cause = f"{what}: {failed.reason or failed.summary or failed.detail}"
        else:
            cause = "No usable reply"
        lines += [
            f"*{i}.* {icon} {label}",
            f"   🕒 {_when(t.started_at)} · 👤 {t.chat_id}",
            f"   💬 “{_short(t.query, 80)}”",
            f"   ❗ {_short(cause, 200)}",
            "",
        ]
    return _fit(lines, "_Send /debug <chat id> for the full report._")


DEBUG_HELP = (
    "🛠️ *Debug commands*\n"
    "\n"
    "*/debug*\nYour last message, step by step\n"
    "\n"
    "*/debug <chat id>*\nThat chat's last message\n"
    "\n"
    "*/debug errors*\nRecent problems from all chats\n"
    "\n"
    "*/debug raw* or */debug raw <chat id>*\nSame report with full technical details\n"
    "\n"
    "_History is kept in memory and clears when the app restarts._"
)
