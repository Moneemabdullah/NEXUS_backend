"""The extraction output contract: a strict JSON Schema sent to the model and the Pydantic
models that validate its answer (``extra="forbid"``, length caps, control characters
stripped). The model's answer is untrusted: nothing here is believed beyond its shape."""

import re
from datetime import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.ai.types import OutputSchema

MAX_ITEMS = 60
TITLE_MAX = 200
COURSE_CODE_MAX = 32
COURSE_NAME_MAX = 200
LOCATION_MAX = 120
SECTION_MAX = 32
DATE_TEXT_MAX = 40
WEEKDAY_MAX = 16
TIME_MAX = 16

DocumentKind = Literal["exam_routine", "class_routine", "assignments", "work_schedule", "other"]
ItemType = Literal["exam", "class_slot", "assignment", "event", "work_shift", "other"]

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_SPACES = re.compile(r"\s+")
_TIME_24 = re.compile(r"^(\d{1,2})[:.](\d{2})(?::\d{2})?$")
_TIME_12 = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?\s*([ap])\.?\s*m\.?$", re.IGNORECASE)


def clean_text(value: Any, max_length: int) -> str | None:
    """Control/bidi characters removed, whitespace collapsed, capped; empty → None."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("must be a string or null")
    cleaned = _SPACES.sub(" ", _CONTROL.sub(" ", value)).strip()
    return cleaned[:max_length] or None


def parse_time(value: str | None) -> time | None:
    """``HH:MM`` (24 h) or ``h[:mm] am/pm``; anything else → None (treated as missing)."""
    if not value:
        return None
    text = value.strip()
    if match := _TIME_24.match(text):
        hour, minute = int(match.group(1)), int(match.group(2))
    elif match := _TIME_12.match(text):
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if match.group(3).lower() == "p" else 0)
    else:
        return None
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


class ExtractedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_type: ItemType
    title: str | None
    course_code: str | None
    course_name: str | None
    date_text: str | None
    date_iso: str | None
    weekday: str | None
    start_time: str | None
    end_time: str | None
    all_day: bool
    location: str | None
    section: str | None
    confidence: float = Field(ge=0, le=1)

    @field_validator("title", mode="before")
    @classmethod
    def _title(cls, value: Any) -> str | None:
        return clean_text(value, TITLE_MAX)

    @field_validator("course_code", mode="before")
    @classmethod
    def _course_code(cls, value: Any) -> str | None:
        return clean_text(value, COURSE_CODE_MAX)

    @field_validator("course_name", mode="before")
    @classmethod
    def _course_name(cls, value: Any) -> str | None:
        return clean_text(value, COURSE_NAME_MAX)

    @field_validator("date_text", mode="before")
    @classmethod
    def _date_text(cls, value: Any) -> str | None:
        return clean_text(value, DATE_TEXT_MAX)

    @field_validator("date_iso", mode="before")
    @classmethod
    def _date_iso(cls, value: Any) -> str | None:
        return clean_text(value, 10)

    @field_validator("weekday", mode="before")
    @classmethod
    def _weekday(cls, value: Any) -> str | None:
        return clean_text(value, WEEKDAY_MAX)

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _time(cls, value: Any) -> str | None:
        return clean_text(value, TIME_MAX)

    @field_validator("location", mode="before")
    @classmethod
    def _location(cls, value: Any) -> str | None:
        return clean_text(value, LOCATION_MAX)

    @field_validator("section", mode="before")
    @classmethod
    def _section(cls, value: Any) -> str | None:
        return clean_text(value, SECTION_MAX)


class ExtractionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_kind: DocumentKind
    unreadable: bool
    items: list[ExtractedItem] = Field(max_length=MAX_ITEMS)


def _nullable(kind: str) -> dict[str, Any]:
    return {"type": [kind, "null"]}


_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "item_type": {
            "type": "string",
            "enum": ["exam", "class_slot", "assignment", "event", "work_shift", "other"],
        },
        "title": _nullable("string"),
        "course_code": _nullable("string"),
        "course_name": _nullable("string"),
        "date_text": _nullable("string"),
        "date_iso": _nullable("string"),
        "weekday": _nullable("string"),
        "start_time": _nullable("string"),
        "end_time": _nullable("string"),
        "all_day": {"type": "boolean"},
        "location": _nullable("string"),
        "section": _nullable("string"),
        "confidence": {"type": "number"},
    },
    "required": [
        "item_type",
        "title",
        "course_code",
        "course_name",
        "date_text",
        "date_iso",
        "weekday",
        "start_time",
        "end_time",
        "all_day",
        "location",
        "section",
        "confidence",
    ],
}

EXTRACTION_SCHEMA = OutputSchema(
    name="schedule_extraction",
    schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "document_kind": {
                "type": "string",
                "enum": ["exam_routine", "class_routine", "assignments", "work_schedule", "other"],
            },
            "unreadable": {"type": "boolean"},
            "items": {"type": "array", "items": _ITEM_SCHEMA},
        },
        "required": ["document_kind", "unreadable", "items"],
    },
)
