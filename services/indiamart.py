"""
IndiaMART Lead Manager source for AI Surfer.

This module uses IndiaMART's Lead Manager Pull API to fetch *your own seller
account enquiries*. It does not scrape IndiaMART supplier/search pages.

Setup:
    1. Open IndiaMART Seller panel.
    2. Go to Lead Manager / Settings / CRM API or Push & Pull API.
    3. Copy your CRM key / glusr_crm_key / mapi key.
    4. Either paste the key in the AI Surfer UI or put it in .env:

       INDIAMART_CRM_KEY=your_key_here

Known API behaviour:
    - A single Pull API call supports a maximum 7-day window.
    - IndiaMART may rate-limit repeated calls for the same key. If that happens,
      wait a few minutes before pulling again.
"""

from __future__ import annotations

import os
from calendar import month_abbr
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import requests
from dotenv import load_dotenv

load_dotenv()

CRM_PULL_URL = "https://mapi.indiamart.com/wservce/crm/crmListing/v2/"
MAX_WINDOW_DAYS = 7
TIMEOUT_SECONDS = 40


def _resolve_key(crm_key: Optional[str] = None) -> str:
    """Return the UI-provided key, falling back to INDIAMART_CRM_KEY."""
    key = (crm_key or os.getenv("INDIAMART_CRM_KEY", "")).strip()
    if not key or "PASTE" in key.upper() or key.lower() in {"none", "null", "your_key_here"}:
        raise ValueError(
            "IndiaMART CRM key is missing. Paste your Lead Manager CRM key in the UI, "
            "or set INDIAMART_CRM_KEY in your .env file."
        )
    return key


def has_env_key() -> bool:
    """Used by the backend/UI to tell whether .env already has a CRM key."""
    key = os.getenv("INDIAMART_CRM_KEY", "").strip()
    return bool(key and "PASTE" not in key.upper() and key.lower() not in {"none", "null", "your_key_here"})


def _format_indiamart_time(dt: datetime) -> str:
    """Format datetime as DD-MON-YYYYHH:MM:SS using English month abbreviations."""
    return f"{dt.day:02d}-{month_abbr[dt.month]}-{dt.year}{dt:%H:%M:%S}"


def build_date_window(days: int = 7, end_dt: Optional[datetime] = None) -> tuple[datetime, datetime]:
    """Build a safe IndiaMART date window capped to MAX_WINDOW_DAYS."""
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = MAX_WINDOW_DAYS
    days = max(1, min(days, MAX_WINDOW_DAYS))
    end_dt = end_dt or datetime.now()
    start_dt = end_dt - timedelta(days=days)
    return start_dt, end_dt


def _safe_json_response(resp: requests.Response) -> Dict[str, Any]:
    try:
        return resp.json()
    except ValueError as exc:
        raise RuntimeError(
            f"IndiaMART API returned a non-JSON response (HTTP {resp.status_code}): "
            f"{resp.text[:300]}"
        ) from exc


def _records_from_response(data: Dict[str, Any], http_status: int) -> List[Dict[str, Any]]:
    """Convert IndiaMART response into a clean list of enquiry dicts."""
    code = str(data.get("CODE") or data.get("code") or http_status)
    message = str(data.get("MESSAGE") or data.get("message") or "").strip()

    if code == "200":
        records = data.get("RESPONSE") or data.get("response") or []
        if isinstance(records, dict):
            records = [records]
        if not isinstance(records, list):
            return []
        return [item for item in records if isinstance(item, dict)]

    # Some accounts/windows return no-data style messages. Treat those as empty,
    # not as a crashing error, so the UI can show "No enquiries found".
    no_data_text = f"{code} {message}".lower()
    if any(word in no_data_text for word in ["no data", "no record", "no lead", "not found", "empty"]):
        return []

    if code == "429" or "limit" in no_data_text:
        raise RuntimeError(
            "IndiaMART API rate limit reached. Wait a few minutes before pulling "
            "the same CRM key again."
        )

    if code in {"401", "403"} or "key" in no_data_text or "auth" in no_data_text:
        raise RuntimeError(
            f"IndiaMART API rejected the CRM key or account permission. Message: {message or data}"
        )

    raise RuntimeError(f"IndiaMART API error (CODE {code}): {message or data}")


def fetch_indiamart_leads(crm_key: Optional[str], start_dt: datetime, end_dt: datetime) -> List[Dict[str, Any]]:
    """Pull buyer enquiries from IndiaMART between start_dt and end_dt.

    Returns a list of raw IndiaMART enquiry dictionaries. The Flask app will
    normalize, score, dedupe and save these records.
    """
    key = _resolve_key(crm_key)

    if end_dt < start_dt:
        start_dt, end_dt = end_dt, start_dt

    if (end_dt - start_dt) > timedelta(days=MAX_WINDOW_DAYS, minutes=5):
        raise ValueError("IndiaMART Pull API supports a maximum 7-day window per request.")

    params = {
        "glusr_crm_key": key,
        "start_time": _format_indiamart_time(start_dt),
        "end_time": _format_indiamart_time(end_dt),
    }

    headers = {
        "Accept": "application/json",
        "User-Agent": "AI-Surfer-IndiaMART-Lead-Manager/1.0",
    }

    try:
        resp = requests.get(CRM_PULL_URL, params=params, headers=headers, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not reach the IndiaMART API: {exc}") from exc

    data = _safe_json_response(resp)
    return _records_from_response(data, resp.status_code)


def test_indiamart_key(crm_key: Optional[str]) -> Dict[str, Any]:
    """Small helper endpoint: pulls the last 24 hours to verify the key works."""
    start_dt, end_dt = build_date_window(days=1)
    records = fetch_indiamart_leads(crm_key, start_dt, end_dt)
    return {
        "ok": True,
        "records_found_last_24h": len(records),
        "start_time": _format_indiamart_time(start_dt),
        "end_time": _format_indiamart_time(end_dt),
    }
