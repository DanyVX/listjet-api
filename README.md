# ListJet

> **Relaunch program:** Read [AGENTS.md](AGENTS.md) and [the backend handoff](docs/relaunch/README.md). The authoritative [relaunch plan](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/ROADMAP.md) and [progress checkpoint](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/PROGRESS.md) are maintained in listjet-web.

**Generate eBay bulk-upload CSVs from any supplier — priced, deduplicated, upload-ready.**

Point ListJet at any eBay seller, give it a keyword, and get back a CSV you can
drop straight into eBay Seller Hub bulk upload. Your pricing formula, your
shipping policy, your categories — all in one config file.

## What it does

1. **Searches** a supplier's eBay inventory via the official Browse API
2. **Scores confidence** on every match and skips anything with a missing
   price, missing images, or a weak keyword match — no listing is better
   than a wrong one
3. **Deduplicates** against everything you've ever processed (Postgres
   registry, scoped per `--account-id` in multi-tenant deployments)
4. **Prices** every item with your margin formula (fees, ads, profit target)
5. **Generates** fresh, SEO-optimised titles and descriptions — not a
   reformatting of the supplier's own listing text
6. **Exports** two CSVs: an eBay bulk-upload file + your own tracking sheet
7. **Self-checks** the output for common upload errors before you waste a run

## Quick start

```bash
# 1. Install
git clone <repo-url> && cd listjet
pip install -r requirements.txt

# 2. Credentials (get free keys at developer.ebay.com)
cp .env.example .env
# edit .env -> set EBAY_APP_ID and EBAY_CERT_ID

# 3. Your settings
cp templates/config.example.json config.json
# edit config.json -> set supplier.seller_id, pricing, shipping

# 4. Run
python core/main.py --keyword "phone case" --location "Miami,FL" --postal 33101
```

Or run `python core/main.py` with no arguments for interactive prompts.

## CLI reference

```
python core/main.py \
  --keyword "wireless charger"   # what to search for
  --seller some_wholesaler       # override config supplier for this run
  --min-price 5 --max-price 80   # source price filter
  --condition NEW                # ANY | NEW | USED
  --quantity 1                   # units per listing
  --max-items 100                # cap results
  --location "Miami,FL"          # item location shown on eBay
  --postal 33101                 # ZIP
  --config path/to/config.json   # use a specific config
  --output-dir /path/out         # write CSVs somewhere else
  --account-id my-store-1        # scope the dedupe registry (multi-tenant deployments)
  --json                         # machine-readable summary (for scripts)
```

## Configuration

All business settings live in `config.json` (see `templates/`):

| Section | Controls |
|---|---|
| `store` | Marketplace, country, currency, site (US / eBayMotors) |
| `supplier` | Which eBay seller to source from |
| `pricing` | Your margin formula: fees, ad rate, profit target |
| `shipping` / `returns` | Fixed policy applied to all listings |
| `categories` | Keyword → eBay category ID map for your niche |
| `output` | Where CSVs are written |

Pricing formula:
```
list_price = (source × source_buffer + price_offset)
             ─────────────────────────────────────────
             1 − ad_rate − marketplace_fee − other_deduction − target_profit
```

## Secrets

Credentials go in `.env` (or real environment variables) — **never** in
`config.json`, never in the repo. With `EBAY_APP_ID` + `EBAY_CERT_ID` set,
tokens are fetched and refreshed automatically; there is no manual token to
paste or rotate.

## After uploading to eBay

Download eBay's result file and sync your tracking sheet:

```bash
python core/merge.py <ebay_result.csv> <tracking_csv>
```

## Requirements

- Python 3.10+
- An eBay developer keyset (free): https://developer.ebay.com
- `pip install -r requirements.txt`

## License

MIT

## Web API mode (powers the ListJet website)

```bash
pip install -r requirements-server.txt
export EBAY_APP_ID=... EBAY_CERT_ID=... LISTJET_API_KEY=any-random-string
uvicorn server:app --host 0.0.0.0 --port 8000
```

One-click deploy on Render: the repo includes `render.yaml`.

### Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness, eBay credential presence, **worker liveness**, and remaining keyset quota |
| `POST /generate` | Synchronous run. Bounded by the caller's request timeout. |
| `POST /generate/stream` | SSE run. Same bound, but with live progress. |
| `POST /jobs/claim-hint` | Wakes the background worker so a queued job starts in ~0s instead of waiting a poll tick. |
| `POST /item-preview` | Single-item lookup for the interactive flow. One Browse call, nothing built, no quota spent. |

