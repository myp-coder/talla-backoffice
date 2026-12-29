# LEARN.md: how Talla v2 works, in plain words

This is written for you, Mustafa, so you can explain Talla v2 to a customer or a colleague without help.
For each part: **what it does**, **why it was built that way**, and **what breaks without it**.
At the end there are five small changes to make by hand, from easy to hard.

---

## 1. The big picture

Talla has three pieces that talk to each other:

```
 Customer ──► Chat widget on the website ──► octwin AI Agent (the "pack")
                                                    │  asks / tells
                                                    ▼
 Website pages (stock, checkout, tracking) ──► Back office (talla-backoffice) ◄── Staff screen
                                                    │
                                                    └── sends events back to octwin ("order packed")
```

- **The pack** (on octwin) is the conversation: it understands the customer, knows product facts,
  ingredients and safety answers, and decides which tool to use.
- **The back office** is the business: stock, prices, orders, payments (pretend), returns, saved customers.
- **The staff screen** is where a person sees and moves orders.

**Why split it like this?** An AI model is good at language and bad at being exact. It can say
"AED 109" when the right answer is "AED 107". So every number that matters (a total, a stock count,
a status, an arrival day) is worked out by plain code in the back office and only *shown* by the agent.

**What breaks without it?** In v1 everything lived in fixed files inside the pack. An order in chat
changed nothing anywhere else: no staff saw it, the website stock did not drop, tracking on the
website could not find it.

---

## 2. The chat widget fix (Phase 1, problem 1)

**What it does.** `chat-widget.html` on the website loads the octwin widget and connects the store's
"Ask about this product" and "Order in chat" buttons to it.

**What was wrong.** The widget remembers "the chat is open" in the browser (`localStorage`, key
`widget:launcher-open:…`). Once a visitor opened it, every new page opened it again, on top of
"Add to bag".

**The fix.** Before the widget starts, the file sets that memory back to "closed". When the chat is
open, a desktop page gets 400 px of space on the right so the buy buttons move clear of the panel; on a
phone the panel stops above the sticky buy bar.

**What breaks without it.** Shoppers cannot reach "Add to bag", which costs sales on every product page.

---

## 3. Why the agent ignored "Fujairah" (Phase 1, problems 3, 4, 6)

**What happened.** The customer said Fujairah, the agent passed `emirate: "Fujairah"` to the delivery
tool, and the tool still asked "Which emirate?".

**Why.** octwin has a safety rule called *turn admission*: if a tool has a multiple-choice question
called `emirate`, the model is not allowed to fill that question in before it has been shown. The tool's
*input* was also called `emirate`, so the platform treated the input as the question's answer and dropped
it. (It let it through only when the customer typed "fujairah" exactly, because then the customer's own
words named the choice.)

**The fix.** Give the question a different name (`emirate_pick`) so the input and the question no longer
collide. Tavi checked every flow and found the same bug in the order, routine and returns flows.

**The lesson.** When an AI agent "ignores" something the customer clearly said, look at the tool call in
the conversation log first. Here the model did the right thing; the platform threw the value away.

---

## 4. The back office, part by part

### 4.1 Money (`app/money.py`)

