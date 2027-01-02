"""Ports (Protocols) between use cases and adapters.

PROVISIONAL for the gateway and counter ports; the repository ports below are the Phase 2
contract. All methods are async and take or return domain types or `app/records.py` DTOs.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from types import TracebackType
from typing import Any, Protocol, Self
from uuid import UUID

from billing.app.catalog_spec import ModelEntry
from billing.app.events import OutboxEvent
from billing.app.invoice_doc import InvoiceDocument
from billing.app.records import (
    Begin,
    BillingAccount,
    ChangeRecord,
    ChangeStatus,
    CreditLot,
    InboxRow,
    InvoiceLineRecord,
    InvoiceRecord,
    Job,
    JobStatus,
    Membership,
    OrgInfo,
    OverrideRecord,
    PaymentRecord,
    PlanVersionRecord,
    RefundRecord,
    SubscriptionHistoryEntry,
    SubscriptionRecord,
    TopupRequest,
    UsageEventRecord,
    WalletRecord,
)
from billing.domain.catalog import (
    DenyReason,
    Interval,
    ModelGroup,
    OrgVariant,
    OwnerType,
    ReserveKind,
)
from billing.domain.entitlements import Entitlement
from billing.domain.ledger import LedgerTransaction
from billing.domain.money import Paise
from billing.domain.rating import PriceBook


class Clock(Protocol):
    def now(self) -> datetime:
        """Timezone-aware, UTC."""
        ...


class IdGenerator(Protocol):
    def new(self) -> UUID: ...


# --- email -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EmailMessage:
    to: str
    subject: str
    text: str
    html: str = ""
    attachments: tuple[tuple[str, str, bytes], ...] = ()  # (filename, content_type, bytes)
    headers: Mapping[str, str] = field(default_factory=dict)
    idempotency_key: str = ""  # a retried send keeps the same Message-ID


class EmailSender(Protocol):
    """Worker-only. Raises when the message could not be handed over (the job then retries)."""

    async def send(self, message: EmailMessage) -> None: ...


# --- payment gateway -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GatewayPlanSpec:
    """What ensure_plan needs. `notes` carries plan_code, version, interval and checksum."""

    name: str
    period: str  # monthly | yearly
    interval: int
    amount: Paise
    currency: str
    notes: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class GatewaySubscription:
    id: str
    plan_id: str
    status: str
    current_start: datetime | None
    current_end: datetime | None
    charge_at: datetime | None
    start_at: datetime | None
    paid_count: int
    notes: Mapping[str, str]
    short_url: str | None = None


@dataclass(frozen=True, slots=True)
class GatewayPayment:
    id: str
    amount: Paise
    currency: str
    status: str
    method: str | None
    fee: Paise | None
    tax: Paise | None  # the GST Razorpay charged on its fee
    order_id: str | None
    invoice_id: str | None
    subscription_id: str | None  # Razorpay payments carry no subscription id; see the adapter
    created_at: datetime
    notes: Mapping[str, str]
    raw: Mapping[str, Any]
    gateway: str = "razorpay"  # "simulator" for payments made by the payment simulator


@dataclass(frozen=True, slots=True)
class GatewayRefund:
    id: str
    payment_id: str
    amount: Paise
    status: str
    notes: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class SettlementItem:
    """One line of Razorpay's settlement reconciliation report."""

    entity_id: str  # payment id, or refund id
    kind: str  # payment | refund | transfer | adjustment
    amount: Paise  # the gross amount of the payment or refund
    credit: Paise  # what reached us (payments)
    debit: Paise  # what left us (refunds, adjustments)
    fee: Paise
    tax: Paise  # GST on the fee
    settled: bool
    settled_at: datetime | None
    settlement_id: str | None
    payment_id: str | None  # for refunds: the payment they belong to


@dataclass(frozen=True, slots=True)
class GatewayPaymentLink:
    id: str
    short_url: str
    status: str
    reference_id: str | None
    amount: Paise


@dataclass(frozen=True, slots=True)
class GatewayOrder:
    id: str
    amount: Paise
    status: str
    receipt: str | None
    notes: Mapping[str, str]


