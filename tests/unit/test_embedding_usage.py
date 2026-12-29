"""memory-service's embedding usage.metered events, through the real billing-usage consumer and the
real seed price book: rated, stored, not dead-lettered. No database and no Kafka."""

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from billing.adapters.catalog.seed_loader import load_model_prices
from billing.adapters.kafka import consumer as consumer_mod
from billing.adapters.kafka.usage_consumer import make_usage_consumer
from billing.app.usage import UsageService
from billing.domain.rating import ModelPrice, PriceBook

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[2]
MODEL = "text-embedding-3-small"


def seed_book() -> PriceBook:
    rows = load_model_prices(ROOT / "config" / "seed" / "model_prices.yaml")
    rows.sort(key=lambda r: r.effective_from)
    return PriceBook(
        {
            r.model: ModelPrice(r.input_usd_per_m, r.cached_input_usd_per_m, r.output_usd_per_m)
            for r in rows
        }
    )


class Uow:
    def __init__(self) -> None:
        self.rows: list = []
        self.claimed: set[str] = set()
        self._pending: set[str] = set()  # claims of the open transaction
        account = SimpleNamespace(id=uuid4())

        async def claim(_consumer: str, key: str) -> bool:
            new = key not in self.claimed
            self._pending.add(key)
            return new

        def returning(value: object):  # type: ignore[no-untyped-def]
            async def call(*_: object) -> object:
                return value

            return call

        async def insert(row: object) -> None:
            self.rows.append(row)

        self.processed = SimpleNamespace(claim=claim)
        self.accounts = SimpleNamespace(get_or_create=returning(account))
        self.subscriptions = SimpleNamespace(live_for_account=returning(None))
        self.pricing = SimpleNamespace(
            price_book_at=returning(seed_book()), fx_at=returning(Decimal("95"))
        )
        self.usage = SimpleNamespace(insert=insert)
        self.plans = SimpleNamespace(by_id=returning(None))

    async def __aenter__(self) -> "Uow":
        return self

    async def __aexit__(self, exc_type: object, *_: object) -> None:
        if exc_type is None:  # a failed transaction rolls its claim back
            self.claimed |= self._pending
        self._pending.clear()


class Producer:
    def __init__(self) -> None:
        self.dead: list = []

    async def send_and_wait(self, *args: object) -> None:
        self.dead.append(args)


class FakeAioConsumer:
    def __init__(self, *_: object, **__: object) -> None:
        pass

    async def commit(self, _offsets: object) -> None:
        pass


def event(feature: str, model: str = MODEL) -> dict:
    """The shape memory-service's usage_metering.build_event writes."""
    return {
        "event_type": "usage.metered",
        "schema_version": "1.0",
        "event_id": str(uuid4()),
        "occurred_at": "2026-12-29T10:00:00Z",
        "producer": "memory-service",
        "user_id": str(uuid4()),
        "conversation_id": None,
        "request_message_id": None,
        "feature": feature,
        "calls": [
            {
                "provider": "openai",
                "model": model,
                "purpose": feature,
                "input_tokens": 2000,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "usage_estimated": False,
            }
        ],
        "fixed_cost_micro_inr": 0,
    }


async def consume(monkeypatch: pytest.MonkeyPatch, *events: dict) -> tuple[Uow, Producer]:
    monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", FakeAioConsumer)
    uow, producer = Uow(), Producer()
    grant = SimpleNamespace(billing_account_id=None, plan_version=SimpleNamespace(id=uuid4()))

    async def resolve(_user: object) -> object:
        return SimpleNamespace(grant=grant)

    service = UsageService(
        lambda: uow,  # type: ignore[arg-type,return-value]
        SimpleNamespace(resolve=resolve),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
    )
    consumer = make_usage_consumer(
        service,
        bootstrap_servers="unused:9092",
        client_id="test",
        producer=producer,  # type: ignore[arg-type]
        backoff=(0.0,),
    )
    for offset, body in enumerate(events):
        await consumer._process(
            SimpleNamespace(  # type: ignore[arg-type]
                topic="usage.metered",
                partition=0,
                offset=offset,
                key=body["user_id"].encode(),
                value=json.dumps(body).encode(),
                headers=[],
            )
        )
    return uow, producer


@pytest.mark.parametrize("feature", ["memory.facts", "memory.lookup"])
async def test_an_embedding_event_is_priced_and_stored(
    monkeypatch: pytest.MonkeyPatch, feature: str
) -> None:
    body = event(feature)
    uow, producer = await consume(monkeypatch, body, body)  # a redelivery counts once
    assert producer.dead == []
    (row,) = uow.rows
    # 2000 tokens x US$0.02 per 1M x 95 INR = 3800 micro-rupees
    assert (row.cost_micro_inr, row.kind, row.price_paise, row.billable_units) == (
        3800,
        "aux",
        0,
        0,
    )
    assert row.aux_input_tokens == 2000 and row.provider_costs == {"openai": 3800}


async def test_an_unpriced_embedding_model_would_be_dead_lettered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow, producer = await consume(monkeypatch, event("memory.facts", "text-embedding-unknown"))
    assert len(producer.dead) == 1 and uow.rows == []
