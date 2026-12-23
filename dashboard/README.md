# Conduit dashboard

A Next.js app (App Router, TypeScript, Tailwind) that reads the Conduit API and shows:

- **Payments**: totals per currency (INR and USD are never added together), provider health,
  a filterable list, and a detail page with the timeline, the ledger and capture, cancel and
  refund buttons.
- **Reconciliation**: open findings by kind, the latest check of each provider, the findings
  themselves, "Mark reviewed" and "Check now".

Every page is rendered on the server, which calls the API. The browser never sees the admin
token. The dashboard has no login, so keep it on a private network.

## Run it

```bash
docker compose up --build        # the dashboard is on http://localhost:3000
```

or, with the API already running on :8000:

```bash
cd dashboard
npm install
API_URL=http://localhost:8000 ADMIN_TOKEN=... npm run dev
```

| Variable      | Meaning                                                                    |
| ------------- | -------------------------------------------------------------------------- |
| `API_URL`     | Where the Conduit API is. Default `http://localhost:8000`.                 |
| `ADMIN_TOKEN` | Must equal the API's `ADMIN_TOKEN` (with `ADMIN_ENABLED=true`). Without it, "Mark reviewed" and "Check now" are hidden. |

## Checks

```bash
npm run lint && npm run typecheck && npm test && npm run build
```
