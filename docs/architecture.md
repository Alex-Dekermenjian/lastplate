# LastPlate architecture (LP-93)

LastPlate sells restaurants' surplus food at a lower price. Customers reserve
it online and pay cash when they collect it. This page explains how the
system is built and why. Every statement refers to code in this repository.
"On `main`" means merged; a branch name means built, tested and pushed but
waiting for review.

## 1. The picture

```mermaid
flowchart LR
    C([Customer]) --> W
    R([Restaurant]) --> W
    A([LastPlate admin]) --> W

    subgraph Edge
      W["Web (BFF / gateway)<br/>Django, :8000<br/>sessions only"]
    end

    W -- "HTTP + user JWT" --> AC["Accounts<br/>users, passwords, tokens"]
    W -- "HTTP + user JWT" --> MP["Marketplace<br/>shops, branches, offers, stock"]
    W -- "HTTP + user JWT" --> RS["Reservations<br/>orders, history, notifications"]
    W -- "HTTP + user JWT<br/>tracking (read)" --> DL["Delivery<br/>delivery jobs, steps, courier"]
    RS -- "HTTP + service key<br/>/internal/allocations" --> MP
    RS -- "HTTP + service key<br/>/internal/jobs" --> DL
    RS -- "HTTP + service key, sync<br/>/internal/payments (charge, refund)" --> PY["Payment (demo)<br/>payments, last 4 digits only"]

    AC --- ADB[(lastplate_accounts)]
    MP --- MDB[(lastplate_marketplace)]
    RS --- RDB[(lastplate_reservations)]
    W --- WDB[(lastplate_web<br/>sessions)]
    DL --- DDB[(lastplate_delivery)]
    PY --- PDB[(lastplate_payment)]

    MP -. "cache-aside 30-60 s" .-> RC[(Redis db 0<br/>page cache)]
    RS -. "outbox, then XADD<br/>after commit" .-> RST[(Redis db 1<br/>order-events stream)]
    RST -. "XREADGROUP" .-> EV["events consumer"]
    EV --- RDB
    T["timers (every 60 s)"] --- RDB
    T -- "release / consume" --> MP
    T -. "retry unsent jobs<br/>and cancellations" .-> DL
```

Solid arrows are synchronous calls that wait for an answer. Dotted arrows are
asynchronous: nobody waits for them.

## 2. Users

| User | What they do | Where |
| --- | --- | --- |
| Customer | Browse food, reserve (up to 2 open orders) for pickup or, where the branch delivers, delivery (LP-94); track a delivery live (LP-95); cancel, see My orders, alerts, favourites, "Your impact" | Web customer pages |
| Restaurant (shop operator) | Apply to join, manage branches (and each branch's delivery fee and areas) and offers, adjust stock, see today's orders, look up a pickup code and mark Paid, move deliveries Accepted, Preparing, Out for delivery, Delivered, cancel with a reason, sales history | Web `/workspace/` |
| LastPlate admin | Approve or reject restaurants, suspend, remove offers, block customers, remove strikes, set temporary passwords | Web `/console/` |

## 3. Bounded contexts and services

| Bounded context | Service | Owns (only it reads and writes these tables) |
| --- | --- | --- |
| Identity | **Accounts** (`services/accounts`) | `User` (email, password hash, role), refresh-token blacklist, `TemporaryPasswordLog` |
| Catalogue and stock | **Marketplace** (`services/marketplace`) | `Shop` (approval, suspension), `Branch` (with delivery on/off, fee and areas, LP-94), `Listing` (offer), `StockAdjustment`, `Allocation`, `PhotoPeek`, `Favourite` |
| Ordering | **Reservations** (`services/reservations`) | `Order` (with `fulfilment`, the delivery fee snapshot and the delivery step), `OrderLine` (snapshot of the offer), `OrderEvent` (history), `DeliveryRequest` (what to send to Delivery), `Notification`, `StrikeRemoval`, `CustomerBlock`, `OutboxEvent`, `ProcessedEvent` |
| Delivery (LP-94) | **Delivery** (`services/delivery`) | `DeliveryJob`: the order's `reservation_ref`, address, area, phone, notes, fee, status (Waiting, Accepted, Preparing, Out for delivery, Delivered, Cancelled), courier name and phone, the time of each step |
| Payment (LP-96) | **Payment** (`services/payment`), a demo provider: no real cards, no real money | `Payment`: the order's `reservation_ref`, amount, currency, the card's last 4 digits, status (Paid, Card declined, Failed, Refunded), transaction id, times. Never the full card number or the CVC |
| Presentation | **Web** (`web/`) | Django sessions only (`lastplate_web`); no business tables |

- Each service is its own Django + DRF project with its own settings,
  migrations, tests, Dockerfile and PostgreSQL database and login role. The
  Compose smoke check proves every role is refused by the other databases
  (`scripts/smoke_check.py`).
- Other services' data is referred to by plain IDs (`customer_user_id`,
  `shop_id`, `listing_id`), never by foreign keys.
