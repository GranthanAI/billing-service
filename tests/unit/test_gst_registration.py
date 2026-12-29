"""GST_REGISTERED decides what /plans says and what the documents print."""

import dataclasses
import io
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pypdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from billing.adapters.pdf import WeasyPrintRenderer
from billing.api.rest import public
from billing.app.invoices import build_document
from billing.app.records import InvoiceLineRecord, InvoiceRecord
from tests.unit.test_effects_and_invoices import FakeUow, account, cfg, charge

SUPPLIER_GSTIN = "10AAAAA0000A1Z5"
CUSTOMER_GSTIN = "29ABCDE1234F1Z5"


class PlansUow:
    def __init__(self, *_: Any) -> None:
        async def all_current() -> list[Any]:
            return []

        self.plans = SimpleNamespace(all_current=all_current)

    async def __aenter__(self) -> "PlansUow":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


def plans_client(registered: bool) -> TestClient:
    app = FastAPI()
    app.include_router(public.router)
    app.state.engine, app.state.gst_registered = object(), registered
    return TestClient(app)


@pytest.mark.parametrize("registered", [True, False])
def test_plans_reports_the_registration(monkeypatch: pytest.MonkeyPatch, registered: bool) -> None:
    monkeypatch.setattr(public, "SqlUnitOfWork", PlansUow)
    body = plans_client(registered).get("/billing/v1/plans").json()
    assert body["gst_registered"] is registered and body["gst_inclusive"] is registered


def test_the_etag_changes_with_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(public, "SqlUnitOfWork", PlansUow)
    before = plans_client(True).get("/billing/v1/plans").headers["etag"]
    after = plans_client(False).get("/billing/v1/plans", headers={"If-None-Match": before})
    assert after.status_code == 200 and after.headers["etag"] != before
    again = plans_client(False).get(
        "/billing/v1/plans", headers={"If-None-Match": after.headers["etag"]}
    )
    assert again.status_code == 304


async def unregistered_bill() -> tuple[InvoiceRecord, list[InvoiceLineRecord]]:
    uow = FakeUow(acct=account("29", gstin=CUSTOMER_GSTIN, legal_name="Acme"))
    await charge(uow, cfg(gst_registered=False))
    ((inv, lines),) = uow.invoices_
    return inv, lines


def pdf_text(inv: InvoiceRecord, lines: list[InvoiceLineRecord], original: Any = None) -> str:
    config = cfg(gst_registered=False, supplier_gstin=SUPPLIER_GSTIN)  # a stray setting
    doc = build_document(inv, lines, account("29"), config, original)
    reader = pypdf.PdfReader(io.BytesIO(WeasyPrintRenderer().render_sync(doc)))
    return " ".join(" ".join((p.extract_text() or "").split()) for p in reader.pages)


def assert_no_gst(text: str) -> None:
    for banned in ("GSTIN", SUPPLIER_GSTIN, CUSTOMER_GSTIN, "CGST", "SGST", "IGST", "Tax invoice"):
        assert banned not in text


async def test_the_unregistered_pdf_is_a_bill_of_supply_without_tax_or_gstin() -> None:
    inv, lines = await unregistered_bill()
    text = pdf_text(inv, lines)
    for expected in (
        "Bill of supply",
        "BS/2627/000001",
        "Bill of supply: no tax is charged on this document.",
        "499.00",
    ):
        assert expected in text
    assert_no_gst(text)


async def test_a_credit_note_against_a_bill_of_supply_has_no_gstin_either() -> None:
    inv, lines = await unregistered_bill()
    note = dataclasses.replace(
        inv, id=uuid4(), number="CN/2627/000001", kind="credit_note", original_invoice_id=inv.id
    )
    text = pdf_text(note, lines, original=inv)
    assert "Credit note" in text and "BS/2627/000001" in text
    assert_no_gst(text)


async def test_a_tax_invoice_still_prints_both_gstins() -> None:
    uow = FakeUow(acct=account("29", gstin=CUSTOMER_GSTIN, legal_name="Acme"))
    await charge(uow, cfg())
    ((inv, lines),) = uow.invoices_
    text = pdf_text(inv, lines)
    assert SUPPLIER_GSTIN in text and CUSTOMER_GSTIN in text and "IGST" in text
