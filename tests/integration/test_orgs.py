"""Stage F: organisation subscriptions by invoice, org grants, seats, renewal and the admin API."""

from datetime import UTC, date, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from billing.app.admin import Staff
from billing.app.errors import ChangePending, SubscriptionStateError, ValidationFailed
from billing.app.records import OrgInfo
from billing.domain.catalog import OrgVariant, OwnerType
from tests.integration.billing_env import ORG_TOKEN, Env


def staff() -> dict[str, str]:
    return {
        "X-User-Id": str(uuid4()),
        "X-Staff-Role": "billing_admin",
        "Idempotency-Key": str(uuid4()),
    }


SEAT = 838800  # org_pro company, per seat per year, GST included


def make_org(env: Env, *, gstin: str | None = "10BBBBB1111B1Z5", state: str = "10") -> OrgInfo:
    org = OrgInfo(uuid4(), "Acme Pvt Ltd", OrgVariant.COMPANY, gstin, "ap@acme.test", state, None)
    env.orgs.add_org(org)
    return org


async def subscribe(env: Env, org: OrgInfo, seats: int = 5, plan: str = "org_pro") -> Any:
    return await env.org_billing.subscribe(
        org, plan, OrgVariant.COMPANY, seats,
        start=None, with_link=True, actor=uuid4(), reason="pilot",
    )  # fmt: skip


async def pay(env: Env, invoice_id: UUID, ref: str = "UTR1") -> bool:
    return await env.org_billing.mark_paid(
        invoice_id, reference=ref, paid_at=None, amount=None, actor=uuid4(), reason="bank"
    )


async def balance(env: Env, code: str) -> int:
    value = await env.scalar(
        "SELECT coalesce(sum(e.amount_paise), 0) FROM billing.ledger_entries e "
        "JOIN billing.ledger_accounts a ON a.id = e.account_id WHERE a.code = :c",
        c=code,
    )
    return int(value)  # type: ignore[call-overload]


async def unbalanced(env: Env) -> int:
    return len(
        await env.sql(
            "SELECT transaction_id FROM billing.ledger_entries GROUP BY 1 HAVING sum(amount_paise) <> 0"  # noqa: E501
        )
    )


async def sub_row(env: Env, org: OrgInfo) -> Any:
    rows = await env.sql(
        "SELECT s.status::text, s.seats, s.pending_seats, s.current_period_end "
        "FROM billing.subscriptions s "
        "JOIN billing.billing_accounts a ON a.id = s.billing_account_id WHERE a.owner_id = :o",
        o=org.org_id,
    )
    return rows[0]


async def test_invoice_then_bank_transfer_activates_org_plan(env: Env) -> None:
    org, member = make_org(env), uuid4()
    env.orgs.join(member, org.org_id, OrgVariant.COMPANY)
    assert await env.plan_code(member) == "free"

    issued = await subscribe(env, org)
    assert issued.total_paise == 5 * SEAT
    assert issued.payment_link_url and issued.payment_link_url.startswith("https://rzp.io/")
    assert (await sub_row(env, org))[0] == "incomplete"
    inv = (await env.sql("SELECT status, igst_paise, cgst_paise FROM billing.invoices"))[0]
    assert inv.status == "issued" and inv.igst_paise == 0 and inv.cgst_paise > 0  # same state

    assert await pay(env, issued.invoice_id) is True
    assert await pay(env, issued.invoice_id) is False
    assert (await sub_row(env, org))[0] == "active"
    assert await env.plan_code(member) == "org_pro"
    assert await balance(env, "asset:bank") == 5 * SEAT
    assert await balance(env, "asset:razorpay_clearing") == 0
    assert await unbalanced(env) == 0
    assert await env.scalar("SELECT count(*) FROM billing.payments") == 1


