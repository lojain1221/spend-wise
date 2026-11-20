from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

TransactionType = Literal["income", "expense"]


class CategoryCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    name: str


class TransactionWrite(BaseModel):
    category_id: UUID
    type: TransactionType
    amount_cents: int = Field(strict=True, gt=0, le=2**63 - 1)
    occurred_at: AwareDatetime
    note: str | None = None

    @field_validator("occurred_at")
    @classmethod
    def normalize_to_utc(cls, occurred_at: datetime) -> datetime:
        try:
            return occurred_at.astimezone(UTC)
        except OverflowError:
            raise ValueError("Timestamp is outside the supported UTC range.") from None


class TransactionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    category_id: str
    type: TransactionType
    amount_cents: int
    occurred_at: datetime
    note: str | None

    @field_validator("occurred_at")
    @classmethod
    def restore_utc(cls, occurred_at: datetime) -> datetime:
        # SQLite stores the UTC clock value without its offset.
        return occurred_at.replace(tzinfo=UTC)
