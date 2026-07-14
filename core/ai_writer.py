"""
ai_writer.py — AI-written listing copy (title + description text)
==================================================================
One small LLM call per item produces an original, natural-sounding
80-character SEO title, an overview paragraph, and five key-point
bullets — grounded ONLY in the facts we pass in (source title, item
specifics, brand, condition) so nothing is invented.

Providers (tried in order until one succeeds)
---------------------------------------------
  groq       — free tier, fast. GROQ_API_KEY
  gemini     — free tier.       GEMINI_API_KEY
  anthropic  — paid.            ANTHROPIC_API_KEY

Set whichever keys you have; the chain skips providers with no key.
Multiple keys per provider are supported as a comma-separated list
(e.g. two keys from two separate legitimate projects) and are rotated
round-robin; a key that rate-limits (429) is benched for the rest of
the run and the next key/provider takes over.

NOTE: keys must be yours to use — registering multiple accounts on a
provider purely to multiply free-tier limits violates Groq's and
Google's terms and tends to get all the keys banned at once. One key
per provider with provider-level fallback is the reliable setup.

Design rules
------------
- OPTIONAL: enabled only when at least one key is set (and not
  explicitly disabled via LISTJET_AI=off).
- NEVER load-bearing: any failure (timeout, quota, bad JSON) falls
  through the chain and finally returns None; the caller then uses the
  heuristic title generator and templated description. A run cannot
  fail because of this module.

Env vars
--------
  GROQ_API_KEY          — one or more keys, comma-separated
  GEMINI_API_KEY        — one or more keys, comma-separated
  ANTHROPIC_API_KEY     — one or more keys, comma-separated
  LISTJET_AI_PROVIDERS  — provider order override (default "groq,gemini,anthropic")
  LISTJET_AI_MODEL_GROQ / _GEMINI / _ANTHROPIC — per-provider model override
  LISTJET_AI            — set to "off"/"0" to force-disable
"""

from __future__ import annotations

import json
import os
import re
import sys

import requests

_TIMEOUT_S = 25

_DEFAULT_MODELS = {
    "groq":      "llama-3.3-70b-versatile",
    "gemini":    "gemini-2.0-flash",
    "anthropic": "claude-haiku-4-5",
}

# Same character set eBay forbids in titles as build._TITLE_FORBIDDEN —
# kept local so this module stays importable standalone.
_FORBIDDEN = re.compile(r'[<>*$%#;!?^_~`|\\{}\[\]"]')

# Keys that returned 429/401 this run — skipped until the process ends.
# The pipeline runs as a fresh subprocess per generation, so a benched
# key is retried automatically on the next run.
_benched: set[str] = set()
# Round-robin cursor per provider.
_cursor: dict[str, int] = {}


def _keys(env_name: str) -> list[str]:
    return [k.strip() for k in os.getenv(env_name, "").split(",") if k.strip()]


_PROVIDER_KEYS = {
    "groq":      lambda: _keys("GROQ_API_KEY"),
    "gemini":    lambda: _keys("GEMINI_API_KEY"),
    "anthropic": lambda: _keys("ANTHROPIC_API_KEY"),
}


def _provider_order() -> list[str]:
    raw = os.getenv("LISTJET_AI_PROVIDERS", "groq,gemini,anthropic")
    return [p.strip().lower() for p in raw.split(",")
            if p.strip().lower() in _PROVIDER_KEYS]


def enabled() -> bool:
    """AI copy is on iff at least one provider key exists and it isn't
    explicitly disabled."""
    if os.getenv("LISTJET_AI", "").strip().lower() in ("off", "0", "false", "no"):
        return False
    return any(_PROVIDER_KEYS[p]() for p in _provider_order())


def _log(msg: str) -> None:
    print(f"  [AI] {msg}", file=sys.stderr)


def _model(provider: str) -> str:
    return os.getenv(f"LISTJET_AI_MODEL_{provider.upper()}",
                     _DEFAULT_MODELS[provider])


_SYSTEM = """You write eBay listing copy for a listing tool. You are given the
supplier's raw listing title and the item's real specifics. Respond with ONLY a
JSON object — no markdown fences, no commentary — with exactly these keys:

  "title":    string, MAX 80 characters — and AIM FOR 60-80. Every unused
              character is lost search traffic, so pack the title with real,
              searchable facts (never filler). A natural, original eBay search
              title that tells the buyer exactly what the item is. Front-load
              brand, model and product type, then the attributes buyers filter
              by (size, color, material, capacity, count, finish). For vehicle
              parts, ALWAYS keep the fitment years from the input (e.g.
              "2016-2021") and the position (Front/Rear, Driver/Passenger) —
              parts buyers search by year first. Plain title case. No promo
              words (WOW, RARE, L@@K, free shipping), no ALL CAPS words unless
              they are model codes, no quotes or special characters like
              <>*$%#;!?[]{}.
  "overview": string, 50-90 words. A factual, readable paragraph describing
              the item for the listing page. Confident retail tone, plain
              language, no hype.
  "bullets":  array of exactly 5 objects, each {"heading": string (2-4 words),
              "text": string (8-20 words)} — the item's key selling points.

HARD RULE: use ONLY facts present in the input. Never invent specifications,
measurements, materials, compatibility, certifications or included accessories
that are not stated. If little is known, write less specific copy rather than
guessing."""


