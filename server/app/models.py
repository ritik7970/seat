"""Pydantic request models for the SeatDrop API."""

from pydantic import BaseModel, Field


class HoldRequest(BaseModel):
    seat_ids: list[int] = Field(min_length=1, max_length=10)
    ttl_seconds: float = Field(default=600.0, ge=5.0, le=1800.0)


class CheckoutRequest(BaseModel):
    token: str = Field(min_length=8, max_length=128)
    customer: str = Field(default="Guest", max_length=120)