- **Web is the BFF and gateway.** It is the only thing users reach. It keeps
  their tokens in its server-side session (the browser only gets a session
  cookie), calls the services' APIs, and renders pages. It has no business
  rules: every service checks roles and ownership itself.

### Why not a monolith?

The course asked for independently running domain services that talk only
through APIs (`docs/microservices-plan.md` §1). In practice this split
gives us: one owner per rule (stock is decided only in Marketplace, order
status only in Reservations); a service can be changed, deployed, tested and
scaled alone (Marketplace runs as three replicas on `LP-87-scaling`); and a
failure stays contained (the site shows "can't load your orders" instead of
falling over). §8 lists what this costs.

### "Order" means different things in two services

- In **Reservations** an *order* is the customer's checkout: who, which
  branch, the offer lines with the price and pickup window agreed at that
  moment (`OrderLine` is a snapshot that is never edited), the pickup code,
  and the status the customer sees (Reserved, Paid, Cancelled, Expired).
- **Marketplace has no orders.** It only knows an *allocation*: stock held
  for one reference (HELD, CONSUMED, RELEASED, SHOP_CANCELLED or REJECTED).
  It does not know the customer, the pickup code or the status label. Free
  stock = total − HELD − CONSUMED.
- The two meet only through the internal stock API, keyed by the
  allocation reference. That keeps each model simple and lets each service
  change its own model alone.

## 4. Synchronous and asynchronous communication

| Call | Kind | Why |
| --- | --- | --- |
| Web → Accounts / Marketplace / Reservations | sync HTTP, user JWT, timeouts (8 s, checkout 20 s) | The page needs the answer now |
| Reservations → Marketplace `/internal/allocations…` | sync HTTP, `X-Service-Name` + `X-Service-Key`, 3 s timeout | Checkout must know if stock was held |
| Reservations → Delivery `/internal/jobs…` (LP-94/95) | sync HTTP, `X-Service-Name` + `X-Service-Key`, 3 s timeout, LP-89 circuit breaker | Create the job after the order is Reserved, cancel it with the order, and move it one step (the restaurant waits for the answer) |
| Web → Delivery `/api/deliveries/{ref}` (LP-95) | sync HTTP, customer JWT | The order page's timeline, refreshed every 5 seconds by the browser |
| Reservations → Payment `/internal/payments…` (LP-96) | sync HTTP, service key, 5 s timeout, LP-89 circuit breaker | The customer waits for the payment's answer on the same request; refunds too |
| Marketplace / Reservations / Delivery verify JWTs | no call: RS256 public key, offline | Accounts is not on every request's path |
| Timers (`run_timers`, every 60 s) | async, scheduled | Expiry, consuming Paid orders after the 10-minute undo window, retrying unanswered releases, resolving orders stuck in Processing for 2 minutes, re-sending unpublished events |
| Order events (LP-90, on `main`) | async, Redis Stream | Others can react to OrderPlaced / Cancelled / Paid / Expired without Reservations waiting for them |
| Delivery events (LP-95) | async, the same outbox and stream | DeliveryAccepted / DeliveryPreparing / DeliveryOutForDelivery / DeliveryDelivered; IDs and the step only, never the address, phone or courier |
| Payment events (LP-96) | async, the same outbox and stream, only after Payment decided | PaymentSucceeded / PaymentFailed / PaymentRefunded; they only make sure the notification exists and never decide whether a payment succeeded |
| Cache invalidation (LP-86, on `main`) | after commit, in-process | Changed offers show up at once |

## 5. The reserve and cancel Saga

There is no shared transaction across services, so a checkout is a Saga:
local steps in each service, each with a compensation, coordinated by
Reservations (`reservations/checkout.py`, `cancellation.py`, `timers.py`).

