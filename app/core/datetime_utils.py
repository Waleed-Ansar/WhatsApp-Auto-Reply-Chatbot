import re
from datetime import datetime
from zoneinfo import ZoneInfo

from dateparser.search import search_dates
from dateutil import parser


# Appointments are arranged in Singapore time. Naive values from the agent are
# Singapore wall-clock times.
SG_TZ = ZoneInfo("Asia/Singapore")

# ISO-like "YYYY-MM-DD", optionally followed by a time. These must never be
# parsed with dayfirst, otherwise 2026-12-01 turns into 12 January 2026.
_ISO_DATE = re.compile(r"^\s*\d{4}-\d{1,2}-\d{1,2}")


def has_date_and_time(text):
    """Check if text contains both date and time information"""
    parsed = search_dates(text)
    if parsed:
        for _, dt in parsed:
            if dt.time() != dt.replace(hour=0, minute=0, second=0).time():
                return True
    return False

def has_time_info(dt: datetime) -> bool:
    """Check if datetime object has time information (not just date)"""
    return not (dt.hour == 0 and dt.minute == 0 and dt.second == 0)


def parse_appointment_datetime(value, field_name: str = "time") -> datetime:
    """Parse one appointment date-time.

    ``YYYY-MM-DD[ HH:MM]`` (what the agent is told to send) is always read as
    year-month-day. Other formats such as ``1/12/2026 9:30 AM`` are read
    day-first, the Singapore convention.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        if _ISO_DATE.match(text):
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                dt = parser.parse(text, dayfirst=False, yearfirst=True, fuzzy=False)
        else:
            dt = parser.parse(text, dayfirst=True, fuzzy=False)
    else:
        raise ValueError(
            f"{field_name} must be a valid date-time string or datetime object."
        )
    return dt.replace(microsecond=0)


def is_in_past(dt: datetime) -> bool:
    """True if ``dt`` (naive = Singapore time) is earlier than now."""
    aware = dt if dt.utcoffset() is not None else dt.replace(tzinfo=SG_TZ)
    return aware < datetime.now(SG_TZ)


def normalize_appointment_times(start_time, end_time):
    """
    Accept datetime objects or common date-time strings and return
    normalized startTime and endTime strings for an API request.

    Examples accepted:
        2026-10-29 09:00
        2026-10-29T09:00:00
        29/10/2026 9:00 AM
        October 29, 2026 9:00 AM
        2026-10-29T09:00:00+05:00
    """
    start_dt = parse_appointment_datetime(start_time, "start_time")
    end_dt = parse_appointment_datetime(end_time, "end_time")

    # Do not silently mix timezone-aware and timezone-naive values.
    if (start_dt.utcoffset() is None) != (end_dt.utcoffset() is None):
        raise ValueError(
            "Start and end times must both include a timezone "
            "or both omit it."
        )

    if end_dt <= start_dt:
        raise ValueError("end_time must be later than start_time.")

    start_time = start_dt.isoformat(timespec="seconds")
    end_time = end_dt.isoformat(timespec="seconds")

    return start_time, end_time
