"""The invalidation listener keeps one subscription through quiet periods."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from billing.adapters.valkey.entitlement_cache import ValkeyEntitlementCache


async def test_silence_does_not_end_the_subscription() -> None:
    user = uuid4()
    pubsub = MagicMock(subscribe=AsyncMock(), aclose=AsyncMock())
    pubsub.get_message = AsyncMock(
        side_effect=[{"type": "subscribe", "data": 1}, None, {"type": "message", "data": str(user)}]
    )
    client = MagicMock()
    client.pubsub.return_value = pubsub

    stream = ValkeyEntitlementCache(client).invalidations()
    assert await anext(stream) is None  # subscribed
    assert await anext(stream) == user
    client.pubsub.assert_called_once()
