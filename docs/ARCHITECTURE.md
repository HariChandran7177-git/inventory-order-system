# Architecture: Inventory & Order Management System

This document explains the project from the ground up: what it does, the ideas it is built on, the
technologies it uses, and exactly how a purchase moves through the system, including what happens
when things go wrong.

---

## 1. The project in plain words

It is an online shop split into two independent back-end services and a web front end:

- **Inventory Service** knows *what is for sale*: products, prices and how many units are left.
- **Payment Service** knows *what was bought*: orders and payments.
- **Frontend** is the shop window and admin screens a person clicks through.

A shop like this has three classic ways to go wrong, and the whole design exists to prevent them:

| Problem | Example | How this project prevents it |
| :--- | :--- | :--- |
| **Overselling** | 1 unit left, two people click "Buy" at the same moment, both are charged | Stock is taken by an **atomic Lua script inside Redis**: only one of them can get the unit |
| **Wrong price** | Customer saw $50, admin raised it to $60, customer is charged $60 (or tampers the request to pay $1) | Checkout issues a **signed token** that locks the price the customer agreed to; the server refuses a tampered token |
| **Inconsistent status** | Payment failed but stock stays "held" forever, or an order says "paid" but stock was never taken | A strict **order state machine**, **compensation** (release stock on failure), a **reaper** for abandoned checkouts and a **reconciliation audit** that detects any remaining drift |

---

## 2. Core ideas, explained from basics

**Microservice.** A small program that owns one job and its own data. Inventory never touches Payment's
database and Payment never touches Inventory's Redis; they only talk over HTTP or events. That way each can
be changed, scaled or restarted alone.

**Redis.** An in-memory key-value database: extremely fast reads and writes. Inventory keeps products,
stock and reservations in Redis.

**Lua script (atomicity).** Redis can run a small Lua program *as one indivisible step*: while it runs, no
other command touches Redis. "Check stock, then subtract" done as two separate commands has a gap in which
another buyer can sneak in; done in one Lua script there is no gap.

**Reservation.** Instead of subtracting stock only after payment (too late: two people could both pay
for the last unit), the order first *reserves* the units. Reserved units are off the shelf for a few
minutes while payment happens. Then the reservation is either **confirmed** (sold) or **released**
(back on sale).

**HMAC-signed token.** A short text containing `{product, quantity, price, expiry}` plus a signature made
with a secret only the server knows. If anyone changes a single character (say, the price), the signature
no longer matches and the server rejects it.

**Redis Streams, consumer groups, PEL.** A stream is an append-only log of events
(`order_failed`, `reservation_released`, ...). A *consumer group* lets a worker read new events and
*acknowledge* (XACK) each one when done. Anything read but not yet acknowledged sits in the
**Pending Entries List (PEL)**; if a worker crashes mid-event, it reclaims those on restart (`XAUTOCLAIM`),
so no event is lost.

**Saga with compensation.** A purchase spans two services, so there is no single database transaction.
Instead each step has an "undo" (a *compensation*): if payment fails after stock was reserved, the
reservation is released.

**Reconciliation.** A periodic audit that checks the books still balance:
`available = initial − sold − reserved` for every product, and no stock held for orders that already failed.

**Cache-aside.** Product reads are cached for 10 minutes; any write (update, reservation, release) deletes
the cached copy so the next read is fresh.

---

## 3. Technologies used

| Layer | Technology | Version | Used for |
| :--- | :--- | :--- | :--- |
| Language (backend) | **Python** | 3.11 | Both services and all workers |
| Web framework | **FastAPI** + **Uvicorn** | 0.115 / 0.34 | Async REST APIs, request validation, OpenAPI docs at `/docs` |
| Validation | **Pydantic** | 2.11 | Request/response schemas, field constraints (e.g. `quantity > 0`) |
| Inventory data | **Redis** + **redis-om** | Redis 7, redis-om 0.3.5 | Product hashes, reservations, Lua scripts, streams |
| Atomic stock ops | **Redis Lua** | built into Redis | `reserve.lua`, `confirm.lua`, `release.lua`, admin stock edit |
| Caching | **fastapi-cache2** | 0.2.2 | Cache-aside for product reads (600 s TTL) |
| Order data | **PostgreSQL** + **SQLModel** (SQLAlchemy) + **asyncpg** | 16 / 0.0.24 / 0.30 | Orders, payments, reconciliation reports |
| Service-to-service | **HTTPX** | 0.28 | Payment → Inventory calls, with connection retries |
| Events | **Redis Streams** | Redis 7 | `order_confirmed`, `order_failed`, `reservation_released`, `reconciliation_alerts` |
| Logging | **Loguru** | 0.7 | Structured logs with request-id / order-id correlation |
| Frontend | **React** + **React Router** + **Vite** | 19 / 7 / 6 | SPA: storefront, cart, two-step checkout, orders, admin |
| UI kit | **Bootstrap** + Bootstrap Icons | 5.3 | Layout and components |
| Containers | **Docker** + **docker-compose**, **nginx** | nginx 1.27 | Runs the whole stack; nginx serves the built frontend |
| Tests | **pytest**, pytest-asyncio, **fakeredis** + **lupa** | | 133 tests, no real Redis/Postgres needed (lupa runs the real Lua scripts) |
| CI | **GitHub Actions** | | Runs the test suite on every push/PR to `main` |