**Reserve** (`place_order`):
1. Recheck each item with Marketplace (still on sale, price, stock, limit per
   customer). Any problem: nothing is saved, the customer sees what changed.
2. Local transaction in Reservations: save the order as PROCESSING
   (`sync_state = ALLOCATE_PENDING`) under a per-customer lock, with its
   snapshot lines. It exists before any stock is touched.
3. For each line, Marketplace holds stock: `POST /internal/allocations` with a
   reference derived from the order (`item_ref`, `uuid5`). Marketplace
   stores HELD or a REJECTED record either way.
4. All held → the order becomes CONFIRMED ("Reserved").
5. **Compensation:** any definitive refusal → release every line already held
   (`_give_up`), and the order becomes NOT_RESERVED, never shown. All or
   nothing.
6. No answer (timeout, Marketplace down) → the order stays PROCESSING and
   hidden; the customer is asked to press Reserve again (§6). After 2 minutes
   the timer gives up: NOT_RESERVED, and anything held is released.

**Cancel** (customer before pick-up-by, restaurant with a reason, or expiry):
1. Local transaction: CANCELLED or EXPIRED, `sync_state = RELEASE_PENDING`,
   history row (and the notification, and the LP-90 outbox event).
2. Marketplace releases the allocation (`release`), or for a restaurant
   cancellation `shop-cancel` (the units leave stock, one StockAdjustment per
   reference).
3. No answer → it stays RELEASE_PENDING and the timer retries until
   Marketplace confirms. Marketplace never releases on its own initiative.

Marketplace only ever moves an allocation from HELD, so a late or repeated
call can never free units twice.

### The delivery saga (LP-94, LP-95)

The pickup flow above is unchanged. A delivery adds one service and these
steps, coordinated by Reservations (`checkout.py`, `delivery_jobs.py`,
`delivery_steps.py`):

1. **Checkout.** The customer chooses Delivery in the cart (only offered when
   the branch delivers) and gives address, area, phone and notes.
   Reservations reads the branch's delivery settings from Marketplace with
   the offer; an area the branch does not serve, or a branch that does not
   deliver, is refused before anything is saved. The fee comes from
   Marketplace, is stored on the order once and is added to the total once.
2. **Reserve.** Exactly as for pickup: stock is held, the order becomes
   Reserved. The `DeliveryRequest` is saved with the order.
3. **Create the job.** Delivery is asked for the job (synchronous, 3 s,
   circuit breaker). If it is down the order still stands; the timer sends
   the job every minute until Delivery answers. Create is idempotent by
   `order_ref`, so a lost answer never makes two jobs.
4. **Steps.** The restaurant presses Accept, Start preparing, Out for
   delivery (courier name and phone), Delivered. Each press locks the
   order, checks it is the next step, asks Delivery to move the job (Delivery
   also refuses skipping or going back), then, in one transaction, records
   the step, a history row, one notification and one outbox event. A repeat
   of the same step changes nothing. Delivered marks the order Paid (cash on
   delivery); the stock is consumed as for a pickup payment.
5. **Compensation.** The customer may cancel until Preparing; the
   restaurant, with a reason (LP-79), until Out for delivery. The order is
   cancelled and its stock released (or removed, for the restaurant) as
   before, and in the same transaction the job is marked for cancellation;
   Delivery cancels it after the commit, retried by the timer.

A delivery order never expires for a missed pickup time (so it never gives a
strike) and its pickup code cannot be used to mark it Paid.

### The payment saga (LP-96)

Cash is exactly as before. Pay online adds the Payment service (a demo
provider) and these steps, coordinated by Reservations (`payment_flow.py`):

1. **Reserve.** The customer chooses Pay online in the cart and presses
   Reserve. Stock is held exactly as for cash, but the order becomes
   `PAYMENT_PENDING` ("Awaiting payment") instead of Reserved.
2. **Pay (synchronous).** On the page "Demo payment - no real card is
   charged" the customer enters a card and presses Pay. Reservations locks
   the order and calls Payment over HTTP (5 s timeout, circuit breaker),
   waiting for the answer before showing the result. Test cards:
   4242 4242 4242 4242 succeeds, 4000 0000 0000 0002 is declined,
   4000 0000 0000 9995 has insufficient funds; any other number is refused
   ("Use a test card") and nothing is charged.
