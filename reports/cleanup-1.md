# Cleanup 1: pre-existing test and lint failures

All of these failed before the 22 Nov quick-wins work. No behaviour changes in src.

## 1. tests/unit/domain/test_catalog_entitlements.py
- test_price_for_and_models asserted Free cannot use claude-haiku-5-5. Free's lineup changed on purpose
  (b8b369b: Free = Fast + gpt-oss-120b + Claude Haiku 5.5 + GPT-6 Luna), and the fixtures load config/plans.yaml,
  so the test was wrong about the product. Now asserts Free allows haiku and gpt-6-luna and still not sonnet.
- Behind that, the same test asserted Pro cannot use claude-sonnet-5-5, but plans.yaml gives Pro groups
  [fast, smart, best]. The test was stale; it now asserts Pro allows sonnet.
- test_fixture_limits asserted Max best_per_day == 12. plans.yaml says 15 for individual Max (12 is only the
  org_max company variant), so the test was fixed to 15.

## 2. mypy (9 errors in src/billing/app/catalog.py), types/renames only
- PlanRepo.set_gateway_plan_ids in ports.py lacked the gateway_kind argument that the DB adapter and
  sync_catalog already use; the port now matches (optional, default None).
- In sync_catalog a local dict named `ids` shadowed the IdGenerator parameter `ids`, and `action` / `new_id`
  reused names bound earlier with other types. Renamed to plan_ids, pid_action, gw_plan_id.

## 3. ruff (267 findings) and migration 0023 line length
- ruff --fix: unsorted imports, unused imports, extraneous parens, quoted annotation.
- ruff format on the files with long lines, then line-wrapping by hand/script: comments and docstrings re-flowed,
  long string literals split into adjacent literals (identical value), long dict/call lines one item per line,
  two over-long test names shortened (test_a_priced_model_..., test_gemini_3_8_flash_...).
- E741 `l` -> `ln` in tests/unit/test_tidy_env.py. F841 created_before in tests/integration/test_catalog.py:
  the variable was never used; it now backs an assertion (gw.created == created_before) that matches its comment
  (stricter, not weaker).
- migrations/versions/0023_model_think_flag.py docstring re-wrapped to 100 columns.
- No ruff/mypy config change and no per-file ignores were added.

## Verification
make lint exits 0; make test-fast green (log in the run). Integration tests were not run (they need the DB
containers); the touched integration files were only checked for collection.
