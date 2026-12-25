# Tomato Live architecture

## Request and dispatch flow

```mermaid
flowchart LR
  Client[Customer, restaurant, rider] --> API[FastAPI API]
  API --> DB[(Neon PostgreSQL)]
  API -->|READY order pointer| Q[Vercel Queue]
  Q --> W[Dispatch subscriber]
  W --> DB
  Rider[Rider app] -->|location ping| API
  Customer[Customer app] -->|SSE subscription| API
  API -->|order events and snapshot| Customer
```

The API validates a bearer token and checks the actor's current role in PostgreSQL. Order, payment, offer, rider-location, and event data live in PostgreSQL. A transition to `READY` commits the order event and a durable `dispatch_jobs` row together, then publishes an order pointer to Vercel Queues. The subscriber calls the dispatch service; PostgreSQL remains the source of truth if a message is retried.

## Data model

| Table | Main data and purpose |
| --- | --- |
| `users` | Actor id, role, active flag, and rider capacity. |
| `orders` | Customer, restaurant, optional rider, state, payment state, total, items, and dropoff point. |
| `idempotency_records` | Unique `(customer_id, key)` pair mapped to the created order. |
| `rider_locations` | One latest coordinate, speed, and timestamp per rider. |
| `dispatch_jobs` | One durable dispatch job per order, with retry/claim state. |
| `offers` | Rider reservation, offer status, and 30-second expiry. |
| `payment_events` | Webhook event ids; primary key prevents replay processing. |
| `order_events` | Durable status, assignment, location, and offer events used by SSE. |

## Concurrency and capacity

Dispatch locks the order job and order row, then locks each candidate rider while counting active assigned orders and pending unexpired offers. Acceptance locks the offer, order, and rider rows and checks expiry and capacity again. Those database checks are the final guard against duplicate assignment or over-capacity riders; queue delivery is at-least-once and may safely retry.

## Location and tracking

Location pings upsert the rider's single latest-location row. Freshness is checked at dispatch time with a 60-second cutoff. A latitude/longitude bounding box narrows candidates and Haversine distance ranks them inside the configured radius. SSE sends a snapshot and then durable events; clients reconnect with `Last-Event-ID` because serverless requests have finite lifetimes.

## Trade-offs

- PostgreSQL row locks and unique keys keep assignment correctness in one durable system. This adds database work to dispatch, but avoids relying on queue delivery order for correctness.
- The latest-location table and coordinate indexes keep writes bounded and fit a single-city prototype. Redis GEO or PostGIS would provide more efficient spatial queries at higher rider density.
- SSE plus a durable event table makes reconnects simple. WebSockets could reduce connection overhead for many bidirectional clients, but are less natural for a serverless function.
- Support answers use database-backed `lookup_order` and `lookup_rider_location` calls with deterministic wording. The API returns these calls in `tool_calls`; it does not call an external LLM or persist a separate AI audit table.

## Operational limits

The Vercel function, PostgreSQL, and queue configuration are intended for the evaluation deployment. The repository includes `scripts/simulate.py`, but a production-scale race/load run is not recorded as completed. SQLite is for local development; PostgreSQL is required for the row-lock concurrency guarantees described above.