---

## 4. System architecture

```mermaid
flowchart LR
    Browser["Browser<br/>React SPA :3000"]

    subgraph Inventory["Inventory Service :8000 (owns Redis data)"]
        InvAPI["FastAPI<br/>/inventory/* · /reservations/*"]
        Lua["Lua scripts<br/>reserve · confirm · release"]
        InvWorker["inventory-worker<br/>consumes order_failed"]
    end

    subgraph Payment["Payment Service :8001 (owns PostgreSQL data)"]
        PayAPI["FastAPI<br/>/checkout/validate · /orders · /reconciliation/run"]
        Gateway["MockPaymentGateway"]
        PayWorker["payment-worker<br/>consumes reservation_released"]
    end

    Recon["reconciliation-worker<br/>every 30 s"]
    Redis[("Redis 7<br/>products · reservations · streams · cache")]
    PG[("PostgreSQL 16<br/>orders · payments · reconciliation_reports")]

    Browser -->|catalog, admin| InvAPI
    Browser -->|checkout, orders| PayAPI
    PayAPI -->|"HTTP: product, reserve, confirm, release, audit"| InvAPI
    PayAPI --> Gateway
    InvAPI --> Lua --> Redis
    InvAPI --> Redis
    PayAPI --> PG
    PayAPI -->|"XADD order_confirmed / order_failed / reconciliation_alerts"| Redis
    InvAPI -->|"XADD reservation_released"| Redis
    Redis -->|order_failed| InvWorker
    Redis -->|reservation_released| PayWorker
    PayWorker --> PG
    Recon -->|"POST /reservations/expire"| InvAPI
    Recon -->|"POST /reconciliation/run"| PayAPI
```

**Rule of ownership.** Each store has exactly one owner. Payment learns about stock only through
Inventory's HTTP API (including the audit endpoint), never by reading Redis keys.

**Synchronous vs asynchronous.**
- *HTTP (sync)* when the caller needs the answer right now: "is this in stock?", "reserve 2 units", "confirm", "release".
- *Streams (async)* for things that must eventually happen even if a service was briefly down:
  retrying a lost release, marking an abandoned order as expired, alerting on a discrepancy.

---

## 5. Data model

### Inventory (Redis)

| Key | Type | Fields / content |
| :--- | :--- | :--- |
| `inventory_order_system:inventory.Product:{pk}` | hash | `name`, `price`, `quantity` (available now), `initial_quantity`, `confirmed_sold_units`, `category`, `creation_time` |
| `reservation:{order_id}` | hash | `order_id`, `product_id`, `quantity`, `status` (`RESERVED` → `CONFIRMED` / `RELEASED`), `created_at`, `expires_at` |
| `inventory:active_reservations:{pk}` | set | order ids currently holding stock for that product |
| `fastapi-cache:*` | string | cached product responses (600 s) |

The **stock invariant** every product must satisfy:

```
quantity == initial_quantity − confirmed_sold_units − (units held by RESERVED reservations)
```

An admin restock (`PUT quantity`) moves `initial_quantity` by the same amount, atomically, so the invariant still holds.

### Payment (PostgreSQL)

| Table | Key columns |
| :--- | :--- |
| `orders` | `order_id` (UUID), `product_id`, `price`, `fee_per_unit`, `total`, `order_quantity`, `status`, `created_at` |
| `payments` | `payment_id`, `order_id`, `amount`, `payment_method`, `status`, `provider_tx_id`, `created_at` |
| `reconciliation_reports` | `id`, `product_id`, `type` (`STOCK_MISMATCH` / `ORPHANED_RESERVATION`), `expected`, `actual`, `status`, `detected_at` |

### Money

```
fee_per_unit = price × 1.5%, rounded half-up to the cent (Decimal; same integer rule in the UI)
total        = (price + fee_per_unit) × quantity
```
Prices are shown including 5% GST; the storefront displays the GST portion as `price − price / 1.05`.

