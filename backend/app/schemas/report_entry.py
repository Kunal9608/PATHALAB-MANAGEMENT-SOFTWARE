"""Schemas for structured report result submission (§2.2 / §2.4)."""
import re
import uuid
from typing import Optional, List
from pydantic import BaseModel, Field, field_validator


def _sanitize_xml_note(val: Optional[str]) -> Optional[str]:
    if val is None:
        return None
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", val).strip()
    return cleaned or None


class ParameterResultItem(BaseModel):
    parameter_id: uuid.UUID
    entered_value: str = Field(..., max_length=100)
    is_abnormal: Optional[bool] = None
    interpretation_note: Optional[str] = Field(None, max_length=2000)

    @field_validator("entered_value")
    @classmethod
    def validate_entered_value(cls, v: str) -> str:
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(v)).strip()
        if not cleaned:
            raise ValueError("entered_value cannot be blank")
        return cleaned

    @field_validator("interpretation_note")
    @classmethod
    def sanitize_note(cls, v: Optional[str]) -> Optional[str]:
        return _sanitize_xml_note(v)


class TestResultGroup(BaseModel):
    test_id: uuid.UUID
    results: List[ParameterResultItem]
    interpretation_note: Optional[str] = Field(None, max_length=2000)

    @field_validator("interpretation_note")
    @classmethod
    def sanitize_note(cls, v: Optional[str]) -> Optional[str]:
        return _sanitize_xml_note(v)


class ReportEntrySubmit(BaseModel):
    tests: List[TestResultGroup]
    letterhead_mode: bool = False