class PlanGateway(Protocol):
    kind: str  # fake | simulator | razorpay: which provider the plan ids it returns belong to

    async def ensure_plan(self, spec: GatewayPlanSpec) -> str:
        """Idempotent: returns the id of an existing plan with the same notes.checksum and
        notes.interval, and creates one only when there is none."""
        ...


class PaymentGateway(PlanGateway, Protocol):
    """Raises GatewayRejected on a 4xx and GatewayUnavailable once retries are exhausted."""

    async def create_subscription(
        self,
        plan_id: str,
        *,
        total_count: int,
        start_at: datetime | None,
        notes: Mapping[str, str],
        lookup_first: bool = False,
    ) -> GatewaySubscription:
        """Idempotent on notes["billing_ref"]: a retry after a timeout finds the subscription
        it already created. `lookup_first` makes the first attempt look too (crash recovery)."""
        ...

    async def fetch_subscription(self, subscription_id: str) -> GatewaySubscription: ...

    async def cancel_subscription(
        self, subscription_id: str, *, at_cycle_end: bool
    ) -> GatewaySubscription: ...

    async def fetch_payment(self, payment_id: str) -> GatewayPayment: ...

    async def list_subscription_payments(self, subscription_id: str) -> list[GatewayPayment]:
        """Captured payments of a subscription, newest first (through its invoices)."""
        ...

    async def refund_payment(
        self, payment_id: str, amount: Paise, *, notes: Mapping[str, str]
    ) -> GatewayRefund:
        """Idempotent on notes["refund_key"]."""
        ...

    async def fetch_refund(self, refund_id: str) -> GatewayRefund: ...

    async def create_order(
        self, amount: Paise, *, receipt: str, notes: Mapping[str, str]
    ) -> GatewayOrder:
        """A one-off payment (a wallet top-up). Idempotent on `receipt`."""
        ...

    async def fetch_order(self, order_id: str) -> GatewayOrder: ...

    async def create_payment_link(
        self,
        amount: Paise,
        *,
        description: str,
        customer_name: str,
        customer_email: str | None,
        reference_id: str,
        notes: Mapping[str, str],
    ) -> GatewayPaymentLink:
        """Idempotent on `reference_id`: asking again returns the link already made for it."""
        ...

    async def cancel_payment_link(self, link_id: str) -> None:
        """Close a payment link so it can no longer be paid. Cancelling twice is harmless."""
        ...

    async def list_settlement_items(self, day: date) -> list[SettlementItem]:
        """Razorpay's settlement reconciliation lines for the day they were settled."""
        ...

    async def list_payments(self, start: datetime, end: datetime) -> list[GatewayPayment]:
        """Captured payments created in [start, end)."""
        ...

    def verify_order_signature(self, order_id: str, payment_id: str, signature: str) -> bool: ...

    def verify_checkout_signature(
        self, payment_id: str, subscription_id: str, signature: str
    ) -> bool: ...

    def verify_webhook_signature(self, raw_body: bytes, signature: str) -> bool: ...


# --- Valkey counters -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReserveArgs:
    uid: UUID
    account: UUID | None
    plan_version_id: UUID
    idem_key: str
    kind: ReserveKind
    period: str  # "day" | "month": which IST counter hash the adapter picks (and its TTL)
    now: datetime
    mode: str  # "plan" | "payg"
    field: str
    limit: int
    best_limit: int
    price_paise: Paise
    hold_id: str
    hold_ttl: int
    no_credit_fast: int
    member_cap: int = -1  # an org's per-member monthly cap on its wallet, taxable paise (-1: none)


@dataclass(frozen=True, slots=True)
class ReserveResult:
    allowed: bool
    deny_reason: DenyReason | None
    field: str | None  # the counter field charged: a model group, "youtube" or "manim"
    hold_id: str | None
    price: Paise
    downgraded: bool
    total: int  # the counter total after this reservation (0 on a deny)


@dataclass(frozen=True, slots=True)
class Hold:
    hold_id: str
    user_id: UUID
    kind: ReserveKind
    group: ModelGroup | None
    mode: str
    price: Paise
    day_key: str
    billing_account_id: UUID | None
    plan_version_id: UUID
    expires_at: datetime | None


