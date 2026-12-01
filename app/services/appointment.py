import asyncio
import logging
import time
from datetime import timedelta, timezone, datetime
from typing import Any, Optional

import httpx

from app.core.config import config
from app.core.datetime_utils import (
    is_in_past,
    normalize_appointment_times,
    parse_appointment_datetime,
)
from app.core.session import get_jwt_token
from app.core import debug_trace


logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 30
# Refresh the service token this long before it expires.
TOKEN_REFRESH_MARGIN = timedelta(minutes=2)

TECHNICAL_FAILURE_MESSAGE = (
    "The booking system could not be reached. This is a technical problem, "
    "not a problem with the client's request."
)


class AppointmentServices:
    """Calls the RTD Hub calendar API.

    Every public method returns a plain dict the agent can read:

        success          True only when the API confirmed the action.
        message          The API's own message.
        reason           The API's detailed reason (its ``errors`` field), if any.
        data             The API's ``data`` payload, if any.
        technical_error  True when the call itself failed (network, timeout,
                         invalid response). Absent for normal business answers
                         such as "slot taken" or "email missing".
        action_needed    A hint for the agent when the client must supply
                         something before trying again.
    """

    def __init__(self):
        self.api_base_url = config.API_BASE_URL
        self._token: Optional[str] = None
        self._token_expiry: Optional[datetime] = None
        self._token_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------

    async def _get_headers(self) -> dict:
        """Return auth headers, reusing the service token until it nearly expires."""
        async with self._token_lock:
            now = datetime.now(timezone.utc)
            expiry = self._token_expiry
            if expiry is not None and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if self._token is None or expiry is None or now >= expiry - TOKEN_REFRESH_MARGIN:
                self._token_expiry, self._token = await get_jwt_token()
        return {"Authorization": f"Bearer {self._token}"}

    @staticmethod
    def _normalize_response(response: httpx.Response) -> dict:
        try:
            body = response.json()
        except Exception:
            logger.warning(
                "Calendar API returned non-JSON (HTTP %s): %s",
                response.status_code, response.text[:500],
            )
            return {
                "success": False,
                "technical_error": True,
                "message": TECHNICAL_FAILURE_MESSAGE,
            }

        if not isinstance(body, dict):
            return {"success": False, "technical_error": True, "message": TECHNICAL_FAILURE_MESSAGE}

        result: dict[str, Any] = {
            "success": body.get("success") is True,
            "message": body.get("message"),
        }
        if body.get("errors"):
            result["reason"] = body.get("errors")
        if body.get("data") is not None:
            result["data"] = body.get("data")

        if response.status_code >= 500:
            result["technical_error"] = True
        elif response.status_code == 401 or response.status_code == 403:
            result["technical_error"] = True

        if not result["success"]:
            text = f"{result.get('message') or ''} {result.get('reason') or ''}".lower()
            if "email" in text:
                result["action_needed"] = (
                    "The client's email address is missing or invalid. Ask the client "
                    "for their email address, save it with add_or_update_user_email, "
                    "then try the same booking again."
                )
            logger.info(
                "Calendar API refused (HTTP %s): %s | %s",
                response.status_code, result.get("message"), result.get("reason"),
            )
        return result

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        """Send one request. Retries once on network errors and on an expired token."""
        url = f"{self.api_base_url}{path}"
        sent = kwargs.get("params") or kwargs.get("json") or {}
        name = f"{method} {path}"
        for attempt in range(2):
            started = time.time()
            try:
                headers = await self._get_headers()
                async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    response = await client.request(method, url, headers=headers, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                logger.warning("Calendar API %s %s failed (attempt %d): %s", method, path, attempt + 1, exc)
                debug_trace.record(
                    "api", name, f"sent={sent} -> {type(exc).__name__}: {exc} (attempt {attempt + 1})",
                    ok=False, ms=int((time.time() - started) * 1000),
                    summary=f"no response, {type(exc).__name__} (attempt {attempt + 1} of 2)",
                    reason=str(exc),
                )
                if attempt == 0:
                    continue
                return {"success": False, "technical_error": True, "message": TECHNICAL_FAILURE_MESSAGE}
            except Exception as exc:
                logger.exception("Calendar API %s %s failed", method, path)
                debug_trace.record_exception(name, exc)
                return {"success": False, "technical_error": True, "message": TECHNICAL_FAILURE_MESSAGE}

            ms = int((time.time() - started) * 1000)
            if response.status_code == 401 and attempt == 0:
                # Token rejected: force a new one and retry once.
                debug_trace.record(
                    "api", name, "HTTP 401, service token refreshed and retried", ok=False, ms=ms,
                    summary="HTTP 401, login token expired, refreshed and retried",
                )
                self._token = None
                continue
            result = self._normalize_response(response)
            debug_trace.record(
                "api", name,
                f"sent={sent} -> HTTP {response.status_code}, success={result.get('success')}, "
                f"message={result.get('message')!r}, reason={result.get('reason')!r}"
                + (f", data={result.get('data')}" if result.get("data") is not None else ""),
                ok=bool(result.get("success")),
                ms=ms,
                summary=f"HTTP {response.status_code}"
                + ("" if result.get("success") else ", technical problem" if result.get("technical_error") else ", refused"),
                # A refusal's reason is already shown on the tool line; only
                # technical problems need it repeated here.
                reason=(result.get("reason") or result.get("message") or "") if result.get("technical_error") else "",
            )
            return result

        return {"success": False, "technical_error": True, "message": TECHNICAL_FAILURE_MESSAGE}

    @staticmethod
    def _invalid_input(message: str) -> dict:
        return {"success": False, "reason": "invalid_input", "message": message}

    @staticmethod
    def _past_time(when: str) -> dict:
        return {
            "success": False,
            "reason": "time_in_past",
            "message": f"{when} has already passed in Singapore time. Ask the client for a future time.",
        }

    def _prepare_times(self, start_time, end_time):
        """Return (start, end, error_dict)."""
        try:
            start, end = normalize_appointment_times(start_time, end_time)
        except (ValueError, OverflowError) as exc:
            return None, None, self._invalid_input(
                f"Could not read the date or time ({exc}). Use YYYY-MM-DD HH:MM in Singapore time."
            )
        return start, end, None

    # ------------------------------------------------------------------
    # Calendar actions
    # ------------------------------------------------------------------

    async def check_slot_availability(self, contact_id, start_time: str, end_time: str):
        """Check whether the agent is free between start_time and end_time."""
        start, end, error = self._prepare_times(start_time, end_time)
        if error:
            return error
        if is_in_past(parse_appointment_datetime(end)):
            return self._past_time(f"The time range {start} to {end}")

        return await self._request(
            "GET",
            "/api/GoogleCalendar/CheckSlotAvailability",
            params={"contactId": contact_id, "startTime": start, "endTime": end},
        )

    async def book_appointment(self, contact_id: str, start_time: str, end_time: str, query: str):
        """Book an appointment between start_time and end_time."""
        start, end, error = self._prepare_times(start_time, end_time)
        if error:
            return error
        if is_in_past(parse_appointment_datetime(start)):
            return self._past_time(f"The start time {start}")

        return await self._request(
            "POST",
            "/api/GoogleCalendar/BookAppointment",
            json={
                "contactId": contact_id,
                "startTime": start,
                "endTime": end,
                "summary": "RTD Real Estate Appointment",
                "description": f"Booked via RTD AI Assistant: {query}",
            },
        )

    async def cancel_appointment(self, contact_id: str, start_time: str, end_time: str):
        """Cancel the appointment between start_time and end_time."""
        start, end, error = self._prepare_times(start_time, end_time)
        if error:
            return error

        return await self._request(
            "DELETE",
            "/api/GoogleCalendar/CancelAppointmentAsync",
            params={"contactId": contact_id, "startTime": start, "endTime": end},
        )

    async def reschedule_appointment(self, contact_id: str, query: str, cancel_time: str, appointment_time: str):
        """Move an appointment: check the new slot, cancel the old one, book the new one.

        If the new booking fails after the old one was cancelled, the old slot is
        booked again so the client is not left without an appointment.
        """
        duration = timedelta(minutes=config.DEFAULT_APPOINTMENT_DURATION_MINUTES)
        try:
            old_start = parse_appointment_datetime(cancel_time, "cancel_time")
            new_start = parse_appointment_datetime(appointment_time, "appointment_time")
        except (ValueError, OverflowError) as exc:
            return self._invalid_input(
                f"Could not read the date or time ({exc}). Use YYYY-MM-DD HH:MM in Singapore time."
            )
        old_end, new_end = old_start + duration, new_start + duration

        availability = await self.check_slot_availability(contact_id, new_start, new_end)
        if not availability.get("success"):
            return {**availability, "step": "check_new_slot", "old_appointment_kept": True}
        if not (availability.get("data") or {}).get("isAvailable"):
            return {
                "success": False,
                "reason": "new_slot_unavailable",
                "message": "The new time is not available. The existing appointment was kept.",
                "data": availability.get("data"),
                "old_appointment_kept": True,
            }

        cancelled = await self.cancel_appointment(contact_id, old_start, old_end)
        if not cancelled.get("success"):
            return {**cancelled, "step": "cancel_old_appointment", "old_appointment_kept": True}

        booked = await self.book_appointment(contact_id, new_start, new_end, query)
        if booked.get("success"):
            return {
                "success": True,
                "message": "Appointment rescheduled.",
                "old_time": old_start.isoformat(timespec="minutes"),
                "new_time": new_start.isoformat(timespec="minutes"),
                "data": booked.get("data"),
            }

        restored = await self.book_appointment(contact_id, old_start, old_end, query)
        return {
            **booked,
            "success": False,
            "step": "book_new_slot",
            "old_appointment_kept": bool(restored.get("success")),
            "note": (
                "The new booking failed. The original appointment was booked again."
                if restored.get("success")
                else "The new booking failed and the original appointment could not be restored. "
                     "Tell the client they currently have no appointment and offer to book again."
            ),
        }

    async def add_or_update_user_email(self, contact_id: str, email: str):
        """Save the client's email address on their contact record."""
        email = (email or "").strip()
        if "@" not in email or "." not in email.split("@")[-1]:
            return self._invalid_input("That does not look like a valid email address. Ask the client to check it.")

        return await self._request(
            "PATCH",
            "/api/Contact/UpdateContactEmail",
            json={"contactId": contact_id, "email": email},
        )

    # ------------------------------------------------------------------
    # Date helpers (Singapore time, regardless of the server's time zone)
    # ------------------------------------------------------------------

    async def handle_date_time_if_not_provided(self, days: int):
        """Return date, day, time and year for now and for ``days`` days ahead (Singapore time)."""
        start_time = datetime.now(timezone(timedelta(hours=8)))
        end_time = start_time + timedelta(days=days)

        def extract_components(dt):
            return {
                "date": dt.date().isoformat(),       # YYYY-MM-DD
                "day": dt.strftime("%A"),            # Weekday name, e.g., Monday
                "time": dt.strftime("%H:%M:%S"),     # HH:MM:SS
                "year": dt.year
            }

        return {
            "start_time": extract_components(start_time),
            "end_time": extract_components(end_time)
        }

    async def check_current_date_time(self):
        """Return the current date, time and day in Singapore time."""
        now = datetime.now(timezone(timedelta(hours=8)))

        return {
            "Year": now.year,
            "Month": now.month,
            "Date": now.day,

            "Hour": now.hour,
            "Minute": now.minute,
            "Second": now.second,

            "Day": now.strftime("%A"),
            "TimeZone": "Asia/Singapore"
        }

appointment_services = AppointmentServices()
