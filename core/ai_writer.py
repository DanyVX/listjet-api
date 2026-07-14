"""
ai_writer.py — AI-written listing copy (title + description text)
==================================================================
One cheap LLM call per item produces an original, natural-sounding
80-character SEO title, an overview paragraph, and five key-point
bullets — grounded ONLY in the facts we pass in (source title, item
specifics, brand, condition) so nothing is invented.

Design rules
------------
- OPTIONAL: enabled only when ANTHROPIC_API_KEY is set (and not
  explicitly disabled via config ai.enabled=false or LISTJET_AI=off).
  Without a key the pipeline behaves exactly as before.
- NEVER load-bearing: any failure (timeout, quota, bad JSON) returns
  None and the caller falls back to the heuristic title generator and
  template description. A run cannot fail because of this module.
- One call per item, small token budget: ~700 tokens in / ~400 out —
  roughly $0.003 per listing on the default model.

Env vars
--------
  ANTHROPIC_API_KEY   — enables AI copy when present
  LISTJET_AI_MODEL    — model override (default claude-haiku-4-5)
  LISTJET_AI          — set to "off"/"0" to force-disable even with a key
"""

from __future__ import annotations

import json
import os
import re
import sys

import requests

_API_URL = "https://api.anthropic.com/v1/messages"
_DEFAULT_MODEL = "claude-haiku-4-5"
_TIMEOUT_S = 25

# Same character set eBay forbids in titles as build._TITLE_FORBIDDEN —
# kept local so this module stays importable standalone.
_FORBIDDEN = re.compile(r'[<>*$%#;!?^_~`|\\{}\[\]"]')


def enabled() -> bool:
    """AI copy is on iff a key exists and it isn't explicitly disabled."""
    if os.getenv("LISTJET_AI", "").strip().lower() in ("off", "0", "false", "no"):
        return False
    return bool(os.getenv("ANTHROPIC_API_KEY", "").strip())


def _log(msg: str) -> None:
    print(f"  [AI] {msg}", file=sys.stderr)


_SYSTEM = """You write eBay listing copy for a listing tool. You are given the
supplier's raw listing title and the item's real specifics. Respond with ONLY a
JSON object — no markdown fences, no commentary — with exactly these keys:

  "title":    string, MAX 80 characters. A natural, original eBay search title
              that tells the buyer exactly what the item is. Front-load brand,
              model and product type, then the attributes buyers filter by
              (size, color, material, capacity, count). Plain title case. No
              promo words (WOW, RARE, L@@K, free shipping), no ALL CAPS words
              unless they are model codes, no filler, no quotes or special
              characters like <>*$%#;!?[]{}.
  "overview": string, 50-90 words. A factual, readable paragraph describing
              the item for the listing page. Confident retail tone, plain
              language, no hype.
  "bullets":  array of exactly 5 objects, each {"heading": string (2-4 words),
              "text": string (8-20 words)} — the item's key selling points.

HARD RULE: use ONLY facts present in the input. Never invent specifications,
measurements, materials, compatibility, certifications or included accessories
that are not stated. If little is known, write less specific copy rather than
guessing."""


def generate_listing_copy(raw_title: str, keyword: str, brand: str,
                          specifics: dict, condition: str) -> dict | None:
    """
    Return {"title": str, "overview": str, "bullets": [(heading, text), ...]}
    or None if AI copy is disabled or the call fails for any reason.
    """
    if not enabled():
        return None

    facts = {
        "supplier_title": (raw_title or "")[:200],
        "search_keyword": (keyword or "")[:80],
        "brand": (brand or "")[:60],
        "condition": (condition or "")[:40],
        # Cap specifics so the prompt stays small on spec-heavy listings.
        "specifics": {str(k)[:40]: str(v)[:80]
                      for k, v in list((specifics or {}).items())[:14]},
    }

    try:
        resp = requests.post(
            _API_URL,
            headers={
                "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": os.getenv("LISTJET_AI_MODEL", _DEFAULT_MODEL),
                "max_tokens": 500,
                "system": _SYSTEM,
                "messages": [{"role": "user", "content": json.dumps(facts)}],
            },
            timeout=_TIMEOUT_S,
        )
        if resp.status_code != 200:
            _log(f"copy call failed ({resp.status_code}) — using template copy.")
            return None
        text = "".join(b.get("text", "") for b in resp.json().get("content", []))
        # Tolerate a model that wraps the JSON in a fence despite instructions.
        m = re.search(r"\{.*\}", text, re.DOTALL)
        data = json.loads(m.group(0) if m else text)
    except Exception as exc:  # noqa: BLE001 — must never break the pipeline
        _log(f"copy call failed ({type(exc).__name__}) — using template copy.")
        return None

    title = _FORBIDDEN.sub(" ", str(data.get("title", ""))).strip()
    title = re.sub(r"\s{2,}", " ", title)
    overview = str(data.get("overview", "")).strip()

    bullets = []
    for b in data.get("bullets", []) or []:
        h = str((b or {}).get("heading", "")).strip()
        t = str((b or {}).get("text", "")).strip()
        if h and t:
            bullets.append((h[:40], t[:160]))

    # A result is only usable if the title is real; overview/bullets are
    # optional extras the description template can partially use.
    if len(title) < 10:
        return None
    return {"title": title, "overview": overview, "bullets": bullets[:5]}
