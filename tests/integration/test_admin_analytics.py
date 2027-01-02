"""GET /admin/billing/v1/analytics: earnings, refunds, subscriptions and AI cost in India days."""

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from tests.integration.billing_env import PRO_MONTH, Env
from tests.integration.test_admin_api import ADMIN, staff


async def read(env: Env, days: int = 7) -> dict:  # type: ignore[type-arg]
    async with env.api() as http:
        resp = await http.get(f"{ADMIN}/analytics?days={days}", headers=staff("support"))
    assert resp.status_code == 200, resp.text
    return resp.json()  # type: ignore[no-any-return]


async def test_staff_only_and_bounded(env: Env) -> None:
    async with env.api() as http:
        assert (await http.get(f"{ADMIN}/analytics")).status_code == 401
        for days in (1, 5000):
            resp = await http.get(f"{ADMIN}/analytics?days={days}", headers=staff())
            assert resp.status_code == 422


async def test_nothing_sold_yet_is_all_zeros(env: Env) -> None:
    body = await read(env)
    assert len(body["daily"]) == 14 and len(body["monthly"]) == 13 and len(body["weekly"]) == 13
    assert body["daily"][-1]["day"] == body["today"]
    assert body["totals"]["gross_paise"] == 0 and body["subscriptions"] == []
    assert all(d["gross_paise"] == d["refunds_paise"] == 0 for d in body["daily"])


async def test_payment_refund_and_subscription(env: Env) -> None:
    await env.activate()
    async with env.app_engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO billing.refunds (id, payment_id, amount_paise, reason, status, "
                "created_at) SELECT gen_random_uuid(), id, v.amount, 'test', v.status, :at "
                "FROM billing.payments, (VALUES (1000, 'processed'), (700, 'failed')) "
                "AS v(amount, status)"
            ),
            {"at": env.clock.now()},
        )
    body = await read(env)
    today = body["daily"][-1]
    assert (today["gross_paise"], today["refunds_paise"]) == (PRO_MONTH, 1000)  # not the failed one
    assert (today["payments"], today["payers"]) == (1, 1)
    assert body["totals"] == {
        "gross_paise": PRO_MONTH,
        "refunds_paise": 1000,
        "payments": 1,
        "paying_accounts": 1,
        "simulated_paise": 0,
    }
    assert body["monthly"][-1]["gross_paise"] == body["weekly"][-1]["gross_paise"] == PRO_MONTH
    assert body["by_purpose"] == [{"key": "subscription", "gross_paise": PRO_MONTH, "payments": 1}]
    assert [(s["plan"], s["subscriptions"]) for s in body["subscriptions"]] == [("pro", 1)]
    assert body["subscriptions"][0]["monthly_paise"] > 0


async def test_ai_cost_and_answers_by_india_day(env: Env) -> None:
    await env.activate()
    # usage partitions exist from the real month on, not for the month the test clock starts in
    now = datetime.now(UTC) + timedelta(days=14)
    env.clock.set(now)
    async with env.app_engine.begin() as conn:
        for n, (kind, at) in enumerate(
            (("message", now), ("aux", now), ("message", now - timedelta(days=8)))
        ):
            await conn.execute(
                sa.text(
                    "INSERT INTO billing.usage_events (kind, source_id, occurred_at, user_id, "
                    "billing_account_id, plan_version_id, billable_units, cost_micro_inr, "
                    "fx_usd_inr) SELECT :k, :s, :t, :u, billing_account_id, plan_version_id, 1, "
                    "500, 95 FROM billing.subscriptions"
                ),
                {"k": kind, "s": f"m{n}", "t": at, "u": env.user},
            )
    body = await read(env)
    daily = body["daily"]
    assert (daily[-1]["answers"], daily[-1]["cost_micro_inr"]) == (1, 1000)
    assert sum(d["answers"] for d in daily[:7]) == 1
    # the earlier period is not in the breakdowns; no model was named on these rows
    assert [(r["key"], r["cost_micro_inr"]) for r in body["ai_by_provider"]] == [("unknown", 1000)]
    assert [(r["key"], r["cost_micro_inr"]) for r in body["ai_by_model"]] == [("unknown", 1000)]
    assert sum(w["cost_micro_inr"] for w in body["weekly"]) == 1500
