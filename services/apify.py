"""
Apify lead sources (JustDial + IndiaMART) behind a single API token.

A single Apify token (APIFY_API_TOKEN) can run any actor on the Apify
marketplace, so this one module powers both the JustDial and IndiaMART supplier
scrapers. Each fetch runs the actor synchronously via the
`run-sync-get-dataset-items` endpoint and returns its dataset items.

Get the token at: Apify Console -> Settings -> API & Integrations. Put it in
`.env` as APIFY_API_TOKEN, or pass it from the UI.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List

# Trust the OS certificate store (Windows/corporate networks). Safe no-op otherwise.
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import requests
from dotenv import load_dotenv

load_dotenv()

ENV_TOKEN = "APIFY_API_TOKEN"
BASE_URL = "https://api.apify.com/v2/acts"

# Actor slugs use "~" instead of "/" in the API path.
# tugelbay is pay-per-event (runs on the free plan) and bundles an India
# residential proxy, so JustDial is not blocked.
JUSTDIAL_ACTOR = "tugelbay~justdial-leads-extractor"
INDIAMART_ACTOR = "thirdwatch~indiamart-supplier-scraper"

# run-sync waits for the whole run to finish; keep the HTTP timeout generous but
# bounded (Apify caps run-sync at ~300s anyway).
RUN_TIMEOUT_SECONDS = 240


def _resolve_token(token: str) -> str:
    tok = (token or os.getenv(ENV_TOKEN, "")).strip()
    if not tok or "YOUR_" in tok.upper():
        raise ValueError(
            f"Apify API token is missing. Set {ENV_TOKEN} in your .env file "
            "(Apify Console -> Settings -> API & Integrations), or paste it in the UI."
        )
    return tok


def run_actor(
    actor_id: str, run_input: Dict[str, Any], token: str = "", max_items: int = 0
) -> List[Dict[str, Any]]:
    """Run an Apify actor synchronously and return its dataset items as a list."""
    tok = _resolve_token(token)
    url = f"{BASE_URL}/{actor_id}/run-sync-get-dataset-items"
    params: Dict[str, Any] = {"token": tok}
    if max_items and max_items > 0:
        params["maxItems"] = max_items  # Apify-level cap on items returned

    try:
        resp = requests.post(url, params=params, json=run_input, timeout=RUN_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not reach the Apify API: {exc}") from exc

    if resp.status_code in (401, 403):
        raise RuntimeError(
            f"Apify rejected the token (HTTP {resp.status_code}). Check your {ENV_TOKEN}."
        )
    if resp.status_code == 402:
        raise RuntimeError(
            "Apify usage limit reached (HTTP 402). This actor may require a paid plan or "
            "rental — check your Apify plan/billing, or try a smaller run."
        )
    if resp.status_code == 404:
        raise RuntimeError(f"Apify actor not found: {actor_id.replace('~', '/')}.")
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Apify actor run failed (HTTP {resp.status_code}): {resp.text[:300]}")

    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"Apify returned a non-JSON response: {resp.text[:200]}")

    if isinstance(data, dict):
        # An error object rather than a dataset array.
        error = data.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else error
            raise RuntimeError(f"Apify: {message}")
        return []
    return [item for item in data if isinstance(item, dict)]


def fetch_justdial_leads(
    search: str,
    location: str = "",
    max_items: int = 20,
    token: str = "",
    include_details: bool = False,
) -> List[Dict[str, Any]]:
    """Fetch JustDial business leads (name, phone, address, rating) via Apify.

    The tugelbay actor takes `category` + `city`. `include_details` opens each
    business's detail page to also pull website/email — accurate but MUCH slower
    (one extra proxied page-load per lead), so it defaults to False for speed.
    Name, phone, address and rating are returned either way.
    """
    run_input: Dict[str, Any] = {
        "category": search,
        "city": location or "India",
        "maxItems": max_items,
        "includeDetails": include_details,
    }
    return run_actor(JUSTDIAL_ACTOR, run_input, token, max_items=max_items)


def fetch_indiamart_supplier_leads(
    search: str, location: str = "", max_items: int = 20, token: str = ""
) -> List[Dict[str, Any]]:
    """Fetch IndiaMART supplier leads (company, products, city) via Apify.

    Note: IndiaMART masks supplier phone numbers behind virtual (8047xxxxxx)
    numbers, so the `phone` is often a routing number, not a direct mobile.
    """
    # thirdwatch caps maxResultsPerQuery at 200.
    per_query = min(max_items, 200) if max_items else 200
    run_input: Dict[str, Any] = {"queries": [search], "maxResultsPerQuery": per_query}
    if location:
        run_input["location"] = location
    items = run_actor(INDIAMART_ACTOR, run_input, token, max_items=per_query)
    return items
