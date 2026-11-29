"""What the model picker shows: the catalog of models, and what one user may use right now.

Read-only and hot: the plan and model lists are cached in process for a minute, the entitlement
comes from the entitlement cache, and today's counts are one Valkey read.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from billing.app.catalog_spec import ModelEntry
from billing.app.entitlements import EntitlementService
from billing.app.ports import Clock, Counters, UnitOfWork
from billing.domain.calendar import IST, ist_day, next_ist_midnight
from billing.domain.catalog import UNLIMITED, ModelGroup, PlanVersion


@dataclass(frozen=True, slots=True)
class _Snapshot:
    models: tuple[ModelEntry, ...]
    individual_plans: tuple[PlanVersion, ...]  # self-serve plans, lowest rank first
    payg_groups: frozenset[ModelGroup]  # what Pay as you Go credits can buy


def _left(limit: int, used: int) -> int:
    """What is left of a limit today; UNLIMITED (-1) stays -1, as in every billing response."""
    return UNLIMITED if limit == UNLIMITED else max(0, limit - used)


class ModelPicker:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        entitlements: EntitlementService,
        counters: Counters,
        clock: Clock,
        *,
        payg_enabled: bool = False,
        availability: Any = None,
        ttl_seconds: float = 60.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._uow = uow_factory
        self._ent = entitlements
        self._counters = counters
        self._clock = clock
        self._payg = payg_enabled
        self._availability = availability
        self._ttl = ttl_seconds
        self._monotonic = monotonic
        self._snap: _Snapshot | None = None
        self._loaded_at = float("-inf")

    async def _snapshot(self) -> _Snapshot:
        if self._snap is None or self._monotonic() - self._loaded_at >= self._ttl:
            async with self._uow() as uow:
                models = await uow.plans.list_models()
                plans = await uow.plans.all_current()
                payg = await uow.plans.current("payg", None)
            individual = sorted(
                (
                    r.plan
                    for r in plans
                    if r.plan.variant is None
                    and r.plan.plan_code not in ("payg",)
                    and not r.plan.plan_code.startswith("org_")
                ),
                key=lambda p: p.rank,
            )
            payg_groups = frozenset(payg.plan.allowed_groups) if payg is not None else frozenset()
            self._snap = _Snapshot(tuple(models), tuple(individual), payg_groups)
            self._loaded_at = self._monotonic()
        return self._snap

    async def _down(self) -> dict[str, str]:
        """Unavailable model ids; empty when there is no data (fail open)."""
        if self._availability is None:
            return {}
        return await self._availability.unavailable() or {}

    async def all_models(self) -> list[dict[str, Any]]:
        snap = await self._snapshot()
        down = await self._down()
        return [
            {
                "id": m.id,
                "label": m.label,
                "provider": m.provider,
                "group": m.group.value,
                "sort_order": m.sort_order,
                "available": m.id not in down,
                "think": m.think,
            }
            for m in snap.models
        ]

    def _upgrade_to(self, group: ModelGroup, snap: _Snapshot) -> str | None:
        for plan in snap.individual_plans:
            if group in plan.allowed_groups:
                return plan.plan_code
        return "payg" if group is ModelGroup.ULTRA and self._payg else None

    async def for_user(self, user_id: UUID) -> dict[str, Any]:
        snap = await self._snapshot()
        down = await self._down()
        ent = await self._ent.resolve(user_id)
        now: datetime = self._clock.now()
        counts = await self._counters.day_counts(user_id, ist_day(now))
        limits = ent.limits
        used_total = counts.get("total", 0)
        left_total = _left(limits.messages_per_day, used_total)

        def cap(*values: int) -> int:
            real = [v for v in values if v != UNLIMITED]
            return min(real) if real else UNLIMITED

        # PAYG_ENABLED and spendable credits: a group the plan lacks but Pay as you Go offers
        # (Ultra) is usable, paid from the wallet
        has_credits = False
        if self._payg and ent.overflow_wallet_account_id is not None:
            wallet = await self._counters.wallet_get(ent.overflow_wallet_account_id)
            has_credits = wallet.get("balance", 0) - wallet.get("held", 0) > 0

        groups: list[dict[str, Any]] = []
        for group in ModelGroup:
            plan_allows = group in ent.allowed_groups
            by_credits = not plan_allows and has_credits and group in snap.payg_groups
            # a group the plan lacks can still hold extra models the plan includes (Free: three
            # Smart models)
            has_extra = not plan_allows and any(
                m.id in ent.extra_models for m in snap.models if m.group is group
            )
            allowed = plan_allows or by_credits or has_extra
            entry: dict[str, Any] = {"group": group.value, "allowed": allowed}
            if by_credits:
                entry.update(daily_limit=UNLIMITED, remaining_today=UNLIMITED, funded_by="credits")
            elif not allowed:
                entry.update(daily_limit=0, remaining_today=0)
                entry["upgrade_to"] = self._upgrade_to(group, snap)
            elif group is ModelGroup.BEST:
                best_left = _left(limits.best_per_day, counts.get("best", 0))
                entry.update(
                    daily_limit=limits.best_per_day,
                    remaining_today=cap(best_left, left_total),
                )
            else:  # the other groups share the daily total
                entry.update(daily_limit=limits.messages_per_day, remaining_today=left_total)
            if has_extra:  # the models the plan lacks in this group are on a bigger plan
                entry["upgrade_to"] = self._upgrade_to(group, snap)
            entry["models"] = [
                {
                    "id": m.id,
                    "label": m.label,
                    "provider": m.provider,
                    "allowed": plan_allows or by_credits or m.id in ent.extra_models,
                    "available": m.id not in down,
                    "think": m.think,
                }
                for m in snap.models
                if m.group is group
            ]
            groups.append(entry)

        usable = {
            m["id"]
            for g in groups
            for m in g["models"]
            if m["allowed"] and m.get("available", True)
        }
        wanted = getattr(ent.grant.plan_version, "default_model", None)
        default_model = (
            wanted if wanted in usable else None
        )  # not included or not answering right now: no preference

        return {
            "plan": {
                "code": ent.grant.plan_version.plan_code,
                "source": ent.grant.source.value,
            },
            "default_group": ent.grant.plan_version.default_group.value,
            "default_model": default_model,
            "messages": {
                "daily_limit": limits.messages_per_day,
                "used_today": used_total,
                "remaining_today": left_total,
                "resets_at": next_ist_midnight(now).astimezone(IST).isoformat(),
            },
            "groups": groups,
        }
