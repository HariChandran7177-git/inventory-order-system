# Architectures and upgrades

The full list of options. For what to do first, see [ROADMAP.md](./ROADMAP.md).

Verdict: **Do** (worth it now), **Later** (worth it with spare time), **Skip** (costs more than it gives).
Verdicts are judgements for a one-person portfolio project, not rules.

## 1. Architectures compared

| Architecture | What it is | Good idea to take | Verdict |
|---|---|---|---|
| Your current design | Two services, one orchestrated order flow (`order.py`), Redis Streams as safety nets | Keep it | Keep |
| Modular monolith | One app and database, split into clear modules | Order and stock could change in one transaction. Know this as the simpler alternative | Do not rewrite |
| Saga: orchestration | One coordinator runs each step and undoes earlier ones on failure | You already do this | Keep |
| Saga: choreography | Services react to each other's events, no coordinator | Use only for side effects such as receipts | Later |
| Transactional outbox | Save the event in the same database transaction as the order; a relay publishes it | No lost events. Consumers must ignore repeats | Do |
| Durable workflows (Temporal) | An engine runs the saga and its compensations | Compare with your hand-written flow | Later |
| Database reservations | Stock holds live in the same database as the stock record (Shopify) | Measure against your Redis version | Later |
| Waiting room / queue | Let buyers in at a rate the backend can handle | A simple per-user limit first | Later |
| CQRS and event sourcing | Separate read and write models; store every change as an event | Only an order status history table | Skip the rest |
| API gateway | One entry point for login checks and rate limits | A reverse proxy when you deploy | Later |
| Kafka, Kubernetes, more services | Large-scale messaging and hosting | Nothing here needs them | Skip |

## 2. Upgrades

Size: S = a few days or less, M = about a week, L = more.

### Correctness and reliability
| Upgrade | What you get | Size | Verdict |
|---|---|---|---|
| Retry the stock confirm (`confirm.lua` already ignores repeats); if unknown, leave for reconciliation | A timeout no longer marks a sold order as failed | S | Do |
| Save the payment as `PENDING` before charging | A crash cannot lose a charge | S | Do |
| Transactional outbox | Events survive a Redis outage | M | Do |
| Dead-letter stream | A bad message is set aside instead of retried forever | S | Later |
| Order status history | You can show what happened to any order and when | S | Do |
| One order with many items, one charge | No half-paid carts | M | Do |
| `Decimal` money, Alembic migrations, real timestamp columns | Exact money, safe schema changes | M | Do |

### Security
| Upgrade | What you get | Size | Verdict |
|---|---|---|---|
| Login with admin and customer roles | Only admins edit stock; buyers see their own orders | M | Do |
| Service key between services | Outsiders cannot reserve or release stock | S | Do |
| Rate limits and per-buyer quantity cap | One person cannot hold all the stock | S | Do |
| Generic error messages | Internal URLs stay private | S | Do |

### Payments
| Upgrade | What you get | Size | Verdict |
|---|---|---|---|
| Razorpay or Stripe test mode: reserve, pay, webhook confirms | A realistic payment flow | L | Do |
| Skip repeated webhooks, never move a paid order backwards | Safe with duplicate and out-of-order events | S | Do, with the gateway |
| Ask the gateway about stuck payments | A missed webhook is recovered | S | Do, with the gateway |
| Refunds | Money returns when stock cannot be confirmed | M | Do, with the gateway |

### Speed and scale (measure first)
| Upgrade | What you get | Size | Verdict |
|---|---|---|---|
| Load test with k6 or the existing script; report slowest 5% (p95) | Real numbers | S | Do |
| Pagination for products and orders | Lists stay fast | S | Do |
| One shared HTTP client; check cart items in parallel | Faster checkout | S | Later |
| Async Redis client | Requests stop blocking each other | M | Later, if the load test shows it |

### Operations
| Upgrade | What you get | Size | Verdict |
|---|---|---|---|
| CI: frontend lint and build, Docker build, one test on the real stack | Breakage is caught on push | S | Do |
| JSON logs (the formatter exists but is unused) | Searchable logs | S | Later |
| Metrics and a Grafana dashboard | A live view during the load test, good in a demo | M | Later |
| Tracing with OpenTelemetry | Follow one order across services | M | Later |
| Live deployment with HTTPS and secrets | A link to share (after login) | M | Do |

### What people see
| Upgrade | What you get | Size | Verdict |
|---|---|---|---|
| Own brand, product photos, 20-30 products | A store that looks real | M | Do |
| Festival sale with countdown and "Only 3 left" | Shows off the stock protection | S | Do |
| Payment hold timer (after the real payment flow) | Buyers see how long stock is held | S | Later |
| Order tracking page with status history | A clear order story | S | Do |
| Admin page for reconciliation reports (needs a read API) | Mismatches are visible, not hidden in the database | S | Do |
| Sales dashboard | Sold units, failed and expired orders | M | Later |
| Receipts and low-stock alerts (`order_confirmed` has no consumer yet) | A real use for events | S | Later |

### AI (reads and suggests, never changes data)
| Upgrade | What you get | Size | Verdict |
|---|---|---|---|
| Admin assistant that explains mismatches (after the reports page) | Builds on your strongest feature | M | Do |
| Plain-language search turned into validated filters | Visible in a demo | M | Later |
| Restock suggestions from average sales (arithmetic, no LLM) | Useful once there is sales history | S | Later |

## Sources
Only the Shopify reservations article was read in full; the rest come from search summaries, so check a source before quoting it.
- [Shopify: inventory reservations](https://shopify.engineering/scaling-inventory-reservations)
- [microservices.io: saga pattern](https://microservices.io/patterns/data/saga.html)
- [Temporal: saga pattern](https://docs.temporal.io/design-patterns/saga-pattern)
- [Shopify: monolith and microservices](https://www.shopify.com/enterprise/blog/monolithic-to-microservices)
- [AWS: virtual waiting room](https://docs.aws.amazon.com/solutions/latest/aws-virtual-waiting-room/welcome.html)
- [Razorpay: webhook best practices](https://razorpay.com/docs/webhooks/best-practices/)
- [Saleor: stock reservation](https://docs.saleor.io/developer/stock/stock-reservation)
- [FastAPI observability example](https://github.com/blueswen/fastapi-observability)
