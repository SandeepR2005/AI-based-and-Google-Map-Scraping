"""
Free Map lead source using OpenStreetMap (Nominatim geocoding + Overpass API).

No API key, no billing. Lower coverage than Google Maps, but completely free.

Flow:
    location  --Nominatim-->  bounding box
    industry  --tag map-->    OSM tag filters
    bbox + filters  --Overpass-->  businesses (name, phone, website, email, address)
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple

# Trust the OS certificate store (Windows/corporate networks). Safe no-op otherwise.
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import requests

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# Public Overpass mirrors, in order of preference. overpass-api.de is the most
# reliable with full-planet data; the others are fallbacks if it is busy/down.
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.osm.ch/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
# Search radius (metres) around the geocoded city centre. A bounded `around`
# query is far lighter on the public Overpass servers than a full-city bbox.
SEARCH_RADIUS_M = 12000
# Nominatim/Overpass usage policy asks for a descriptive User-Agent.
USER_AGENT = "AI-Surfer-B2B-Lead-Extractor/1.0 (OpenStreetMap lead generation)"

# Map free-text industry keywords -> OSM tag filters. First-match wins; multiple
# keywords can contribute filters. Keep entries lowercase.
INDUSTRY_TAGS: Dict[str, List[str]] = {
    "restaurant": ['["amenity"="restaurant"]', '["amenity"="fast_food"]'],
    "food": ['["amenity"="restaurant"]', '["amenity"="fast_food"]'],
    "cafe": ['["amenity"="cafe"]'],
    "coffee": ['["amenity"="cafe"]'],
    "bakery": ['["shop"="bakery"]'],
    "bar": ['["amenity"="bar"]', '["amenity"="pub"]'],
    "hotel": ['["tourism"="hotel"]', '["tourism"="guest_house"]'],
    "dental": ['["amenity"="dentist"]', '["healthcare"="dentist"]'],
    "dentist": ['["amenity"="dentist"]', '["healthcare"="dentist"]'],
    "clinic": ['["amenity"="clinic"]', '["healthcare"="clinic"]'],
    "hospital": ['["amenity"="hospital"]'],
    "doctor": ['["amenity"="doctors"]', '["healthcare"="doctor"]'],
    "health": ['["amenity"="clinic"]', '["healthcare"]'],
    "pharmacy": ['["amenity"="pharmacy"]'],
    "gym": ['["leisure"="fitness_centre"]', '["amenity"="gym"]'],
    "fitness": ['["leisure"="fitness_centre"]'],
    "yoga": ['["leisure"="fitness_centre"]', '["sport"="yoga"]'],
    "school": ['["amenity"="school"]'],
    "coaching": ['["amenity"="college"]', '["amenity"="school"]', '["office"="educational_institution"]'],
    "training": ['["amenity"="college"]', '["office"="educational_institution"]'],
    "institute": ['["amenity"="college"]', '["office"="educational_institution"]'],
    "academy": ['["amenity"="college"]', '["amenity"="school"]'],
    "college": ['["amenity"="college"]'],
    "university": ['["amenity"="university"]'],
    "education": ['["amenity"="school"]', '["amenity"="college"]', '["office"="educational_institution"]'],
    "salon": ['["shop"="hairdresser"]', '["shop"="beauty"]'],
    "beauty": ['["shop"="beauty"]'],
    "spa": ['["leisure"="spa"]', '["shop"="beauty"]'],
    "hair": ['["shop"="hairdresser"]'],
    "real estate": ['["office"="estate_agent"]'],
    "property": ['["office"="estate_agent"]'],
    "lawyer": ['["office"="lawyer"]'],
    "legal": ['["office"="lawyer"]'],
    "accountant": ['["office"="accountant"]'],
    "insurance": ['["office"="insurance"]'],
    "bank": ['["amenity"="bank"]'],
    "car": ['["shop"="car"]', '["shop"="car_repair"]'],
    "garage": ['["shop"="car_repair"]'],
    "clothing": ['["shop"="clothes"]'],
    "boutique": ['["shop"="clothes"]'],
    "electronics": ['["shop"="electronics"]'],
    "mobile": ['["shop"="mobile_phone"]'],
    "furniture": ['["shop"="furniture"]'],
    "supermarket": ['["shop"="supermarket"]'],
    "grocery": ['["shop"="convenience"]', '["shop"="supermarket"]'],
    "hardware": ['["shop"="hardware"]', '["shop"="doityourself"]'],
    "jewel": ['["shop"="jewelry"]'],
    "optician": ['["shop"="optician"]'],
    "travel": ['["shop"="travel_agency"]'],
    "agency": ['["office"]'],
    "office": ['["office"]'],
    "shop": ['["shop"]'],
    "store": ['["shop"]'],
}


def _geocode(location: str) -> Tuple[float, float, Optional[str]]:
    """Return (lat, lon, display_name) for the centre of a location name."""
    try:
        resp = requests.get(
            NOMINATIM_URL,
            params={"q": location, "format": "json", "limit": 1},
            headers={"User-Agent": USER_AGENT},
            timeout=20,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not reach OpenStreetMap geocoder: {exc}") from exc

    if resp.status_code != 200:
        raise RuntimeError(f"OpenStreetMap geocoder error: HTTP {resp.status_code}")

    results = resp.json()
    if not results:
        raise RuntimeError(f"Could not find location '{location}' on OpenStreetMap.")

    lat = float(results[0]["lat"])
    lon = float(results[0]["lon"])
    return lat, lon, results[0].get("display_name")


def _tag_filters(industry: str) -> List[str]:
    key = industry.lower()
    filters: List[str] = []
    for word, tags in INDUSTRY_TAGS.items():
        if word in key:
            filters.extend(tags)
    return list(dict.fromkeys(filters))  # de-dupe, preserve order


def _build_query(industry: str, lat: float, lon: float, limit: int) -> str:
    area = f"around:{SEARCH_RADIUS_M},{lat},{lon}"
    filters = _tag_filters(industry)

    parts: List[str] = []
    if filters:
        for flt in filters:
            parts.append(f"node{flt}({area});")
            parts.append(f"way{flt}({area});")
    else:
        # Fallback: search business-like elements whose name matches the industry.
        words = re.sub(r"[^a-zA-Z0-9 ]", " ", industry).split()
        keyword = words[0] if words else industry
        parts.append(f'node["name"~"{keyword}",i]({area});')
        parts.append(f'way["name"~"{keyword}",i]({area});')

    body = "".join(parts)
    # Over-fetch (3x) so we can drop unnamed/duplicate elements and still hit limit.
    return f"[out:json][timeout:25];({body});out center tags {max(limit * 3, 30)};"


def _compose_address(tags: Dict[str, str]) -> Optional[str]:
    parts = [
        tags.get("addr:housenumber"),
        tags.get("addr:street"),
        tags.get("addr:suburb"),
        tags.get("addr:city"),
        tags.get("addr:state"),
        tags.get("addr:postcode"),
    ]
    joined = ", ".join(p for p in parts if p)
    return joined or None


def _category(tags: Dict[str, str]) -> Optional[str]:
    for key in ("amenity", "shop", "office", "leisure", "craft", "healthcare", "tourism"):
        value = tags.get(key)
        if value:
            return str(value).replace("_", " ").title()
    return None


def _element_to_lead(element: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tags = element.get("tags") or {}
    name = tags.get("name")
    if not name:
        return None

    phone = tags.get("phone") or tags.get("contact:phone") or tags.get("contact:mobile")
    website = tags.get("website") or tags.get("contact:website") or tags.get("url")
    email = tags.get("email") or tags.get("contact:email")

    el_type = element.get("type")
    el_id = element.get("id")
    osm_url = (
        f"https://www.openstreetmap.org/{el_type}/{el_id}" if el_type and el_id else None
    )

    # Nodes carry lat/lon directly; ways/relations carry it under `center`
    # (the Overpass query uses `out center`).
    center = element.get("center") or {}
    latitude = element.get("lat", center.get("lat"))
    longitude = element.get("lon", center.get("lon"))

    return {
        "source": "OpenStreetMap",
        "company_name": name,
        "address": _compose_address(tags),
        "phone": phone,
        "website": website,
        "email": email,
        "category": _category(tags),
        "map_url": osm_url,
        "latitude": latitude,
        "longitude": longitude,
    }


# HTTP statuses that mean "server is temporarily overloaded" — worth retrying.
_BUSY_STATUSES = {429, 502, 503, 504}


def _run_overpass(query: str) -> Dict[str, Any]:
    """POST the query to Overpass, retrying transient 'busy' errors and failing
    over across mirrors. Raises a user-friendly RuntimeError if all are down."""
    errors: List[str] = []
    for url in OVERPASS_URLS:
        for attempt in range(2):  # one try + one retry per mirror
            try:
                resp = requests.post(
                    url,
                    data={"data": query},
                    headers={"User-Agent": USER_AGENT},
                    timeout=45,
                )
            except requests.RequestException as exc:
                errors.append(f"{url.split('/')[2]}: {type(exc).__name__}")
                break  # connection failed — move to next mirror

            if resp.status_code == 200:
                return resp.json()

            errors.append(f"{url.split('/')[2]}: HTTP {resp.status_code}")
            if resp.status_code in _BUSY_STATUSES and attempt == 0:
                time.sleep(3)
                continue  # retry the same mirror once
            break  # hard error (e.g. 403/400) — don't retry this mirror

    raise RuntimeError(
        "All public OpenStreetMap (Overpass) servers are busy right now. "
        "Please try again in a minute, or use the Google Maps tab. "
        f"[{'; '.join(errors[:4])}]"
    )


def fetch_osm_leads(industry: str, location: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Fetch up to `limit` business leads from OpenStreetMap for industry + location."""
    if not industry or not location:
        raise ValueError("Industry and location are required.")

    lat, lon, _ = _geocode(location)
    # Be polite to the public Nominatim/Overpass instances.
    time.sleep(1)
    query = _build_query(industry, lat, lon, limit)
    data = _run_overpass(query)

    leads: List[Dict[str, Any]] = []
    seen = set()
    for element in data.get("elements", []):
        lead = _element_to_lead(element)
        if not lead:
            continue
        identity = (lead["company_name"] or "").strip().lower()
        if identity in seen:
            continue
        seen.add(identity)
        leads.append(lead)
        if len(leads) >= limit:
            break

    return leads