async def test_payment_link_webhook_activates_and_replay_is_harmless(env: Env) -> None:
    org, member = make_org(env, state="29"), uuid4()  # another state: IGST
    env.orgs.join(member, org.org_id, OrgVariant.COMPANY)
    issued = await subscribe(env, org)
    link_id = next(iter(env.gateway.payment_links))
    hook = env.gateway.pay_link(link_id)
    await env.deliver(hook, hook.again())
    await env.process()

    assert (await sub_row(env, org))[0] == "active"
    assert await env.plan_code(member) == "org_pro"
    assert await balance(env, "asset:razorpay_clearing") == issued.total_paise
    inv = (await env.sql("SELECT status, igst_paise, cgst_paise FROM billing.invoices"))[0]
    assert inv.status == "paid" and inv.igst_paise > 0 and inv.cgst_paise == 0
    assert await env.scalar("SELECT count(*) FROM billing.payments") == 1
    assert await unbalanced(env) == 0


async def test_leaving_drops_the_entitlement_and_an_outage_degrades(env: Env) -> None:
    org, member = make_org(env), uuid4()
    env.orgs.join(member, org.org_id, OrgVariant.COMPANY)
    await pay(env, (await subscribe(env, org)).invoice_id)
    assert await env.plan_code(member) == "org_pro"
    env.orgs.leave(member)
    await env.entitlements.invalidate(member)
    assert await env.plan_code(member) == "free"

    env.orgs.join(member, org.org_id, OrgVariant.COMPANY)
    await env.entitlements.invalidate(member)
    env.orgs.down = True
    assert await env.plan_code(member) == "free"  # org-service is down: personal plan, no error


async def test_rules_for_subscribing(env: Env) -> None:
    org = make_org(env)
    with pytest.raises(ValidationFailed):  # below the company minimum of 5 seats
        await subscribe(env, org, seats=4)
    with pytest.raises(ValidationFailed):
        await subscribe(env, org, plan="pro")
    with pytest.raises(ValidationFailed):
        await subscribe(env, make_org(env, state=""))
    await subscribe(env, org)
    with pytest.raises(SubscriptionStateError):
        await subscribe(env, org)


async def test_more_seats_are_prorated_fewer_wait_for_renewal(env: Env) -> None:
    org = make_org(env)
    await pay(env, (await subscribe(env, org)).invoice_id)
    env.clock.advance(days=73)
    outcome, extra = await env.org_billing.change_seats(org.org_id, 7, actor=uuid4(), reason="up")
    assert outcome == "invoiced" and extra is not None
    assert 2 * SEAT * 290 // 365 <= extra.total_paise <= 2 * SEAT * 293 // 365 + 1
    with pytest.raises(ChangePending):
        await env.org_billing.change_seats(org.org_id, 8, actor=uuid4(), reason="again")
    await pay(env, extra.invoice_id, "UTR2")
    assert (await sub_row(env, org))[1] == 7
    assert await unbalanced(env) == 0

    outcome, none = await env.org_billing.change_seats(org.org_id, 6, actor=uuid4(), reason="cut")
    assert (outcome, none) == ("at_renewal", None)
    row = await sub_row(env, org)
    assert (row[1], row[2]) == (7, 6)


async def test_renewal_invoice_once_then_unpaid_goes_past_due(env: Env) -> None:
    org, member = make_org(env), uuid4()
    env.orgs.join(member, org.org_id, OrgVariant.COMPANY)
    await pay(env, (await subscribe(env, org)).invoice_id)
    assert await env.org_billing.renew() == (0, 0)  # too early
    env.clock.advance(days=340)  # inside the 30-day notice
    assert await env.org_billing.renew() == (1, 0)
    assert await env.org_billing.renew() == (0, 0)  # not twice
    assert await env.scalar("SELECT count(*) FROM billing.invoices WHERE status = 'issued'") == 1

    env.clock.advance(days=30)  # the period has ended and nothing was paid
    assert await env.org_billing.renew() == (0, 1)
    assert (await sub_row(env, org))[0] == "past_due"
    assert await env.plan_code(member) == "org_pro"  # still inside the grace

    renewal = await env.scalar("SELECT id FROM billing.invoices WHERE status = 'issued'")
    await pay(env, UUID(str(renewal)), "UTR3")
    assert (await sub_row(env, org))[0] == "active"


