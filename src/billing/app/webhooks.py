"""Gateway events -> triggers. `derive` is pure; `EventApplier` is the one path the webhook
processor, `checkout/verify` and `checkout.reconcile` all go through."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID

import structlog

from billing.app.billing_emails import enqueue_email
from billing.app.charges import record_charge
from billing.app.config import BillingContext
from billing.app.effects import GATEWAY_CANCEL, REFUND_ISSUE, EffectContext
from billing.app.org_billing import settle_invoice
from billing.app.org_topups import apply_org_topup
from billing.app.ports import (
    GatewayOrder,
    GatewayPayment,
    GatewayRefund,
    GatewaySubscription,
    UnitOfWork,
)
from billing.app.records import ChangeKind, ChangeRecord, ChangeStatus, SubscriptionRecord
from billing.app.revenue import release_deferred
from billing.app.transitions import IllegalTransition, apply_transition
from billing.app.wallet import apply_topup
from billing.domain.catalog import Interval
from billing.domain.subscription import (
    AuthorisationTimedOut,
    CancelledExternally,
    ChargeCaptured,
    ChargeFailed,
    DowngradeScheduled,
    GatewayHalted,
    NextMandateCharged,
    NextMandateFailed,
    Resumed,
    SubscriptionState,
    SubStatus,
    Trigger,
    UpgradeCharged,
)
from billing.observability import (
    REFUND_FAILED,
    WEBHOOK_UNEXPECTED,
)

log = structlog.get_logger()

PROCESSED = "processed"
IGNORED = "ignored"


class Role(StrEnum):
    CURRENT = "current"
    NEXT = "next"
    CHANGE = "change"


@dataclass(frozen=True, slots=True)
class GatewayEvent:
    """An event with the Razorpay entities already fetched (outside any transaction)."""

    event_id: str
    type: str
    subscription: GatewaySubscription | None = None  # fetched fresh
    snapshot: GatewaySubscription | None = None  # as embedded in the webhook body
    payment: GatewayPayment | None = None
    refund: GatewayRefund | None = None
    payment_link_id: str | None = None
    order: GatewayOrder | None = None


@dataclass(frozen=True, slots=True)
class Derivation:
    triggers: tuple[Trigger, ...] = ()
    change_status: ChangeStatus | None = None  # applies once the triggers did
    unexpected: bool = False
    # `subscription.charged` only: what the payment, invoice and ledger are for
    charge_plan_version_id: UUID | None = None
    charge_interval: Interval | None = None
    charge_purpose: str = "subscription"
    period: tuple[datetime, datetime] | None = None
    reasons: tuple[str, ...] = field(default=(), compare=False)


_FAILED_OK = {"subscription.pending": {"pending", "halted", "paused"}}


def role_of(state: SubscriptionState, mandate_id: str, change: ChangeRecord | None) -> Role | None:
    if state.gateway_subscription_id == mandate_id:
        return Role.CURRENT
    if state.next_gateway_subscription_id == mandate_id:
        return Role.NEXT
    if change is not None and change.gateway_subscription_id == mandate_id:
        return Role.CHANGE
    return None


def _authorise(change: ChangeRecord) -> Trigger | None:
    if change.kind is ChangeKind.DOWNGRADE:
        return DowngradeScheduled(
            change.new_plan_version_id, change.gateway_subscription_id, change.new_interval
        )
    if change.kind is ChangeKind.RESUME:
        return Resumed(change.gateway_subscription_id)
    return None


def derive(
    event: GatewayEvent,
    state: SubscriptionState,
    role: Role,
    change: ChangeRecord | None,
) -> Derivation:
    """The trigger table of the LLD, one branch per row."""
    kind = event.type
    fresh_status = event.subscription.status if event.subscription else None

    if kind == "subscription.authenticated":
        if (
            role is Role.CHANGE
            and change is not None
            and change.status is ChangeStatus.PENDING
            and (trig := _authorise(change)) is not None
        ):
            return Derivation((trig,), ChangeStatus.AUTHORISED)
        return Derivation()
    if kind == "subscription.activated":
        return Derivation()

    if kind == "subscription.charged":
        return _derive_charged(event, state, role, change)

    if kind in ("subscription.pending", "subscription.paused"):
        if role not in (Role.CURRENT, Role.NEXT):
            return Derivation()
        allowed = _FAILED_OK.get(kind, {"paused"})
        if fresh_status not in allowed:  # a later event already moved Razorpay on
            return Derivation(reasons=("stale",))
        if role is Role.NEXT:  # the first charge of a downgrade or resume mandate failed
            return Derivation((NextMandateFailed(),))
        return Derivation((ChargeFailed(),))

    if kind == "subscription.halted":
        if fresh_status != "halted":
            return Derivation()
        if role is Role.CURRENT:
            if state.status is SubStatus.ACTIVE:  # the `pending` event never reached us
                return Derivation((ChargeFailed(), GatewayHalted()))
            return Derivation((GatewayHalted(),))
        if role is Role.NEXT:  # the next mandate took over, failed, and Razorpay gave up
            return Derivation((NextMandateFailed(), GatewayHalted()))
        return Derivation()

    if kind == "subscription.cancelled":
        if role is not Role.CURRENT or fresh_status != "cancelled":
            return Derivation()
        if state.next_gateway_subscription_id is not None:
            return Derivation(reasons=("mandate swap",))  # the old mandate ending is the swap
        return Derivation((CancelledExternally(),))

    if kind in ("subscription.completed", "subscription.expired"):
        return Derivation(unexpected=role is Role.CURRENT)

    return Derivation()


def _derive_charged(
    event: GatewayEvent, state: SubscriptionState, role: Role, change: ChangeRecord | None
) -> Derivation:
    if event.payment is None:
        raise ValueError("subscription.charged without a payment")
    src = event.snapshot or event.subscription
    if src is None or src.current_start is None or src.current_end is None:
        raise ValueError("subscription.charged without a billing period")
    start, end = src.current_start, src.current_end
    amount = event.payment.amount

    if role is Role.CURRENT:
        return Derivation(
            (ChargeCaptured(start, end, amount),),
            charge_plan_version_id=state.plan_version_id,
            charge_interval=state.interval,
            period=(start, end),
        )
    if role is Role.NEXT:
        return Derivation(
            (NextMandateCharged(start, end, amount),),
            ChangeStatus.APPLIED if change is not None else None,
            charge_plan_version_id=state.pending_plan_version_id or state.plan_version_id,
            charge_interval=state.pending_interval or state.interval,
            period=(start, end),
        )
    assert change is not None
    plan = dict(
        charge_plan_version_id=change.new_plan_version_id,
        charge_interval=change.new_interval,
        period=(start, end),
    )
    if change.status in (ChangeStatus.APPLIED, ChangeStatus.ABANDONED):
        # money arrived on a mandate we no longer track: record it, change nothing
        return Derivation(reasons=("dead change",), **plan)  # type: ignore[arg-type]
    if change.kind is ChangeKind.UPGRADE:
        return Derivation(
            (
                UpgradeCharged(
                    change.new_plan_version_id,
                    change.gateway_subscription_id,
                    start,
                    end,
                    amount,
                    change.new_interval,
                ),
            ),
            ChangeStatus.APPLIED,
            charge_purpose="upgrade",
            **plan,  # type: ignore[arg-type]
        )
    # downgrade / resume whose `authenticated` event has not been seen yet: do both steps
    auth = _authorise(change)
    assert auth is not None
    triggers: tuple[Trigger, ...] = (auth, NextMandateCharged(start, end, amount))
    return Derivation(triggers, ChangeStatus.APPLIED, **plan)  # type: ignore[arg-type]


class EventApplier:
    def __init__(self, bctx: BillingContext) -> None:
        self._b = bctx

    async def apply_gateway_event(self, event: GatewayEvent) -> str:
        """Own transaction. Used by checkout/verify and checkout.reconcile."""
        async with self._b.uow_factory() as uow:
            return await self.apply(uow, event)

    async def apply(self, uow: UnitOfWork, event: GatewayEvent) -> str:
        """Inside the caller's transaction. Returns `processed` or `ignored`."""
        if event.type.startswith("refund."):
            return await self._apply_refund(uow, event)
        if event.type == "payment.captured" and event.order is not None:
            if event.payment is None:
                return IGNORED
            return (
                PROCESSED
                if await apply_topup(uow, self._b, event.payment, event.order)
                else IGNORED
            )
        if event.type == "payment_link.paid":
            return await self._apply_link_paid(uow, event)
        if event.subscription is None:
            return IGNORED
        mandate = event.subscription.id
        change = await uow.changes.by_gateway_id(mandate)
        sub = await uow.subscriptions.lock_by_gateway_id(mandate)
        if sub is None and change is not None:
            sub = await uow.subscriptions.lock(change.subscription_id)
        if sub is None:
            log.info("webhook_unknown_mandate", mandate=mandate, gateway_event=event.type)
            return IGNORED
        role = role_of(sub.state, mandate, change)
        if role is None:
            return IGNORED

        d = derive(event, sub.state, role, change)
        if d.unexpected:
            WEBHOOK_UNEXPECTED.labels(event_type=event.type).inc()
            log.error("webhook_unexpected", gateway_event=event.type, subscription_id=str(sub.id))
            return IGNORED

        effect_ctx = EffectContext(
            failed_payment=event.payment,
            next_retry_at=event.subscription.charge_at,
            refund_payment_id=change.refund_payment_id if change else None,
            refund_key=f"upgrade:{change.id}" if change else None,
        )
        if event.type == "subscription.charged":
            assert event.payment is not None and d.period is not None
            assert d.charge_plan_version_id is not None and d.charge_interval is not None
            plan = await uow.plans.by_id(d.charge_plan_version_id)
            assert plan is not None
            recorded = await record_charge(
                uow,
                sub,
                event.payment,
                d.period[0],
                d.period[1],
                d.charge_interval,
                sub.seats,
                plan_code=plan.plan.plan_code,
                config=self._b.config,
                ids=self._b.ids,
                purpose=d.charge_purpose,
            )
            if not recorded:  # applied before (verify, reconcile or a redelivery)
                return PROCESSED
            if sub.state.status is SubStatus.INCOMPLETE:
                live = await uow.subscriptions.live_for_account(sub.billing_account_id)
                if live is not None:  # a second checkout of this account was paid first
                    await self._return_charge(uow, sub, event, d.charge_interval)
                    await apply_transition(
                        uow, self._b, sub, AuthorisationTimedOut(), cause_ref=event.event_id
                    )
                    return PROCESSED
            if not d.triggers:  # money on a mandate we no longer track buys nothing
                await self._return_charge(uow, sub, event, d.charge_interval)
                return PROCESSED

        if not d.triggers:
            return IGNORED
        applied = False
        was_incomplete = sub.state.status is SubStatus.INCOMPLETE
        for trigger in d.triggers:
            try:
                sub = await apply_transition(
                    uow, self._b, sub, trigger, cause_ref=event.event_id, ctx=effect_ctx
                )
                applied = True
            except IllegalTransition as exc:
                log.info(
                    "stale_webhook_ignored",
                    gateway_event=event.type,
                    status=sub.state.status.value,
                    trigger=exc.trigger_name,
                )
                if event.type == "subscription.charged":
                    log.warning(
                        "charge_without_transition",
                        subscription_id=str(sub.id),
                        payment_id=event.payment.id if event.payment else None,
                    )
                    if not applied:
                        assert d.charge_interval is not None
                        await self._return_charge(uow, sub, event, d.charge_interval)
                break
        if applied and was_incomplete and sub.state.status is SubStatus.ACTIVE:
            await self._close_other_checkouts(uow, sub, event.event_id)
        if applied and change is not None and d.change_status is not None:
            await uow.changes.set_status(change.id, d.change_status)
        if (
            applied
            and d.charge_purpose == "upgrade"
            and change is not None
            and change.refund_payment_id is not None
            and not await uow.jobs.exists(f"{REFUND_ISSUE}:upgrade:{change.id}")
        ):
            # nothing is being refunded (the old period was used up): the old payment is earned
            old = await uow.payments.get(change.refund_payment_id)
            if old is not None:
                await release_deferred(uow, old, self._b.clock.now())
        return PROCESSED

    async def _return_charge(
        self, uow: UnitOfWork, sub: SubscriptionRecord, event: GatewayEvent, interval: Interval
    ) -> None:
        """A captured charge that gives the customer nothing (it is already recorded, with its
        invoice): stop the mandate so it cannot charge again, and refund it in full."""
        assert event.payment is not None and event.subscription is not None
        payment = await uow.payments.by_gateway_id(event.payment.id)
        assert payment is not None
        now = self._b.clock.now()
        mandate = event.subscription.id
        await uow.jobs.enqueue(
            GATEWAY_CANCEL,
            {"gateway_subscription_id": mandate, "at_cycle_end": False},
            now,
            f"{GATEWAY_CANCEL}:{mandate}:0",
        )
        key = f"unused:{event.payment.id}"
        await uow.jobs.enqueue(
            REFUND_ISSUE,
            {
                "subscription_id": str(sub.id),
                "payment_id": str(payment.id),
                "amount": int(payment.amount_paise),
                "reason": "unused_charge",
                "refund_key": key,
                "interval": interval.value,
            },
            now,
            f"{REFUND_ISSUE}:{key}",
        )
        log.warning(
            "unused_charge_refunded",
            subscription_id=str(sub.id),
            payment_id=event.payment.id,
            status=sub.state.status.value,
        )

    async def _close_other_checkouts(
        self, uow: UnitOfWork, paid: SubscriptionRecord, cause_ref: str
    ) -> None:
        """One checkout was paid: the account's other unpaid ones must not be approved later."""
        for other in await uow.subscriptions.list_open_for_account(paid.billing_account_id):
            if other.id == paid.id or other.state.status is not SubStatus.INCOMPLETE:
                continue
            locked = await uow.subscriptions.lock(other.id)
            if locked is not None and locked.state.status is SubStatus.INCOMPLETE:
                await apply_transition(
                    uow, self._b, locked, AuthorisationTimedOut(), cause_ref=cause_ref
                )

    async def _apply_link_paid(self, uow: UnitOfWork, event: GatewayEvent) -> str:
        """An organisation paid an invoice through its payment link."""
        if event.payment_link_id is None or event.payment is None:
            return IGNORED
        topup = await uow.topups.by_link(event.payment_link_id, lock=True)
        if topup is not None:  # an organisation wallet top-up (notes kind = org_topup)
            done = await apply_org_topup(
                uow,
                self._b,
                topup,
                payment=event.payment,
                reference=event.payment.id,
                paid_at=event.payment.created_at,
            )
            return PROCESSED if done else IGNORED
        invoice = await uow.invoices.by_payment_link(event.payment_link_id)
        if invoice is None:
            log.info("payment_link_unknown", link=event.payment_link_id)
            return IGNORED
        done = await settle_invoice(
            uow,
            self._b,
            invoice,
            reference=event.payment.id,
            paid_at=event.payment.created_at,
            gateway_payment=event.payment,
        )
        return PROCESSED if done else IGNORED

    async def _apply_refund(self, uow: UnitOfWork, event: GatewayEvent) -> str:
        refund = event.refund
        if refund is None:
            return IGNORED
        status = "failed" if event.type == "refund.failed" else refund.status
        if not await uow.refunds.set_status(refund.id, status):
            if await uow.payments.by_gateway_id(refund.payment_id) is None:
                return IGNORED  # not one of ours
            raise LookupError(f"refund {refund.id} is not recorded yet")  # retry shortly
        if event.type == "refund.processed" and status == "processed":
            await self._refund_email(uow, refund.id)
        if event.type == "refund.failed":
            REFUND_FAILED.inc()
            log.error("refund_failed", refund_id=refund.id, payment_id=refund.payment_id)
        return PROCESSED

    async def _refund_email(self, uow: UnitOfWork, gateway_refund_id: str) -> None:
        """refund_issued: queued with the refund's processing, in its transaction. The credit note
        is the one of that payment with the refund's amount; its PDF is attached when sent."""
        rec = await uow.refunds.by_gateway_id(gateway_refund_id)
        pay = await uow.payments.get(rec.payment_id) if rec else None
        if rec is None or pay is None:
            return
        account = await uow.accounts.get(pay.billing_account_id)
        notes = await uow.invoices.credit_notes_for_payment(rec.payment_id)
        note = next((n for n in notes if int(n.total_paise) == int(rec.amount_paise)), None)
        await enqueue_email(
            uow, self._b.config, "refund_issued", str(rec.id), account,
            {
                "amount_paise": int(rec.amount_paise),
                "credit_note_id": str(note.id) if note else None,
                "credit_note_number": note.number if note else None,
            },
            self._b.clock.now(),
        )  # fmt: skip