3. **Succeeded.** The order becomes Reserved and is marked Paid online
   (transaction id and last 4 digits only). Delivery orders then send their
   job. The restaurant hands over without asking for cash.
4. **Declined / insufficient funds (compensation).** The order is cancelled
   and the held stock released at once; the customer sees the reason and can
   try again with a new order or pay cash.
5. **Payment down or timing out.** The outcome is unknown, so nothing is
   confirmed: the order is cancelled, the stock released, and the customer
   sees "Payment unavailable, try again or pay cash". A refund is then asked
   for (and retried by the timer) in case the charge went through after all.
6. **Refund (compensation).** When a paid-online order is cancelled by the
   customer or the restaurant, the same transaction marks it for a refund;
   Payment is called synchronously right after the commit and the order
   shows "Refunded" (the timer retries if Payment did not answer).
7. An order left on the payment page for 15 minutes is cancelled by the
   timer and its food released; nothing was charged.

Charges and refunds are idempotent by the order's `reservation_ref`, so a
retried request never charges or refunds twice. The full card number and the
CVC are never stored or logged anywhere; both services keep only the last 4
digits.

## 6. Idempotent checkout retries

- The web page puts a `request_key` (UUID) in the Reserve form. Reservations
  stores it with the order (unique per customer). Pressing Reserve again, a
  double click, or a retry after a timeout sends the same key: the same order
  comes back (`_existing`), never a second one. The same key with a different
  cart is refused (`request_key_reused`).
- Each allocation reference is derived from the order and the offer, so a
  repeated allocate call returns the stored allocation instead of holding
  stock again. Release, consume and shop-cancel are idempotent the same way.
- Two tabs at once: a PostgreSQL advisory lock per customer serialises
  checkouts, so the 2-open-orders limit and the per-customer limit hold.

## 7. Building blocks we use, and why

| Building block | Where | Why |
| --- | --- | --- |
| Database per service (PostgreSQL 17, one role each) | `main` | Data ownership is enforced, not just agreed |
| BFF / gateway | `web/`, `main` | One entry point; tokens stay on the server |
| JWT, RS256 | Accounts signs, others verify with the public key (`main`) | No call to Accounts per request; only Accounts can make tokens |
| Service-to-service keys | `/internal/` in Marketplace (`main`) | Internal stock API is not reachable with a user token |
| Saga with compensations | Reservations (`main`) | Consistency without a distributed transaction |
| Idempotency keys | `request_key`, allocation references (`main`) | Safe retries |
| Transactional outbox + Redis Streams | LP-90 (`main`) | Events exactly when the change commits; ordering never waits for the broker |
| Idempotent consumer | `ProcessedEvent` (`main`) | At-least-once delivery without double effects |
| Cache-aside (Redis) | LP-86, Marketplace browse and restaurant pages (`main`) | The busiest public reads skip the database for 30-60 s; deleted on every change |
| Scheduled jobs | `timers` container (`main`) | Expiry, consumption, retries |
| Health checks | `/health/live/`, `/health/ready/` everywhere (`main`) | Docker Compose starts dependants only when a service is ready (database reachable, migrations applied) |
| Load balancing, 3 replicas | NGINX in front of Marketplace, branch `LP-87-scaling` | Horizontal scaling; one replica can stop without breaking the app |
| Circuit breaker + retries with backoff | web and Reservations clients, branch `LP-89-resilience` | Fail fast when a service is down; retry only safe calls |
| Request IDs + JSON request logs | every service, branch `LP-91-observability` | Follow one click across services; no secrets in logs |
| CI | `.github/workflows/django.yml` (`main`): tests per service + Compose smoke check | Every pull request is tested |
| CD to GHCR | branch `LP-92-cd` | Images published after tests pass on `main` |
| Delivery service (LP-94/95) | `services/delivery`, own database, CI job and image | Deliveries change and scale apart from ordering; Reservations keeps working when it is down |
| Payment service (LP-96) | `services/payment`, own database, CI job and image | A separate, small trust boundary for card data (last 4 digits only); cash orders never depend on it |
| Load testing | Locust, branch `LP-88-load-test` | Measured effect of cache and replicas (`docs/load-test.md`) |

Not used, on purpose: a shared database, two-phase commit, a service mesh, a
separate API gateway product. Kubernetes is the next step (§10).

