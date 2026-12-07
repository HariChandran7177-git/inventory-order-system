# Upgrade plan

Do the phases in order, one PR each. A phase is done when its check passes.

## Phase 0: verify what exists (small)

- Push the branch and open a PR so CI runs.
- Run `docker compose up --build`, seed products, place one successful and one failed order.
- Fix the outdated statements in `docs/DEPLOYMENT.md`.

**Done when:** CI is green and both orders end in the right status with the right stock.

## Phase 1: authentication and roles (large)

- `users` table in the Payment service; register and login endpoints returning a JWT (PyJWT).
  Hash passwords with `hashlib.scrypt`. Roles: `admin`, `customer`. Create the first admin with a script.
- Admin only: product create, update, delete; order update and delete.
- Customer: checkout and order creation; list and read only their own orders (`Order.user_id`).
- Service-to-service key for `/reservations*` and `/reconciliation/run`
  (callers: Payment service, reconciliation worker).
- Frontend: login page, send the token, hide admin pages from customers.
- Paginate `GET /orders`.

**Done when:** tests show 401 without a token, 403 for the wrong role, and no access to another user's order.

## Phase 2: money, migrations, crash safety (medium)

- Alembic: baseline the current schema, then migrate.
- Money columns to `Numeric(12, 2)` and `Decimal` in code; timestamps to timezone-aware `timestamptz`.
- Add `orders.user_id` through a migration (if Phase 1 shipped first, with `create_all`,
  existing databases need it: `create_all` does not add columns).
- Write the `Payment` row as `PENDING` before calling the gateway, then update it.
- Reconcile orders stuck between payment and confirmation.

**Done when:** a migration upgrades a database holding old rows, and a test that crashes
checkout after the charge leaves a traceable payment record.

## Phase 3: CI (small)

- Add frontend lint and build, and `docker compose build`.
- One smoke test against the running compose stack, which exercises real Redis and PostgreSQL.

**Done when:** a broken Dockerfile or frontend build fails the PR.

## Later, not needed now

| Upgrade | Start when |
|---|---|
| One order with many items, one charge | Before any real payment gateway |
| Real gateway (test mode), webhooks, refunds | After Phase 2 and multi-item orders |
| Transactional outbox, dead-letter stream | Reconciliation shows lost events |
| Metrics, tracing, alerting | There is a hosted environment |
| Rate limiting, TLS, secrets manager, backups | Before public deployment |
| Async Redis client | Load test shows the event loop blocking |