class Counters(Protocol):
    async def reserve(self, args: ReserveArgs) -> ReserveResult: ...

    async def rate_check(self, user_id: UUID, request_key: str, now: datetime, limit: int) -> bool:
        """Per-minute message limit: True = allowed and counted, False = over it (no count)."""
        ...

    async def rate_release(self, user_id: UUID, request_key: str, now: datetime) -> None:
        """Undo rate_check for a request that was refused afterwards for another reason."""
        ...

    async def commit(
        self,
        user_id: UUID,
        hold_id: str,
        charged: Paise,
        source_id: str,
        kind: ReserveKind,
        field: str,
        occurred_at: datetime,
    ) -> str:
        """`OK`, or `DUP` when this source_id was already committed."""
        ...

    async def release(self, user_id: UUID, hold_id: str, reason: str) -> bool:
        """False when the hold is already gone (committed or released)."""
        ...

    async def peek_hold(self, user_id: UUID, hold_id: str) -> Hold | None: ...

    async def day_counts(self, user_id: UUID, day: date) -> dict[str, int]: ...

    async def mark_user_deleted(self, user_id: UUID, now: datetime) -> None:
        """Remember that this user was deleted (their counters were wiped but their usage_events are
        kept)."""
        ...

    async def deleted_users(self, since: datetime) -> set[UUID]:
        """Users deleted at or after `since` (the reconciliation leaves them out of the counter
        comparison)."""
        ...

    async def erase_user(self, user_id: UUID) -> int:
        """Delete every Valkey key of the user (counters, holds, idempotency, thresholds); returns
        how many keys were removed."""
        ...

    async def day_counts_all(self, day: date) -> dict[UUID, dict[str, int]]:
        """Every user's counters for one IST day (a key scan: for the daily reconciliation)."""
        ...

    async def month_counts(self, user_id: UUID, now: datetime) -> dict[str, int]:
        """The IST month's counters (youtube videos) for the month `now` falls in."""
        ...

    async def wallet_credit(self, account: UUID, delta: int) -> None: ...

    async def wallet_sync(self, account: UUID, balance: int) -> bool: ...

    async def wallet_set_cap(self, account: UUID, cap: int | None) -> None: ...

    async def wallet_reset_mtd(self, account: UUID) -> None: ...

    async def wallet_get(self, account: UUID) -> dict[str, int]: ...

    async def set_once(self, key: str, ttl_seconds: int) -> bool:
        """SET NX with a TTL: True only for the first caller (threshold event guards)."""
        ...

    async def due_holds(self, now_unix: int, limit: int) -> list[tuple[UUID, str]]: ...

    async def open_holds(self) -> int: ...


class OrgDirectory(Protocol):
    """org-service as billing sees it. Raises OrgDirectoryUnavailable when it cannot be reached."""

    async def membership(self, user_id: UUID) -> Membership | None: ...

    async def org(self, org_id: UUID) -> OrgInfo | None: ...

    async def members(self, org_id: UUID) -> list[UUID]: ...

    async def forget_membership(self, user_id: UUID) -> None:
        """Drop any cached membership of the user (called when org.member.* arrives)."""
        ...


class EntitlementCache(Protocol):
    async def get(self, user_id: UUID) -> Entitlement | None: ...

    async def set(self, user_id: UUID, entitlement: Entitlement, ttl_seconds: int) -> None: ...

    async def delete(self, user_id: UUID) -> None:
        """Also announces the invalidation to other replicas."""
        ...

    def invalidations(self) -> AsyncIterator[UUID | None]:
        """User ids other replicas invalidated; None whenever the subscription is (re)made."""
        ...


# --- storage ---------------------------------------------------------------------------


class InvoiceRenderer(Protocol):
    async def render(self, doc: InvoiceDocument) -> bytes: ...


class ObjectStorage(Protocol):
    async def put(self, key: str, data: bytes, content_type: str) -> None: ...

    async def get(self, key: str) -> bytes | None:
        """The object's bytes, or None when there is no such object."""
        ...

    async def presigned_get(self, key: str, expires_s: int) -> str: ...


# --- repositories ----------------------------------------------------------------------


