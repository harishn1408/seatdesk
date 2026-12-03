"""Pydantic v2 request and response schemas for SeatDesk."""
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, field_validator


def ensure_no_nul(value: str) -> str:
    """Reject NUL bytes that PostgreSQL text columns and query parameters disallow."""
    if "\x00" in value:
        raise ValueError("NUL characters are not allowed")
    return value


NoNulStr = Annotated[str, AfterValidator(ensure_no_nul)]


class RegisterRequest(BaseModel):
    email: NoNulStr = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=72)
    full_name: NoNulStr = Field(min_length=1, max_length=100)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("Email must not be blank")
        return cleaned

    @field_validator("full_name")
    @classmethod
    def normalize_full_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Full name must not be blank")
        return cleaned

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Password must be valid UTF-8") from exc
        if len(encoded) > 72:
            raise ValueError("Password must not exceed 72 bytes")
        return value


class LoginRequest(BaseModel):
    email: NoNulStr = Field(min_length=1, max_length=255)
    password: str = Field(json_schema_extra={"maxLength": 4096})

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("password", mode="before")
    @classmethod
    def limit_password_length(cls, value: object) -> object:
        if isinstance(value, str) and len(value) > 4096:
            raise ValueError("Password must not exceed 4096 characters")
        return value


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    full_name: str
    role: str


class TripOut(BaseModel):
    id: int
    origin: str
    destination: str
    operator: str
    departure_at: str
    bus_type: str
    fare_inr: int
    seats_left: int


class TripPage(BaseModel):
    items: list[TripOut]
    total: int
    page: int
    limit: int


class BookingCreate(BaseModel):
    trip_id: StrictInt
    seats: StrictInt = Field(ge=1, le=6)


class BookingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    trip_id: int
    passenger_id: int
    seats: int
    amount_inr: int
    status: str
    created_at: str


class BookingPage(BaseModel):
    items: list[BookingOut]
    total: int
    page: int
    limit: int


class BookingStatusUpdate(BaseModel):
    status: Literal["boarded", "completed"]


class CancelResponse(BaseModel):
    id: int
    status: Literal["cancelled"]
    refund_inr: int


class OperatorSummary(BaseModel):
    revenue_inr: int
    bookings_by_status: dict[str, int]
    busiest_route: str
    busiest_route_seats: int


class ReleaseHoldsResponse(BaseModel):
    released: int
    booking_ids: list[int]


class TimetableEntry(BaseModel):
    trip_id: int
    operator: str
    departure_at: str


class TripQuery(BaseModel):
    origin: NoNulStr | None = Field(default=None, max_length=50)
    destination: NoNulStr | None = Field(default=None, max_length=50)
    max_fare_inr: StrictInt | None = None
    bus_type: NoNulStr | None = Field(default=None, max_length=20)

    @field_validator("origin", "destination", "bus_type")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Trip filter string must not be blank")
        return cleaned

    @field_validator("max_fare_inr")
    @classmethod
    def validate_positive_max_fare(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("max_fare_inr must be greater than 0")
        return value


class AISearchRequest(BaseModel):
    query: str = Field(max_length=1000)


class AISearchResponse(BaseModel):
    parsed: TripQuery
    total: int
    trips: list[TripOut]


class AdvisorySearchHit(BaseModel):
    id: int
    title: str
    score: float