---

## 6. Order lifecycle (state machine)

```mermaid
stateDiagram-v2
    [*] --> PENDING: valid token, order row created
    PENDING --> RESERVED: reserve.lua took the stock
    PENDING --> FAILED: out of stock / inventory unreachable
    RESERVED --> CONFIRMED: payment OK and confirm.lua succeeded
    RESERVED --> FAILED: payment declined, or confirm refused (reservation expired)
    RESERVED --> EXPIRED: checkout abandoned, reaper released the stock
    PENDING --> EXPIRED: reservation released while order still pending
    CONFIRMED --> [*]
    FAILED --> [*]
    EXPIRED --> [*]
```

`OrderStateMachine` rejects any other transition with **409 Conflict** (e.g. `CONFIRMED → PENDING`).

---

## 7. The checkout flow, step by step

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant FE as Frontend
    participant P as Payment API
    participant I as Inventory API
    participant R as Redis
    participant G as Payment Gateway
    participant DB as PostgreSQL

    C->>FE: Review cart
    FE->>P: POST /orders/validate (all cart items)
    P->>I: GET /inventory/product/{id} (per item)
    P-->>FE: per item: ok / price hike / price drop / insufficient stock
    Note over FE: Customer accepts any price change

    C->>FE: Pay
    loop each cart item
        FE->>P: POST /checkout/validate {product, qty, displayed_price}
        P->>I: GET /inventory/product/{id}
        P-->>FE: status=valid + signed token (price locked, 5 min)
        FE->>P: POST /orders {validation_token}
        P->>P: verify signature + expiry
        P->>DB: INSERT order (PENDING)
        P->>I: POST /reservations {order_id, product, qty, ttl 300s}
        I->>R: EVAL reserve.lua (check + subtract, atomic)
        I-->>P: reserved
        P->>DB: status = RESERVED
        P->>G: charge
        alt payment succeeded
            P->>I: POST /reservations/{id}/confirm (confirm.lua)
            P->>DB: status = CONFIRMED, payment row
            P->>R: XADD order_confirmed
        else declined (or confirm refused)
            P->>DB: status = FAILED, payment row
            P->>I: POST /reservations/{id}/release (release.lua)
            P->>R: XADD order_failed
        end
        P-->>FE: order (CONFIRMED or FAILED)
    end
