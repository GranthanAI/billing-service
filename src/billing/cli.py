"""Operator commands: `python -m billing.cli catalog sync` and `pricing seed`.

They connect as the migrator role (BILLING_MIGRATION_DATABASE_URL), because only the migrator
may write plan_versions and the pricing tables.
"""

import argparse
import asyncio
import sys
from datetime import date
from pathlib import Path
from uuid import UUID

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine

from billing.adapters.catalog.catalog_io import spec_to_raw
from billing.adapters.catalog.seed_loader import load_fx_rates, load_model_prices
from billing.adapters.catalog.yaml_loader import CatalogError, load_catalog, parse_catalog
from billing.adapters.clock import SystemClock
from billing.adapters.db.engine import make_engine
from billing.adapters.db.uow import SqlUnitOfWork
from billing.adapters.gateways import make_gateway
from billing.adapters.ids import Uuid7Generator
from billing.adapters.valkey.client import make_valkey
from billing.adapters.valkey.counters import ValkeyCounters
from billing.app.admin import Staff
from billing.app.catalog import CatalogSyncError, sync_catalog
from billing.app.catalog_admin import CatalogAdminService
from billing.app.catalog_diff import describe_diff, diff_specs
from billing.app.catalog_spec import CatalogSpec
from billing.app.errors import CatalogConflict, CatalogInvalid
from billing.app.ports import PlanGateway
from billing.domain.calendar import ist_day
from billing.domain.rating import NoFxRate


class CliSettings(BaseSettings):
    """Only what the CLI needs, so it does not require the API's secrets."""

    model_config = SettingsConfigDict(extra="ignore")

    billing_migration_database_url: str
    payment_gateway: str = "razorpay"
    environment: str = "development"
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""
    payment_simulation: bool = False


def _gateway(settings: CliSettings, engine: AsyncEngine | None = None) -> PlanGateway:
    if (
        not settings.payment_simulation
        and settings.payment_gateway == "razorpay"
        and not (settings.razorpay_key_id and settings.razorpay_key_secret)
    ):
        raise ValueError("RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET are required")
    return make_gateway(
        settings.payment_gateway,
        settings.environment,
        key_id=settings.razorpay_key_id,
        key_secret=settings.razorpay_key_secret,
        webhook_secret=settings.razorpay_webhook_secret,
        clock=SystemClock(),
        simulation=settings.payment_simulation,
        engine=engine,
    )


async def _active_catalog(
    engine: AsyncEngine, path: Path, force_yaml: bool
) -> tuple[CatalogSpec, str]:
    """The catalog to sync: the published one when there is one (it wins over plans.yaml), else the
    YAML file."""
    yaml_spec = load_catalog(path)  # always validated, even when it is not the one used
    if force_yaml:
        return yaml_spec, f"yaml ({path}), forced with --yaml"
    async with SqlUnitOfWork(engine, Uuid7Generator()) as uow:
        row = await uow.catalog.get_active()
    if row is None:
        return yaml_spec, f"yaml ({path})"
    spec = parse_catalog(row["catalog"])
    return (
        spec,
        f"published draft (catalog_version {spec.catalog_version}, published "
        f"{row['published_at']:%Y-%m-%d %H:%M})",
    )


async def _catalog_diff_yaml(path: Path) -> int:
    settings = CliSettings()  # type: ignore[call-arg]
    engine = make_engine(settings.billing_migration_database_url, pool_size=2)
    try:
        spec, source = await _active_catalog(engine, path, force_yaml=False)
    finally:
        await engine.dispose()
    yaml_spec = load_catalog(path)
    print(f"active catalog: {source}")
    print(f"plans.yaml:     {path} (catalog_version {yaml_spec.catalog_version})")
    diff = diff_specs(spec, yaml_spec)  # what changes if plans.yaml replaced the active catalog
    if not diff["changed"]:
        print("no differences")
        return 0
    print("differences (active -> plans.yaml):")
    for line in describe_diff(diff):
        print("  " + line)
    return 0


CLI_STAFF_ID = UUID("00000000-0000-4000-8000-0000000c11c1")  # audit actor for operator commands


