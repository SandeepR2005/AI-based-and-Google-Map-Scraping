"""
Google Maps lead source using the Google Places API (v1 Text Search).

This returns public business listings (name, address, phone, website, rating,
review count, Maps URL, open/closed status) for a query like
"coaching centers in Chennai". The Places API does not expose email addresses,
so leads are enriched/scored downstream in app.py.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, List, Optional

# Trust the OS certificate store so requests works on Windows/corporate networks
# that would otherwise throw CERTIFICATE_VERIFY_FAILED. Safe no-op if unavailable.
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import requests
from dotenv import load_dotenv

load_dotenv()

GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()

TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"

# Places Text Search returns at most 20 results per page and up to 3 pages (60).
PAGE_SIZE = 20
MAX_PAGES = 3
# Google needs a short moment before a freshly issued nextPageToken is valid.
PAGE_TOKEN_DELAY_SECONDS = 2

# Only the fields we actually keep: company name, mobile number, and location
# (used solely to plot the lead on the map). Fewer fields also lowers API cost.
FIELD_MASK = (
    "places.displayName,"
    "places.nationalPhoneNumber,"
    "places.internationalPhoneNumber,"
    "places.location,"
    "nextPageToken"
)


def _extract_mobile(place: Dict[str, Any]) -> Optional[str]:
    """Return a bare 10-digit Indian mobile number (no +91), or None.

    Only direct mobile numbers are kept: landlines (with STD codes) and toll-free
    numbers (1800/1860) are rejected so the lead list is dialable mobiles only.
    """
    for raw in (place.get("internationalPhoneNumber"), place.get("nationalPhoneNumber")):
        if not raw:
            continue
        digits = re.sub(r"\D", "", raw)
        # Drop the +91 country code and any trunk-prefix 0.
        if digits.startswith("91") and len(digits) > 10:
            digits = digits[2:]
        digits = digits.lstrip("0")
        # Reject toll-free numbers (1800.., 1860..) — these are not mobile leads.
        if digits.startswith(("1800", "1860")):
            continue
        # A valid Indian mobile is exactly 10 digits starting with 6, 7, 8 or 9.
        if len(digits) == 10 and digits[0] in "6789":
            return digits
    return None


def _place_to_lead(place: Dict[str, Any]) -> Dict[str, Any]:
    """Convert one Places API result into a minimal lead dict.

    Only company name, contact person, and a normalised mobile number are kept.
    The Google Places API does not expose a contact person, so `person_name` is
    always None. Latitude/longitude are retained solely to plot the lead on the
    interactive map, not as user-facing lead fields.
    """
    display_name = place.get("displayName") or {}
    location = place.get("location") or {}
    return {
        "source": "Google Maps",
        "company_name": display_name.get("text"),
        "person_name": None,  # Places API has no contact-person field
        "phone": _extract_mobile(place),
        "latitude": location.get("latitude"),
        "longitude": location.get("longitude"),
    }


def _extract_api_error(response: requests.Response) -> str:
    try:
        payload = response.json()
        message = payload.get("error", {}).get("message")
        status = payload.get("error", {}).get("status")
        if message:
            return f"{status + ': ' if status else ''}{message}"
    except Exception:
        pass
    return response.text[:300] or f"HTTP {response.status_code}"


def fetch_google_map_leads(industry: str, location: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Fetch up to `limit` business leads from Google Maps for the given query.

    Only leads with a valid Indian mobile number are returned (no landlines or
    1800/1860 toll-free numbers), and the phone is normalised to a bare 10-digit
    number without the +91 country code.

    Note: Google's Text Search returns at most 60 results per query (20/page x 3
    pages), so the mobile-only filter means the actual count is usually well below
    a large `limit`.

    Raises ValueError if the API key is missing and RuntimeError on API errors,
    so the caller can surface a clear message to the user.
    """
    if not GOOGLE_MAPS_API_KEY or "PASTE" in GOOGLE_MAPS_API_KEY.upper():
        raise ValueError(
            "GOOGLE_MAPS_API_KEY is missing or a placeholder. Add it to your .env "
            "file: GOOGLE_MAPS_API_KEY=<your key from Google Cloud Places API>."
        )

    query = f"{industry} in {location}".strip()
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
        "X-Goog-FieldMask": FIELD_MASK,
    }

    leads: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    pages_fetched = 0

    while len(leads) < limit and pages_fetched < MAX_PAGES:
        payload: Dict[str, Any] = {"textQuery": query, "pageSize": PAGE_SIZE}
        if page_token:
            payload["pageToken"] = page_token

        try:
            response = requests.post(TEXT_SEARCH_URL, headers=headers, json=payload, timeout=25)
        except requests.RequestException as exc:
            raise RuntimeError(f"Could not reach Google Places API: {exc}") from exc

        if response.status_code != 200:
            raise RuntimeError(f"Google Places API error: {_extract_api_error(response)}")

        data = response.json()
        for place in data.get("places", []):
            lead = _place_to_lead(place)
            # Keep only leads with a valid mobile number (no landlines/toll-free).
            if not lead["phone"]:
                continue
            leads.append(lead)
            if len(leads) >= limit:
                break

        pages_fetched += 1
        page_token = data.get("nextPageToken")
        if not page_token or len(leads) >= limit:
            break

        time.sleep(PAGE_TOKEN_DELAY_SECONDS)

    return leads[:limit]
