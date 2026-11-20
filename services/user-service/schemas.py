from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator


class LoginRequest(BaseModel):
    email: EmailStr
    password: str

    @field_validator("email")
    @classmethod
    def normalize_email(cls, email: str) -> str:
        return email.lower()


class RegisterRequest(LoginRequest):
    password: str = Field(min_length=8)
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class UserProfile(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: str
    display_name: str
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def restore_utc(cls, created_at: datetime) -> datetime:
        # SQLite's datetime column stores UTC values without their offset.
        return created_at.replace(tzinfo=UTC)


class AccessToken(BaseModel):
    access_token: str
    token_type: str = "bearer"
