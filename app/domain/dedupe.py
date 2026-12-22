"""Shared dedupe key for schedule items, so the same commitment saved in chat
(``ScheduleItemService.save``) and imported from a document (``app.documents``) gets the same
key and is stored once.

Key: ``sha256(kind | identity | when[@HHMM])``.

- ``identity`` is the course code without spaces or hyphens (``CSE 220`` → ``CSE220``), else
  the casefolded, whitespace-collapsed title (see ``dedupe_identity``).
- ``when`` is the local date (ISO) or, for a weekly class slot, ``w<weekday>``.
- ``@HHMM`` is added only when the caller passes a start time: meetings, busy blocks and
  classes (two on one day are different items); exams, events and shifts key on the date.
- A section is not part of the key: the user sits one section, and a lecture and a lab on the
  same day are told apart by their start times.
"""

import hashlib
from datetime import date, time


def dedupe_identity(course_code: str | None, *labels: str | None) -> str | None:
    """The course code (upper case, no spaces or hyphens), else the first non-empty label
    casefolded with whitespace collapsed; None when there is neither."""
    if course_code and course_code.strip():
        return "".join(course_code.upper().split()).replace("-", "")
    for label in labels:
        if label and label.strip():
            return " ".join(label.split()).casefold()
    return None


def schedule_dedupe_key(
    kind: str, identity: str, when: date | str, start_time: time | None = None
) -> str:
    """sha256(kind | identity | local date or ``w<weekday>`` [@HHMM])."""
    stamp = when.isoformat() if isinstance(when, date) else when
    if start_time is not None:
        stamp += "@" + start_time.strftime("%H%M")
    raw = "|".join((kind, identity, stamp))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
