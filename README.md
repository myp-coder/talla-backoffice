# Talla back office

The small real system that Talla "runs on". The octwin AI Agent and the store website both
ask it for stock, prices and orders, so when something happens in the chat you can see it
happen somewhere else: on the staff screen, in the website's stock, on the tracking page.

**Everything here is sample data.** Talla is a fictional store. No real customers, payments
or deliveries.

## Who owns what

| The back office owns | The octwin pack owns |
| --- | --- |
| stock, prices, quotes, orders, payments (simulated), returns, saved customers | product facts, ingredients, safety answers, the conversation |

The back office is seeded from the store's own files in `data/`: `catalog.json`
(96 variants), `policies.json` and `demo-orders.json` (6 orders).

## The files

| File | What it does |
| --- | --- |
| `app/money.py` | Every money and arrival-day rule. The only place totals are worked out. |
| `app/shop.py` | The business rules: stock and holds, quotes, orders, tracking, changes, returns, customers, demo faults. |
| `app/events.py` | Writes each order move to the audit trail, the staff feed and the outbox, and sends the outbox to octwin. |
| `app/db.py` | The tables. SQLite on your laptop, Postgres on Railway. |
| `app/main.py` | The web routes, who may call them, the staff screen routes and the background loop. |
| `app/staff.html` | The staff screen. |
| `tests/` | Automated tests: v1 money tests 24 to 33, then orders, holds, tracking privacy, returns, faults. |

## The routes

Agent routes need the `X-Talla-Key` header. Website routes only answer pages from
`STORE_ORIGIN` and are rate limited. Staff routes need the staff sign-in.

| Route | Who | Rule that matters |
| --- | --- | --- |
| `GET /api/health` | anyone | 503 when the "back office off" fault is on |
| `GET /api/stock/{sku}`, `GET /api/stock?skus=` | agent, website | live number, holds taken off |
| `POST /api/quotes` | agent, website | all money is worked out here; a good quote holds the stock for 10 minutes |
| `POST /api/orders` | agent, website | needs a quote and a `request_key`; the same key twice gives the same order |
| `POST /api/orders/lookup` | agent, website | order number and mobile must both match; the same answer whichever is wrong |
| `PATCH /api/orders/{id}`, `POST /api/orders/{id}/cancel` | agent, website | only before the order is packed |
| `POST /api/returns` | agent, website | checks the window and the product, works out the refund |
| `POST /api/payments/{id}/simulate` | agent, website | paid, declined or expired; no card details anywhere |
| `POST /api/otp/start`, `/api/otp/verify` | agent | the code is shown on the staff screen (demo, no SMS) |
| `GET /api/customers/me`, `PUT`, `POST .../forget` | agent | only with a verification from lookup or a code; saving needs consent |
| `POST /api/callbacks`, `/api/stock-alerts`, `/api/ratings` | agent (callbacks and alerts also website) | |
| `/staff`, `/staff/api/...`, `/api/demo/advance`, `/api/demo/fault`, `/api/demo/reset` | staff | |

## Order life

`awaiting_payment` (card or wallet) → `paid`, or `cod` (cash) → `packed` → `out_for_delivery`
→ `delivered`. Side roads: `payment_failed` (nothing ordered, stock back), `cancelled`
(only before packed, stock back), a `delayed` flag with a new day, and returns.

Each move is saved with its time and who did it (chat, website or staff), written to the staff
feed, and queued as an event for octwin.

## Run it on your laptop

```bash
pip install -r requirements.txt
python -m pytest -q                                   # all tests
AGENT_KEY=dev STAFF_PASSWORD=dev HTTPS_ONLY=0 uvicorn app.main:app --reload
# open http://localhost:8000/staff  (password: dev)
```

Hosting, keys and connecting octwin: see [SETUP.md](SETUP.md).