async def _catalog_publish_yaml(path: Path, reason: str) -> int:
    load_catalog(path)  # an invalid plans.yaml fails here, before anything touches the database
    settings = CliSettings()  # type: ignore[call-arg]
    engine = make_engine(settings.billing_migration_database_url, pool_size=2)
    gateway = _gateway(settings, engine)
    ids = Uuid7Generator()

    async def no_cache(_owner: UUID) -> None:  # the API invalidates its caches on its own TTL
        return None

    admin = CatalogAdminService(
        lambda: SqlUnitOfWork(engine, ids),
        SystemClock(),
        ids,
        gateway,
        parse=parse_catalog,
        to_raw=spec_to_raw,
        seed=lambda: load_catalog(path),
        parse_error=CatalogError,
        invalidate=no_cache,
    )
    try:
        try:
            result = await admin.publish_yaml(Staff(CLI_STAFF_ID, "billing_admin"), reason)
        except (CatalogInvalid, CatalogConflict) as exc:
            raise ValueError(f"publish refused: {exc}") from None
    finally:
        await engine.dispose()
    if result is None:
        print("no differences: the active catalog already equals plans.yaml")
        return 0
    print(f"published catalog_version {result['catalog_version']} from {path}")
    for line in result["sync"]:
        print("  " + line)
    for entry in result["apply_limits"]:
        print(f"  limits lowered, apply with the admin API: {entry}")
    return 0


async def _catalog_sync(path: Path, dry_run: bool, force_yaml: bool = False) -> int:
    load_catalog(path)  # an invalid plans.yaml fails here, before anything touches the database
    settings = CliSettings()  # type: ignore[call-arg]
    engine = make_engine(settings.billing_migration_database_url, pool_size=2)
    gateway = _gateway(
        settings, engine
    )  # refuses an unsafe gateway; the simulator keeps its plans in Postgres
    ids = Uuid7Generator()
    try:
        spec, source = await _active_catalog(engine, path, force_yaml)
        print(f"catalog source: {source}")
        report = await sync_catalog(
            spec, lambda: SqlUnitOfWork(engine, ids), gateway, SystemClock(), ids, dry_run=dry_run
        )
    finally:
        await engine.dispose()
    for line in report.lines():
        print(line)
    print(f"gateway plans created: {report.gateway_plans_created}")
    print(f"models changed: {report.models_changed}")
    return 0


class RebuildSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    billing_database_url: str
    billing_valkey_url: str
    day_counter_ttl_seconds: int = 172_800
    month_counter_ttl_seconds: int = 40 * 86_400


async def _valkey_rebuild(day: date | None) -> int:
    """Rewrite one IST day's counters (and that month's YouTube counts) from usage_events.

    Open holds are not rebuilt: they last at most 10 minutes and are lost with the instance.
    """
    settings = RebuildSettings()  # type: ignore[call-arg]
    target = day or ist_day(SystemClock().now())
    engine = make_engine(settings.billing_database_url, pool_size=2)
    client = make_valkey(settings.billing_valkey_url)
    counters = ValkeyCounters(
        client,
        day_ttl=settings.day_counter_ttl_seconds,
        month_ttl=settings.month_counter_ttl_seconds,
    )
    try:
        async with SqlUnitOfWork(engine, Uuid7Generator()) as uow:
            per_day = await uow.usage.counts_by_user_for_day(target)
            per_month = await uow.usage.youtube_counts_for_month(target.year, target.month)
        for user_id, counts in per_day.items():
            await counters.rebuild_day(user_id, target, counts)
        for user_id, videos in per_month.items():
            await counters.rebuild_month(user_id, target.year, target.month, {"youtube": videos})
    finally:
        await client.aclose()
        await engine.dispose()
    users = len(set(per_day) | set(per_month))
    print(f"rebuilt counters for {users} user(s) for {target}")
    return 0


async def _invoices_backfill() -> int:
    """Queue the one-off `invoice.backfill` job (the worker does the rendering)."""
    settings = RebuildSettings()  # type: ignore[call-arg]
    engine = make_engine(settings.billing_database_url, pool_size=2)
    clock = SystemClock()
    try:
        async with SqlUnitOfWork(engine, Uuid7Generator()) as uow:
            now = clock.now()
            await uow.jobs.enqueue(
                "invoice.backfill", {}, now, f"invoice.backfill:{now.isoformat()}"
            )
    finally:
        await engine.dispose()
    print("queued invoice.backfill; the worker will render the missing PDFs")
    return 0


async def _costs_import(provider: str, path: Path) -> int:
    """Load `day,cost_inr` rows into provider_costs (an upsert: re-importing a day replaces it)."""
    from billing.app.reconciliation import parse_cost_csv

    rows = parse_cost_csv(path.read_text(encoding="utf-8"))
    settings = RebuildSettings()  # type: ignore[call-arg]
    engine = make_engine(settings.billing_database_url, pool_size=2)
    try:
        async with SqlUnitOfWork(engine, Uuid7Generator()) as uow:
            for day, micro in rows:
                await uow.admin.upsert_provider_cost(provider, day, micro, path.name)
    finally:
        await engine.dispose()
    print(f"imported {len(rows)} day(s) of {provider} cost from {path.name}")
    return 0


class KafkaSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    kafka_bootstrap_servers: str


