# Testing and Quality Checks

## Latest results (2026-12-02)

| Check | Command | Result |
|---|---|---|
| Python suite (unit, integration, e2e) | `npm test` or `python -m pytest -q` (venv active) | **133 passed in ~10 s, 0 warnings** |
| Frontend lint | `npm --workspace=frontend run lint` | Passed, no ESLint findings |
| Frontend production build | `npm run build:frontend` | Passed |

## How the tests run without Redis or PostgreSQL

- **fakeredis + lupa**: an in-memory Redis that runs the *real* Lua scripts (`reserve.lua`, `confirm.lua`,
  `release.lua`), so atomicity and idempotency are tested for real.
- **MockAsyncSession** (`tests/conftest.py`): an in-memory stand-in for the SQLModel async session.
- **In-process service calls**: Payment's HTTP calls to Inventory are routed straight into the Inventory
  app (ASGI transport), so cross-service flows run without network ports.
- `pytest.ini` sets the test paths and `pythonpath`, and filters redis-om's Pydantic-v1 deprecation warnings.

These prove application behaviour, not real Redis/PostgreSQL interoperability or a browser workflow.
`tests/e2e` can run against a live stack with `LIVE_TEST=true`, but several of its assertions read the
in-memory test database, so that mode is not wired into CI yet.

## What is covered

| Folder | Tests | Highlights |
|---|---:|---|
| `tests/unit/` | 52 | 1.5% fee rounding; checkout validation (price hike/drop, out of stock); **two valid tokens for the last unit → exactly one order wins**; input boundaries; reservation engine; reconciliation-worker scheduling and failure isolation |
| `tests/integration/` | 21 | Route behaviour; payment decline releases stock; deleted product blocks checkout; admin price edit does not undo a reservation; admin restock keeps reconciliation clean; inventory worker releases on `order_failed`; payment worker expires in-flight orders on `reservation_released`; reaper releases only overdue reservations; stock audit invariant |
| `tests/e2e/` | 60 | Tier 1 features · Tier 2 boundaries (tokens expired/tampered, sub-penny prices) · Tier 3 cross-feature (price change + depletion, payment failure restoration, TTL expiry) · Tier 4 scenarios (**100 buyers for 10 units**, delayed payment, abandoned checkout, discrepancy injection and alert) |

## Repeat checks

```powershell
# from the project root, with the virtual environment activated
npm test
npm --workspace=frontend run lint
npm run build:frontend
```