class AccountRepo(Protocol):
    async def get_by_owner(
        self, owner_type: OwnerType, owner_id: UUID
    ) -> BillingAccount | None: ...

    async def get_or_create(
        self, owner_type: OwnerType, owner_id: UUID, email: str | None = None
    ) -> BillingAccount: ...

    async def get(self, account_id: UUID) -> BillingAccount | None: ...

    async def update_checkout(
        self,
        account_id: UUID,
        *,
        state_code: str,
        email: str,
        legal_name: str | None,
        gstin: str | None,
    ) -> None:
        """Checkout always refreshes state and email; name and GSTIN only when given."""
        ...

    async def set_blocked(self, account_id: UUID, reason: str | None, now: datetime) -> None:
        """Block (reason given) or unblock (reason None) the account."""
        ...

    async def anonymise(self, account_id: UUID) -> None:
        """Email, legal name and gateway customer id removed; state code and GSTIN kept."""
        ...

    async def set_state_code(self, account_id: UUID, code: str) -> None: ...

    async def update_profile(
        self,
        account_id: UUID,
        *,
        email: str,
        state_code: str,
        gstin: str | None,
        legal_name: str | None,
    ) -> None: ...

    async def set_gstin(
        self, account_id: UUID, gstin: str | None, legal_name: str | None
    ) -> None: ...


class PlanRepo(Protocol):
    async def by_id(self, plan_version_id: UUID) -> PlanVersionRecord | None: ...

    async def current(
        self, plan_code: str, variant: OrgVariant | None
    ) -> PlanVersionRecord | None: ...

    async def all_current(self) -> Sequence[PlanVersionRecord]: ...

    async def insert_version(self, record: PlanVersionRecord) -> None: ...

    async def retire(self, plan_version_id: UUID, at: datetime) -> None: ...

    async def list_models(self) -> list[ModelEntry]: ...

    async def sync_models(self, entries: Sequence[ModelEntry]) -> int:
        """Make the models table equal `entries`; returns rows added, changed or removed."""
        ...

    async def set_gateway_plan_ids(
        self,
        plan_version_id: UUID,
        month: str | None,
        year: str | None,
        gateway_kind: str | None = None,
    ) -> None: ...


class PricingRepo(Protocol):
    """Implemented in Phase 3."""

    async def price_book_at(self, ts: datetime) -> PriceBook: ...

    async def fx_at(self, ts: datetime) -> Decimal: ...

    async def model_groups_at(self, ts: datetime) -> dict[str, ModelGroup]:
        """model id -> its group, for the prices effective at `ts`."""
        ...

    async def add_model_price(
        self,
        *,
        model: str,
        provider: str,
        model_group: ModelGroup,
        input_usd_per_m: Decimal,
        cached_input_usd_per_m: Decimal | None,
        output_usd_per_m: Decimal,
        effective_from: datetime,
    ) -> None: ...

    async def add_fx_rate(self, effective_from: date, usd_inr: Decimal, source: str) -> None: ...


class SubscriptionRepo(Protocol):
    async def get(self, subscription_id: UUID) -> SubscriptionRecord | None: ...

    async def lock(self, subscription_id: UUID) -> SubscriptionRecord | None:
        """SELECT ... FOR UPDATE."""
        ...

    async def lock_by_gateway_id(self, gateway_subscription_id: str) -> SubscriptionRecord | None:
        """Matches the current or the next mandate; locks the row."""
        ...

    async def live_for_account(self, billing_account_id: UUID) -> SubscriptionRecord | None: ...

    async def find_reusable_incomplete(
        self,
        billing_account_id: UUID,
        plan_version_id: UUID,
        interval: Interval,
        created_after: datetime,
    ) -> SubscriptionRecord | None: ...

    async def list_incomplete_before(
        self, cutoff: datetime, limit: int
    ) -> Sequence[SubscriptionRecord]:
        """`incomplete` subscriptions created before `cutoff`, oldest first."""
        ...

    async def list_grace_due(self, now: datetime, limit: int) -> Sequence[SubscriptionRecord]:
        """`past_due` with grace_until <= now."""
        ...

    async def list_cancelling_due(self, now: datetime, limit: int) -> Sequence[SubscriptionRecord]:
        """`cancelling` with current_period_end <= now."""
        ...

    async def list_stale_live(self, cutoff: datetime, limit: int) -> Sequence[SubscriptionRecord]:
        """active, past_due or suspended whose period ended before `cutoff`, oldest first."""
        ...

    async def list_renewing(
        self, start: datetime, end: datetime, limit: int
    ) -> Sequence[SubscriptionRecord]:
        """`active` subscriptions whose period ends in [start, end)."""
        ...

    async def list_invoice_mode_due(
        self, horizon: datetime, limit: int
    ) -> Sequence[SubscriptionRecord]:
        """Invoice-mode subscriptions that are active, past due or suspended and whose period ends
        before `horizon`."""
        ...

    async def list_open_for_account(self, billing_account_id: UUID) -> Sequence[SubscriptionRecord]:
        """Every subscription of the account that has not ended."""
        ...

    async def list_live_yearly(self) -> Sequence[SubscriptionRecord]:
        """Yearly subscriptions in a status that grants the plan."""
        ...

    async def count_live_for_plan(self, plan_code: str) -> int:
        """Subscriptions on any version of the plan that are active, past_due, suspended or
        cancelling."""
        ...

    async def insert(self, record: SubscriptionRecord) -> None: ...

    async def save(self, record: SubscriptionRecord) -> SubscriptionRecord:
        """Compare-and-swap on lock_version; raises StaleRecord on a mismatch."""
        ...

    async def append_history(self, entry: SubscriptionHistoryEntry) -> None: ...


