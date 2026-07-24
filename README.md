# ListJet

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

Endpoints: `GET /health`, `POST /generate` (JSON body, `X-API-Key` header).
One-click deploy on Render: repo includes `render.yaml`.

`POST /generate` accepts an optional `account_id` field — pass your
end-customer's id here in a multi-tenant deployment so the dedupe registry
(and the one-generation-at-a-time guard) are scoped per customer instead of
globally. `LISTJET_MAX_CONCURRENT` (default `4`) caps how many pipeline
subprocesses run at once; requests beyond that fail fast with a 503
instead of queueing invisibly.