## 8. Trade-offs

| Gained | Paid |
| --- | --- |
| Clear ownership: one service decides stock, one decides orders | A checkout spans two services, so it needs a Saga, states such as PROCESSING / ALLOCATE_PENDING / RELEASE_PENDING, and a timer to finish what was interrupted |
| Services deploy, scale and fail separately | More moving parts: four apps, a timer, an events consumer, Redis, NGINX, four databases |
| Each service's tests run alone, with other services mocked | Cross-service behaviour needs extra checks (`scripts/order flow check.py`, smoke check) |
| A down service affects only its own pages | Network calls can time out, so "unknown outcome" must be handled everywhere (§5) |
| Cached public pages are fast | An offer whose pickup window opens or closes by itself can appear up to 60 s late; edits and stock changes are instant |
| Events let new features react without touching checkout | Eventual consistency: consumers see changes a little later; duplicates must be ignored |
| Data stays private to its owner | Reports across services (for example overall revenue) need an API in each, not one SQL join |

## 9. Admin Q&A

**How does the admin approve or reject a restaurant, and why there?**
In `/console/restaurants/<id>/` the admin reviews the application and
approves (after confirming identity) or rejects with a reason. Web calls
Marketplace's `POST /api/admin/shops/{id}/review` with the admin's token;
Marketplace checks the token's role is ADMIN. Approval lives in Marketplace
because whether a shop may publish offers is a marketplace rule. A rejected
restaurant can fix its details and ask for review again (LP-45).

**What does suspending a restaurant do?**
`POST /api/admin/shops/{id}/suspend` with a reason (`marketplace/moderation.py`):
the restaurant and all its offers leave the site, new reservations are
refused (`shop_suspended`) and it cannot publish; its owner sees the reason.
Existing Reserved orders stay valid, so customers who already reserved can
still collect. Restore brings everything back.

**How are offers removed?**
`POST /api/admin/listings/{id}/remove` with a reason: the offer becomes
WITHDRAWN, as if the owner took it down, customers no longer see it and new
reservations are refused; existing ones stay valid. The owner sees why.

**How are customers blocked?**
In `/console/customers/<id>/` the admin blocks ordering until a chosen day,
with a reason (`POST /api/admin/customers/{id}/block` in Reservations,
`reservations/blocks.py`). Browsing is never blocked. Blocks are never
deleted: unblocking only sets `lifted_at`, so the history stays. Separately,
3 expired orders within 30 days block ordering for 7 days automatically
(strikes, LP-80); the admin can remove one strike with a reason. This lives
in Reservations because it is an ordering rule.

**Can the admin see all orders and revenue?**
Not on `main`. The console home shows counts of pending, approved and
rejected restaurants and live offers (`GET /api/admin/summary`). Each
restaurant sees its own sales and cash collected (LP-33,
`/workspace/sales/`). An admin view of all orders and revenue was started
on the branch `LP-43-admin-orders-revenue`, which is not merged; with
separate databases it must come from a Reservations API, not a query across
services.

**What are temporary passwords and why?**
There is no email, so a customer or restaurant who forgot their password
contacts support. In `/console/accounts/` the admin finds the account and
sets a temporary password (`POST /api/admin/users/{id}/temporary-password/`
in Accounts). Accounts makes a random password, stores only its hash, marks
the account `must_change_password`, revokes its refresh tokens, shows the
password once, and records who did it for whom and when (never the
password) in `TemporaryPasswordLog`. At the next sign-in the only page that
opens is "Choose a new password". It works only for customer and
restaurant accounts; admin and staff accounts are recovered with the
`create_admin` command or the Django admin. It lives in Accounts because
only Accounts holds password hashes.

## 10. Next step for production: Kubernetes

Today the stack runs with Docker Compose on one computer, with Marketplace
scaled to three replicas behind NGINX (`docs/scaling.md`). For production
the next step is Kubernetes: Deployments with readiness and liveness probes
on the existing `/health/ready/` and `/health/live/`, Services instead of the
hand-written NGINX round-robin, automatic restarts and rolling updates,
horizontal autoscaling of Marketplace, Secrets for keys and passwords, and
a managed PostgreSQL. The images it would run are the ones CD publishes to
GHCR (LP-92). No code change is needed for it: services already find each
other by name and read all settings from the environment.