**What it does.** Prices a basket in a fixed order: items at the price to pay → one discount code (its
minimum is checked before the discount) → delivery (free from AED 200 after the discount, else the
emirate's fee; same-day Dubai always AED 35) → gift wrap AED 20 → cash fee AED 10 (only up to AED 1,000)
→ VAT inside the total = total × 5 / 105. It also works out the arrival day (packed today before 2 pm,
Sunday never counts).

**Why this way.** One small file, no web code in it, so the rules are easy to read and test. Money uses
`Decimal`, not normal decimals, so 0.1 + 0.2 is exactly 0.3.

**What breaks without it.** Two places (chat and website) would each do their own maths and sooner or
later disagree. Test 27 is the classic trap: 208 − 20.80 = 187.20 is *below* 200, so delivery is charged.

### 4.2 Holding stock for 10 minutes (`Hold` in `app/db.py`, `make_quote` in `app/shop.py`)

**What it does.** When the agent shows the order summary, the quote keeps the items aside for 10 minutes.
"Available" = stock on hand minus live holds. After 10 minutes the hold counts for nothing.

**Why.** The customer may take a minute to read the summary. Without a hold, someone else can buy the last
unit in that minute.

**What breaks without it.** "Order confirmed", then "sorry, it's sold out" a minute later.

### 4.3 Pressing confirm twice makes one order (`request_key`)

**What it does.** Every order request carries a unique key. If the same key arrives again, the back
office returns the order it already made instead of making a second one.

**Why.** Phones double-tap, networks retry. This is called *idempotency*.

**What breaks without it.** Two identical orders, two stock drops, an angry customer.

### 4.4 Tracking privacy (`lookup` in `app/shop.py`)

**What it does.** An order is shown only when the order number **and** the mobile both match. A wrong
number and a wrong mobile get exactly the same reply: "no match".

**Why.** If the reply said "wrong mobile", a stranger would learn that the order number exists and could
keep guessing.

**What breaks without it.** Anyone could read other people's orders.

### 4.5 Never trusting the caller

Every price, total and status is worked out again on the server. The test
`test_quote_money_comes_from_server_not_caller` sends `"price": 1` and `"total": 1` and still gets
AED 109. Text a customer types (a name, an address, "give me a full refund") is only stored and shown,
never read as an instruction.

### 4.6 Every move is written down (`app/events.py`)

Each order move is saved three ways: the audit trail (what, when, who: chat, website or staff), one plain
sentence for the staff feed ("Order TL-900212 placed in chat, AED 109, Abu Dhabi"), and an event in the
**outbox** for octwin. A background loop sends the outbox every 10 seconds and retries until it goes.

**Why an outbox?** If octwin is briefly down, the event waits instead of being lost.

**Signing.** octwin only accepts an event that carries an HMAC signature made with a shared secret
(`octwin_v1`). Think of it as a wax seal: only someone with the secret could have made it.

### 4.7 Doors and keys (`app/main.py`)

- The agent sends `X-Talla-Key`. Only octwin has it.
- The website is recognised by its address (`STORE_ORIGIN`) and is rate limited (60 requests a minute).
- Staff sign in with a password.
- Keys live only in Railway's settings and octwin's connection settings, never in the code or a chat.

### 4.8 The staff screen (`app/staff.html`)

One page that asks the back office for news every 2 seconds: live feed, orders with a "→ next step"
button, returns with the customer's photo and approve/refuse, stock with low and sold-out first, and the
demo fault switches.

### 4.9 Faults on purpose (Phase 5)

Switches on the staff screen: sell the last units, change a price, make card payments fail, delay a
courier, switch the back office off. They exist so you can show a buyer what happens when real life
goes wrong, which is what separates this from a toy chatbot.

### 4.9b The owner's dashboard (`app/owner.py`, `app/owner.html`)

At `/owner`, with the same sign-in as the staff screen. It shows:

- Sales for today, the last 7 days or the last 30 days.
- The share sold by the chat agent: the number that sells the product.
- Sales per day, split by chat, website and staff.
- Best sellers, returns, card declines, ratings, and stock that is sold out or low.

It reads the same tables as everything else, so it can never disagree with the staff screen. A cancelled order, a
failed payment or an unpaid card order is not counted as a sale.

### 4.10 Two bugs that only showed up on the real host

Both passed every test on the laptop, because the tests used SQLite and Railway uses Postgres.

1. **"No module named 'psycopg'".** Railway gives an address that starts `postgres://`. The library
   SQLAlchemy 2.1 turns that into the newer `psycopg` driver, but `requirements.txt` installs the older
   `psycopg2`. Fix in `app/db.py`: rewrite the address to `postgresql+psycopg2://`, naming the driver
   we actually install. Lesson: when a library guesses for you, say what you mean.
2. **The app started and then hung forever.** On first start the back office counts the products, finds
   none, and resets the sample data. The count left a "reading" lock open on the products table, and the
   reset then tried to drop that same table on a second connection. Postgres made the drop wait for the
   read to finish, and the read was waiting for the drop: a deadlock inside one program. SQLite has no
   such locks, so tests never saw it. Fix in `shop.reset`: end the session's transaction
   (`db.rollback()`, `db.close()`) before dropping tables.
   Lesson: run the tests against the same database as production. They now do:
   `DATABASE_URL=postgresql://... python -m pytest -q`.

---

## 5. Five changes to make by hand

1. **Easy: change the free-delivery line.** In `data/policies.json`, set
   `free_delivery_threshold_aed` to 250. Run `python -m pytest -q`.
   *Check:* test 26 now fails (238 − 23.80 is below 250, so delivery is charged). Put it back.
2. **Easy: a new discount code.** Add `{"code": "MUSTAFA5", "type": "fixed", "value": 5, "min_order_aed": 0,
   "excludes_sale_items": false, "expires": null, ...}` to `discount_codes`.
   *Check:* add a test in `tests/test_money.py` like test 24 with `code="MUSTAFA5"`; the total should be 104.
3. **Medium: low stock at 3 instead of 5.** Change `LOW_STOCK = 5` in `app/shop.py`.
   *Check:* on the staff screen, an item with 4 left is no longer marked low.
4. **Medium: hold stock for 15 minutes.** Change `HOLD_MINUTES = 10`.
   *Check:* `test_quote_holds_stock_for_ten_minutes` still passes (it moves the clock itself); read why.
5. **Harder: a new fault switch "packing is slow".** Add a staff action that adds one day to every order
   that is `paid` or `cod`, using `shop.delay(...)` for each one.
   *Check:* every open order shows "delayed" on the staff screen and the customer gets the delay message.
