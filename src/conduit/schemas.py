from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PaymentCreate(BaseModel):
    amount: int = Field(gt=0, le=100_000_000_00, description="Minor units, e.g. cents")
    currency: str = Field(min_length=3, max_length=3)
    description: str | None = Field(default=None, max_length=255)
    provider: str | None = Field(
        default=None, max_length=32, description="Defaults to the server default"
    )

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        if not v.isalpha():
            raise ValueError("currency must be 3 letters")
        return v.upper()


class RefundRequest(BaseModel):
    amount: int | None = Field(default=None, gt=0, description="Omit to refund what is left")


class PaymentEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    from_status: str | None
    to_status: str
    detail: str | None
    created_at: datetime


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    amount: int
    currency: str
    status: str
    refunded_amount: int
    description: str | None
    provider: str | None
    provider_ref: str | None
    created_at: datetime
    updated_at: datetime


class PaymentDetail(PaymentOut):
    events: list[PaymentEventOut]
