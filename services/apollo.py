"""
Apollo.io people-search lead source.

Fetches B2B people/leads from Apollo's People Search API. To pull up to ~500
leads in minimal time, pages are fetched CONCURRENTLY (per_page=100, up to 5
pages = 500): page 1 is fetched first to learn the page count, then the rest run
in parallel threads.

Auth: `X-Api-Key` header. Important: People Search requires a PAID Apollo plan —
a free plan returns HTTP 403 `API_INACCESSIBLE`. Set APOLLO_API_KEY in `.env`
or pass it from the UI.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

# Trust the OS certificate store (Windows/corporate networks). Safe no-op otherwise.
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import requests
from dotenv import load_dotenv

load_dotenv()

ENV_KEY = "APOLLO_API_KEY"
SEARCH_URL = "https://api.apollo.io/api/v1/mixed_people/search"
PER_PAGE = 100        # Apollo's maximum page size
MAX_PAGES = 5         # 5 x 100 = 500 leads max per search
MAX_WORKERS = 5       # concurrent page fetches
REQUEST_TIMEOUT = 45


def _resolve_key(api_key: str) -> str:
    key = (api_key or os.getenv(ENV_KEY, "")).strip()
    if not key or "YOUR_" in key.upper():
        raise ValueError(
            f"Apollo API key is missing. Set {ENV_KEY} in your .env file, or paste it in the UI."
        )
    return key


def _build_body(titles: List[str], locations: List[str], keywords: str, page: int) -> Dict[str, Any]:
    body: Dict[str, Any] = {"page": page, "per_page": PER_PAGE}
    if titles:
        body["person_titles"] = titles
    if locations:
        body["person_locations"] = locations
    if keywords:
        body["q_keywords"] = keywords
    return body


def _fetch_page(key: str, body: Dict[str, Any]) -> Dict[str, Any]:
    headers = {
        "X-Api-Key": key,
        "Content-Type": "application/json",
        "Cache-Control": "no-cache",
    }
    try:
        resp = requests.post(SEARCH_URL, headers=headers, json=body, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not reach the Apollo API: {exc}") from exc

    if resp.status_code == 401:
        raise RuntimeError(f"Apollo rejected the API key (HTTP 401). Check your {ENV_KEY}.")
    if resp.status_code == 403:
        message = None
        try:
            message = resp.json().get("error")
        except Exception:
            message = resp.text[:200]
        raise RuntimeError(
            message
            or "Apollo People Search is not accessible on this plan (HTTP 403). Upgrade at app.apollo.io."
        )
    if resp.status_code == 429:
        raise RuntimeError("Apollo rate limit reached (HTTP 429). Wait a moment and retry.")
    if resp.status_code != 200:
        raise RuntimeError(f"Apollo API error (HTTP {resp.status_code}): {resp.text[:200]}")

    try:
        return resp.json()
    except ValueError:
        raise RuntimeError(f"Apollo returned a non-JSON response: {resp.text[:200]}")


def fetch_apollo_leads(
    titles: Optional[List[str]] = None,
    locations: Optional[List[str]] = None,
    keywords: str = "",
    limit: int = 500,
    api_key: str = "",
) -> List[Dict[str, Any]]:
    """Fetch up to `limit` people from Apollo, pulling pages concurrently."""
    key = _resolve_key(api_key)
    titles = [t.strip() for t in (titles or []) if t and t.strip()]
    locations = [l.strip() for l in (locations or []) if l and l.strip()]
    keywords = (keywords or "").strip()

    limit = max(1, min(limit, PER_PAGE * MAX_PAGES))
    pages_needed = (limit + PER_PAGE - 1) // PER_PAGE

    # Page 1 first — also tells us the real page count (and surfaces 403/401 early).
    first = _fetch_page(key, _build_body(titles, locations, keywords, 1))
    people: List[Dict[str, Any]] = list(first.get("people") or [])
    pagination = first.get("pagination") or {}
    total_pages = int(pagination.get("total_pages") or 1)
    last_page = min(pages_needed, total_pages)

    if last_page > 1:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = {
                executor.submit(_fetch_page, key, _build_body(titles, locations, keywords, page)): page
                for page in range(2, last_page + 1)
            }
            for future in as_completed(futures):
                try:
                    data = future.result()
                    people.extend(data.get("people") or [])
                except Exception:
                    # Skip a failed page (e.g. transient 429) and keep what we have.
                    continue

    return people[:limit]
