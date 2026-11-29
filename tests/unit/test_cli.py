from pathlib import Path

import pytest

from billing.cli import main
from billing.settings import check_gateway_allowed

ROOT = Path(__file__).resolve().parents[2]


def test_invalid_catalog_exits_nonzero_before_touching_the_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BILLING_MIGRATION_DATABASE_URL", raising=False)  # would fail if reached
    bad = tmp_path / "plans.yaml"
    bad.write_text((ROOT / "config/plans.yaml").read_text().replace("  custom_modes: 3\n", ""))
    assert main(["catalog", "sync", "--file", str(bad)]) == 1
    assert "custom_modes" in capsys.readouterr().err


def test_fake_gateway_is_refused_in_production(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BILLING_MIGRATION_DATABASE_URL", "postgresql+asyncpg://x@nowhere/x")
    monkeypatch.setenv("PAYMENT_GATEWAY", "fake")
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert main(["catalog", "sync", "--file", str(ROOT / "config/plans.yaml")]) == 1
    assert "refused" in capsys.readouterr().err
    with pytest.raises(ValueError):
        check_gateway_allowed("fake", "production")
    check_gateway_allowed("fake", "development")
    check_gateway_allowed("razorpay", "production")


def test_razorpay_needs_credentials(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BILLING_MIGRATION_DATABASE_URL", "postgresql+asyncpg://x@nowhere/x")
    monkeypatch.setenv("PAYMENT_GATEWAY", "razorpay")
    monkeypatch.delenv("RAZORPAY_KEY_ID", raising=False)
    monkeypatch.delenv("RAZORPAY_KEY_SECRET", raising=False)
    assert main(["catalog", "sync", "--file", str(ROOT / "config/plans.yaml")]) == 1
    assert "RAZORPAY_KEY_ID" in capsys.readouterr().err


def test_s26_e2e_script_cleans_up_its_published_catalog() -> None:
    """The e2e-down draft once outlived the run and overrode plans.yaml in the dev database."""
    text = (ROOT / "scripts/e2e/s26_catalog_draft_publish_revert.sh").read_text()
    assert "trap cleanup EXIT" in text
    assert "catalog publish-yaml" in text
    assert text.index("trap cleanup EXIT") < text.index("e2e-up-")  # armed before it publishes
    assert text.index("need_stack") < text.index("admin POST /catalog/drafts")
