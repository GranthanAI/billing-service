# Leftovers 1: the leftover published catalog

## C1. What created `e2e-down-1795272514`
`scripts/e2e/s26_catalog_draft_publish_revert.sh` (e2e scenario s26). It runs against the live dev
stack (not a pytest, no test database): it publishes a Pro rise (`e2e-up-<stamp>`), then publishes the
revert as `e2e-down-<stamp>`. A published catalog cannot be deleted and wins over plans.yaml, so the
revert stayed active. Fix: the script now arms `trap cleanup EXIT` right after reading the catalog;
if the run started on plans.yaml it runs `catalog publish-yaml`, so plans.yaml is active again.
Test: `tests/unit/test_cli.py::test_s26_e2e_script_cleans_up_its_published_catalog`.
The script is an e2e against the dev stack by design; no pytest creates drafts in the dev database
(the catalog_admin integration tests use per-run databases).

## C2. `catalog publish-yaml --reason "<text>"`
`CatalogAdminService.publish_yaml` creates a draft from plans.yaml and publishes it (same validation,
impact check, sync and audit as the editor). It does nothing when plans.yaml already equals the active
catalog. Note: the catalog_version in plans.yaml must differ from the active one (existing rule).
Audit actor is a fixed CLI staff id. Test: `test_publish_yaml_makes_the_active_catalog_equal_plans_yaml`.

## C3. Startup warning
`warn_if_yaml_differs` (called in `main_api` after the catalog source log) logs ONE
`catalog_differs_from_plans_yaml` warning with the changed plan codes and both commands; it never
changes the catalog. Same test as C2 (also asserts no warning when equal).

## C4. Dev database
- Before: active `e2e-down-1795272514`; diff-yaml showed think_longer_per_day 0 -> 10/30/20/20 for pro, max, org_max.
- `publish-yaml` published `2026-11-22-think-longer`. Pro stayed at v10 (unchanged, reused), think_longer_per_day 10, messages_per_day 60. Only new gateway (simulator) plan ids were created.
- After: `catalog diff-yaml` prints "no differences".
- The e2e Pro override ("e2e quick wins") still points at pro v10 and is live until 2026-12-30; no re-grant needed.
- Billing was NOT restarted; the parent must restart it.

## Also
Two stale literals `2026-11-15` in `tests/integration/test_catalog_admin.py` (plans.yaml version moved on) now read `base_raw()["catalog_version"]`.
Integration tests ran against the existing graphgpt-postgres (own per-run databases).

## Tests and exit codes
- unit+property+health: 516 passed, 1 failed (`test_generated_code_matches_the_protos`, fails on the untouched tree too: gen_proto.py exits 1). exit 1.
- `tests/integration/test_catalog_admin.py`: 9 passed (incl. the new one). `tests/unit/test_cli.py`: 4 passed.
- ruff 0, mypy 0, lint-imports 0.
- The full integration suite was NOT completed: a first attempt pointed TEST_VALKEY_URL at the dev billing-valkey (db 0) and its conftest runs flushdb, so I killed it. Dev valkey db0 counters may have been flushed or polluted: restart billing and run `valkey rebuild` if counters look wrong.
