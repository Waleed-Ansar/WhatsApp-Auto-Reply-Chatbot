"""Per-request context shared with the agent's tools.

The client a request belongs to is set here by the /ask route from the
authenticated request, never by the model. Tools read it with
``get_current_contact_id`` so the model cannot act on another client's
calendar, email or memory, whatever the conversation says.
"""

from contextvars import ContextVar
from typing import Optional

_current_contact_id: ContextVar[Optional[str]] = ContextVar("current_contact_id", default=None)


def set_current_contact_id(contact_id: str):
    """Bind the client for the current request. Returns a token for ``reset``."""
    return _current_contact_id.set(contact_id)


def reset_current_contact_id(token) -> None:
    _current_contact_id.reset(token)


def get_current_contact_id() -> str:
    """Return the client for the current request, or raise if none is bound."""
    contact_id = _current_contact_id.get()
    if not contact_id:
        raise RuntimeError("No client is bound to this request.")
    return contact_id
