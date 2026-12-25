# Tomato Live

Backend for payment-gated orders, async rider dispatch, and live tracking. The service is a single deployable FastAPI app; it runs the HTTP API and a database-backed dispatch queue consumer in separate modules. PostgreSQL is the deployment database. SQLite is available for a quick local run.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the request flow, data model, concurrency design, and trade-offs.

## Run locally

With Docker Compose (PostgreSQL, API, dispatch worker, and evaluation hooks enabled):

```sh
docker compose up --build
```

Then open [http://localhost:8000/docs](http://localhost:8000/docs). To run without Docker, create a virtual environment, install the project with `pip install -e .`, copy `.env.example` to `.env`, and run `uvicorn app.main:app --reload`. Set `DATABASE_URL=sqlite:///./tomato.db` for the local SQLite option. The service creates its tables at startup.

## Deploy on Vercel

This repository is Vercel-ready. Vercel runs the FastAPI app as a Python Function and Vercel Queues invokes a separate private dispatch consumer. The app disables its in-process worker in Vercel; PostgreSQL continues to hold the durable assignment and offer state, while the queue delivers dispatch and 30 second offer-timeout work.

1. Import `Praj044/tomato-live-backend` in Vercel and deploy the `main` branch. Vercel detects the FastAPI entrypoint at `app/main.py`.
2. Connect a Postgres provider from the Vercel Marketplace and set `DATABASE_URL` to its connection string. The SQLAlchemy URL may be `postgresql://` or `postgres://`; this app selects the psycopg 3 driver automatically.
3. Enable Vercel Queues for the project. The Python subscriber is declared in `pyproject.toml` as `app.vercel_worker`.
4. Set these Vercel environment variables: `JWT_SECRET` to a new long random value; `WEBHOOK_SECRET=whsec_aiopen_r2_test`; `EVAL_ACTORS_ENABLED=true` for evaluation (otherwise `false`); `START_DISPATCH_WORKER=false`; and `VERCEL_QUEUE_ENABLED=true`. `DISPATCH_RADIUS_KM` and `DISPATCH_RETRY_SECONDS` are optional.
5. Redeploy after connecting storage and setting the environment. Open `/docs` on the deployment to inspect the live API.

Vercel's current FastAPI runtime runs an ASGI application as a Function, and its Queues service supports Python subscribers in push mode. SSE clients should reconnect and send `Last-Event-ID` because function durations are finite. See Vercel's [FastAPI deployment guide](https://vercel.com/docs/frameworks/backend/fastapi), [Python Queues SDK reference](https://vercel.com/docs/queues/python-sdk), and [Marketplace Postgres guide](https://vercel.com/docs/postgres).

## Authentication and actors

Protected routes use `Authorization: Bearer <JWT>`. Tokens are HS256 JWTs with a one day default lifetime. The role is looked up against the active database actor on every request. Roles are `customer`, `restaurant`, `rider`, and `admin`; set `ADMIN_TOKEN` to enable a fixed admin credential. Evaluation actors are disabled unless `EVAL_ACTORS_ENABLED=true`.

Errors use one envelope: `{"error":{"code":"...","message":"..."}}`. Validation errors include a `details` array. FastAPI's OpenAPI document and Swagger UI are available at `/openapi.json` and `/docs`.

## Main flow

1. A customer creates an order with `POST /api/orders`, an `Idempotency-Key`, a restaurant id, items, and dropoff coordinates. The order starts `PLACED` and payment `PENDING`.
2. The mock payment provider posts a signed `payment.succeeded` webhook. The order becomes `ACCEPTED` only after a valid payment. Webhook `data.amount` is the order total in major currency units, such as `18.50`.
3. The restaurant advances the order to `READY` using `POST /api/orders/{id}/status`. This transaction also puts a dispatch job in the durable queue.
4. The worker finds the nearest online rider inside `DISPATCH_RADIUS_KM`, reserves capacity, and creates a 30 second offer. An expired/declined offer is excluded for that order and dispatch advances to the next candidate. If there is no rider, the job is retried.
5. The rider accepts at `POST /api/riders/{id}/offers/{offerId}/accept`. The order locks serialize accept attempts. A late accept receives `409 offer_expired`. Rider capacity counts both accepted active orders and unexpired offers.
6. The rider reports `PICKED_UP` and `DELIVERED`; customer tracking is an SSE stream at `GET /api/orders/{id}/track`.

`POST /api/orders/{id}/status` accepts only legal state transitions. Customers or restaurants may cancel before pickup; after pickup cancellation is rejected by the state machine. Restaurants set `READY`; assigned riders set `PICKED_UP` and `DELIVERED`.

## API examples

Create an order:

```http
POST /api/orders
Authorization: Bearer <customer-token>
Idempotency-Key: checkout-001
Content-Type: application/json

{"restaurant_id":"<restaurant-id>","items":[{"name":"Bowl","quantity":1,"unit_price":"18.50"}],"dropoff":{"lat":37.775,"lng":-122.419}}
```

Sign a webhook using the exact raw body bytes. `X-Signature` is `t=<unix-seconds>,v1=<lowercase hex HMAC-SHA256(secret, "<t>.<raw body>")>`; default secret is `whsec_aiopen_r2_test`.

```json
{"id":"evt-001","type":"payment.succeeded","data":{"order_id":"<order-id>","amount":"18.50"}}
```

Rider location pings are upserts into one indexed latest-location row per rider, so five second pings do not grow a location history table. Dispatch only considers pings updated within 60 seconds and uses a latitude/longitude bounding box before exact distance sorting.

## Evaluation hooks

- `POST /api/eval/actors`: enable with `EVAL_ACTORS_ENABLED=true`. Accepts `{ "riders": n, "restaurants": n, "customers": n, "near": {"lat": number, "lng": number}, "rider_capacity": 2 }`; returns exactly the requested actor arrays and signed tokens. Rider actors get a fresh location at `near`.
- `GET /api/riders/{id}/offers`: returns `{"offers":[{"offer_id":"...","order_id":"..."}]}` for unexpired pending offers.
- `POST /api/payments/webhook`: validates HMAC, timestamp tolerance, event id uniqueness, and amount before processing.
- Order responses include `id`, `status`, and numeric `total`.

## Tracking and support

SSE starts with a `snapshot` event, then emits durable `status_changed`, `rider_assigned`, and `rider_location` events. Send `Last-Event-ID` when reconnecting. ETA uses current distance and reported speed, with a conservative 5 m/s fallback and two minutes for an order not yet picked up. Events are stored in PostgreSQL, so a reconnect or another API process can resume from its event id.

`POST /api/support/ask` uses database-backed `lookup_order` and `lookup_rider_location` tools. It reports the recorded order status, location and ETA, or says that the available data cannot confirm a location. `POST /api/support/classify-delay` (admin) returns a state-based reason such as `restaurant_preparation`, `rider_dispatch`, or `in_transit` with evidence from the order and latest location.

## Dispatch and scaling notes

The `dispatch_jobs` table is a durable queue/outbox. A READY update and its job enqueue share one database transaction. Local consumers claim with `FOR UPDATE SKIP LOCKED`; Vercel Queues messages point to the same durable job. Order and rider rows are locked while offers/capacity are checked. The order row is locked again on acceptance, so simultaneous accepts cannot attach two riders. Offers count as capacity reservations while they are pending. Use PostgreSQL for deployment and concurrency; the SQLite mode is for local development and does not provide PostgreSQL row-lock semantics.

The current location table stores only the latest point and has freshness plus latitude/longitude indexes. For a much denser city or many independent dispatch consumers, move the same query boundary to Redis GEO or PostGIS and add a broker consumer; the API contract and durable assignment checks remain the same. Run one app process per deployment replica; multiple replicas can safely consume database jobs.

## Configuration

See `.env.example`. The Compose setup turns on evaluation hooks for local evaluation. In a public deployment, set strong `JWT_SECRET`, `ADMIN_TOKEN`, and database credentials, and explicitly set `EVAL_ACTORS_ENABLED` to the desired value. Set `WEBHOOK_SECRET=whsec_aiopen_r2_test` for the supplied evaluator signature.

## Test logins

There are no static test usernames or passwords. With `EVAL_ACTORS_ENABLED=true`, call `POST /api/eval/actors` to create database-backed customer, restaurant, and rider actors and receive role-specific bearer tokens. Use the returned token in Swagger's **Authorize** dialog. The actors remain in the database; keep evaluation actor counts small on the live deployment.

## Feature status

| Requirement | Status |
| --- | --- |
| JWT roles, request validation, and OpenAPI docs | Implemented |
| Payment-gated order state machine and idempotency | Implemented |
| Latest rider location and 60-second online cutoff | Implemented |
| Queue-driven dispatch, expiring offers, and capacity checks | Implemented |
| SSE snapshots, durable events, and ETA | Implemented |
| Signed, idempotent payment webhook | Implemented |
| Database-grounded support and delay classification | Implemented with deterministic tool-backed responses |
| Concurrent race and 100-rider/300-order load run | Not recorded as completed |

The deployment's root redirect, `/api/health`, and `/docs` were checked after deployment. The full payment, dispatch, SSE, and load scenarios should still be exercised before making performance claims.

## AI usage and tool-call log

`POST /api/support/ask` returns a `tool_calls` array with the database lookups used for that response. `lookup_order` reads the authenticated account's order; `lookup_rider_location` is included when rider location is relevant. Delay classification is based on stored order state and location. This implementation does not call an external language model, and it does not persist a separate AI audit table.