class OverrideRepo(Protocol):
    async def active_for(
        self, owner_type: OwnerType, owner_id: UUID, now: datetime
    ) -> Sequence[OverrideRecord]: ...

    async def insert(self, record: OverrideRecord) -> None: ...

    async def end(self, override_id: UUID, now: datetime) -> None: ...

    async def get(self, override_id: UUID) -> OverrideRecord | None: ...


class UsageRepo(Protocol):
    async def insert(self, record: UsageEventRecord) -> bool:
        """False when the (kind, source_id, occurred_at) key already exists."""
        ...

    async def counts_for_day(self, user_id: UUID, ist_day: date) -> dict[ModelGroup, int]: ...

    async def counts_by_user_for_day(
        self, ist_day: date, *, reserved: bool | None = None
    ) -> dict[UUID, dict[str, int]]:
        """Committed usage of one IST day per user, by counter field (a model group, or manim)."""
        ...

    async def youtube_counts_for_month(self, year: int, month: int) -> dict[UUID, int]: ...

    async def rollup_day(self, ist_day: date) -> int:
        """Recompute that IST day's usage_daily rows; returns the number of rows written."""
        ...


class PaymentRepo(Protocol):
    async def insert(self, record: PaymentRecord) -> bool: ...

    async def by_gateway_id(self, gateway_payment_id: str) -> PaymentRecord | None: ...

    async def get(self, payment_id: UUID) -> PaymentRecord | None: ...

    async def seat_payments(self, subscription_id: UUID) -> list[PaymentRecord]: ...

    async def latest_for_subscription(self, subscription_id: UUID) -> PaymentRecord | None:
        """The most recent captured (or part-refunded) payment of a subscription."""
        ...

    async def mark_refunded(self, payment_id: UUID, total_refunded: Paise) -> None: ...


class RefundRepo(Protocol):
    async def insert(self, record: RefundRecord) -> bool:
        """False when that gateway refund is already recorded."""
        ...

    async def by_gateway_id(self, gateway_refund_id: str) -> RefundRecord | None: ...

    async def set_status(self, gateway_refund_id: str, status: str) -> bool:
        """False when we have no such refund."""
        ...

    async def total_for_payment(self, payment_id: UUID) -> Paise:
        """Sum of the refunds recorded for a payment, whatever their status except failed."""
        ...


class ChangeRepo(Protocol):
    async def insert(self, record: ChangeRecord) -> None: ...

    async def get(self, change_id: UUID) -> ChangeRecord | None: ...

    async def by_gateway_id(self, gateway_subscription_id: str) -> ChangeRecord | None: ...

    async def open_for_subscription(self, subscription_id: UUID) -> ChangeRecord | None:
        """The one `pending` or `authorised` change, if any."""
        ...

    async def set_status(self, change_id: UUID, status: ChangeStatus) -> None: ...

    async def list_pending_before(self, cutoff: datetime, limit: int) -> Sequence[ChangeRecord]: ...


