# Setting up the Talla back office on Railway

Railway Hobby costs $5 a month and includes $5 of usage, which covers this service plus a
small Postgres database.

## 1. Create the service

1. Sign in at railway.com with GitHub.
2. **New Project → Deploy from GitHub repo → `myp-coder/talla-backoffice`.**
3. In the project, **+ New → Database → PostgreSQL.** Railway adds `DATABASE_URL` to the
   service by itself (check it under the service's **Variables**; if not, add a reference to
   the Postgres `DATABASE_URL`).
4. Under the service's **Settings → Networking → Generate Domain.** You get an address like
   `https://talla-backoffice-production.up.railway.app`.

## 2. Set the keys (Variables)

Make each value long and random (a password manager's generator is fine). They live only in
Railway and octwin. Never in this repository, a chat or a web page.

| Name | Value |
| --- | --- |
| `AGENT_KEY` | random text; the same value goes into octwin's connection (step 3) |
| `STAFF_PASSWORD` | the password for the staff screen |
| `SECRET_KEY` | random text for staff sign-in cookies |
| `STORE_ORIGIN` | `https://myp-coder.github.io` |
| `OCTWIN_INBOUND_URL` | from step 3 |
| `OCTWIN_INBOUND_SECRET` | from step 3 |

Railway redeploys after each change. Check `https://<your domain>/api/health` says `"ok": true`.

## 3. Connect octwin

In the octwin console, on the project that runs Talla v2: **Integrations → talla_backoffice**.

- **Base URL:** your Railway address.
- **Key:** the same `AGENT_KEY`.
- **Inbound `talla_events`:** press **Generate secret**. Copy the secret into Railway as
  `OCTWIN_INBOUND_SECRET`, and the inbound's address into `OCTWIN_INBOUND_URL`.
- Press **Check connection**. It calls `/api/health`.

## 4. Check it end to end

1. Open `https://<your domain>/staff` and sign in.
2. On the website, open a product page: the stock line comes from the back office.
3. Order something in the chat. The order appears in the staff feed within a few seconds.
4. Press **→ packed** on the staff screen. The customer gets the update in the chat.

## Nightly reset

At 03:00 Dubai the sample data goes back to the start. Turn it off with
`NIGHTLY_RESET=off`. Staff can also press **Reset everything** on the staff screen.

## If the back office is down

The website still opens and says ordering is paused. The agent says ordering is paused, saves
a callback, and never guesses stock or invents an order number.