async def test_seats_cannot_change_under_an_issued_renewal_invoice(env: Env) -> None:
    org = make_org(env)
    await pay(env, (await subscribe(env, org, seats=8)).invoice_id)
    env.clock.advance(days=340)
    assert await env.org_billing.renew() == (1, 0)
    for seats in (9, 6):
        with pytest.raises(ChangePending):
            await env.org_billing.change_seats(org.org_id, seats, actor=uuid4(), reason="x")
    renewal = await env.scalar("SELECT id FROM billing.invoices WHERE status = 'issued'")
    await pay(env, UUID(str(renewal)), "UTR9")
    outcome, _ = await env.org_billing.change_seats(org.org_id, 9, actor=uuid4(), reason="up")
    assert outcome == "invoiced"


async def test_admin_api_subscribe_pay_and_usage_report(env: Env) -> None:
    org = make_org(env)
    async with env.api() as api:
        r = await api.post(
            f"/admin/billing/v1/orgs/{org.org_id}/subscriptions",
            headers=staff(),
            json={"plan_code": "org_pro", "variant": "company", "seats": 5, "reason": "pilot"},
        )
        assert r.status_code == 201, r.text
        invoice_id = r.json()["invoice_id"]
        pay_url = f"/admin/billing/v1/invoices/{invoice_id}/mark-paid"
        assert (
            await api.post(pay_url, headers=staff(), json={"reference": "U"})
        ).status_code == 422
        paid = await api.post(
            pay_url, headers=staff(), json={"reference": "UTR1", "reason": "bank statement 7 Nov"}
        )
        assert paid.status_code == 200 and paid.json()["changed"] is True
        url = f"/internal/orgs/{org.org_id}/usage?from=2026-11-01&to=2026-11-30"
        assert (await api.get(url)).status_code == 401
        ok = await api.get(url, headers={"Authorization": f"Bearer {ORG_TOKEN}"})
        assert ok.status_code == 200 and ok.json()["rows"] == []
    assert (await sub_row(env, org))[0] == "active"
    assert await env.scalar("SELECT count(*) FROM billing.admin_audit") == 2


# --- Stage F leftovers: pilot rule, CSV report, true-up revenue, the exit scenario -------------


async def make_override(env: Env, org: OrgInfo, days: int, plan: str = "org_pro") -> Any:
    now = env.clock.now()
    return await env.admin.create_override(
        Staff(uuid4(), "billing_admin"),
        OwnerType.ORG,
        org.org_id,
        plan,
        "pilot",
        now + timedelta(days=days),
    )


async def test_pilot_rule_30_days_and_25_members(env: Env) -> None:
    org = make_org(env)
    with pytest.raises(ValidationFailed):
        await make_override(env, org, 31)
    for _ in range(26):
        env.orgs.join(uuid4(), org.org_id, OrgVariant.COMPANY)
    with pytest.raises(ValidationFailed):
        await make_override(env, org, 30)
    env.orgs.memberships = dict(list(env.orgs.memberships.items())[:25])
    record = await make_override(env, org, 30)
    assert record.owner_id == org.org_id


async def test_true_up_is_deferred_and_recognised_over_the_months_left(env: Env) -> None:
    org = make_org(env)
    await pay(env, (await subscribe(env, org)).invoice_id)
    env.clock.advance(days=73)
    _, extra = await env.org_billing.change_seats(org.org_id, 7, actor=uuid4(), reason="up")
    assert extra is not None
    await pay(env, extra.invoice_id, "UTR2")
    taxable = int(
        await env.scalar("SELECT taxable_paise FROM billing.invoices WHERE seat_change_to = 7")
    )  # type: ignore[arg-type]
    assert await balance(env, "liability:deferred_revenue") == -(5 * SEAT * 100 // 118) - taxable
    for _ in range(14):  # monthly runs until well past the end of the period
        env.clock.advance(days=31)
        await env.run_job("revenue.recognise")
    assert await balance(env, "liability:deferred_revenue") == 0
    assert await unbalanced(env) == 0


async def add_usage(
    env: Env, account_owner: UUID, user: UUID, day: str, group: str, n: int
) -> None:
    """One usage_daily row billed to the account that belongs to `account_owner` (a user or an
    organisation)."""
    async with env.app_engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO billing.usage_daily (day, billing_account_id, user_id, model_group, "
                "messages, billable_units, cost_micro_inr, price_paise) "
                "SELECT :d, id, :u, CAST(:g AS billing.model_group), :n, :n, 1000, 0 "
                "FROM billing.billing_accounts WHERE owner_id = :o"
            ),
            {"d": date.fromisoformat(day), "u": user, "g": group, "n": n, "o": account_owner},
        )


