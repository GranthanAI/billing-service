"""Read models for the admin console and the user's own account views (raw SQL, JSON-ready rows)."""

from datetime import date, datetime, time, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from billing.domain.calendar import IST

LIVE = "('active', 'past_due', 'suspended', 'cancelling')"


def _row(r: Any) -> dict[str, Any]:
    return dict(r._mapping)


class SqlAdminRepo:
    def __init__(self, conn: AsyncConnection) -> None:
        self._c = conn

    async def _all(self, query: str, **params: object) -> list[dict[str, Any]]:
        return [_row(r) for r in (await self._c.execute(sa.text(query), params)).all()]

    # --- accounts ------------------------------------------------------------------------

    async def search_accounts(self, q: str, limit: int = 50) -> list[dict[str, Any]]:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return await self._all(
            """
            SELECT a.id, a.owner_type::text AS owner_type, a.owner_id, a.billing_email,
                   a.legal_name, a.gstin, a.state_code, a.blocked_at
              FROM billing.billing_accounts a
             WHERE a.billing_email ILIKE :like
                OR a.id::text = :q OR a.owner_id::text = :q
                OR a.gstin = upper(:q)
                OR EXISTS (SELECT 1 FROM billing.subscriptions s
                            WHERE s.billing_account_id = a.id
                              AND :q IN (s.gateway_subscription_id, s.next_gateway_subscription_id))
                OR EXISTS (SELECT 1 FROM billing.payments p
                            WHERE p.billing_account_id = a.id AND p.gateway_payment_id = :q)
                OR EXISTS (SELECT 1 FROM billing.invoices i
                            WHERE i.billing_account_id = a.id AND i.number = :q)
             ORDER BY a.created_at DESC LIMIT :n
            """,
            like=like,
            q=q,
            n=limit,
        )

    async def account_detail(
        self, account_id: UUID, month_start: datetime, month_end: datetime
    ) -> dict[str, Any] | None:
        accounts = await self._all(
            "SELECT id, owner_type::text AS owner_type, owner_id, billing_email, legal_name, "
            "gstin, state_code, blocked_at, blocked_reason, created_at "
            "FROM billing.billing_accounts WHERE id = :a",
            a=account_id,
        )
        if not accounts:
            return None
        subs = await self._all(
            "SELECT s.id, s.status::text AS status, s.interval::text AS interval, s.seats, "
            "pv.plan_code, pv.version, s.current_period_start, s.current_period_end, "
            "s.grace_until, s.gateway_subscription_id, s.next_gateway_subscription_id, "
            "s.lock_version "
            "FROM billing.subscriptions s JOIN billing.plan_versions pv "
            "ON pv.id = s.plan_version_id WHERE s.billing_account_id = :a "
            "ORDER BY s.created_at DESC",
            a=account_id,
        )
        history = await self._all(
            "SELECT h.from_status::text AS from_status, h.to_status::text AS to_status, "
            "h.trigger, h.cause_ref, h.at FROM billing.subscription_history h "
            "JOIN billing.subscriptions s ON s.id = h.subscription_id "
            "WHERE s.billing_account_id = :a ORDER BY h.id DESC LIMIT 100",
            a=account_id,
        )
        payments = await self._all(
            "SELECT id, gateway_payment_id, purpose, method, amount_paise, status, captured_at "
            "FROM billing.payments WHERE billing_account_id = :a "
            "ORDER BY captured_at DESC LIMIT 100",
            a=account_id,
        )
        invoices = await self._all(
            "SELECT id, number, kind, total_paise, status, issued_at "
            "FROM billing.invoices WHERE billing_account_id = :a ORDER BY issued_at DESC LIMIT 100",
            a=account_id,
        )
        cost = await self._all(
            "SELECT coalesce(sum(cost_micro_inr), 0)::bigint AS cost_micro_inr, count(*) AS events "
            "FROM billing.usage_events WHERE billing_account_id = :a "
            "AND occurred_at >= :s AND occurred_at < :e",
            a=account_id,
            s=month_start,
            e=month_end,
        )
        revenue = await self._all(
            "SELECT coalesce(sum(CASE WHEN kind = 'credit_note' THEN -taxable_paise "
            "ELSE taxable_paise END), 0)::bigint AS revenue_paise "
            "FROM billing.invoices WHERE billing_account_id = :a "
            "AND issued_at >= :s AND issued_at < :e",
            a=account_id,
            s=month_start,
            e=month_end,
        )
        cost_micro = int(cost[0]["cost_micro_inr"])
        revenue_paise = int(revenue[0]["revenue_paise"])
        return {
            "account": accounts[0],
            "overrides": await self.overrides_for(account_id),
            "subscriptions": subs,
            "history": history,
            "payments": payments,
            "invoices": invoices,
            "this_month": {
                "usage_events": int(cost[0]["events"]),
                "cost_micro_inr": cost_micro,
                "revenue_paise": revenue_paise,  # taxable value, credit notes netted off
                "margin_micro_inr": revenue_paise * 10_000 - cost_micro,  # 1 paisa = 10,000 µINR
            },
        }

    # --- costs and reconciliation ---------------------------------------------------------

    async def costs(self, start: datetime, end: datetime, by: str) -> list[dict[str, Any]]:
        window = {"s": start, "e": end}
        if by == "plan":
            return await self._all(
                "SELECT pv.plan_code AS key, sum(ue.cost_micro_inr)::bigint AS cost_micro_inr, "
                "count(*) AS events, sum(ue.price_paise)::bigint AS price_paise "
                "FROM billing.usage_events ue JOIN billing.plan_versions pv "
                "ON pv.id = ue.plan_version_id WHERE ue.occurred_at >= :s AND ue.occurred_at < :e "
                "GROUP BY 1 ORDER BY 2 DESC",
                **window,
            )
        if by == "user":
            return await self._all(
                "SELECT user_id::text AS key, sum(cost_micro_inr)::bigint AS cost_micro_inr, "
                "count(*) AS events, sum(price_paise)::bigint AS price_paise "
                "FROM billing.usage_events WHERE occurred_at >= :s AND occurred_at < :e "
                "GROUP BY user_id ORDER BY 2 DESC LIMIT 20",
                **window,
            )
        return await self.provider_costs_between(start, end)

    async def analytics(self, today: date, days: int) -> dict[str, Any]:
        """Money is what customers paid (GST included) when it was captured, and refunds on the day
        they were made; failed refunds moved nothing. Totals only."""
        first_day = today - timedelta(days=2 * days - 1)
        period_start = datetime.combine(today - timedelta(days=days - 1), time(), tzinfo=IST)
        tomorrow = datetime.combine(today + timedelta(days=1), time(), tzinfo=IST)
        monday = today - timedelta(days=today.weekday())
        year_ago = date(today.year - 1, today.month, 1)
        return {
            "totals": (
                await self._all(
                    """
                    SELECT coalesce(sum(amount_paise), 0)::bigint AS gross_paise,
                           count(*) AS payments,
                           count(DISTINCT billing_account_id) AS paying_accounts,
                           coalesce(sum(amount_paise) FILTER (WHERE gateway = 'simulator'), 0)
                             ::bigint AS simulated_paise,
                           (SELECT coalesce(sum(amount_paise), 0)::bigint FROM billing.refunds
                             WHERE status <> 'failed') AS refunds_paise
                      FROM billing.payments
                    """
                )
            )[0],
            "daily": await self._money_by("day", first_day, today),
            "weekly": await self._money_by("week", monday - timedelta(weeks=12), today),
            "monthly": await self._money_by("month", year_ago, today),
            "ai_by_provider": await self.provider_costs_between(period_start, tomorrow),
            "ai_by_model": await self._all(
                "SELECT coalesce(model, 'unknown') AS key, sum(cost_micro_inr)::bigint "
                "AS cost_micro_inr, count(*) AS events, "
                "sum(input_tokens::bigint + output_tokens + aux_input_tokens + aux_output_tokens)"
                "::bigint AS tokens "
                "FROM billing.usage_events WHERE occurred_at >= :s AND occurred_at < :e "
                "GROUP BY 1 ORDER BY 2 DESC LIMIT 20",
                s=period_start,
                e=tomorrow,
            ),
            "by_purpose": await self._all(
                "SELECT purpose AS key, sum(amount_paise)::bigint AS gross_paise, "
                "count(*) AS payments FROM billing.payments WHERE captured_at >= :s "
                "GROUP BY 1 ORDER BY 2 DESC",
                s=period_start,
            ),
            # What live subscriptions bring in each month: a yearly price counts as a twelfth.
            "subscriptions": await self._all(
                """
                SELECT pv.plan_code AS plan, count(*) AS subscriptions,
                       sum(s.seats)::bigint AS seats,
                       coalesce(sum(s.seats * CASE WHEN s.interval = 'year'
                                    THEN pv.price_year_paise / 12 ELSE pv.price_month_paise END), 0)
                         ::bigint AS monthly_paise
                  FROM billing.subscriptions s
                  JOIN billing.plan_versions pv ON pv.id = s.plan_version_id
                 WHERE s.status IN ('active', 'past_due', 'cancelling')
                 GROUP BY 1 ORDER BY 4 DESC, 1
                """
            ),
        }

    async def _money_by(self, unit: str, start: date, today: date) -> list[dict[str, Any]]:
        """One row per India day, week (from Monday) or month from `start` to
        today, gaps filled with zeros."""
        if unit not in ("day", "week", "month"):
            raise ValueError(unit)
        bucket = f"date_trunc('{unit}', {{}} AT TIME ZONE 'Asia/Kolkata')::date"
        return await self._all(
            f"""
            WITH b AS (
              SELECT generate_series(CAST(:start AS date), CAST(:today AS date),
                                     interval '1 {unit}')::date AS bucket
            ), p AS (
              SELECT {bucket.format("captured_at")} AS bucket, sum(amount_paise) AS gross,
                     sum(coalesce(fee_paise, 0) + coalesce(fee_gst_paise, 0)) AS fees,
                     count(*) AS n, count(DISTINCT billing_account_id) AS payers
                FROM billing.payments WHERE captured_at >= :since GROUP BY 1
            ), r AS (
              SELECT {bucket.format("created_at")} AS bucket, sum(amount_paise) AS refunded
                FROM billing.refunds WHERE created_at >= :since AND status <> 'failed' GROUP BY 1
            ), u AS (
              SELECT {bucket.format("occurred_at")} AS bucket, sum(cost_micro_inr) AS cost,
                     count(*) FILTER (WHERE kind = 'message') AS answers
                FROM billing.usage_events WHERE occurred_at >= :since GROUP BY 1
            )
            SELECT b.bucket AS {unit}, coalesce(p.gross, 0)::bigint AS gross_paise,
                   coalesce(r.refunded, 0)::bigint AS refunds_paise,
                   coalesce(p.fees, 0)::bigint AS fees_paise, coalesce(p.n, 0) AS payments,
                   coalesce(p.payers, 0) AS payers, coalesce(u.cost, 0)::bigint AS cost_micro_inr,
                   coalesce(u.answers, 0) AS answers
              FROM b LEFT JOIN p USING (bucket) LEFT JOIN r USING (bucket)
                     LEFT JOIN u USING (bucket)
             ORDER BY b.bucket
            """,
            start=start,
            today=today,
            since=datetime.combine(start, time(), tzinfo=IST),
        )

    async def provider_costs_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Cost per provider; events recorded before the breakdown existed fall back to the
        provider of the model that answered."""
        return await self._all(
            """
            WITH r AS (SELECT * FROM billing.usage_events
                        WHERE occurred_at >= :s AND occurred_at < :e)
            SELECT key, sum(v)::bigint AS cost_micro_inr, count(*) AS events FROM (
              SELECT kv.key AS key,
                     CASE WHEN kv.value ~ '^-?[0-9]+(\.[0-9]+)?$'
                          THEN round(kv.value::numeric)::bigint ELSE 0 END AS v
                FROM r, LATERAL jsonb_each_text(
                       CASE WHEN jsonb_typeof(r.provider_costs) = 'object'
                            THEN r.provider_costs ELSE '{}'::jsonb END) kv
               WHERE jsonb_typeof(r.provider_costs) = 'object'
              UNION ALL
              -- no per-provider breakdown (SQL NULL, JSON null, or any non-object):
              -- the provider of the model that answered
              SELECT coalesce(m.provider, 'unknown'), r.cost_micro_inr
                FROM r LEFT JOIN billing.models m ON m.id = r.model
               WHERE r.provider_costs IS NULL OR jsonb_typeof(r.provider_costs) <> 'object'
            ) x GROUP BY key ORDER BY 2 DESC
            """,
            s=start,
            e=end,
        )

    async def model_price_history(self) -> list[dict[str, Any]]:
        """Every effective-dated price row, newest first (history is never edited, only added
        to)."""
        return await self._all(
            "SELECT model, provider, model_group::text AS model_group, input_usd_per_m, "
            "cached_input_usd_per_m, "
            "output_usd_per_m, effective_from FROM billing.model_prices ORDER BY model, "
            "effective_from DESC"
        )

    async def fx_rate_history(self) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT effective_from, usd_inr, source FROM billing.fx_rates ORDER BY effective_from "
            "DESC"
        )

    async def overrides_for(self, account_id: UUID) -> list[dict[str, Any]]:
        """The owner's plan overrides (a user's own, an organisation's), newest first."""
        return await self._all(
            "SELECT o.id, pv.plan_code, o.reason, o.starts_at, o.expires_at, o.ended_at "
            "FROM billing.plan_overrides o JOIN billing.plan_versions pv ON pv.id = "
            "o.plan_version_id "
            "JOIN billing.billing_accounts a ON a.owner_type = o.owner_type AND a.owner_id = "
            "o.owner_id "
            "WHERE a.id = :a ORDER BY o.created_at DESC LIMIT 50",
            a=account_id,
        )

    async def latest_reconciliation(self, run_date: date) -> list[dict[str, Any]]:
        return await self._all(
            'SELECT DISTINCT ON ("check") "check", status, difference_paise, details, created_at '
            'FROM billing.reconciliation_runs WHERE run_date = :d ORDER BY "check", id DESC',
            d=run_date,
        )

    # --- the user's own views --------------------------------------------------------------

    async def daily_usage(self, user_id: UUID, start: date, end: date) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT day, model_group::text AS model_group, messages, billable_units "
            "FROM billing.usage_daily WHERE user_id = :u AND day >= :f AND day <= :t "
            "ORDER BY day, model_group",
            u=user_id,
            f=start,
            t=end,
        )

    async def account_usage(
        self, billing_account_id: UUID, start: date, end: date
    ) -> list[dict[str, Any]]:
        """Everything billed to ONE account between two IST days, per user, day and model
        group, in one query. For an organisation this is its members' usage while the org plan
        paid for it: people who have since left are included, and a member's personal-plan
        usage (billed to their own account) is not."""
        return await self._all(
            "SELECT user_id::text AS user_id, day, model_group::text AS model_group, "
            "messages, billable_units "
            "FROM billing.usage_daily WHERE billing_account_id = :a AND day >= :f AND day <= :t "
            "ORDER BY user_id, day, model_group",
            a=billing_account_id,
            f=start,
            t=end,
        )

    # --- catalog changes ---------------------------------------------------------------------

    async def audit_row(self, audit_id: int) -> dict[str, Any] | None:
        rows = await self._all(
            "SELECT id, action, target_type, target_id, before, after "
            "FROM billing.admin_audit WHERE id = :i",
            i=audit_id,
        )
        return rows[0] if rows else None

    async def repoint_plan_version(self, old: UUID, new: UUID) -> list[dict[str, Any]]:
        """Move live subscriptions from `old` to `new` (a limits-only change: same prices).
        Returns the owners whose entitlement cache must be cleared."""
        moved = await self._all(
            f"UPDATE billing.subscriptions SET plan_version_id = :new, "  # noqa: S608
            f"lock_version = lock_version + 1, updated_at = now() "
            f"WHERE plan_version_id = :old AND status IN {LIVE} RETURNING billing_account_id",
            old=old,
            new=new,
        )
        await self._c.execute(
            sa.text(
                "UPDATE billing.subscriptions SET pending_plan_version_id = :new "
                "WHERE pending_plan_version_id = :old"
            ),
            {"old": old, "new": new},
        )
        ids = [m["billing_account_id"] for m in moved]
        if not ids:
            return []
        return await self._all(
            "SELECT owner_type::text AS owner_type, owner_id FROM billing.billing_accounts "
            "WHERE id = ANY(:ids)",
            ids=ids,
        )

    async def gauge_counts(
        self,
    ) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
        inbox = {
            r["status"]: int(r["n"])
            for r in await self._all(
                "SELECT status, count(*) AS n FROM billing.webhook_inbox GROUP BY status"
            )
        }
        subs = {
            (r["plan_code"], r["status"]): int(r["n"])
            for r in await self._all(
                "SELECT pv.plan_code, s.status::text AS status, count(*) AS n "
                "FROM billing.subscriptions s JOIN billing.plan_versions pv "
                "ON pv.id = s.plan_version_id GROUP BY 1, 2"
            )
        }
        return inbox, subs

    # --- reconciliation ------------------------------------------------------------------------

    async def payments_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT gateway_payment_id, amount_paise FROM billing.payments "
            "WHERE captured_at >= :s AND captured_at < :e "
            "AND method IS DISTINCT FROM 'bank_transfer'",  # never went through Razorpay
            s=start,
            e=end,
        )

    async def clearing_charged_between(self, start: datetime, end: datetime) -> int:
        """What the ledger says was charged to customers: debits to the clearing account by
        charge and top-up transactions."""
        rows = await self._all(
            "SELECT coalesce(sum(e.amount_paise), 0)::bigint AS total "
            "FROM billing.ledger_entries e "
            "JOIN billing.ledger_transactions t ON t.id = e.transaction_id "
            "JOIN billing.ledger_accounts a ON a.id = e.account_id "
            "WHERE a.code = 'asset:razorpay_clearing' AND e.amount_paise > 0 "
            "AND t.kind IN ('subscription_charge', 'wallet_topup') "
            "AND t.occurred_at >= :s AND t.occurred_at < :e",
            s=start,
            e=end,
        )
        return int(rows[0]["total"])

    async def ledger_integrity(self) -> dict[str, Any]:
        unbalanced = await self._all(
            "SELECT transaction_id::text AS transaction_id, sum(amount_paise)::bigint AS total "
            "FROM billing.ledger_entries GROUP BY transaction_id HAVING sum(amount_paise) <> 0 "
            "LIMIT 100"
        )
        mismatched = await self._all(
            "SELECT a.code, coalesce(b.balance_paise, 0)::bigint AS balance, "
            "coalesce(e.total, 0)::bigint AS entries "
            "FROM billing.ledger_accounts a "
            "LEFT JOIN billing.ledger_balances b ON b.account_id = a.id "
            "LEFT JOIN (SELECT account_id, sum(amount_paise) AS total FROM billing.ledger_entries "
            "GROUP BY account_id) e ON e.account_id = a.id "
            "WHERE coalesce(b.balance_paise, 0) <> coalesce(e.total, 0) ORDER BY a.code LIMIT 100"
        )
        return {"unbalanced": unbalanced, "balance_mismatches": mismatched}

    async def imported_provider_costs(self, day: date) -> dict[str, int]:
        rows = await self._all(
            "SELECT provider, cost_micro_inr FROM billing.provider_costs WHERE day = :d", d=day
        )
        return {r["provider"]: int(r["cost_micro_inr"]) for r in rows}

    async def upsert_provider_cost(
        self, provider: str, day: date, cost_micro_inr: int, source: str
    ) -> None:
        await self._c.execute(
            sa.text(
                "INSERT INTO billing.provider_costs (provider, day, cost_micro_inr, source) "
                "VALUES (:p, :d, :c, :s) ON CONFLICT (provider, day) DO UPDATE SET "
                "cost_micro_inr = EXCLUDED.cost_micro_inr, source = EXCLUDED.source, "
                "imported_at = now()"
            ),
            {"p": provider, "d": day, "c": cost_micro_inr, "s": source},
        )

    async def record_reconciliation(
        self, run_date: date, check: str, status: str, difference: int, details: dict[str, Any]
    ) -> None:
        import json

        await self._c.execute(
            sa.text(
                'INSERT INTO billing.reconciliation_runs (run_date, "check", status, '
                "difference_paise, details) VALUES (:d, :c, :s, :x, CAST(:j AS jsonb))"
            ),
            {"d": run_date, "c": check, "s": status, "x": difference, "j": json.dumps(details)},
        )