```

**Why the order is marked CONFIRMED only after inventory confirms:** if a payment is very slow the
reservation can expire and its units go back on sale. Confirming stock first means an order is never
"paid" for units someone else already bought; in that case the order fails instead.

### Why this cannot oversell

Two customers both get a valid token for the last unit (a token checks stock but does *not* hold it).
Both orders call `reserve.lua`. Redis runs the two scripts one after the other, never interleaved:
the first sees `quantity = 1`, takes it; the second sees `quantity = 0` and gets `INSUFFICIENT_STOCK`,
so that order fails with 400 before any charge. Covered by
`tests/unit/test_stock_validation.py::test_last_unit_two_valid_tokens_only_one_order_wins` and the
100-buyers-for-10-units flash-sale scenario in `tests/e2e/test_tier4_scenarios.py`.

---

## 8. Events (Redis Streams)

| Stream | Published by | Consumed by | Effect |
| :--- | :--- | :--- | :--- |
| `order_confirmed` | Payment (order confirmed) | (none yet; audit trail / future consumers) | |
| `order_failed` | Payment (order failed) | **inventory-worker** | Releases the order's reservation again. Safety net for a release HTTP call that never arrived. Idempotent. |
| `reservation_released` | Inventory (any release, incl. reaper) | **payment-worker** | If the order is still `PENDING`/`RESERVED`, mark it `EXPIRED` |
| `reconciliation_alerts` | Payment (reconciliation) | (operators / monitoring) | One event per stock mismatch |

Workers acknowledge an event only after handling it. An unexpected error (e.g. database down) leaves
it in the PEL and it is retried on restart. A permanent "nothing to do" outcome (reservation never
existed) is acknowledged so it does not loop forever.

---

## 9. Background jobs

The **reconciliation-worker** is a small scheduler with no data of its own. Every
`RECONCILIATION_INTERVAL_SECONDS` (30 s in compose) it calls:

1. `POST /reservations/expire` on Inventory: the **reaper**. Every `RESERVED` reservation past its
   `expires_at` is released (`release.lua`), emitting `reservation_released`. Abandoned and crashed
   checkouts return their stock within one interval.
2. `POST /reconciliation/run` on Payment: the **audit**. Payment fetches `GET /reservations/audit` from
   Inventory (stock invariant per product, computed by the owner of the data, scanning with `SCAN`, not
   the blocking `KEYS`), adds the check only it can do (active reservation whose order is `FAILED`/`EXPIRED`),
   stores every finding in `reconciliation_reports` and emits stock mismatches to `reconciliation_alerts`.

Each job is isolated: if Inventory is down, the audit still runs (and reports 502 rather than "clean").

---

## 10. Failure handling

| What goes wrong | What happens |
| :--- | :--- |
| Price changed since the customer looked | `/checkout/validate` returns `price_changed`, no token; UI asks the customer to accept |
| Token tampered, expired or for another product | `POST /orders` → 400, nothing reserved or charged |
| Not enough stock at reserve time | `reserve.lua` refuses → order `FAILED`, 400 |
| Inventory unreachable | Connection retried twice; then order `FAILED`, 502 |
| Payment declined | Order `FAILED`, stock released immediately |
| Release call lost (network/crash) | `order_failed` event → inventory-worker releases it |
| Payment service crashes mid-checkout | Reservation expires → reaper releases → order `EXPIRED` |
| Payment slower than the 5 min reservation | Confirm refused → order `FAILED` (never "paid" without stock) |
| A worker crashes mid-event | Event stays in the PEL, reclaimed with `XAUTOCLAIM` on restart |
| Admin edits a product during checkouts | Only edited fields are written; stock edits are an atomic Lua delta, so reservations are never overwritten |
| Stock changed outside the Lua scripts (bug, manual edit) | Reconciliation reports `STOCK_MISMATCH` + alert |

---

## 11. Security

- **Signed checkout tokens** (HMAC-SHA256, constant-time comparison, 5-minute expiry, random nonce).
- **No default secret.** Payment refuses to start unless `VALIDATION_SECRET_KEY` (32+ chars) is set;
  docker-compose refuses to start without it too.
- **Input validation** at every API boundary via Pydantic (`quantity > 0`, `price ≥ 0`, name length, UUID order ids).
- **CORS** limited to the configured frontend origins (`CORS_ORIGINS`).
- Backend and worker containers run as a non-root user (the nginx frontend image does not yet).

## 12. Observability

Every request gets an `X-Request-ID` (taken from the caller or generated) and, where present, an
`X-Order-ID`; both are logged on every line and returned in response headers, so one order can be
followed across both services. `/health` on each service reports Redis (and, for Payment, PostgreSQL) connectivity and returns 503 when a dependency is down.

---

## 13. Running it (docker-compose)

| Container | Port | Role |
| :--- | :--- | :--- |
| `frontend` | 3000 | nginx serving the built React app |
| `inventory-service` | 8000 | Inventory API |
| `payment-service` | 8001 | Payment API |
| `inventory-worker` | (none) | consumes `order_failed` |
| `payment-worker` | (none) | consumes `reservation_released` |
| `reconciliation-worker` | (none) | reaper + audit every 30 s |
| `redis` | 6379 | Inventory data, streams, cache |
| `postgres` | 5432 | Payment data |

```bash
cp .env.example .env        # then set VALIDATION_SECRET_KEY
docker compose up --build
```

## 14. Repository layout

Each service is layered the same way: `main.py` (app, lifespan) → `middleware.py` → `routes/` (HTTP only)
→ `services/` (business logic) → `models/` and `db/`. See the README's
[Repository Directory Structure](../README.md#-repository-directory-structure) for the file-by-file map.

## 15. Known limits and next steps

- **redis-om 0.3.x** uses Pydantic v1 APIs (deprecation warnings, filtered in `pytest.ini`) and will break on
  Pydantic v3. Replacing it with plain `redis` hashes is the main remaining migration.
- **One cart = one order per item.** Multi-item carts are checked out item by item, so one item can
  succeed while another fails (the UI reports which). True all-or-nothing carts need a multi-item reservation.
- Payment opens one HTTP client per Inventory call (connection retries, no pooling); move to a lifespan-scoped
  client if that shows up in latency. There is no circuit breaker.
- `TOKEN_TTL_SECONDS` exists in `.env.example`/compose but the code does not read it yet (token TTL is 300 s).
  `GATEWAY_MODE` / `GATEWAY_LATENCY_MS` drive the mock gateway; per-request `mock_gateway` needs `ALLOW_CLIENT_GATEWAY_SIMULATION=true`.
- The e2e suite's `LIVE_TEST=true` mode is not run in CI: several e2e assertions read the in-memory test
  database, so they need adapting before they can run against the real stack.