async def personal_account(env: Env, user: UUID) -> None:
    async with env.app_engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO billing.billing_accounts (id, owner_type, owner_id) "
                "VALUES (gen_random_uuid(), 'user', :u) ON CONFLICT DO NOTHING"
            ),
            {"u": user},
        )


async def test_csv_usage_report(env: Env) -> None:
    org, member = make_org(env), uuid4()
    env.orgs.join(member, org.org_id, OrgVariant.COMPANY)
    await subscribe(env, org)  # creates the organisation's billing account
    await add_usage(env, org.org_id, member, "2026-11-03", "smart", 12)
    url = f"/internal/orgs/{org.org_id}/usage?from=2026-11-01&to=2026-11-30&format=csv"
    async with env.api() as api:
        r = await api.get(url, headers={"Authorization": f"Bearer {ORG_TOKEN}"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().split("\n")
    assert lines[0] == "user_id,day,model_group,messages,billable_units"
    assert lines[1] == f"{member},2026-11-03,smart,12,12"


async def test_usage_report_includes_leavers_and_excludes_personal_usage(env: Env) -> None:
    org, member, leaver = make_org(env), uuid4(), uuid4()
    env.orgs.join(member, org.org_id, OrgVariant.COMPANY)  # the leaver is NOT a member any more
    await subscribe(env, org)
    await personal_account(env, member)
    await add_usage(env, org.org_id, member, "2026-11-03", "smart", 12)
    await add_usage(env, org.org_id, leaver, "2026-11-04", "fast", 7)  # billed to the org, left
    await add_usage(env, member, member, "2026-11-05", "best", 99)  # the member's OWN plan paid
    async with env.api() as api:
        r = await api.get(
            f"/internal/orgs/{org.org_id}/usage?from=2026-11-01&to=2026-11-30",
            headers={"Authorization": f"Bearer {ORG_TOKEN}"},
        )
    rows = {(x["user_id"], x["day"], x["model_group"]): x["messages"] for x in r.json()["rows"]}
    assert rows == {
        (str(member), "2026-11-03", "smart"): 12,
        (str(leaver), "2026-11-04", "fast"): 7,
    }
    ids = [x["user_id"] for x in r.json()["rows"]]
    assert ids == sorted(ids)


async def test_usage_report_is_one_query_and_empty_without_an_account(env: Env) -> None:
    org = make_org(env)
    first, last = date(2026, 11, 1), date(2026, 11, 30)
    assert await env.org_billing.usage_report(org.org_id, first, last) == []
    await subscribe(env, org)
    for _ in range(20):
        await add_usage(env, org.org_id, uuid4(), "2026-11-03", "fast", 1)
    statements: list[str] = []

    def count(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if "usage_daily" in statement:
            statements.append(statement)

    engine = env.app_engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        rows = await env.org_billing.usage_report(org.org_id, first, last)
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    assert len(rows) == 20 and len(statements) == 1  # not one query per member


async def get_subscription(env: Env, org_id: UUID, token: str | None = ORG_TOKEN) -> Any:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with env.api() as api:
        return await api.get(f"/internal/orgs/{org_id}/subscription", headers=headers)


@pytest.mark.parametrize("plan", ["org_pro", "org_max"])
async def test_subscription_route_shape(env: Env, plan: str) -> None:
    org = make_org(env)
    issued = await subscribe(env, org, seats=6, plan=plan)
    await pay(env, issued.invoice_id)
    body = (await get_subscription(env, org.org_id)).json()
    row = await sub_row(env, org)
    assert set(body) == {
        "subscription_id", "plan_code", "variant", "seats", "pending_seats", "status", "period_end",
    }  # fmt: skip
    assert (body["plan_code"], body["variant"], body["seats"], body["status"]) == (
        plan, "company", 6, "active",
    )  # fmt: skip
    assert body["pending_seats"] is None
    expected_end = row.current_period_end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert body["period_end"] == expected_end
    assert body["subscription_id"]


async def test_subscription_route_shows_a_pending_seat_decrease(env: Env) -> None:
    org = make_org(env)
    await pay(env, (await subscribe(env, org, seats=8)).invoice_id)
    result, _ = await env.org_billing.change_seats(org.org_id, 6, actor=uuid4(), reason="down")
    assert result == "at_renewal"
    body = (await get_subscription(env, org.org_id)).json()
    assert body["seats"] == 8 and body["pending_seats"] == 6


async def test_subscription_route_404_no_subscription(env: Env) -> None:
    unknown = make_org(env)  # no billing account at all
    r = await get_subscription(env, unknown.org_id)
    assert r.status_code == 404 and r.json()["code"] == "NO_SUBSCRIPTION"
    assert str(unknown.org_id) in r.json()["detail"]
    piloted = make_org(env)  # an org-only pilot override is NOT a subscription
    await make_override(env, piloted, 30)
    r = await get_subscription(env, piloted.org_id)
    assert r.status_code == 404 and r.json()["code"] == "NO_SUBSCRIPTION"
    unpaid = make_org(env)  # subscribed but the invoice is unpaid: incomplete is not live
    await subscribe(env, unpaid)
    assert (await get_subscription(env, unpaid.org_id)).json()["code"] == "NO_SUBSCRIPTION"


async def test_subscription_route_needs_the_service_token(env: Env) -> None:
    org = make_org(env)
    assert (await get_subscription(env, org.org_id, token=None)).status_code == 401
    assert (await get_subscription(env, org.org_id, token="wrong")).status_code == 401


async def test_exit_scenario_pilot_to_paid_by_bank_transfer(env: Env) -> None:
    org, members = make_org(env), [uuid4() for _ in range(3)]
    for m in members:
        env.orgs.join(m, org.org_id, OrgVariant.COMPANY)
    await make_override(env, org, 30)  # the free pilot
    assert [await env.plan_code(m) for m in members] == ["org_pro"] * 3

    issued = await subscribe(env, org, seats=10)  # the pilot converts
    assert await pay(env, issued.invoice_id, "UTR-9") is True  # bank transfer
    inv = (
        await env.sql(
            "SELECT number, kind, customer_gstin, customer_state_code, taxable_paise, cgst_paise, "
            "sgst_paise, igst_paise, total_paise, status FROM billing.invoices"
        )
    )[0]
    assert inv.number.startswith("GA/2627/") and inv.kind == "tax_invoice" and inv.status == "paid"
    assert inv.customer_gstin == org.gstin and inv.customer_state_code == "10"
    assert inv.igst_paise == 0 and inv.sgst_paise - inv.cgst_paise in (0, 1)
    assert inv.taxable_paise + inv.cgst_paise + inv.sgst_paise == inv.total_paise == 10 * SEAT
    assert await balance(env, "asset:bank") == 10 * SEAT
    assert [await env.plan_code(m) for m in members] == ["org_pro"] * 3
    async with env.api() as api:
        url = f"/internal/orgs/{org.org_id}/usage?from=2026-11-01&to=2026-11-30"
        r = await api.get(url, headers={"Authorization": f"Bearer {ORG_TOKEN}"})
    assert r.status_code == 200 and r.json()["org_id"] == str(org.org_id)
    assert await unbalanced(env) == 0