class InvoiceRepo(Protocol):
    async def allocate_number(self, series: str, financial_year: str) -> str: ...

    async def insert(self, invoice: InvoiceRecord, lines: Sequence[InvoiceLineRecord]) -> None: ...

    async def set_pdf(self, invoice_id: UUID, object_key: str) -> bool:
        """False when the invoice already has a PDF (only the first render counts)."""
        ...

    async def lines(self, invoice_id: UUID) -> list[InvoiceLineRecord]: ...

    async def without_pdf(self, limit: int) -> list[UUID]:
        """Ids of invoices and credit notes whose PDF has not been rendered, oldest first."""
        ...

    async def for_account(self, billing_account_id: UUID, limit: int) -> list[InvoiceRecord]:
        """Invoices and credit notes of an account, newest first."""
        ...

    async def get(self, invoice_id: UUID) -> InvoiceRecord | None: ...

    async def mark_paid(self, invoice_id: UUID, payment_id: UUID | None = None) -> None: ...

    async def set_payment_link(self, invoice_id: UUID, link_id: str, url: str) -> None: ...

    async def by_payment_link(self, link_id: str) -> InvoiceRecord | None: ...

    async def for_period(
        self, subscription_id: UUID, period_start: datetime
    ) -> InvoiceRecord | None:
        """The (non true-up) invoice of a subscription for the period starting then."""
        ...

    async def unpaid_for_subscription(self, subscription_id: UUID) -> list[InvoiceRecord]:
        """Issued, unpaid invoices of a subscription, oldest period first."""
        ...

    async def credited_taxable(self, payment_id: UUID) -> Paise:
        """Taxable value of the credit notes issued against a payment."""
        ...

    async def credit_notes_for_payment(self, payment_id: UUID) -> list[InvoiceRecord]:
        """Credit notes issued against a payment, newest first."""
        ...

    async def by_payment(self, payment_id: UUID) -> InvoiceRecord | None:
        """The tax invoice (or bill of supply) issued for a payment; never a credit note."""
        ...


class LedgerRepo(Protocol):
    async def post(
        self, tx: LedgerTransaction, ref_type: str, ref_id: str, occurred_at: datetime
    ) -> bool:
        """False when the idempotency key already exists."""
        ...

    async def balance(self, code: str) -> int: ...

    async def recognised_for_payment(self, payment_id: UUID) -> int:
        """Taxable value of a payment already moved out of deferred revenue (monthly slices and a
        release), as a positive number."""
        ...

    async def lock_balance(self, code: str) -> int: ...


class StorageUsage(Protocol):
    async def bytes_used(self, user_id: UUID) -> int:
        """Bytes the user stores (file-service). Raises when it cannot be asked."""
        ...


class TopupRepo(Protocol):
    async def insert(self, request: TopupRequest) -> None: ...

    async def get(self, request_id: UUID, *, lock: bool = False) -> TopupRequest | None: ...

    async def by_link(self, link_id: str, *, lock: bool = False) -> TopupRequest | None: ...

    async def set_link(self, request_id: UUID, link_id: str) -> None: ...

    async def mark_paid(self, request_id: UUID, payment_id: UUID) -> None: ...

    async def cancel(self, request_id: UUID) -> None: ...


class WalletRepo(Protocol):
    async def get(self, account_id: UUID) -> WalletRecord | None: ...

    async def ensure(self, account_id: UUID) -> WalletRecord: ...

    async def set_cap(self, account_id: UUID, cap: Paise | None) -> None: ...

    async def balance(self, account_id: UUID, *, lock: bool = False) -> int:
        """Spendable value in taxable paise."""
        ...

    async def add_lot(self, lot: CreditLot) -> None: ...

    async def lots(self, ledger_account_id: UUID) -> Sequence[CreditLot]:
        """Lots with value left, earliest expiry first."""
        ...

    async def debit(
        self,
        account_id: UUID,
        price_incl_gst: Paise,
        key: str,
        now: datetime,
        *,
        registered: bool = True,
    ) -> int:
        """Pay for usage from credits, earliest-expiring lots first. Returns the paise taken:
        taxable when GST registered; the full price when not (top-ups are credited gross)."""
        ...

    async def expired_lots(self, now: datetime, limit: int) -> Sequence[tuple[UUID, CreditLot]]: ...

    async def expire(self, account_id: UUID, lot_id: UUID, now: datetime) -> int: ...

    async def lots_expiring_between(
        self, start: datetime, end: datetime
    ) -> Sequence[tuple[UUID, CreditLot]]: ...

    async def all_balances(self) -> dict[UUID, int]: ...

    async def user_wallets(self) -> list[tuple[UUID, UUID]]:
        """(billing account id, user id) of every individual's wallet."""
        ...

    async def transactions(self, account_id: UUID, limit: int) -> list[dict[str, Any]]: ...


