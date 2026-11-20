from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class BudgetThresholdReached(BaseModel):
    event_id: UUID
    budget_id: UUID
    user_id: UUID
    month: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    threshold: Literal[80, 100]
    spent_cents: int = Field(strict=True, ge=0, le=2**63 - 1)
    limit_cents: int = Field(strict=True, gt=0, le=2**63 - 1)

    @field_validator("month")
    @classmethod
    def validate_month(cls, month: str) -> str:
        if month.startswith("0000"):
            raise ValueError("Month must be a valid YYYY-MM.")
        return month


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    event_id: str
    user_id: str
    budget_id: str
    kind: str
    message: str
    created_at: datetime
    read_at: datetime | None

    @field_validator("created_at", "read_at")
    @classmethod
    def restore_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


class WebSocketAuth(BaseModel):
    token: str = Field(min_length=1)
