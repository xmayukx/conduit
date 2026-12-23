from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Currencies Conduit accepts. There is no conversion: each payment, and later each ledger
# transaction, stays in its own currency. Add a code here only after a provider has
# been tried with it.
SUPPORTED_CURRENCIES = ("INR", "USD")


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
        v = v.upper()
        if v not in SUPPORTED_CURRENCIES:
            raise ValueError(f"currency must be one of {', '.join(SUPPORTED_CURRENCIES)}")
        return v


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


class LedgerEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    account: str
    side: str
    amount: int


class LedgerTransactionOut(BaseModel):
    id: int
    kind: str
    created_at: datetime
    entries: list[LedgerEntryOut]


class AccountTotalOut(BaseModel):
    account: str
    debit: int
    credit: int


class LedgerOut(BaseModel):
    payment_id: str
    currency: str
    transactions: list[LedgerTransactionOut]
    totals: list[AccountTotalOut]


class ProviderHealthOut(BaseModel):
    name: str
    currencies: list[str]
    circuit: str  # closed | open | half_open
    retry_after_seconds: int
    window_seconds: int
    calls: int
    failures: int
    success_rate: float | None  # None when there were no calls in the window
    avg_latency_ms: int | None


class ProviderControl(BaseModel):
    down: bool | None = None
    failure_rate: float | None = Field(default=None, ge=0, le=1)
    latency_ms: int | None = Field(default=None, ge=0, le=30_000)


class PaymentPage(BaseModel):
    items: list[PaymentOut]
    total: int
    limit: int
    offset: int


class CurrencySummary(BaseModel):
    """Money in one currency. Currencies are never added together."""

    currency: str
    payments: int
    captured_count: int
    volume: int  # gross amount of captured payments, minor units
    refunded: int
    net: int  # volume - refunded
    failed: int
    success_rate: float | None  # authorized-or-better / (that + failed); None if neither


class SummaryOut(BaseModel):
    hours: int
    since: datetime
    currencies: list[CurrencySummary]
    failovers: int  # payments that only succeeded because another provider took over
    reconciliation_open: int


class FindingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    provider: str
    kind: str
    payment_id: str | None
    reference: str | None
    expected: str
    actual: str
    detail: str
    status: str
    first_run_id: int
    last_run_id: int
    created_at: datetime
    updated_at: datetime
    reviewed_at: datetime | None


class FindingPage(BaseModel):
    items: list[FindingOut]
    total: int
    limit: int
    offset: int


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    provider: str
    status: str
    window_start: datetime
    window_end: datetime
    started_at: datetime
    finished_at: datetime | None
    error: str | None
    records_seen: int
    payments_checked: int
    findings_open: int


class ReconciliationSummary(BaseModel):
    open: int
    reviewed: int
    by_kind: dict[str, int]  # open findings only
    last_runs: list[RunOut]  # the latest run of each provider


class RunRequest(BaseModel):
    providers: list[str] | None = Field(default=None, description="Omit to check every provider")


class RunResultOut(BaseModel):
    run_id: int | None
    provider: str
    status: str  # ok | failed | skipped
    records_seen: int
    payments_checked: int
    findings_open: int
    error: str | None
