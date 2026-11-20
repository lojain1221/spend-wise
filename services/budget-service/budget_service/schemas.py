from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

MAX_SQLITE_INTEGER = 2**63 - 1
PositiveCents = Annotated[int, Field(strict=True, gt=0, le=MAX_SQLITE_INTEGER)]


def validate_month(month: str) -> str:
    if month.startswith("0000"):
        raise ValueError("Month must be a valid YYYY-MM.")
    return month


Month = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"),
    AfterValidator(validate_month),
]


class BudgetCreate(BaseModel):
    category_id: UUID
    month: Month
    limit_cents: PositiveCents


class BudgetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    category_id: str
    month: str
    limit_cents: int
    spent_cents: int


class TransactionSnapshot(BaseModel):
    category_id: UUID
    type: Literal["income", "expense"]
    amount_cents: PositiveCents
    occurred_at: AwareDatetime