async def _dlq_replay(topic: str, limit: int | None) -> int:
    from billing.adapters.kafka.dlq import replay

    result = await replay(KafkaSettings().kafka_bootstrap_servers, topic, limit=limit)  # type: ignore[call-arg]
    print(f"replayed {result.replayed} message(s) from {topic}; skipped {result.skipped}")
    return 0


async def _pricing_seed(prices: Path, fx: Path) -> int:
    price_rows = load_model_prices(prices)
    fx_rows = load_fx_rates(fx)
    settings = CliSettings()  # type: ignore[call-arg]
    engine = make_engine(settings.billing_migration_database_url, pool_size=2)
    try:
        async with SqlUnitOfWork(engine, Uuid7Generator()) as uow:
            for p in price_rows:
                await uow.pricing.add_model_price(
                    model=p.model,
                    provider=p.provider,
                    model_group=p.group,
                    input_usd_per_m=p.input_usd_per_m,
                    cached_input_usd_per_m=p.cached_input_usd_per_m,
                    output_usd_per_m=p.output_usd_per_m,
                    effective_from=p.effective_from,
                )
            for r in fx_rows:
                await uow.pricing.add_fx_rate(r.effective_from, r.usd_inr, r.source)
    finally:
        await engine.dispose()
    print(f"seeded {len(price_rows)} model prices and {len(fx_rows)} fx rate(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="billing")
    top = parser.add_subparsers(dest="group", required=True)

    catalog = top.add_parser("catalog").add_subparsers(dest="cmd", required=True)
    sync = catalog.add_parser("sync", help="sync config/plans.yaml into plan_versions")
    sync.add_argument("--file", default="config/plans.yaml", type=Path)
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument(
        "--yaml", action="store_true", help="use plans.yaml even when a catalog was published"
    )
    diff_cmd = catalog.add_parser(
        "diff-yaml", help="show where plans.yaml and the active catalog differ"
    )
    diff_cmd.add_argument("--file", default="config/plans.yaml", type=Path)

    publish_cmd = catalog.add_parser(
        "publish-yaml", help="publish plans.yaml as the active catalog (audited)"
    )
    publish_cmd.add_argument("--file", default="config/plans.yaml", type=Path)
    publish_cmd.add_argument("--reason", required=True)

    pricing = top.add_parser("pricing").add_subparsers(dest="cmd", required=True)
    seed = pricing.add_parser("seed", help="load model prices and FX rates (idempotent)")
    seed.add_argument("--prices", default="config/seed/model_prices.yaml", type=Path)
    seed.add_argument("--fx", default="config/seed/fx_rates.yaml", type=Path)

    dlq = top.add_parser("dlq").add_subparsers(dest="cmd", required=True)
    replay_cmd = dlq.add_parser("replay", help="republish dead-lettered messages to their source")
    replay_cmd.add_argument("--topic", required=True, help="e.g. billing.usage.dlq")
    replay_cmd.add_argument("--limit", type=int, default=None, help="at most this many messages")

    invoices = top.add_parser("invoices").add_subparsers(dest="cmd", required=True)
    invoices.add_parser("backfill", help="queue a PDF render for every invoice without one")

    costs = top.add_parser("costs").add_subparsers(dest="cmd", required=True)
    cost_import = costs.add_parser("import", help="import a provider's daily cost export (CSV)")
    cost_import.add_argument("--provider", required=True, help="e.g. anthropic, groq, google")
    cost_import.add_argument("--file", required=True, type=Path, help="CSV with day,cost_inr")

    valkey = top.add_parser("valkey").add_subparsers(dest="cmd", required=True)
    rebuild = valkey.add_parser("rebuild", help="rebuild one day's counters from usage_events")
    rebuild.add_argument("--day", type=date.fromisoformat, default=None, help="IST day, YYYY-MM-DD")

    args = parser.parse_args(argv)
    try:
        if args.group == "invoices":
            return asyncio.run(_invoices_backfill())
        if args.group == "costs":
            return asyncio.run(_costs_import(args.provider, args.file))
        if args.group == "dlq":
            return asyncio.run(_dlq_replay(args.topic, args.limit))
        if args.group == "valkey":
            return asyncio.run(_valkey_rebuild(args.day))
        if args.group == "catalog":
            if args.cmd == "diff-yaml":
                return asyncio.run(_catalog_diff_yaml(args.file))
            if args.cmd == "publish-yaml":
                return asyncio.run(_catalog_publish_yaml(args.file, args.reason))
            return asyncio.run(_catalog_sync(args.file, args.dry_run, args.yaml))
        return asyncio.run(_pricing_seed(args.prices, args.fx))
    except (CatalogError, CatalogSyncError, NoFxRate, ValueError, NotImplementedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
