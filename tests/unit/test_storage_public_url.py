"""Invoice links are signed for OBJECT_STORE_PUBLIC_ENDPOINT; reads and writes stay internal."""

from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import pytest
from botocore.auth import S3SigV4QueryAuth  # type: ignore[import-untyped]
from botocore.awsrequest import AWSRequest  # type: ignore[import-untyped]
from botocore.credentials import Credentials  # type: ignore[import-untyped]
from botocore.httpsession import URLLib3Session  # type: ignore[import-untyped]

from billing.adapters.storage import S3Storage
from billing.settings import Settings
from billing.wiring import make_storage

INTERNAL = "http://file-minio:9000"
PUBLIC = "https://files.example.com"


def storage(public: str) -> S3Storage:
    return S3Storage(
        endpoint_url=INTERNAL,
        bucket="billing-invoices",
        access_key="ak",
        secret_key="sk",
        public_endpoint_url=public,
    )


def signature_for(url: str, host: str) -> str:
    """Signs the link again, for `host`, with botocore's own S3 presign signer."""
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query) if k != "X-Amz-Signature"]
    request = AWSRequest(method="GET", url=f"https://{host}{parts.path}?{urlencode(pairs)}")
    request.context["timestamp"] = dict(pairs)["X-Amz-Date"]
    signer = S3SigV4QueryAuth(Credentials("ak", "sk"), "s3", "us-east-1")
    string_to_sign = signer.string_to_sign(request, signer.canonical_request(request))
    return str(signer.signature(string_to_sign, request))


async def test_link_uses_the_public_https_host_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_network(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("signing must not make a network call")

    monkeypatch.setattr(URLLib3Session, "send", no_network)
    url = await storage(PUBLIC).presigned_get("inv/1.pdf", 600)
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc) == ("https", "files.example.com")
    assert parts.path == "/billing-invoices/inv/1.pdf"
    query = parse_qs(parts.query)
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert query["X-Amz-SignedHeaders"] == ["host"]
    assert query["X-Amz-Signature"] == [signature_for(url, "files.example.com")]
    assert query["X-Amz-Signature"] != [signature_for(url, "file-minio:9000")]


async def test_without_a_public_endpoint_links_are_unchanged() -> None:
    url = await storage("").presigned_get("inv/1.pdf", 600)
    assert url.startswith(f"{INTERNAL}/billing-invoices/inv/1.pdf?")


def test_reads_and_writes_keep_the_internal_endpoint() -> None:
    s = storage(PUBLIC)
    assert s._endpoint == INTERNAL


def test_settings_reach_the_storage() -> None:
    settings = Settings(
        billing_database_url="x", billing_valkey_url="x", kafka_bootstrap_servers="x",
        razorpay_key_id="k", razorpay_key_secret="s", razorpay_webhook_secret="w",
        service_token_keys="t", supplier_state_code="10", gateway_shared_secret="g",
        object_store_endpoint=INTERNAL, object_store_access_key="ak",
        object_store_secret_key="sk", object_store_public_endpoint=PUBLIC,
    )  # fmt: skip
    made = make_storage(settings)
    assert isinstance(made, S3Storage)
    assert (made._endpoint, made._public_endpoint) == (INTERNAL, PUBLIC)