All except `/health` require the `X-API-Key` header, compared in constant
time against `LISTJET_API_KEY`.

### The background worker

This is the path the website actually uses. The web app inserts a row into
Supabase's `generation_jobs`; a worker loop inside this process claims it
with `FOR UPDATE SKIP LOCKED`, runs the pipeline, streams progress back
into the row, and reconciles quota on the way out.

Why it exists: the synchronous and SSE paths are bounded by the *caller's*
request timeout — on Vercel that's a hard 300s that isn't ours to raise,
and a 300-item run legitimately exceeds it. Queueing removes the ceiling
entirely and lets the customer close the tab.

The worker only starts when `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`
are set (see `core/jobs.py`). Without them the service still serves
`/generate` normally — it just never claims jobs, and `/health` reports
`worker.enabled: false`.

`SUPABASE_URL` must be the bare project URL. A trailing `/rest/v1` breaks
both the dedupe registry and keyset rotation, and does so quietly.

### ⚠️ The stdout/stderr protocol

`server.py` spawns `core/main.py` as a subprocess and reads two streams:
progress events on stderr, one JSON summary on stdout.

**Both must be drained concurrently.** Reading stderr to EOF and *then*
reading stdout deadlocks — the child blocks writing past the ~64KB pipe
buffer into an unread stdout, while the parent waits for a stderr EOF that
will never come because the child is blocked. This is what made 10-item
runs succeed and 25-item runs hang forever with no error anywhere.

Reproduced at 1MB and verified fixed at 1/5/10/20MB. If you touch the
subprocess handling in `_run_job` or `_stream_generation`, keep the
concurrent stdout drain.

### Environment variables

| Variable | Default | What it does |
|---|---|---|
| `EBAY_APP_ID`, `EBAY_CERT_ID` | — | eBay keyset. Required. |
| `LISTJET_API_KEY` | — | Required. Without it `/generate` returns 503 for everything. |
| `LISTJET_ALLOW_NO_AUTH` | unset | Set to `1` to run without auth. **Dev only.** |
| `LISTJET_CORS` | unset | Comma-separated origins. CORS middleware only mounts when set. |
| `SUPABASE_URL` | unset | Bare project URL. Enables the worker + dedupe. |
| `SUPABASE_SERVICE_ROLE_KEY` | unset | Enables the worker + dedupe. |
| `LISTJET_MAX_CONCURRENT` | `4` | Concurrent pipeline subprocesses. Beyond this, 503 rather than invisible queueing. |
| `LISTJET_MAX_ITEMS` | — | Hard cap per run. |
| `LISTJET_TIMEOUT` / `_STREAM_TIMEOUT` / `_FINALIZE_TIMEOUT` | — | Subprocess timeouts for each path. |
| `LISTJET_JOB_TIMEOUT` | `1800` | How long a claimed job may run before it's killed. |
| `LISTJET_JOB_POLL_SECONDS` | `5` | Worker poll interval. |
| `LISTJET_JOB_STALE_SECONDS` | job timeout + 300 | When the reaper fails a job whose worker died. |
| `SENTRY_DSN` | unset | Error alerting. Inert when unset. |
| `SENTRY_ENVIRONMENT` | `production` | Tag on Sentry events. |

On Render's free tier keep `WEB_CONCURRENCY=1`. More than one worker
process means more than one job loop competing for the same queue —
`FOR UPDATE SKIP LOCKED` keeps that correct, but it also multiplies
memory on a tier that has very little.

### Multi-tenancy

`POST /generate` and every job carry an `account_id`. **In the ListJet web
deployment that is the STORE id, not the user id** — that's what scopes
the dedupe registry and the one-generation-at-a-time guard per store
rather than per customer. The web app's first store for each customer is
deliberately minted with `id = user_id` so dedupe rows written before
multi-store existed stayed correctly keyed.

### Tests

```bash
pip install -r requirements-dev.txt
pytest
```

54 tests covering pricing (including the non-obvious contract that a
below-minimum price returns `viable=False` with `listing_price: 0.0`
rather than clamping — **callers must check `viable`**), bulk pricing, and
the locked-column enforcement that stops a revise CSV editing fields eBay
treats as fixed.