def _system_prompt() -> str:
    """Base prompt, plus optional operator style rules from the
    LISTJET_AI_STYLE env var (e.g. 'Always mention the color first.')
    so copy can be tuned without a code change."""
    extra = os.getenv("LISTJET_AI_STYLE", "").strip()
    return _SYSTEM + (f"\n\nAdditional style rules from the operator:\n{extra}" if extra else "")


# ════════════════════════════════════════════════════════════════════
#  PER-PROVIDER CALLS  — each returns raw model text, or raises
# ════════════════════════════════════════════════════════════════════

class _RateLimited(Exception):
    """Key exhausted (429) or rejected (401/403) — bench it, try the next."""


def _call_groq(key: str, user_msg: str) -> str:
    resp = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"},
        json={
            "model": _model("groq"),
            "max_tokens": 500,
            "temperature": 0.4,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _system_prompt()},
                {"role": "user", "content": user_msg},
            ],
        },
        timeout=_TIMEOUT_S,
    )
    if resp.status_code in (401, 403, 429):
        raise _RateLimited(str(resp.status_code))
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


def _call_gemini(key: str, user_msg: str) -> str:
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{_model('gemini')}:generateContent",
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
        json={
            "system_instruction": {"parts": [{"text": _system_prompt()}]},
            "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
            "generationConfig": {
                "maxOutputTokens": 500,
                "temperature": 0.4,
                "responseMimeType": "application/json",
            },
        },
        timeout=_TIMEOUT_S,
    )
    if resp.status_code in (401, 403, 429):
        raise _RateLimited(str(resp.status_code))
    # Google reports an invalid key as 400, not 401 — bench it too so a
    # dead key doesn't cost a failed round-trip on every single item.
    if resp.status_code == 400 and "api key" in resp.text.lower():
        raise _RateLimited("400 invalid key")
    resp.raise_for_status()
    parts = resp.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts)


def _call_anthropic(key: str, user_msg: str) -> str:
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": key,
                 "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={
            "model": _model("anthropic"),
            "max_tokens": 500,
            "system": _system_prompt(),
            "messages": [{"role": "user", "content": user_msg}],
        },
        timeout=_TIMEOUT_S,
    )
    if resp.status_code in (401, 403, 429):
        raise _RateLimited(str(resp.status_code))
    resp.raise_for_status()
    return "".join(b.get("text", "") for b in resp.json().get("content", []))


_CALLERS = {"groq": _call_groq, "gemini": _call_gemini, "anthropic": _call_anthropic}


def _try_chain(user_msg: str) -> str | None:
    """Walk providers/keys in order; return the first successful raw text."""
    for provider in _provider_order():
        keys = [k for k in _PROVIDER_KEYS[provider]() if k not in _benched]
        if not keys:
            continue
        # Round-robin across this provider's live keys so multiple keys
        # share the per-run load instead of hammering the first one.
        start = _cursor.get(provider, 0) % len(keys)
        for i in range(len(keys)):
            key = keys[(start + i) % len(keys)]
            _cursor[provider] = start + i + 1
            try:
                return _CALLERS[provider](key, user_msg)
            except _RateLimited as exc:
                _benched.add(key)
                _log(f"{provider} key benched ({exc}) — trying next key/provider.")
            except Exception as exc:  # noqa: BLE001 — keep walking the chain
                _log(f"{provider} call failed ({type(exc).__name__}) — trying next.")
                break  # transient provider issue: move on rather than burn every key
    return None


# ════════════════════════════════════════════════════════════════════
#  PUBLIC API
# ════════════════════════════════════════════════════════════════════

def generate_listing_copy(raw_title: str, keyword: str, brand: str,
                          specifics: dict, condition: str) -> dict | None:
    """
    Return {"title": str, "overview": str, "bullets": [(heading, text), ...]}
    or None if AI copy is disabled or every provider fails.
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

    text = _try_chain(json.dumps(facts))
    if not text:
        _log("all providers unavailable — using template copy.")
        return None

    try:
        # Tolerate a model that wraps the JSON in a fence despite instructions.
        m = re.search(r"\{.*\}", text, re.DOTALL)
        data = json.loads(m.group(0) if m else text)
    except Exception:  # noqa: BLE001 — must never break the pipeline
        _log("unparseable AI response — using template copy.")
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
