# Roadmap

Goal: a portfolio store that shows one thing well, selling limited stock safely when things go wrong.
Work top to bottom. An item is done only when its check passes.
Every option, with the architectures compared: [UPGRADES.md](./UPGRADES.md).

Status on 2026-12-07: 148 tests pass, frontend lint and build pass. The full stack with real
Redis and PostgreSQL has not been verified yet.

## 1. Do first

| Task | Done when |
|---|---|
| Run `docker compose up --build`, seed products | One successful and one failed order end with the right status and stock |
| Run `scripts/load_test_festival.py` on that stack | The README shows the real result: orders accepted, rejected, response times |
| Correct the README and `DEPLOYMENT.md` | Test counts match, "high-throughput" is gone unless measured, Docker Compose is mentioned |

## 2. Change (known problems)

| Problem | Fix | Done when |
|---|---|---|
| The payment record is saved after the charge, so a crash loses it | Save it as `PENDING` first, then update; reconcile stuck orders | A test that crashes after the charge finds the record |
| If the confirm call times out after Inventory accepted it, the order is marked `FAILED` but the units count as sold (from reading `order.py`, not reproduced) | Retry the confirm or leave the order for reconciliation | A test with a lost confirm response ends consistent |
| No login: anyone can edit products and read or delete orders | JWT login, `admin` and `customer` roles, a service key for reservation and reconciliation endpoints | Tests show 401, 403 and no access to another user's order |
| A cart with several items becomes several orders and charges | One order with items and one charge | A failing item leaves nothing charged |
| Name and address typed at checkout are thrown away | Store them on the order | They show in order history |
| Money is stored as `float`; no database migrations | `Numeric(12, 2)`, `Decimal`, Alembic | A database with old rows upgrades cleanly |
| Error messages show internal service URLs | Return a generic message, log the URL | No URL in any API response |
| Many variables in `.env.example` are never read | Delete them | Every listed variable is used |

## 3. Enhance (what people see)

Use your own brand name, not a real company's name, logo or product photos.

1. 20-30 electronics products with free-to-use or generated images and prices in rupees.
2. Brand name, logo and colours, with a "Portfolio demo, no real payments" line.
3. Festival sale banner with a countdown and "Only 3 left" stock labels.
4. Razorpay or Stripe in test mode, with webhooks and refunds (after section 2's payment fixes).
5. Live deployment (after login).

CI should also run frontend lint and build, `docker compose build`, and one test against the running stack.

## 4. AI features

Rule for all of them: **AI reads and suggests. It never changes stock, prices, orders or payments.**

| Order | Feature | How it works | Why it is worth showing |
|---|---|---|---|
| 1 | Operations assistant for admins | An LLM reads reconciliation reports, orders and reservations, then explains a mismatch and suggests what to check | Builds on the strongest part of the project |
| 2 | Plain-language search | "wireless headphones under 5000" becomes filters (category, price, keyword) that the server validates | Visible in a demo |
| Later | Restock suggestions | Average daily sales against current stock; plain arithmetic, no LLM | Needs sales history; label simulated data as simulated |

Needed for either LLM feature:
- API key on the server only, never in the frontend.
- Structured output, validated before use.
- If the AI call fails or times out, normal search and the report list still work.
- A rate limit, so nobody can run up your bill.
- A set of about 30 test questions with expected answers; quote the score you actually get.

Not worth it: a general chatbot, generated reviews, or recommendations without real purchase data.

## Skip

Kubernetes, Kafka and more microservices: they solve no problem this project has.