class Publisher(Protocol):
    async def enqueue(self, event: OutboxEvent) -> None:
        """Write to the outbox inside the current unit of work."""
        ...


class ProcessedEventRepo(Protocol):
    async def claim(self, consumer: str, event_id: str) -> bool:
        """True if this call claimed the event, False if it was already processed."""
        ...


class IdempotencyRepo(Protocol):
    async def begin(self, scope: str, key: str, request_hash: str, lock_seconds: int) -> Begin: ...

    async def complete(self, scope: str, key: str, status: int, body: Any) -> None: ...

    async def release(self, scope: str, key: str) -> None:
        """Forget an unfinished key (the handler failed with a 5xx) so the client can retry."""
        ...


class WebhookInboxRepo(Protocol):
    async def store(
        self, gateway: str, event_id: str, event_type: str, payload: Mapping[str, Any]
    ) -> bool: ...

    async def claim_due(self, limit: int, lease_seconds: int, now: datetime) -> list[InboxRow]:
        """`received` rows due at `now` (FOR UPDATE SKIP LOCKED); their next_try_at moves
        `lease_seconds` ahead, so another replica leaves them alone while this one works."""
        ...

    async def mark(self, row_id: int, status: str) -> None:
        """`processed` or `ignored`."""
        ...

    async def record_failure(
        self, row_id: int, error: str, now: datetime, max_attempts: int
    ) -> str:
        """attempts += 1; retry at now + min(30 s * 2**(attempts-1), 1 h); `failed` once
        attempts reach max_attempts. Returns the new status."""
        ...


class JobRepo(Protocol):
    async def enqueue(
        self,
        kind: str,
        payload: Mapping[str, Any],
        run_at: datetime,
        dedupe_key: str | None,
        max_attempts: int | None = None,
    ) -> bool: ...

    async def claim(self, limit: int, lock_seconds: int, now: datetime) -> list[Job]:
        """Queued jobs due at `now` become running and locked (FOR UPDATE SKIP LOCKED)."""
        ...

    async def complete(self, job_id: int) -> None: ...

    async def exists(self, dedupe_key: str) -> bool:
        """Whether a job with this dedupe key was ever queued."""
        ...

    async def fail(self, job_id: int, error: str, now: datetime) -> JobStatus:
        """Requeue with run_at = now + min(2**attempts, 3600) s, or `dead` at max_attempts."""
        ...

    async def reap(self, now: datetime) -> int:
        """Requeue running jobs whose lock expired; returns how many."""
        ...


class CatalogRepo(Protocol):
    """Catalog drafts and the published catalog."""

    async def get_active(self) -> dict[str, Any] | None: ...

    async def set_active(
        self, catalog: dict[str, Any], version: str, draft_id: UUID, actor: UUID, at: datetime
    ) -> None: ...

    async def insert_draft(
        self,
        draft_id: UUID,
        based_on: str,
        catalog: dict[str, Any],
        note: str,
        diff: dict[str, Any],
        impact: dict[str, Any],
        warnings: list[str],
        actor: UUID,
    ) -> None: ...

    async def get_draft(self, draft_id: UUID, *, lock: bool = False) -> dict[str, Any] | None: ...

    async def list_drafts(self, limit: int = 50) -> list[dict[str, Any]]: ...

    async def mark_published(
        self, draft_id: UUID, actor: UUID, reason: str, at: datetime
    ) -> None: ...

    async def plan_version_history(self) -> list[dict[str, Any]]: ...

    async def last_audit_id(self) -> int: ...

    async def limits_only_audits_after(self, audit_id: int) -> list[dict[str, Any]]: ...


