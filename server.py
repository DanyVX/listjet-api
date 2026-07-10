"""
server.py — ListJet Web API
============================
Thin FastAPI wrapper around the ListJet pipeline so the web dashboard
can generate CSVs. Uses the tested `main.py --json` CLI contract via
subprocess — the pipeline code itself is untouched.

Run locally:
    pip install -r requirements-server.txt
    uvicorn server:app --host 0.0.0.0 --port 8000

Deploy (Render/Railway free tier):
    Start command:  uvicorn server:app --host 0.0.0.0 --port $PORT
    Env vars:       EBAY_APP_ID_1/EBAY_CERT_ID_1, _2, _3, ... (one pair per
                    approved keyset — see .env.example), or the single
                    EBAY_APP_ID/EBAY_CERT_ID pair for one keyset
                    LISTJET_API_KEY   (any random string; the web app
                                       must send it as X-API-Key)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from dotenv import load_dotenv

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
load_dotenv()
HERE = Path(__file__).parent
CORE = HERE / "core"
API_KEY = os.getenv("LISTJET_API_KEY", "")
# Auth is required by default. Set LISTJET_ALLOW_NO_AUTH=1 to explicitly
# run without an API key (local dev only) — an unset/empty LISTJET_API_KEY
# no longer silently disables auth.
ALLOW_NO_AUTH = os.getenv("LISTJET_ALLOW_NO_AUTH", "").strip().lower() in ("1", "true", "yes")
if not API_KEY and not ALLOW_NO_AUTH:
    print(
        "[server] WARNING: LISTJET_API_KEY is not set — /generate will reject "
        "all requests with 503 until it's configured. Set LISTJET_API_KEY, or "
        "set LISTJET_ALLOW_NO_AUTH=1 to explicitly run without auth (dev only).",
        file=sys.stderr,
    )
MAX_ITEMS_CAP = int(os.getenv("LISTJET_MAX_ITEMS", "100"))
TIMEOUT_S = int(os.getenv("LISTJET_TIMEOUT", "300"))

app = FastAPI(title="ListJet API", version="1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("LISTJET_CORS", "*").split(","),
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
)


class GenerateRequest(BaseModel):
    keyword: str = Field(min_length=1, max_length=120)
    seller: str = Field(min_length=1, max_length=80)
    min_price: float | None = Field(default=None, ge=0)
    max_price: float | None = Field(default=None, ge=0)
    condition: str = Field(default="ANY", pattern="^(ANY|NEW|USED)$")
    quantity: int = Field(default=1, ge=1, le=999)
    max_items: int = Field(default=25, ge=1, le=1000)
    location: str = Field(min_length=4, max_length=60)   # "City,ST"
    postal: str = Field(pattern=r"^\d{5}$")
    dispatch: int = Field(default=3, ge=0, le=30)
    # Optional pricing overrides (else config defaults apply)
    pricing: dict | None = None
    # Optional store/site override: "US" or "eBayMotors"
    site_id: str | None = Field(default=None, pattern="^(US|eBayMotors)$")


def _has_ebay_creds() -> bool:
    if os.getenv("EBAY_APP_ID_1") and os.getenv("EBAY_CERT_ID_1"):
        return True
    return bool(os.getenv("EBAY_APP_ID")) and bool(os.getenv("EBAY_CERT_ID"))


@app.get("/health")
def health():
    return {"ok": True, "creds": _has_ebay_creds()}


@app.post("/generate")
def generate(req: GenerateRequest, x_api_key: str = Header(default="")):
    if not API_KEY and not ALLOW_NO_AUTH:
        raise HTTPException(503, "Server auth not configured (LISTJET_API_KEY missing)")
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(401, "Invalid API key")

    if not _has_ebay_creds():
        raise HTTPException(500, "Server missing eBay credentials")

    run_id = uuid.uuid4().hex[:12]
    workdir = Path(tempfile.gettempdir()) / f"listjet_{run_id}"
    workdir.mkdir(parents=True, exist_ok=True)

    # Per-request config: defaults + user's pricing/site overrides
    cfg: dict = {"supplier": {"seller_id": req.seller}}
    if req.pricing:
        allowed = {"source_buffer", "price_offset", "ad_rate",
                   "marketplace_fee", "other_deduction", "target_profit"}
        cfg["pricing"] = {k: float(v) for k, v in req.pricing.items()
                          if k in allowed}
    if req.site_id:
        cfg["store"] = {"site_id": req.site_id}
    cfg_path = workdir / "config.json"
    cfg_path.write_text(json.dumps(cfg))

    cmd = [
        sys.executable, str(CORE / "main.py"),
        "--config", str(cfg_path),
        "--keyword", req.keyword,
        "--seller", req.seller,
        "--condition", req.condition,
        "--quantity", str(req.quantity),
        "--max-items", str(min(req.max_items, MAX_ITEMS_CAP)),
        "--location", req.location,
        "--postal", req.postal,
        "--dispatch", str(req.dispatch),
        "--output-dir", str(workdir),
        "--json",
    ]
    if req.min_price is not None:
        cmd += ["--min-price", str(req.min_price)]
    if req.max_price is not None:
        cmd += ["--max-price", str(req.max_price)]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=TIMEOUT_S, cwd=str(CORE),
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Generation timed out — try fewer items")

    # main.py prints one JSON object to stdout in --json mode
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        detail = (proc.stderr or proc.stdout or "")[-800:]
        raise HTTPException(500, f"Pipeline error: {detail}")

    if result.get("status") == "quota_exhausted":
        raise HTTPException(429, "; ".join(result.get("errors", ["eBay daily call limit reached"])))
    if result.get("status") == "error":
        raise HTTPException(422, "; ".join(result.get("errors", ["unknown"])))
    if result.get("status") == "empty":
        return {"status": "empty", "message": result.get("message", "No new items.")}

    # Attach CSV file contents so the browser can download them
    def read(p: str | None) -> str | None:
        try:
            return Path(p).read_text(encoding="utf-8-sig") if p else None
        except Exception:
            return None

    return {
        "status": "success",
        "rows": result.get("rows", 0),
        "total_value": result.get("total_value", 0),
        "keyword": result.get("keyword"),
        "supplier": result.get("supplier"),
        "ebay_csv": {
            "filename": Path(result["ebay_csv"]).name if result.get("ebay_csv") else None,
            "content": read(result.get("ebay_csv")),
        },
        "tracking_csv": {
            "filename": Path(result["tracking_csv"]).name if result.get("tracking_csv") else None,
            "content": read(result.get("tracking_csv")),
        },
    }
