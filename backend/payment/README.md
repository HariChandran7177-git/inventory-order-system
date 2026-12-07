# 💳 Payment & Orders Microservice

The **Payment Microservice** governs order registration, fee and tax computations, relational transaction recording in PostgreSQL, and asynchronous saga choreography across the platform.

---

## ⚡ Technical Specifications

- **Port:** `8001`
- **Framework:** FastAPI (Asynchronous lifespan handlers)
- **Primary Database:** PostgreSQL 16
- **ORM / Data Layer:** SQLModel (SQLAlchemy 2.0 Async) + `asyncpg` connection pooling
- **Message Broker:** Redis Streams (publishes `order_confirmed`, `order_failed`, `reconciliation_alerts`; consumes `reservation_released`)
- **Inter-Service Client:** `services/inventory_client.py`: HTTPX with timeout and connection retries

---

## 📂 Folder Structure

```
backend/payment/
├── app/
│   ├── db/
│   │   ├── postgresql.py         # Async engine, connection pool & session dependency
│   │   └── redis_stream.py       # Redis Stream client connection factory
│   ├── models/
│   │   └── models.py             # SQLModel Order table & Pydantic request/response schemas
│   ├── routes/
│   │   └── route.py              # Order lifecycle HTTP endpoints & /health probe
│   ├── events/
│   │   └── producer.py           # Publishes order_confirmed / order_failed / reconciliation_alerts
│   ├── services/
│   │   ├── checkout.py           # Stage 1: live check + signed token (requires VALIDATION_SECRET_KEY)
│   │   ├── order.py              # Stage 2 saga: token -> reserve -> pay -> confirm/release; state machine
│   │   ├── reconciliation.py     # Audit via Inventory's /reservations/audit + orphaned reservations
│   │   ├── inventory_client.py   # HTTP client settings for Inventory calls
│   │   └── payment_gateway.py    # Mock gateway (success / failure / delay)
│   ├── workers/
│   │   └── consumer.py           # reservation_released -> marks in-flight orders EXPIRED
│   └── main.py                   # FastAPI application root & lifespan context
└── requirements.txt              # Pinned microservice dependencies
```

---

## 💰 Fee Structure & Tax Architecture

Every order follows this transparent pricing breakdown:

1. **Main Product Price ($P$):** Shelf price (inclusive of 5% GST tax).
2. **Base Price without GST:**
   $$\text{Price}_{\text{excl}} = \text{round}\left(\frac{P}{1.05}, 2\right)$$
3. **Included 5% GST Amount:**
   $$\text{GST} = \text{round}(P - \text{Price}_{\text{excl}}, 2)$$
4. **Platform Fee (1.5%):**
   $$\text{Fee}_{\text{unit}} = \text{round}(0.015 \times P, 2)$$
5. **Grand Total Amount:**
   $$\text{Total} = (P + \text{Fee}_{\text{unit}}) \times \text{Quantity}$$

### Numerical Example ($100 Item, Quantity 2):
- Base Price excl. GST: **$95.24**
- Included 5% GST: **$4.76**
- Main Price incl. GST: **$100.00**
- Platform Fee (1.5%): **$1.50** / unit
- Total Charged: **$203.00**

---

## 🔄 Distributed Choreography Saga Flow

```mermaid
sequenceDiagram
    autonumber
    participant UI as React Storefront (Port 3000)
    participant Pay as Payment API (Port 8001)
    participant Inv as Inventory API (Port 8000)
    participant PG as PostgreSQL (Port 5432)
    participant RS as Redis Streams

    UI->>Pay: POST /checkout/validate {product_id, quantity, displayed_price}
    Pay->>Inv: GET /inventory/product/{id}
    Pay-->>UI: status valid + signed token (price locked 5 min)
    UI->>Pay: POST /orders/ {validation_token}
    Pay->>PG: INSERT order (PENDING)
    Pay->>Inv: POST /reservations (atomic reserve.lua)
    Pay->>PG: status RESERVED
    Pay->>Pay: charge via MockPaymentGateway
    alt paid
        Pay->>Inv: POST /reservations/{id}/confirm
        Pay->>PG: status CONFIRMED + payment row
        Pay->>RS: XADD order_confirmed
    else declined / confirm refused
        Pay->>PG: status FAILED + payment row
        Pay->>Inv: POST /reservations/{id}/release
        Pay->>RS: XADD order_failed
    end
    Pay-->>UI: order (CONFIRMED or FAILED)
```

Abandoned checkouts: the reaper releases the expired reservation, Inventory emits `reservation_released`,
and the payment worker marks the order `EXPIRED`.

---

## 📡 REST API Reference

| Method | Endpoint | Description | Status Codes |
| :---: | :--- | :--- | :--- |
| `GET` | `/health` | Service health probe | `200`, `503` |
| `POST` | `/orders/validate` | Cart review for all items (read-only) | `200`, `502` |
| `POST` | `/checkout/validate` | Stage 1: one item → signed token | `200`, `422`, `502` |
| `POST` | `/orders/` | Stage 2: order with `validation_token` | `200`, `400`, `422`, `502` |
| `GET` | `/orders/` | Retrieve all orders | `200` |
| `GET` | `/orders/{order_id}` | Retrieve single order | `200`, `404` |
| `PUT` | `/orders/{order_id}` | Update order (state machine enforced) | `200`, `404`, `409` |
| `DELETE` | `/orders/{order_id}` | Remove order record | `200`, `404` |
| `POST` | `/reconciliation/run` | Audit stock, reservations and orders | `200`, `502` |

---

## 🚀 How to Run Locally

From the project root:

```powershell
# 1. Start Payment API (Port 8001 with auto-reload)
npm run dev:payment

# 2. Start the stream worker (reservation_released -> EXPIRED)
npm run dev:payment-worker
```

*Interactive Swagger UI:* [http://localhost:8001/docs](http://localhost:8001/docs)

