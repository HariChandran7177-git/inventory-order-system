<div align="center">

# ⚡ Inventory Order System

### _Event-Driven Distributed Microservices Platform_

[![Tests](<https://img.shields.io/badge/Tests-133%2F133%20Passing-success?style=for-the-badge&logo=pytest&logoColor=white>)](#-testing--quality-assurance)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Redis](https://img.shields.io/badge/Redis-Streams%20%26%20OM-DC382D?style=for-the-badge&logo=redis&logoColor=white)](https://redis.io/)
[![React](https://img.shields.io/badge/React-19-61DAFB?style=for-the-badge&logo=react&logoColor=black)](https://react.dev/)
[![Vite](https://img.shields.io/badge/Vite-6.2-646CFF?style=for-the-badge&logo=vite&logoColor=white)](https://vitejs.dev/)
[![License](https://img.shields.io/badge/License-MIT-blue?style=for-the-badge)](./LICENSE)

<p align="center">
  A high-throughput, event-driven e-commerce microservices platform demonstrating <b>service-owned data</b>, <b>atomic Lua stock reservations for zero overselling</b>, <b>signed price-locked checkout tokens</b>, <b>saga compensation over Redis Streams</b>, <b>automated reconciliation</b>, and a <b>React 19 storefront</b>.
</p>

[Architecture](#-system-architecture--service-topology) •
[Checkout Flow](#-checkout-flow) •
[Quickstart](#-quickstart-guide-local-development) •
[API Reference](#-api-endpoints-reference) •
[Testing & QA](#-testing--quality-assurance)

---

</div>

## 📌 Project Overview

1. **What It Is:** A decoupled e-commerce platform splitting catalog browsing from order processing into independent microservices.
2. **The Problem It Solves:** Prevents **inventory overselling during flash sales** when multiple concurrent users purchase limited stock at the exact same millisecond.
3. **How It Works:** A two-step checkout issues a **signed token** that locks the price, then **reserves** stock with an **atomic Redis Lua script** before charging. Failures release the stock; **Redis Streams** workers, a **reaper** and a **reconciliation audit** keep orders and stock consistent.
4. **Transparent Pricing:** Features an itemized financial breakdown: base price excluding 5% GST tax, included 5% GST, and a 1.5% platform fee.
5. **Modern Frontend:** Built with **React 19** and **Bootstrap 5**, providing a real-time storefront, offcanvas cart drawer, admin inventory management, and order history tracking.

---

## 🏛️ System Architecture & Service Topology

> Full explanation, from basics to failure handling: **[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)**

```
                         Browser: React 19 SPA (:3000)
                 catalog/admin |                  | checkout/orders
                               v                  v
  +------------------------------+  HTTP   +--------------------------------+
  | INVENTORY SERVICE (:8000)    |<--------| PAYMENT SERVICE (:8001)        |
  | products, stock, reservations|  stock, | checkout tokens, orders,       |
  | Lua: reserve/confirm/release |  audit  | payments, reconciliation       |
  +--------------+---------------+         +---------------+----------------+
                 |                                         |
                 v                                         v
         +---------------+   streams: order_failed,   +---------------+
         |   Redis 7     |   reservation_released,    | PostgreSQL 16 |
         | (owned by Inv)|   order_confirmed, alerts  | (owned by Pay)|
         +-------+-------+                            +-------+-------+
                 |                                            |
   inventory-worker: order_failed -> release          payment-worker: reservation_released -> EXPIRED
   reconciliation-worker (every 30s): POST /reservations/expire, POST /reconciliation/run
```

### Service Topology & Port Allocation

| Component | Port | Technology | Purpose |
| :--- | :---: | :--- | :--- |
| **Storefront & Admin SPA** | `3000` | React 19, Vite, Bootstrap 5 | Catalog, cart, two-step checkout, order history, admin CRUD |
| **Inventory Service** | `8000` | FastAPI, Redis OM, Lua, fastapi-cache2 | Products, stock, atomic reservations, stock audit, reaper |
| **Payment Service** | `8001` | FastAPI, SQLModel, PostgreSQL | Checkout tokens, order saga, payments, reconciliation |
| **inventory-worker** | — | Redis Streams consumer | `order_failed` → release reservation (safety net) |
| **payment-worker** | — | Redis Streams consumer | `reservation_released` → mark in-flight order `EXPIRED` |
| **reconciliation-worker** | — | Python + HTTPX | Every 30 s: expire stale reservations, run the audit |
| **Redis** | `6379` | Redis 7 | Inventory data, event streams, cache |
| **PostgreSQL** | `5432` | PostgreSQL 16 | Orders, payments, reconciliation reports |

---

## 🔄 Checkout Flow

```mermaid
sequenceDiagram
    autonumber
    participant FE as Frontend
    participant P as Payment API
    participant I as Inventory API
    FE->>P: POST /checkout/validate {product, qty, displayed_price}
    P->>I: GET /inventory/product/{id}
    P-->>FE: valid + signed token (price locked 5 min) | price_changed | out_of_stock
    FE->>P: POST /orders {validation_token}
    P->>I: POST /reservations (reserve.lua: check + subtract atomically)
    Note over P: charge via payment gateway
    alt paid
        P->>I: POST /reservations/{id}/confirm
        Note over P: CONFIRMED, emit order_confirmed
    else declined
        P->>I: POST /reservations/{id}/release
        Note over P: FAILED, emit order_failed
    end
```

Order states: `PENDING → RESERVED → CONFIRMED | FAILED | EXPIRED`; any other transition returns `409`.

---

## 🛡️ Zero Overselling

Stock is never "checked, then subtracted" in two steps. `backend/inventory/app/lua/reserve.lua` does both inside Redis as one indivisible operation, so when two buyers race for the last unit, Redis runs their scripts one after the other: the first takes it, the second gets `INSUFFICIENT_STOCK` and its order fails before any charge. Verified by a last-unit test and a 100-buyers-for-10-units flash-sale test.

---

## 💰 Fee & Tax Calculation Model

All product prices use this transparent computation:

$$\text{Price (excl. 5\% GST)} = \text{round}\left(\frac{\text{Price}}{1.05}, 2\right)$$

$$\text{Included 5\% GST} = \text{round}\left(\text{Price} - \text{Price (excl. GST)}, 2\right)$$

$$\text{Platform Fee (1.5\%)} = \text{round}(0.015 \times \text{Price}, 2)$$

$$\text{Total Amount} = (\text{Price} + \text{Platform Fee}) \times \text{Quantity}$$

---

## 📂 Repository Directory Structure

Every service follows the same layered layout: `main.py` (app + lifespan) → `middleware.py` (request-id / timing logs) → `routes/` (HTTP only) → `services/` (business logic) → `db/` (connections) and `models/` (schemas). Background `workers/` consume Redis Streams.

```
inventory-order-system/
├── backend/
│   ├── inventory/                       # Inventory Service · FastAPI · port 8000 · owns products, stock, reservations (Redis)
│   │   ├── app/
│   │   │   ├── main.py                  # App factory, lifespan (Redis OM + cache init), CORS, routers
│   │   │   ├── middleware.py            # Request-ID + order-ID correlation logging
│   │   │   ├── routes/route.py          # /inventory/products|product CRUD  +  /reservations (reserve/confirm/release/audit/expire)
│   │   │   ├── services/
│   │   │   │   ├── service.py           # Product CRUD; field-only updates + atomic stock edit
│   │   │   │   ├── reservation.py       # Runs the Lua scripts; stock audit; expiry reaper
│   │   │   │   └── utils.py             # Cache key builder + cache invalidation
│   │   │   ├── lua/                     # Atomic stock operations (run inside Redis)
│   │   │   │   ├── reserve.lua          #   stock -= qty, create reservation:{order_id}, no key TTL while held (idempotent)
│   │   │   │   ├── confirm.lua          #   mark reservation confirmed, count units as sold
│   │   │   │   └── release.lua          #   return qty to stock on failure / expiry
│   │   │   ├── workers/consumer.py      # Consumes order_failed -> releases reservation; PEL crash recovery
│   │   │   ├── models/models.py         # Product HashModel, reservation request/response schemas
│   │   │   ├── db/redis.py              # Redis OM, cache and stream clients
│   │   │   └── exceptions/              # CustomNotFoundException → 404
│   │   ├── Dockerfile
│   │   └── requirements.txt
│   │
│   └── payment/                         # Payment Service · FastAPI · port 8001 · owns orders, payments, reports (PostgreSQL)
│       ├── app/
│       │   ├── main.py                  # App, lifespan (create tables), CORS, health
│       │   ├── middleware.py            # Request-ID + order-ID correlation logging
│       │   ├── routes/route.py          # /checkout/validate, /orders/validate (cart review), /orders CRUD, /reconciliation/run
│       │   ├── services/
│       │   │   ├── checkout.py          # Stage 1: live price/stock check → signed HMAC token (secret required)
│       │   │   ├── order.py             # Stage 2: verify token → reserve → pay → confirm/release; state machine
│       │   │   ├── reconciliation.py    # Audit: inventory invariant + orphaned reservations → reports & alerts
│       │   │   ├── inventory_client.py  # The one HTTP client config for calls to Inventory (URL, timeout, retries)
│       │   │   └── payment_gateway.py   # Mock gateway (success / failure / delay)
│       │   ├── events/producer.py       # Publishes order_confirmed / order_failed / reconciliation_alerts
│       │   ├── workers/consumer.py      # Consumes reservation_released -> marks in-flight orders EXPIRED
│       │   ├── models/models.py         # Order, Payment, ReconciliationReport tables + request schemas
│       │   ├── db/postgresql.py         # Async SQLModel engine + session dependency
│       │   └── db/redis_stream.py       # Redis stream client
│       ├── Dockerfile
│       └── requirements.txt
│
├── workers/
│   └── reconciliation-worker/           # Scheduler: every 30s calls /reservations/expire and /reconciliation/run
│
├── frontend/                            # React 19 + Vite SPA · port 3000
│   └── src/
│       ├── main.jsx                     # Root + ErrorBoundary
│       ├── App.jsx                      # Routes
│       ├── api/client.js                # inventoryApi (8000) + paymentApi (8001)
│       ├── context/CartContext.jsx      # Cart state, persisted to localStorage
│       ├── components/                  # ProductsStore, CartDrawer, Checkout, Orders,
│       │                                #   Products / ProductsCreate / ProductEdit (admin), Wrapper, NotFound
│       └── utils/formatters.js          # formatPrice, formatDate, parseQuantity
│
├── tests/                               # 133 tests, no live Redis/Postgres needed (fakeredis + MockAsyncSession)
│   ├── conftest.py                      # Shared isolation: patches every Redis client, mock DB session
│   ├── unit/                    (52)    # Fees, stock & checkout validation, boundaries, reservation engine, worker schedule
│   ├── integration/             (21)    # Routes, stream workers, reaper, audit, cross-service order flows
│   └── e2e/                     (60)    # Tier 1–4: features, boundaries, cross-features, flash-sale scenarios
│       └── conftest.py                  #   Dual mode: in-process by default, LIVE_TEST=true hits real services
│
├── scripts/
│   ├── seed_products.py                 # Seed the catalog
│   └── load_test_festival.py            # 100 concurrent buyers vs 10 units (oversell check)
│
├── docs/                                # ARCHITECTURE · API · SETUP · TESTING · DEPLOYMENT
├── .github/workflows/ci.yml             # CI: Redis service + pytest
├── docker-compose.yml                   # postgres, redis, inventory + payment (APIs and workers), reconciliation-worker, frontend
├── .env.example                         # All environment variables
├── requirements.txt                     # Unified Python deps (local dev)
├── package.json                         # npm workspace root + dev scripts (run inside the activated venv)
└── pytest.ini                           # test paths, pythonpath, warning filters
```

### Request flow through the folders

```
Checkout (two-step)
 frontend Checkout.jsx
   │ 1. POST /checkout/validate ─────► payment routes → services/checkout.py ──HTTP──► inventory GET /inventory/product/{id}
   │    ◄── current price/stock + signed token
   │ 2. POST /orders (token) ─────────► payment routes → services/order.py
   │                                        ├─HTTP─► inventory POST /reservations        → lua/reserve.lua
   │                                        ├─────► services/payment_gateway.py
   │                                        ├─HTTP─► /reservations/{id}/confirm|release → lua/confirm.lua | release.lua
   │                                        └─────► events/producer.py → stream order_confirmed | order_failed
   ▼
 Order row (PostgreSQL) · reservation:{order_id} (Redis)

Reconciliation (reconciliation-worker, every 30s)
 POST /reservations/expire  → inventory: release overdue reservations → reservation_released → payment-worker: order EXPIRED
 POST /reconciliation/run   → payment services/reconciliation.py ──HTTP──► inventory GET /reservations/audit
   → ReconciliationReport rows + reconciliation_alerts stream
```

---

## 🚀 Quickstart Guide (Local Development)

### 1. Prerequisites
- **Python 3.10+** (existing `.venv` is Python 3.11)
- **Node.js 20+** and npm
- **Redis server** running locally on port `6379`
- **PostgreSQL server** running locally on port `5432`

---

### 2. Installation

```powershell
# 1. Clone repository
git clone https://github.com/HariChandran7177-git/inventory-order-system.git
cd inventory-order-system

# 2. Setup Python virtual environment
.\.venv\Scripts\activate   # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# 3. Setup Frontend dependencies
npm install

# 4. Configuration: the payment service will not start without a signing secret
cp .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"   # paste as VALIDATION_SECRET_KEY in .env
```

> Run the `npm run dev:*` and `npm test` commands from a terminal where the virtual environment is **activated**: they call `python` directly.

---

### 3. Launch Services (Separate Terminals)

```powershell
# Terminal 1: Inventory API (Port 8000)
npm run dev:inventory

# Terminal 2: Payment API (Port 8001)
npm run dev:payment

# Terminal 3: React Frontend Storefront (Port 3000)
npm run dev:frontend
```

Background workers (recommended; they handle failed-order cleanup, abandoned checkouts and the audit):
`npm run dev:inventory-worker`, `npm run dev:payment-worker`, `npm run dev:reconciliation-worker`.

Or run everything, workers included, with Docker: `docker compose up --build`.

#### Endpoints
- 🛒 **Customer Storefront:** [http://localhost:3000](http://localhost:3000)
- 📦 **Admin Inventory Management:** [http://localhost:3000/admin](http://localhost:3000/admin)
- 📋 **Order History & Tracking:** [http://localhost:3000/orders](http://localhost:3000/orders)
- 📑 **Inventory Swagger UI:** [http://localhost:8000/docs](http://localhost:8000/docs)
- 📑 **Payment Swagger UI:** [http://localhost:8001/docs](http://localhost:8001/docs)

---

## 📡 API Endpoints Reference

### 1. Inventory Service (Port 8000)

| Method | Endpoint | Description | Cache Strategy |
| :---: | :--- | :--- | :--- |
| `GET` | `/health` | Service health probe | None |
| `GET` | `/inventory/products` | Retrieve all products (supports `?category=`) | FastAPICache (600s TTL) |
| `GET` | `/inventory/product/{pk}` | Retrieve single product by PK | FastAPICache (`inventory.product:{pk}`) |
| `POST` | `/inventory/product` | Create a new catalog product | Invalidation (`inventory.products`) |
| `PUT` | `/inventory/product/{pk}` | Update name, price, stock, category | Invalidation (item & list) |
| `DELETE` | `/inventory/product/{pk}` | Delete product from catalog | Invalidation (item & list) |
| `POST` | `/reservations` | Atomically reserve stock for an order (`reserve.lua`, idempotent) | Invalidation (item & list) |
| `POST` | `/reservations/{order_id}/confirm` | Mark reserved units as sold (`confirm.lua`) | — |
| `POST` | `/reservations/{order_id}/release` | Return reserved units to stock (`release.lua`), emits `reservation_released` | Invalidation (item & list) |
| `GET` | `/reservations/audit` | Stock invariant per product + active reservations (used by reconciliation) | None |
| `POST` | `/reservations/expire` | Release reservations past their deadline (the reaper) | Invalidation |

### 2. Payment Service (Port 8001)

| Method | Endpoint | Description | Status Codes |
| :---: | :--- | :--- | :--- |
| `GET` | `/health` | Service health probe | `200`, `503` |
| `POST` | `/orders/validate` | Cart review: stock and price hike/drop for every item (read-only) | `200`, `502` |
| `POST` | `/checkout/validate` | Stage 1 for one item: `valid` + signed token, `price_changed` or `out_of_stock` | `200`, `422`, `502` |
| `POST` | `/orders/` | Stage 2: place order with `validation_token` → `CONFIRMED` or `FAILED` | `200`, `400`, `422`, `502` |
| `GET` | `/orders/` | List all orders | `200` |
| `GET` | `/orders/{order_id}` | Retrieve single order | `200`, `404` |
| `PUT` | `/orders/{order_id}` | Update order (state machine enforced) | `200`, `404`, `409` |
| `DELETE` | `/orders/{order_id}` | Delete order record | `200`, `404` |
| `POST` | `/reconciliation/run` | Audit stock vs reservations vs orders, store reports, emit alerts | `200`, `502` |

---

## 🧪 Testing & Quality Assurance

The platform features an isolated automated test suite of **133 tests** (52 unit · 21 integration · 60 e2e) that executes in about 10 seconds using in-memory test doubles (**fakeredis** with **lupa** for real Lua execution and **MockAsyncSession** for SQLModel).

Run the tests anytime without external databases:

```powershell
npm test
```

### Test Breakdown

| Folder | Tests | Covers |
| :--- | :---: | :--- |
| `tests/unit/` | 52 | Fee precision, stock & checkout validation (incl. last-unit race), boundaries, reservation engine, worker schedule |
| `tests/integration/` | 21 | Routes, stream workers, reaper, audit, admin-edit safety, cross-service order flows |
| `tests/e2e/` | 60 | Tier 1 features · Tier 2 boundaries · Tier 3 cross-feature · Tier 4 flash-sale / delayed-payment / discrepancy scenarios |

E2E tests run in-process by default. Set `LIVE_TEST=true` to run them against the docker-compose stack.

---

## 📊 Project Status & Interview Readiness

| Quality Metric | Status | Assessment |
| :--- | :---: | :--- |
| **Backend Test Suite** | `133 / 133 Passed` | Unit, integration and e2e, no live external daemons needed, zero warnings. |
| **Frontend Code Quality** | `0 Errors / Warnings` | Clean ESLint across all React 19 components and hooks. |
| **Frontend Production Build** | `Passed (3.22s)` | Optimized Vite bundle with local Bootstrap 5.3 & Icons. |
| **Two-Step Checkout Flow** | `Stock & Price Gate` | Real-time validation detecting stock shortage, price hike, or price drop. |
| **Concurrency & Integrity** | `Zero Overselling` | Atomic Lua reservations, failure compensation, reaper, and reconciliation audit. |
| **Architecture Docs** | `Complete` | [docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md): from basics to failure handling. |

---

## 📚 Technical Documentation Directory

- 🏛️ [**System Architecture & Topology**](./docs/ARCHITECTURE.md) — Service boundaries, saga patterns, and data consistency models.
- 📡 [**REST API Documentation**](./docs/API.md) — Comprehensive schema specifications, headers, and error codes.
- ⚙️ [**Local Setup & Runbook**](./docs/SETUP.md) — Step-by-step setup guide for native Windows, macOS, and Linux.
- 🧪 [**Testing Guide**](./docs/TESTING.md) — 4-tier testing hierarchy and mock execution details.
- 🚢 [**Deployment Guide**](./docs/DEPLOYMENT.md) — Production requirements, connection pooling, and security hardening.
- 🗺️ [**Roadmap**](./docs/ROADMAP.md) — What to fix, what to improve, and where AI fits.

---

## 📄 License

This project is licensed under the [MIT License](./LICENSE). Open source and ready for technical interview defense and portfolio presentation.