class AdminRepo(Protocol):
    """Read models for the admin console and the user's own views: JSON-ready rows."""

    async def model_price_history(self) -> list[dict[str, Any]]: ...

    async def fx_rate_history(self) -> list[dict[str, Any]]: ...

    async def overrides_for(self, account_id: UUID) -> list[dict[str, Any]]: ...

    async def search_accounts(self, q: str, limit: int = 50) -> list[dict[str, Any]]: ...

    async def account_detail(
        self, account_id: UUID, month_start: datetime, month_end: datetime
    ) -> dict[str, Any] | None: ...

    async def costs(self, start: datetime, end: datetime, by: str) -> list[dict[str, Any]]: ...

    async def provider_costs_between(
        self, start: datetime, end: datetime
    ) -> list[dict[str, Any]]: ...

    async def analytics(self, today: date, days: int) -> dict[str, Any]: ...

    async def latest_reconciliation(self, run_date: date) -> list[dict[str, Any]]: ...

    async def daily_usage(self, user_id: UUID, start: date, end: date) -> list[dict[str, Any]]: ...

    async def account_usage(
        self, billing_account_id: UUID, start: date, end: date
    ) -> list[dict[str, Any]]: ...

    async def audit_row(self, audit_id: int) -> dict[str, Any] | None: ...

    async def repoint_plan_version(self, old: UUID, new: UUID) -> list[dict[str, Any]]: ...

    async def gauge_counts(
        self,
    ) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
        """(webhook inbox rows by status, subscriptions by (plan code, status))."""
        ...

    async def payments_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]: ...

    async def clearing_charged_between(self, start: datetime, end: datetime) -> int: ...

    async def ledger_integrity(self) -> dict[str, Any]: ...

    async def imported_provider_costs(self, day: date) -> dict[str, int]: ...

    async def upsert_provider_cost(
        self, provider: str, day: date, cost_micro_inr: int, source: str
    ) -> None: ...

    async def record_reconciliation(
        self, run_date: date, check: str, status: str, difference: int, details: dict[str, Any]
    ) -> None: ...


class HousekeepingRepo(Protocol):
    async def prune(self, now: datetime) -> dict[str, int]:
        """Delete what has outlived its retention window; returns rows removed per table."""
        ...


class AuditRepo(Protocol):
    async def record(
        self,
        actor_id: UUID,
        action: str,
        target_type: str,
        target_id: str,
        reason: str,
        before: Mapping[str, Any] | None,
        after: Mapping[str, Any] | None,
    ) -> None: ...


class UnitOfWork(Protocol):
    @property
    def accounts(self) -> AccountRepo: ...

    @property
    def plans(self) -> PlanRepo: ...

    @property
    def pricing(self) -> PricingRepo: ...

    @property
    def subscriptions(self) -> SubscriptionRepo: ...

    @property
    def overrides(self) -> OverrideRepo: ...

    @property
    def usage(self) -> UsageRepo: ...

    @property
    def payments(self) -> PaymentRepo: ...

    @property
    def refunds(self) -> RefundRepo: ...

    @property
    def changes(self) -> ChangeRepo: ...

    @property
    def invoices(self) -> InvoiceRepo: ...

    @property
    def ledger(self) -> LedgerRepo: ...

    @property
    def wallets(self) -> WalletRepo: ...

    @property
    def topups(self) -> TopupRepo: ...

    @property
    def publisher(self) -> Publisher: ...

    @property
    def processed(self) -> ProcessedEventRepo: ...

    @property
    def idempotency(self) -> IdempotencyRepo: ...

    @property
    def inbox(self) -> WebhookInboxRepo: ...

    @property
    def jobs(self) -> JobRepo: ...

    @property
    def audit(self) -> AuditRepo: ...

    @property
    def housekeeping(self) -> HousekeepingRepo: ...

    @property
    def admin(self) -> AdminRepo: ...

    @property
    def catalog(self) -> CatalogRepo: ...

    def after_commit(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Run `callback` once the transaction has committed; dropped on rollback. A callback
        that raises is logged and does not undo the commit."""
        ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...
