# ListJet — Full Setup Guide

Fifteen minutes from zero to your first generated CSV.

---

## 1. Install Python

You need Python **3.10 or newer**.

- **Windows**: https://python.org/downloads → run installer → tick
  "Add python.exe to PATH" before clicking Install.
- **macOS**: `brew install python` (or python.org installer)
- **Linux**: `sudo apt install python3 python3-pip`

Verify: `python --version`

## 2. Get the code and install dependencies

```bash
git clone <repo-url>
cd listjet
pip install -r requirements.txt
```

## 3. Get free eBay API keys

1. Go to **https://developer.ebay.com** and sign in (any eBay account works)
2. Top-right → **Your Account** → **Application Keys**
3. Under **Production**, click **Create a keyset** (takes ~1 minute)
4. Copy two values:
   - **App ID** (Client ID)
   - **Cert ID** (Client Secret)

> These let ListJet *read* public listings. They cannot buy, sell, or touch
> your account — the Browse API is read-only.

## 4. Set your credentials

```bash
cp .env.example .env
```

Open `.env` in any editor and paste your keys:

```
EBAY_APP_ID=YourAppId-Goes-Here-abc123
EBAY_CERT_ID=YourCertId-Goes-Here-xyz789
```

That's it — tokens are fetched and refreshed automatically from here on.

**Optional — AI-written titles & descriptions.** Add any of these keys
and every listing gets an original, natural-language title and
description written from the item's real specifics (instead of the
built-in heuristic/template copy). Providers are tried in order —
free tiers first — and any failure falls through to the next:

```
GROQ_API_KEY=gsk_...          # free tier — console.groq.com
GEMINI_API_KEY=AIza...        # free tier — aistudio.google.com
ANTHROPIC_API_KEY=sk-ant-...  # paid — ~$0.003/listing
# Optional:
# LISTJET_AI_PROVIDERS=groq,gemini,anthropic   (order override)
# LISTJET_AI_MODEL_GROQ / _GEMINI / _ANTHROPIC (model overrides)
# LISTJET_AI=off                               (disable without removing keys)
# LISTJET_AI_STYLE="..."                       (extra style rules appended to
#                                               the copywriting prompt, e.g.
#                                               "Always mention color first.")
```

Multiple keys per provider are accepted comma-separated and rotated;
a key that rate-limits is benched for the rest of the run. Note: the
keys must be yours — multiple accounts registered on one provider just
to multiply free limits violates Groq's and Google's terms and risks
all of them being banned. Also note Google may use free-tier Gemini
inputs for training. If every provider fails, that item silently falls
back to the built-in copy — a run never breaks because of the AI.

## 5. Configure your business

```bash
cp templates/config.example.json config.json
```

Open `config.json` and set at minimum:

```jsonc
"supplier": {
  "seller_id": "the_ebay_username_you_source_from"
}
```

Then tune your pricing. The formula is:

```
list = (source × source_buffer + price_offset)
       ÷ (1 − ad_rate − marketplace_fee − other_deduction − target_profit)
```

Example — "I want 15% profit after eBay's 13.25% fee, no ads":

```json
"pricing": {
  "source_buffer": 1.00,
  "price_offset": 0.30,
  "ad_rate": 0.00,
  "marketplace_fee": 0.1325,
  "other_deduction": 0.00,
  "target_profit": 0.15
}
```

A $10 source item lists at (10 + 0.30) / 0.7175 = **$14.36**.

### Categories (optional but recommended)

Map your niche's keywords to eBay leaf category IDs so listings land in the
right place:

```json
"categories": {
  "keyword_map": {
    "phone case": "20349",
    "screen protector": "20349",
    "charging cable": "182089"
  },
  "fallback_category": ""
}
```

Find category IDs: browse eBay to the category → the number is in the URL,
or use eBay's category lookup in Seller Hub.

If you sell **auto parts**, start from
`templates/config.autoparts-example.json` instead — it ships with a
parts-and-accessories category map and eBay Motors site settings.

## 6. First run

```bash
python core/main.py
```

Answer the prompts (keyword, price range, location…). Or skip prompts:

```bash
python core/main.py --keyword "wireless charger" \
    --max-items 25 --location "Miami,FL" --postal 33101
```

Output lands in:

```
output/uploads/ebay_upload_<keyword>_<timestamp>.csv    ← upload this
output/tracking/tracking_<keyword>_<timestamp>.csv      ← your records
```

## 7. Upload to eBay

1. Go to **ebay.com/sh/reports/uploads**
2. **Upload a file** → choose the CSV from `output/uploads/`
3. Wait for processing, download eBay's result file
4. Sync your tracking sheet:
   `python core/merge.py <ebay_result.csv> <your_tracking.csv>`

## Troubleshooting

| Symptom | Fix |
|---|---|
| `eBay credentials missing` warning | `.env` not found or keys empty — check step 4 |
| `supplier missing` error | Set `supplier.seller_id` in config.json or pass `--seller` |
| 0 results found | Check the supplier username is exact; try a broader keyword |
| Category errors in eBay upload result | Your `keyword_map` points at a parent category — use a *leaf* category ID |
| `ModuleNotFoundError: requests` | `pip install -r requirements.txt` |

Run the built-in checker on any generated CSV:

```bash
python core/diagnose.py output/uploads/your_file.csv
```
