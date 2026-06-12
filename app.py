"""
AI Surfer — AI scraping + safe B2B lead generation tool.

Run:
    python app.py
Then open http://127.0.0.1:5000 in your browser.

Important: this app is designed for public business/company pages. It blocks
social/profile scraping and adds rate limiting + contact-page discovery for a
safer lead-generation workflow.
"""

from __future__ import annotations
from services.google_places import fetch_google_map_leads
from services.osm_overpass import fetch_osm_leads
from services.indiamart import build_date_window, fetch_indiamart_leads, has_env_key, test_indiamart_key
from services.apify import fetch_justdial_leads, fetch_indiamart_supplier_leads
from services.apollo import fetch_apollo_leads
import csv
import io
import json
import os
import re
import sqlite3
import time
import traceback
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib import robotparser
from urllib.error import URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

# Trust the OS certificate store when truststore is installed. This helps on
# Windows/corporate networks where Python may otherwise throw
# CERTIFICATE_VERIFY_FAILED.
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, send_file
from scrapegraphai.graphs import SmartScraperGraph

load_dotenv()

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "ai_surfer_leads.db")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

BLOCKED_DOMAINS = [
    "linkedin.com",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "tiktok.com",
    "snapchat.com",
    "reddit.com",
]

PROFILE_HINTS = [
    "/in/",
    "/profile/",
    "/people/",
    "/user/",
    "login",
    "signin",
    "signup",
]

DEFAULT_SERVICES = (
    "Website development, website redesign, mobile app development, CRM, "
    "lead management system, appointment booking, online forms, automation, "
    "AI chatbot, business dashboard, LMS/student portal"
)

CONTACT_KEYWORDS = [
    "contact",
    "contact us",
    "about",
    "about us",
    "services",
    "solutions",
    "support",
    "enquiry",
    "inquiry",
]

GUESS_PATHS = [
    "/contact",
    "/contact-us",
    "/about",
    "/about-us",
    "/services",
    "/solutions",
]

USER_AGENT = "AI-Surfer-B2B-Lead-Extractor/1.0"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_config() -> Dict[str, Any]:
    """Build the ScrapeGraphAI config, reading the Gemini key from .env."""
    api_key = os.environ.get("GOOGLE_API_KEY", "").strip()
    if not api_key or "PASTE" in api_key.upper():
        raise RuntimeError(
            "GOOGLE_API_KEY is missing or still a placeholder. Create a .env file "
            "and add GOOGLE_API_KEY=<your Gemini API key>."
        )

    return {
        "llm": {
            "api_key": api_key,
            "model": f"google_genai/{GEMINI_MODEL}",
            "model_tokens": 1_000_000,
            "temperature": 0,
        },
        "verbose": True,
        "headless": True,
    }


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def get_domain(url: str) -> str:
    return urlparse(url).netloc.lower().replace("www.", "")


def is_blocked_url(url: str) -> Tuple[bool, str]:
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    lower_url = url.lower()

    for blocked in BLOCKED_DOMAINS:
        if blocked in domain:
            return True, "Social/profile websites are blocked for safer lead generation."

    for hint in PROFILE_HINTS:
        if hint in lower_url:
            return True, "Login/profile-style pages are blocked. Use public company websites or directories."

    return False, ""


def allowed_by_robots(url: str) -> Tuple[bool, str]:
    """Check robots.txt. If robots.txt cannot be read, allow but be respectful."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return False, "Invalid URL."

    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = robotparser.RobotFileParser()
    rp.set_url(robots_url)

    try:
        rp.read()
        if not rp.can_fetch(USER_AGENT, url):
            return False, "Blocked by robots.txt for this crawler."
        return True, "Allowed by robots.txt."
    except Exception:
        # Many small business sites do not have robots.txt configured correctly.
        # We do not fail hard, but we still use rate limiting and low page limits.
        return True, "robots.txt could not be checked; continuing carefully."


class LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: List[Tuple[str, str]] = []
        self._current_href: Optional[str] = None
        self._current_text: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            return
        attrs_dict = {key.lower(): value for key, value in attrs if key}
        href = attrs_dict.get("href")
        if href:
            self._current_href = href
            self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._current_href:
            self._current_text.append(data.strip())

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._current_href:
            text = " ".join(part for part in self._current_text if part).strip()
            self.links.append((self._current_href, text))
            self._current_href = None
            self._current_text = []


def fetch_html(url: str, timeout: int = 8) -> str:
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=timeout) as res:
        content_type = res.headers.get("Content-Type", "")
        if "text/html" not in content_type and "application/xhtml" not in content_type:
            return ""
        raw = res.read(500_000)
        return raw.decode("utf-8", errors="ignore")


def discover_contact_pages(url: str, max_pages: int = 3) -> List[str]:
    """Find likely contact/about/service pages from the homepage."""
    url = normalize_url(url)
    if not url:
        return []

    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    candidates: List[str] = [url]

    try:
        html = fetch_html(url)
    except Exception:
        html = ""

    if html:
        parser = LinkExtractor()
        try:
            parser.feed(html)
        except Exception:
            pass

        for href, text in parser.links:
            label = f"{href} {text}".lower()
            if any(keyword in label for keyword in CONTACT_KEYWORDS):
                absolute = urljoin(base, href.split("#")[0])
                if get_domain(absolute) == get_domain(url):
                    candidates.append(absolute)

    for path in GUESS_PATHS:
        candidates.append(urljoin(base, path))

    seen = set()
    clean: List[str] = []
    for item in candidates:
        item = item.rstrip("/")
        if item in seen:
            continue
        blocked, _ = is_blocked_url(item)
        if blocked:
            continue
        seen.add(item)
        clean.append(item)
        if len(clean) >= max_pages:
            break

    return clean


def lead_prompt(industry: str, services: str, source_url: str) -> str:
    industry_text = industry.strip() or "general B2B company"
    services_text = services.strip() or DEFAULT_SERVICES
    return f"""
You are extracting public B2B lead information for a service-based IT startup.
Target industry/category: {industry_text}
Startup services offered: {services_text}
Current source URL: {source_url}

Return ONLY valid JSON using this exact structure:
{{
  "leads": [
    {{
      "company_name": null,
      "website": null,
      "industry": null,
      "location": null,
      "generic_email": null,
      "phone": null,
      "contact_page_url": null,
      "short_description": null,
      "website_weaknesses": [],
      "possible_it_need": null,
      "recommended_service": null,
      "evidence": null,
      "source_url": "{source_url}"
    }}
  ]
}}

Rules:
- Extract only public company/business information.
- Do not extract LinkedIn, Facebook, Instagram, X/Twitter, or private profile data.
- Prefer generic business emails like info@, contact@, sales@, support@.
- Do not guess missing fields. Use null when not visible.
- If the page lists multiple companies, return multiple leads.
- If the page is only one company website, return one lead for that company.
- For website_weaknesses, mention visible business gaps such as no contact form, weak CTA, no booking, no chatbot, no lead capture, no clear service page, old design, or poor mobile clues only when visible from the page content.
- possible_it_need and recommended_service must connect to the startup services offered.
""".strip()


def run_ai_scraper(url: str, prompt: str) -> Any:
    scraper = SmartScraperGraph(prompt=prompt, source=url, config=build_config())
    return scraper.run()


def ensure_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def extract_leads_from_result(result: Any) -> List[Dict[str, Any]]:
    """Normalize many possible LLM/ScrapeGraphAI output shapes into lead dicts."""
    if isinstance(result, dict):
        if isinstance(result.get("leads"), list):
            return [item for item in result["leads"] if isinstance(item, dict)]
        # Some LLMs return a single object instead of leads array.
        lead_keys = {"company_name", "website", "generic_email", "phone", "industry"}
        if any(key in result for key in lead_keys):
            return [result]
        # Try nested values.
        for value in result.values():
            nested = extract_leads_from_result(value)
            if nested:
                return nested
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)]
    return []


def normalize_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    text = text.strip()
    return text or None


def normalize_email(value: Any) -> Optional[str]:
    text = normalize_text(value)
    if not text:
        return None
    match = re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", text, re.I)
    return match.group(0).lower() if match else None


def first_value(raw: Dict[str, Any], *keys: str) -> Any:
    """Return the first non-empty value for IndiaMART/API records.

    Handles both uppercase IndiaMART keys and lowercase/alternative names.
    """
    for key in keys:
        value = raw.get(key)
        if value is not None and str(value).strip() != "":
            return value
        lower_key = key.lower()
        value = raw.get(lower_key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def normalize_lead(raw: Dict[str, Any], source_url: str, industry: str, services: str) -> Dict[str, Any]:
    website = normalize_text(raw.get("website")) or normalize_text(raw.get("url"))
    if website and not website.startswith(("http://", "https://")) and "." in website:
        website = "https://" + website

    weaknesses = raw.get("website_weaknesses") or raw.get("visible_weaknesses") or []
    if isinstance(weaknesses, str):
        weaknesses = [part.strip() for part in re.split(r"[,;\n]", weaknesses) if part.strip()]
    if not isinstance(weaknesses, list):
        weaknesses = []

    lead = {
        "company_name": normalize_text(raw.get("company_name") or raw.get("name")),
        "website": website,
        "industry": normalize_text(raw.get("industry") or industry),
        "location": normalize_text(raw.get("location") or raw.get("address")),
        "generic_email": normalize_email(raw.get("generic_email") or raw.get("email") or raw.get("contact_email")),
        "phone": normalize_text(raw.get("phone") or raw.get("phone_number") or raw.get("contact_number")),
        "contact_page_url": normalize_text(raw.get("contact_page_url")) or source_url,
        "short_description": normalize_text(raw.get("short_description") or raw.get("description") or raw.get("summary")),
        "website_weaknesses": weaknesses[:8],
        "possible_it_need": normalize_text(raw.get("possible_it_need") or raw.get("possible_need")),
        "recommended_service": normalize_text(raw.get("recommended_service")),
        "evidence": normalize_text(raw.get("evidence")) or f"Extracted from {source_url}",
        "source_url": normalize_text(raw.get("source_url")) or source_url,
        "status": normalize_text(raw.get("status")) or "New",
        "notes": normalize_text(raw.get("notes")) or "",
    }

    if not lead["possible_it_need"]:
        lead["possible_it_need"] = infer_possible_need(lead, services)
    if not lead["recommended_service"]:
        lead["recommended_service"] = infer_recommended_service(lead, services)

    score, reason = score_lead(lead)
    lead["lead_score"] = score
    lead["score_reason"] = reason
    lead["quality"] = "High" if score >= 75 else "Medium" if score >= 45 else "Low"
    return lead


def map_lead_weaknesses(raw: Dict[str, Any], source: str) -> List[str]:
    """Derive visible business gaps from map listing signals (Google or OSM)."""
    weaknesses: List[str] = []
    website = normalize_text(raw.get("website"))
    rating = raw.get("rating")
    reviews = raw.get("reviews")

    if not website:
        weaknesses.append(f"No website listed on {source} (strong digital opportunity)")
    try:
        if reviews is not None and int(reviews) < 10:
            weaknesses.append("Very few reviews (weak online reputation)")
    except (TypeError, ValueError):
        pass
    try:
        if rating is not None and float(rating) and float(rating) < 4.0:
            weaknesses.append("Below-average rating (reputation management gap)")
    except (TypeError, ValueError):
        pass
    if not normalize_text(raw.get("phone")):
        weaknesses.append("No public phone number found")
    return weaknesses


def normalize_map_lead(raw: Dict[str, Any], industry: str, services: str) -> Dict[str, Any]:
    """Normalize a map listing (Google Maps or OpenStreetMap) into the standard lead shape."""
    source = raw.get("source") or "Map"

    website = normalize_text(raw.get("website"))
    if website and not website.startswith(("http://", "https://")) and "." in website:
        website = "https://" + website

    map_url = normalize_text(raw.get("map_url") or raw.get("google_maps_url") or raw.get("osm_url"))
    rating = raw.get("rating")
    reviews = raw.get("reviews")
    category = normalize_text(raw.get("category"))
    email = normalize_email(raw.get("email") or raw.get("generic_email"))

    description_bits = []
    if category:
        description_bits.append(category)
    if rating is not None:
        description_bits.append(f"{rating}★ ({reviews or 0} reviews)")
    if raw.get("business_status") and raw.get("business_status") != "OPERATIONAL":
        description_bits.append(str(raw.get("business_status")).replace("_", " ").title())

    lead = {
        "company_name": normalize_text(raw.get("company_name")),
        "website": website,
        "industry": normalize_text(category or industry),
        "location": normalize_text(raw.get("address") or raw.get("location")),
        "generic_email": email,
        "phone": normalize_text(raw.get("phone")),
        "contact_page_url": website or map_url,
        "short_description": " · ".join(description_bits) or None,
        "website_weaknesses": map_lead_weaknesses(raw, source)[:8],
        "possible_it_need": None,
        "recommended_service": None,
        "evidence": f"{source} listing: {map_url}" if map_url else f"{source} listing",
        "source_url": map_url or website,
        "status": "New",
        "notes": "",
        # Map-specific extras (shown in UI / JSON, not all persisted to DB)
        "rating": rating,
        "reviews": reviews,
        "google_maps_url": map_url,
        "latitude": raw.get("latitude"),
        "longitude": raw.get("longitude"),
        "source": source,
    }

    lead["possible_it_need"] = infer_possible_need(lead, services)
    lead["recommended_service"] = infer_recommended_service(lead, services)

    score, reason = score_lead(lead)
    # Reward "no website" map leads — they are prime targets for an IT startup.
    if not website:
        score = min(100, score + 18)
        reason = (reason + ", no website (high-fit opportunity)").strip(", ")
    lead["lead_score"] = score
    lead["score_reason"] = reason
    lead["quality"] = "High" if score >= 75 else "Medium" if score >= 45 else "Low"
    return lead


def normalize_indiamart_lead(raw: Dict[str, Any], services: str) -> Dict[str, Any]:
    """Normalize one IndiaMART Lead Manager enquiry into AI Surfer's lead shape.

    IndiaMART field names can vary slightly between accounts/API versions, so
    this function accepts multiple possible key names for the same value.
    """
    contact_person = normalize_text(first_value(raw, "SENDER_NAME", "BUYER_NAME", "NAME", "CONTACT_PERSON"))
    company = normalize_text(first_value(raw, "SENDER_COMPANY", "COMPANY", "COMPANY_NAME", "ORGANIZATION")) or contact_person

    city = normalize_text(first_value(raw, "SENDER_CITY", "CITY"))
    state = normalize_text(first_value(raw, "SENDER_STATE", "STATE"))
    address = normalize_text(first_value(raw, "SENDER_ADDRESS", "ADDRESS"))
    pincode = normalize_text(first_value(raw, "SENDER_PINCODE", "PINCODE", "ZIP"))
    location_parts = [part for part in [address, city, state, pincode] if part]
    location = ", ".join(dict.fromkeys(location_parts)) if location_parts else None

    product = normalize_text(first_value(raw, "QUERY_PRODUCT_NAME", "PRODUCT_NAME", "PRODUCT", "ENQUIRY_FOR"))
    mcat = normalize_text(first_value(raw, "QUERY_MCAT_NAME", "MCAT_NAME", "CATEGORY", "INDUSTRY"))
    message = normalize_text(first_value(raw, "QUERY_MESSAGE", "MESSAGE", "ENQUIRY_MESSAGE", "REQUIREMENT"))
    query_time = normalize_text(first_value(raw, "QUERY_TIME", "ENQUIRY_DATE", "DATE", "CREATED_AT"))
    query_id = normalize_text(first_value(raw, "QUERY_ID", "UNIQUE_QUERY_ID", "LEAD_ID"))
    query_type = normalize_text(first_value(raw, "QUERY_TYPE", "ENQUIRY_TYPE"))

    email = normalize_email(first_value(raw, "SENDER_EMAIL", "EMAIL", "BUYER_EMAIL"))
    phone = normalize_text(first_value(raw, "SENDER_MOBILE", "SENDER_PHONE", "MOBILE", "PHONE", "BUYER_MOBILE"))

    description_bits = [bit for bit in [product, message] if bit]
    note_bits = []
    if contact_person and contact_person != company:
        note_bits.append(f"Contact person: {contact_person}")
    if query_id:
        note_bits.append(f"IndiaMART query id: {query_id}")
    if query_type:
        note_bits.append(f"Query type: {query_type}")
    if message:
        note_bits.append(f"Message: {message}")

    evidence = "IndiaMART Lead Manager buyer enquiry"
    if product:
        evidence += f" for '{product}'"
    if query_time:
        evidence += f" on {query_time}"

    lead = {
        "company_name": company,
        "website": None,
        "industry": normalize_text(mcat),
        "location": location,
        "generic_email": email,
        "phone": phone,
        "contact_page_url": "https://seller.indiamart.com/bltxn/buyleads",
        "short_description": " — ".join(description_bits) or None,
        "website_weaknesses": [],
        "possible_it_need": None,
        "recommended_service": None,
        "evidence": evidence,
        "source_url": "https://seller.indiamart.com/bltxn/buyleads",
        "status": "New",
        "notes": "\n".join(note_bits),
        "source": "IndiaMART Lead Manager",
        "buyer_name": contact_person,
        "query_id": query_id,
        "query_time": query_time,
        "product": product,
    }

    lead["possible_it_need"] = infer_possible_need(lead, services)
    lead["recommended_service"] = infer_recommended_service(lead, services)

    score, reason = score_lead(lead)
    # Inbound enquiries are warmer than cold scraped leads.
    score = min(100, score + 18)
    reason = (reason + ", inbound IndiaMART enquiry (high intent)").strip(", ")
    lead["lead_score"] = score
    lead["score_reason"] = reason
    lead["quality"] = "High" if score >= 75 else "Medium" if score >= 45 else "Low"
    return lead


def _clean_indian_phone(value: Any) -> Optional[str]:
    """Return a phone number with the +91 country code and trunk 0 stripped.

    Keeps both mobiles and landlines (JustDial lists either) — only the country
    code / leading zero are removed so the number is clean and dedupe-friendly.
    """
    text = normalize_text(value)
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if digits.startswith("91") and len(digits) > 10:
        digits = digits[2:]
    digits = digits.lstrip("0")
    return digits or None


def _join_location(*parts: Any) -> Optional[str]:
    seen: List[str] = []
    for part in parts:
        text = normalize_text(part)
        if text and text not in seen:
            seen.append(text)
    return ", ".join(seen) or None


def normalize_apify_justdial_lead(raw: Dict[str, Any], services: str) -> Dict[str, Any]:
    """Normalize one JustDial listing (Apify scrapeai actor) into a standard lead."""
    name = normalize_text(raw.get("name") or raw.get("company_name"))
    phone = _clean_indian_phone(raw.get("phone"))
    address = normalize_text(raw.get("address"))
    city = normalize_text(raw.get("city"))

    categories = raw.get("category") or raw.get("allCategories") or raw.get("categories")
    if isinstance(categories, list):
        category = ", ".join(str(c) for c in categories[:4]) or None
    else:
        category = normalize_text(categories)

    website = normalize_text(raw.get("website") or raw.get("websiteLink"))
    if website and not website.startswith(("http://", "https://")) and "." in website:
        website = "https://" + website
    listing_url = normalize_text(raw.get("url")) or "https://www.justdial.com"

    lead = {
        "company_name": name,
        "website": website,
        "industry": category,
        "location": _join_location(address, city) or city,
        "generic_email": normalize_email(raw.get("email")),
        "phone": phone,
        "contact_page_url": listing_url,
        "short_description": category,
        "website_weaknesses": [],
        "possible_it_need": None,
        "recommended_service": None,
        "evidence": "JustDial listing via Apify",
        "source_url": listing_url,
        "status": "New",
        "notes": "",
        "rating": raw.get("rating"),
        "reviews": raw.get("ratingCount"),
        "source": "JustDial",
    }

    lead["possible_it_need"] = infer_possible_need(lead, services)
    lead["recommended_service"] = infer_recommended_service(lead, services)

    score, reason = score_lead(lead)
    lead["lead_score"] = score
    lead["score_reason"] = reason
    lead["quality"] = "High" if score >= 75 else "Medium" if score >= 45 else "Low"
    return lead


def normalize_apify_indiamart_lead(raw: Dict[str, Any], services: str) -> Dict[str, Any]:
    """Normalize one IndiaMART supplier listing (Apify) into a lead.

    Handles both the thirdwatch and aadyantha actor field names. Note IndiaMART
    masks supplier numbers, so `phone` may be a virtual routing number.
    """
    name = normalize_text(raw.get("company_name") or raw.get("seller"))
    phone = _clean_indian_phone(raw.get("phone") or raw.get("seller_contact"))
    address = normalize_text(raw.get("location") or raw.get("seller_address"))
    city = normalize_text(raw.get("city") or raw.get("seller_location"))
    product = normalize_text(raw.get("product_name"))
    company_url = normalize_text(
        raw.get("catalog_url") or raw.get("product_url") or raw.get("company_url")
    ) or "https://www.indiamart.com"

    lead = {
        "company_name": name,
        "website": None,
        "industry": product,
        "location": _join_location(address, city) or city,
        "generic_email": None,
        "phone": phone,
        "contact_page_url": company_url,
        "short_description": product,
        "website_weaknesses": [],
        "possible_it_need": None,
        "recommended_service": None,
        "evidence": "IndiaMART supplier listing via Apify",
        "source_url": company_url,
        "status": "New",
        "notes": normalize_text(raw.get("gst_number")) and f"GST: {normalize_text(raw.get('gst_number'))}" or "",
        "rating": raw.get("supplier_rating") or raw.get("rating"),
        "reviews": raw.get("rating_count") or raw.get("reviews_count"),
        "source": "IndiaMART (Apify)",
    }

    lead["possible_it_need"] = infer_possible_need(lead, services)
    lead["recommended_service"] = infer_recommended_service(lead, services)

    score, reason = score_lead(lead)
    lead["lead_score"] = score
    lead["score_reason"] = reason
    lead["quality"] = "High" if score >= 75 else "Medium" if score >= 45 else "Low"
    return lead


def _apollo_email(value: Any) -> Optional[str]:
    """Apollo masks locked emails as 'email_not_unlocked@domain.com' — treat those
    (and anything not a real address) as no email."""
    text = normalize_text(value)
    if not text or "not_unlocked" in text.lower():
        return None
    return normalize_email(text)


def _apollo_phone(raw: Dict[str, Any]) -> Optional[str]:
    phones = raw.get("phone_numbers") or []
    if isinstance(phones, list) and phones:
        first = phones[0]
        if isinstance(first, dict):
            return normalize_text(first.get("sanitized_number") or first.get("raw_number"))
        return normalize_text(first)
    return None


def normalize_apollo_lead(raw: Dict[str, Any], services: str) -> Dict[str, Any]:
    """Normalize one Apollo person into a standard lead (company = their org)."""
    org = raw.get("organization") or {}
    person = normalize_text(
        raw.get("name") or " ".join(p for p in [raw.get("first_name"), raw.get("last_name")] if p)
    )
    company = normalize_text(org.get("name")) or person
    title = normalize_text(raw.get("title") or raw.get("headline"))

    website = normalize_text(org.get("website_url") or org.get("primary_domain"))
    if website and not website.startswith(("http://", "https://")) and "." in website:
        website = "https://" + website
    linkedin = normalize_text(raw.get("linkedin_url"))

    lead = {
        "company_name": company,
        "website": website,
        "industry": normalize_text(org.get("industry")),
        "location": _join_location(raw.get("city"), raw.get("state"), raw.get("country")),
        "generic_email": _apollo_email(raw.get("email")),
        "phone": _apollo_phone(raw),
        "contact_page_url": linkedin or website or "https://www.apollo.io",
        "short_description": " · ".join(p for p in [person, title] if p) or None,
        "website_weaknesses": [],
        "possible_it_need": None,
        "recommended_service": None,
        "evidence": f"Apollo contact: {person or 'unknown'}{f' ({title})' if title else ''}",
        "source_url": linkedin or website or "https://www.apollo.io",
        "status": "New",
        "notes": "",
        "person_name": person,
        "title": title,
        "source": "Apollo",
    }

    lead["possible_it_need"] = infer_possible_need(lead, services)
    lead["recommended_service"] = infer_recommended_service(lead, services)

    score, reason = score_lead(lead)
    lead["lead_score"] = score
    lead["score_reason"] = reason
    lead["quality"] = "High" if score >= 75 else "Medium" if score >= 45 else "Low"
    return lead


def infer_possible_need(lead: Dict[str, Any], services: str) -> str:
    industry = (lead.get("industry") or "").lower()
    weaknesses = " ".join(lead.get("website_weaknesses") or []).lower()

    if "clinic" in industry or "hospital" in industry or "health" in industry:
        return "May need appointment booking, patient enquiry forms, WhatsApp automation, or website improvement."
    if "education" in industry or "training" in industry or "academy" in industry or "school" in industry:
        return "May need admission forms, LMS/student portal, payment collection, or lead management."
    if "restaurant" in industry or "food" in industry:
        return "May need online ordering, menu management, booking, or WhatsApp enquiry automation."
    if "real estate" in industry or "property" in industry:
        return "May need lead capture forms, property listing dashboard, CRM, or landing pages."
    if weaknesses:
        return "May need website redesign, stronger lead capture, automation, or chatbot support."
    return "May need website, app, CRM, automation, or AI chatbot services depending on their current digital setup."


def infer_recommended_service(lead: Dict[str, Any], services: str) -> str:
    need = (lead.get("possible_it_need") or "").lower()
    if "appointment" in need:
        return "Appointment booking system + website improvement"
    if "lms" in need or "student" in need or "admission" in need:
        return "LMS/student portal + online admission form"
    if "ordering" in need or "menu" in need:
        return "Online ordering system + mobile-friendly website"
    if "crm" in need or "lead" in need:
        return "CRM + lead capture landing page"
    if "chatbot" in need:
        return "AI chatbot + enquiry automation"
    return "Website redesign + lead capture form + automation"


def score_lead(lead: Dict[str, Any]) -> Tuple[int, str]:
    score = 10
    reasons: List[str] = []

    if lead.get("company_name"):
        score += 10
        reasons.append("company identified")
    if lead.get("website"):
        score += 10
        reasons.append("website available")
    if lead.get("generic_email"):
        score += 20
        reasons.append("public business email found")
    if lead.get("phone"):
        score += 12
        reasons.append("public phone found")
    if lead.get("contact_page_url"):
        score += 8
        reasons.append("contact/source page available")
    weaknesses = lead.get("website_weaknesses") or []
    if weaknesses:
        score += min(20, len(weaknesses) * 6)
        reasons.append("visible website/business gaps found")
    if lead.get("possible_it_need"):
        score += 10
        reasons.append("possible IT need identified")
    if lead.get("recommended_service"):
        score += 10
        reasons.append("service match available")

    score = max(0, min(100, score))
    return score, ", ".join(reasons) or "basic public information found"


def lead_identity(lead: Dict[str, Any]) -> str:
    if lead.get("website"):
        return "website:" + get_domain(lead["website"])
    if lead.get("generic_email"):
        return "email:" + lead["generic_email"].lower()
    if lead.get("phone"):
        return "phone:" + re.sub(r"\D+", "", lead["phone"])
    return "name:" + (lead.get("company_name") or "").lower().strip()


def dedupe_leads(leads: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    seen = set()
    unique: List[Dict[str, Any]] = []
    duplicates = 0
    for lead in leads:
        key = lead_identity(lead)
        if not key or key == "name:":
            key = json.dumps(lead, sort_keys=True)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        unique.append(lead)
    return unique, duplicates


def dedupe_by_company(leads: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Dedupe by company name + city (used for IndiaMART, where suppliers share
    masked virtual phone numbers and phone-based dedupe would over-collapse)."""
    seen = set()
    unique: List[Dict[str, Any]] = []
    duplicates = 0
    for lead in leads:
        name = (lead.get("company_name") or "").lower().strip()
        city = (lead.get("location") or "").lower().strip()
        key = f"{name}|{city}" if name else lead_identity(lead)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        unique.append(lead)
    return unique, duplicates


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_name TEXT,
                website TEXT,
                industry TEXT,
                location TEXT,
                generic_email TEXT,
                phone TEXT,
                contact_page_url TEXT,
                short_description TEXT,
                website_weaknesses TEXT,
                possible_it_need TEXT,
                recommended_service TEXT,
                lead_score INTEGER,
                score_reason TEXT,
                quality TEXT,
                evidence TEXT,
                source_url TEXT,
                status TEXT DEFAULT 'New',
                notes TEXT DEFAULT '',
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        conn.commit()


def save_leads_to_db(leads: List[Dict[str, Any]]) -> Dict[str, int]:
    init_db()
    inserted = 0
    updated = 0
    skipped = 0
    timestamp = now_iso()

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        for lead in leads:
            website = lead.get("website") or ""
            email = lead.get("generic_email") or ""
            phone = lead.get("phone") or ""

            existing = None
            if website or email or phone:
                existing = conn.execute(
                    """
                    SELECT id FROM leads
                    WHERE (website != '' AND website = ?)
                       OR (generic_email != '' AND generic_email = ?)
                       OR (phone != '' AND phone = ?)
                    LIMIT 1
                    """,
                    (website, email, phone),
                ).fetchone()

            payload = (
                lead.get("company_name"),
                website,
                lead.get("industry"),
                lead.get("location"),
                email,
                phone,
                lead.get("contact_page_url"),
                lead.get("short_description"),
                json.dumps(lead.get("website_weaknesses") or [], ensure_ascii=False),
                lead.get("possible_it_need"),
                lead.get("recommended_service"),
                int(lead.get("lead_score") or 0),
                lead.get("score_reason"),
                lead.get("quality"),
                lead.get("evidence"),
                lead.get("source_url"),
                lead.get("status") or "New",
                lead.get("notes") or "",
                timestamp,
            )

            if existing:
                conn.execute(
                    """
                    UPDATE leads
                    SET company_name = COALESCE(NULLIF(?, ''), company_name),
                        website = COALESCE(NULLIF(?, ''), website),
                        industry = COALESCE(NULLIF(?, ''), industry),
                        location = COALESCE(NULLIF(?, ''), location),
                        generic_email = COALESCE(NULLIF(?, ''), generic_email),
                        phone = COALESCE(NULLIF(?, ''), phone),
                        contact_page_url = COALESCE(NULLIF(?, ''), contact_page_url),
                        short_description = COALESCE(NULLIF(?, ''), short_description),
                        website_weaknesses = ?,
                        possible_it_need = COALESCE(NULLIF(?, ''), possible_it_need),
                        recommended_service = COALESCE(NULLIF(?, ''), recommended_service),
                        lead_score = ?,
                        score_reason = ?,
                        quality = ?,
                        evidence = COALESCE(NULLIF(?, ''), evidence),
                        source_url = COALESCE(NULLIF(?, ''), source_url),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    payload[:-3] + (timestamp, existing["id"]),
                )
                updated += 1
            elif lead.get("company_name") or website or email or phone:
                conn.execute(
                    """
                    INSERT INTO leads (
                        company_name, website, industry, location, generic_email, phone,
                        contact_page_url, short_description, website_weaknesses,
                        possible_it_need, recommended_service, lead_score, score_reason,
                        quality, evidence, source_url, status, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload + (timestamp,),
                )
                inserted += 1
            else:
                skipped += 1
        conn.commit()

    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def row_to_lead(row: sqlite3.Row) -> Dict[str, Any]:
    item = dict(row)
    try:
        item["website_weaknesses"] = json.loads(item.get("website_weaknesses") or "[]")
    except Exception:
        item["website_weaknesses"] = []
    return item


def generate_outreach(lead: Dict[str, Any]) -> str:
    company = lead.get("company_name") or "your team"
    need = lead.get("possible_it_need") or "improving your digital workflow"
    service = lead.get("recommended_service") or "website/app development and automation"
    weakness_list = lead.get("website_weaknesses") or []
    weakness = weakness_list[0] if weakness_list else "there may be scope to improve your online customer experience"

    return f"""Subject: Quick idea to improve {company}'s digital experience

Hi {company} team,

I came across your public website and noticed that {weakness}.

We help businesses with {service}. Based on your current online presence, {need}

Would you be open to a short discussion this week?

Regards,
Your Name
Your IT Startup""".strip()


def flatten_for_export(leads: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows = []
    for lead in leads:
        row = dict(lead)
        weaknesses = row.get("website_weaknesses") or row.get("visible_weaknesses") or []
        if isinstance(weaknesses, list):
            row["website_weaknesses"] = "; ".join(str(item) for item in weaknesses)
        rows.append(row)
    return rows


def csv_response(leads: List[Dict[str, Any]]) -> Response:
    rows = flatten_for_export(leads)
    fields = [
        "company_name",
        "website",
        "industry",
        "location",
        "generic_email",
        "phone",
        "contact_page_url",
        "short_description",
        "website_weaknesses",
        "possible_it_need",
        "recommended_service",
        "lead_score",
        "quality",
        "score_reason",
        "evidence",
        "source_url",
        "status",
        "notes",
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=ai_surfer_leads.csv"},
    )


def excel_response(leads: List[Dict[str, Any]]) -> Response:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except Exception:
        return jsonify({"error": "openpyxl is not installed. Run: pip install openpyxl"}), 500

    rows = flatten_for_export(leads)
    fields = [
        "company_name",
        "website",
        "industry",
        "location",
        "generic_email",
        "phone",
        "contact_page_url",
        "short_description",
        "website_weaknesses",
        "possible_it_need",
        "recommended_service",
        "lead_score",
        "quality",
        "score_reason",
        "evidence",
        "source_url",
        "status",
        "notes",
    ]
    wb = Workbook()
    ws = wb.active
    ws.title = "AI Surfer Leads"
    ws.append(fields)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append([row.get(field, "") for field in fields])
    for col in ws.columns:
        max_length = max(len(str(cell.value or "")) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_length + 2, 12), 45)

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return Response(
        buffer.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=ai_surfer_leads.xlsx"},
    )


# ---------------------------------------------------------------------------
# Batch (bulk CSV) lead generation — shared by the web upload and the CLI.
# ---------------------------------------------------------------------------

BATCH_OUTPUT_DIR = os.path.join(BASE_DIR, "output")

# Output columns for batch CSVs (superset of the standard export).
BATCH_CSV_FIELDS = [
    "company_name", "website", "industry", "location", "generic_email", "phone",
    "rating", "reviews", "google_maps_url", "source",
    "contact_page_url", "short_description", "website_weaknesses",
    "possible_it_need", "recommended_service", "lead_score", "quality",
    "score_reason", "evidence", "source_url", "status", "notes",
    "query_industry", "query_location",
]

_QUERY_INDUSTRY_COLS = ["industry", "business", "business_type", "business type", "type", "category", "keyword", "query"]
_QUERY_LOCATION_COLS = ["location", "city", "place", "area", "region"]
_QUERY_LIMIT_COLS = ["limit", "count", "leads", "max"]


def _pick_col(row: Dict[str, Any], names: List[str]) -> str:
    lowered = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
    for name in names:
        value = str(lowered.get(name, "")).strip()
        if value:
            return value
    return ""


def parse_query_rows(rows_iter: Iterable[Dict[str, Any]]) -> List[Tuple[str, str, str]]:
    """From CSV DictReader rows, extract (industry, location, limit) tuples."""
    queries: List[Tuple[str, str, str]] = []
    for raw in rows_iter:
        industry = _pick_col(raw, _QUERY_INDUSTRY_COLS)
        location = _pick_col(raw, _QUERY_LOCATION_COLS)
        limit = _pick_col(raw, _QUERY_LIMIT_COLS)
        if industry and location:
            queries.append((industry, location, limit))
    return queries


def write_batch_csv(leads: List[Dict[str, Any]], path: str) -> str:
    rows = flatten_for_export(leads)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=BATCH_CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def _batch_lead_key(lead: Dict[str, Any]) -> str:
    key = lead_identity(lead)
    if not key or key == "name:":
        key = json.dumps(lead, sort_keys=True)
    return key


def run_batch(
    queries: List[Tuple[str, str, str]],
    source: str = "google",
    per_query: int = 50,
    batch_size: int = 500,
    out_dir: str = BATCH_OUTPUT_DIR,
    services: str = DEFAULT_SERVICES,
    delay: float = 2.0,
    save_db: bool = False,
    progress=None,
) -> Dict[str, Any]:
    """Run all queries in order, de-dupe globally, and write a CSV every
    `batch_size` leads. Returns written file paths, totals, and a per-row log.

    `progress`, if given, is called with dict events ('row_start','file','row_done')
    so callers (CLI) can stream live output."""
    fetcher = fetch_google_map_leads if source == "google" else fetch_osm_leads
    per_query = max(1, min(per_query, 60))
    batch_size = max(1, batch_size)
    os.makedirs(out_dir, exist_ok=True)

    def emit(event):
        if progress:
            progress(event)

    seen = set()
    buffer: List[Dict[str, Any]] = []
    db_buffer: List[Dict[str, Any]] = []
    batch_no = 1
    total = 0
    written: List[str] = []
    run_log: List[Dict[str, Any]] = []

    for index, (industry, location, row_limit) in enumerate(queries, 1):
        try:
            limit = max(1, min(int(row_limit), 60)) if row_limit else per_query
        except (TypeError, ValueError):
            limit = per_query

        emit({"type": "row_start", "i": index, "n": len(queries), "industry": industry, "location": location, "limit": limit})
        try:
            raw_leads = fetcher(industry, location, limit)
        except Exception as exc:
            traceback.print_exc()
            run_log.append({"industry": industry, "location": location, "status": "error", "error": f"{type(exc).__name__}: {exc}"})
            emit({"type": "row_done", "industry": industry, "location": location, "status": "error", "error": str(exc), "total": total})
            time.sleep(delay)
            continue

        added = 0
        for raw in raw_leads:
            lead = normalize_map_lead(raw, industry, services)
            lead["query_industry"] = industry
            lead["query_location"] = location
            key = _batch_lead_key(lead)
            if key in seen:
                continue
            seen.add(key)
            buffer.append(lead)
            db_buffer.append(lead)
            total += 1
            added += 1
            if len(buffer) >= batch_size:
                path = write_batch_csv(buffer, os.path.join(out_dir, f"leads_batch_{batch_no:03d}.csv"))
                written.append(path)
                emit({"type": "file", "path": path, "count": len(buffer), "total": total})
                buffer = []
                batch_no += 1

        run_log.append({"industry": industry, "location": location, "status": "ok", "new_leads": added, "running_total": total})
        emit({"type": "row_done", "industry": industry, "location": location, "status": "ok", "added": added, "total": total})
        time.sleep(delay)

    if buffer:
        path = write_batch_csv(buffer, os.path.join(out_dir, f"leads_batch_{batch_no:03d}.csv"))
        written.append(path)
        emit({"type": "file", "path": path, "count": len(buffer), "total": total, "final": True})

    db_stats = save_leads_to_db(db_buffer) if (save_db and db_buffer) else {"inserted": 0, "updated": 0, "skipped": 0}
    return {"written": written, "total": total, "run_log": run_log, "saved": db_stats}


@app.route("/")
def index():
    init_db()
    # The Maps JavaScript API key is rendered into the page for the interactive
    # map. Restrict this key by HTTP referrer in Google Cloud Console.
    maps_api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    return render_template("index.html", maps_api_key=maps_api_key)


@app.route("/batch-template", methods=["GET"])
def batch_template():
    sample = (
        "industry,location,limit\n"
        "Coaching centers,Chennai,50\n"
        "Dental clinics,Bangalore,40\n"
        "Restaurants,Mumbai,50\n"
    )
    return Response(
        sample,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=queries_template.csv"},
    )


@app.route("/batch-upload", methods=["POST"])
def batch_upload():
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "Please choose a CSV file to upload."}), 400

    source = (request.form.get("source") or "google").strip().lower()
    if source not in ("google", "osm"):
        source = "google"
    try:
        per_query = int(request.form.get("per_query") or 50)
    except (TypeError, ValueError):
        per_query = 50
    try:
        batch_size = int(request.form.get("batch_size") or 500)
    except (TypeError, ValueError):
        batch_size = 500
    save_db = str(request.form.get("save", "")).lower() in ("true", "1", "on", "yes")
    services = (request.form.get("services") or DEFAULT_SERVICES).strip()

    try:
        text = upload.read().decode("utf-8-sig", errors="ignore")
    except Exception as exc:
        return jsonify({"error": f"Could not read the CSV file: {exc}"}), 400

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return jsonify({"error": "The CSV has no header row. The first row must be column names, e.g. industry,location,limit"}), 400

    queries = parse_query_rows(reader)
    if not queries:
        return jsonify({"error": "No valid rows found. The CSV needs 'industry' and 'location' columns with values."}), 400

    run_id = datetime.now().strftime("run_%Y%m%d_%H%M%S")
    out_dir = os.path.join(BATCH_OUTPUT_DIR, run_id)

    result = run_batch(
        queries,
        source=source,
        per_query=per_query,
        batch_size=batch_size,
        out_dir=out_dir,
        services=services,
        delay=1.0,
        save_db=save_db,
    )

    files = [
        {"name": os.path.basename(p), "url": f"/download-batch?run={run_id}&file={os.path.basename(p)}"}
        for p in result["written"]
    ]
    return jsonify(
        {
            "summary": {
                "source": source,
                "queries": len(queries),
                "total_leads": result["total"],
                "files": len(files),
                "saved": result["saved"],
            },
            "run_id": run_id,
            "files": files,
            "zip_url": f"/download-batch-zip?run={run_id}" if files else None,
            "run_log": result["run_log"],
        }
    )


@app.route("/download-batch", methods=["GET"])
def download_batch():
    run = request.args.get("run", "")
    fname = request.args.get("file", "")
    if not re.fullmatch(r"run_\d{8}_\d{6}", run) or not re.fullmatch(r"leads_batch_\d{3}\.csv", fname):
        return jsonify({"error": "Invalid file reference."}), 400
    path = os.path.join(BATCH_OUTPUT_DIR, run, fname)
    if not os.path.exists(path):
        return jsonify({"error": "File not found (it may have been cleaned up)."}), 404
    return send_file(path, mimetype="text/csv", as_attachment=True, download_name=fname)


@app.route("/download-batch-zip", methods=["GET"])
def download_batch_zip():
    import zipfile

    run = request.args.get("run", "")
    if not re.fullmatch(r"run_\d{8}_\d{6}", run):
        return jsonify({"error": "Invalid run reference."}), 400
    folder = os.path.join(BATCH_OUTPUT_DIR, run)
    if not os.path.isdir(folder):
        return jsonify({"error": "Run not found."}), 404

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(os.listdir(folder)):
            if name.endswith(".csv"):
                zf.write(os.path.join(folder, name), name)
    buffer.seek(0)
    return Response(
        buffer.getvalue(),
        mimetype="application/zip",
        headers={"Content-Disposition": f"attachment; filename={run}_leads.zip"},
    )

@app.route("/google-map-leads", methods=["POST"])
def google_map_leads():
    data = request.get_json(silent=True) or {}

    industry = (data.get("industry") or "").strip()
    location = (data.get("location") or "").strip()
    save_to_db = bool(data.get("save", True))

    try:
        limit = int(data.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    # Allow requesting up to 500. Note: a single Google Places Text Search query
    # returns at most 60 results, and the mobile-only filter trims that further.
    limit = max(1, min(limit, 500))

    if not industry or not location:
        return jsonify({"error": "Industry and location are required."}), 400

    try:
        raw_leads = fetch_google_map_leads(industry, location, limit)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    # Google Maps leads are intentionally minimal: company name, contact person
    # (if available), and mobile number only. latitude/longitude are retained
    # solely to plot markers on the map — they are not user-facing lead fields.
    leads = [
        {
            "company_name": raw.get("company_name"),
            "person_name": raw.get("person_name"),
            "phone": raw.get("phone"),
            "latitude": raw.get("latitude"),
            "longitude": raw.get("longitude"),
            "source": "Google Maps",
        }
        for raw in raw_leads
    ]
    unique_leads, duplicate_count = dedupe_leads(leads)
    db_stats = (
        save_leads_to_db(unique_leads)
        if save_to_db
        else {"inserted": 0, "updated": 0, "skipped": 0}
    )

    return jsonify(
        {
            "summary": {
                "source": "Google Maps",
                "query": f"{industry} in {location}",
                "leads_found": len(leads),
                "unique_leads": len(unique_leads),
                "duplicates_removed": duplicate_count,
                "saved": db_stats,
            },
            "count": len(unique_leads),
            "leads": unique_leads,
        }
    )


def enrich_leads_with_ai(
    leads: List[Dict[str, Any]], industry: str, services: str, max_sites: int = 5
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Best-effort: visit each lead's website with ScrapeGraphAI to fill in the
    email/description/weaknesses the map source did not provide. Capped to keep
    runs fast and within LLM quota."""
    attempted = 0
    enriched = 0

    for lead in leads:
        if attempted >= max_sites:
            break
        website = lead.get("website")
        if not website or lead.get("generic_email"):
            continue  # nothing to fetch, or we already have an email
        blocked, _ = is_blocked_url(website)
        if blocked:
            continue

        attempted += 1
        try:
            result = run_ai_scraper(website, lead_prompt(industry, services, website))
            extracted = extract_leads_from_result(result)
            if not extracted:
                continue
            found = normalize_lead(extracted[0], website, industry, services)

            changed = False
            if found.get("generic_email"):
                lead["generic_email"] = found["generic_email"]
                changed = True
            if found.get("short_description") and not lead.get("short_description"):
                lead["short_description"] = found["short_description"]
            extra_weak = found.get("website_weaknesses") or []
            if extra_weak:
                merged = (lead.get("website_weaknesses") or []) + extra_weak
                lead["website_weaknesses"] = list(dict.fromkeys(merged))[:8]
                changed = True

            if changed:
                score, reason = score_lead(lead)
                lead["lead_score"] = score
                lead["score_reason"] = reason
                lead["quality"] = "High" if score >= 75 else "Medium" if score >= 45 else "Low"
                enriched += 1
            time.sleep(1.5)
        except Exception:
            traceback.print_exc()

    return leads, {"attempted": attempted, "enriched": enriched}


@app.route("/free-map-leads", methods=["POST"])
def free_map_leads():
    data = request.get_json(silent=True) or {}

    industry = (data.get("industry") or "").strip()
    location = (data.get("location") or "").strip()
    services = (data.get("services") or DEFAULT_SERVICES).strip()
    save_to_db = bool(data.get("save", True))
    enrich = bool(data.get("enrich", False))

    try:
        limit = int(data.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 60))

    if not industry or not location:
        return jsonify({"error": "Industry and location are required."}), 400

    try:
        raw_leads = fetch_osm_leads(industry, location, limit)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    leads = [normalize_map_lead(raw, industry, services) for raw in raw_leads]

    enrich_stats = {"attempted": 0, "enriched": 0}
    if enrich and leads:
        leads, enrich_stats = enrich_leads_with_ai(leads, industry, services, max_sites=5)

    unique_leads, duplicate_count = dedupe_leads(leads)
    db_stats = (
        save_leads_to_db(unique_leads)
        if save_to_db
        else {"inserted": 0, "updated": 0, "skipped": 0}
    )

    return jsonify(
        {
            "summary": {
                "source": "OpenStreetMap",
                "query": f"{industry} in {location}",
                "leads_found": len(leads),
                "unique_leads": len(unique_leads),
                "duplicates_removed": duplicate_count,
                "ai_enrichment": enrich_stats,
                "saved": db_stats,
            },
            "count": len(unique_leads),
            "leads": unique_leads,
        }
    )


@app.route("/indiamart-status", methods=["GET"])
def indiamart_status():
    """Tell the UI whether an env CRM key is already configured."""
    return jsonify(
        {
            "has_env_key": has_env_key(),
            "key_hint": "Paste CRM key in the UI or set INDIAMART_CRM_KEY in .env",
            "source": "IndiaMART Lead Manager Pull API",
            "max_days_per_pull": 7,
        }
    )


@app.route("/indiamart-test", methods=["POST"])
def indiamart_test():
    """Optional button/API for checking whether the CRM key can reach IndiaMART."""
    data = request.get_json(silent=True) or {}
    crm_key = (data.get("crm_key") or "").strip()
    try:
        result = test_indiamart_key(crm_key)
        return jsonify(result)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500


@app.route("/indiamart-leads", methods=["POST"])
def indiamart_leads():
    data = request.get_json(silent=True) or {}

    crm_key = (data.get("crm_key") or "").strip()
    services = (data.get("services") or DEFAULT_SERVICES).strip()
    save_to_db = bool(data.get("save", True))

    try:
        days = int(data.get("days", 7))
    except (TypeError, ValueError):
        days = 7

    try:
        start_dt, end_dt = build_date_window(days=days)
        raw_leads = fetch_indiamart_leads(crm_key, start_dt, end_dt)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    leads = [normalize_indiamart_lead(raw, services) for raw in raw_leads]
    unique_leads, duplicate_count = dedupe_leads(leads)
    db_stats = (
        save_leads_to_db(unique_leads)
        if save_to_db
        else {"inserted": 0, "updated": 0, "skipped": 0}
    )

    return jsonify(
        {
            "summary": {
                "source": "IndiaMART Lead Manager",
                "range_days": max(1, min(days, 7)),
                "start_time": start_dt.isoformat(timespec="seconds"),
                "end_time": end_dt.isoformat(timespec="seconds"),
                "leads_found": len(leads),
                "unique_leads": len(unique_leads),
                "duplicates_removed": duplicate_count,
                "saved": db_stats,
                "used_env_key": bool(not crm_key and has_env_key()),
            },
            "count": len(unique_leads),
            "leads": unique_leads,
        }
    )


@app.route("/apify-leads", methods=["POST"])
def apify_leads():
    """Fetch JustDial or IndiaMART supplier leads via Apify (one token for both).

    `source` selects the actor: "justdial" or "indiamart". Searches by keyword +
    location and returns scored, de-duplicated leads.
    """
    data = request.get_json(silent=True) or {}

    source = (data.get("source") or "justdial").strip().lower()
    search = (data.get("search") or "").strip()
    location = (data.get("location") or "").strip()
    services = (data.get("services") or DEFAULT_SERVICES).strip()
    token = (data.get("api_token") or "").strip()
    save_to_db = bool(data.get("save", True))
    include_details = bool(data.get("include_details", False))  # slower: adds email/website

    try:
        limit = int(data.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 500))

    if not search:
        return jsonify({"error": "Enter a search keyword (e.g. 'dentists', 'coaching centers')."}), 400

    try:
        if source == "indiamart":
            raw_leads = fetch_indiamart_supplier_leads(search, location, limit, token)
            leads = [normalize_apify_indiamart_lead(raw, services) for raw in raw_leads]
            source_label = "IndiaMART (Apify)"
        else:
            raw_leads = fetch_justdial_leads(search, location, limit, token, include_details)
            leads = [normalize_apify_justdial_lead(raw, services) for raw in raw_leads]
            source_label = "JustDial (Apify)"
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    if source == "indiamart":
        # IndiaMART masks many suppliers behind one virtual number, so phone-based
        # dedupe would wrongly collapse distinct companies — dedupe by company instead.
        unique_leads, duplicate_count = dedupe_by_company(leads)
    else:
        unique_leads, duplicate_count = dedupe_leads(leads)
    db_stats = (
        save_leads_to_db(unique_leads)
        if save_to_db
        else {"inserted": 0, "updated": 0, "skipped": 0}
    )

    return jsonify(
        {
            "summary": {
                "source": source_label,
                "query": f"{search} in {location}".strip() if location else search,
                "leads_found": len(leads),
                "unique_leads": len(unique_leads),
                "duplicates_removed": duplicate_count,
                "saved": db_stats,
            },
            "count": len(unique_leads),
            "leads": unique_leads,
        }
    )


def _split_csv(value: Any) -> List[str]:
    """Split a comma/newline-separated string (or list) into a clean list."""
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [part.strip() for part in re.split(r"[,\n]", str(value or "")) if part.strip()]


@app.route("/apollo-leads", methods=["POST"])
def apollo_leads():
    """Search Apollo.io for B2B people/leads (up to 500, pages fetched in parallel)."""
    data = request.get_json(silent=True) or {}

    titles = _split_csv(data.get("titles"))
    locations = _split_csv(data.get("locations"))
    keywords = (data.get("keywords") or "").strip()
    api_key = (data.get("api_key") or "").strip()
    services = (data.get("services") or DEFAULT_SERVICES).strip()
    save_to_db = bool(data.get("save", True))

    try:
        limit = int(data.get("limit", 500))
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, 500))

    if not titles and not locations and not keywords:
        return jsonify({"error": "Enter at least a job title, location, or keyword to search Apollo."}), 400

    try:
        raw_leads = fetch_apollo_leads(titles, locations, keywords, limit, api_key)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        # Expected, user-facing conditions (e.g. free-plan 403, rate limit) — surface
        # Apollo's own message cleanly without a scary traceback.
        return jsonify({"error": str(exc)}), 502
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    leads = [normalize_apollo_lead(raw, services) for raw in raw_leads]

    # Each Apollo person is a distinct lead; dedupe by person, not company website
    # (many contacts share one company domain).
    seen = set()
    unique_leads: List[Dict[str, Any]] = []
    duplicate_count = 0
    for lead in leads:
        key = "|".join([
            (lead.get("contact_page_url") or ""),
            (lead.get("person_name") or ""),
            (lead.get("company_name") or ""),
        ]).lower()
        if key in seen:
            duplicate_count += 1
            continue
        seen.add(key)
        unique_leads.append(lead)

    db_stats = (
        save_leads_to_db(unique_leads)
        if save_to_db
        else {"inserted": 0, "updated": 0, "skipped": 0}
    )

    return jsonify(
        {
            "summary": {
                "source": "Apollo",
                "query": ", ".join(titles + locations) or keywords,
                "leads_found": len(leads),
                "unique_leads": len(unique_leads),
                "duplicates_removed": duplicate_count,
                "saved": db_stats,
            },
            "count": len(unique_leads),
            "leads": unique_leads,
        }
    )


@app.route("/scrape", methods=["POST"])
def scrape():
    data = request.get_json(silent=True) or {}
    url = normalize_url(data.get("url") or "")
    prompt = (data.get("prompt") or "").strip()

    if not url:
        return jsonify({"error": "Please enter a URL to scrape."}), 400
    if not prompt:
        return jsonify({"error": "Please describe what you want to extract."}), 400

    blocked, reason = is_blocked_url(url)
    if blocked:
        return jsonify({"error": reason}), 400

    allowed, robots_reason = allowed_by_robots(url)
    if not allowed:
        return jsonify({"error": robots_reason}), 403

    try:
        result = run_ai_scraper(url, prompt)
        return jsonify({"result": result, "robots_note": robots_reason})
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@app.route("/extract-leads", methods=["POST"])
def extract_leads():
    data = request.get_json(silent=True) or {}
    urls_raw = data.get("urls") or []
    if isinstance(urls_raw, str):
        urls = [line.strip() for line in urls_raw.splitlines() if line.strip()]
    else:
        urls = [str(item).strip() for item in urls_raw if str(item).strip()]

    industry = (data.get("industry") or "").strip()
    services = (data.get("services") or DEFAULT_SERVICES).strip()
    auto_contact = bool(data.get("auto_contact", True))
    save_to_db = bool(data.get("save", True))
    max_urls = int(data.get("max_urls") or 10)
    max_pages_per_url = int(data.get("max_pages_per_url") or 3)

    urls = urls[:max(1, min(max_urls, 25))]
    if not urls:
        return jsonify({"error": "Please provide at least one public company/directory URL."}), 400

    all_leads: List[Dict[str, Any]] = []
    run_log: List[Dict[str, Any]] = []

    for original_url in urls:
        url = normalize_url(original_url)
        blocked, reason = is_blocked_url(url)
        if blocked:
            run_log.append({"url": url, "status": "blocked", "reason": reason})
            continue

        allowed, robots_reason = allowed_by_robots(url)
        if not allowed:
            run_log.append({"url": url, "status": "blocked", "reason": robots_reason})
            continue

        pages = discover_contact_pages(url, max_pages=max_pages_per_url) if auto_contact else [url]
        url_leads_before = len(all_leads)

        for page_url in pages:
            blocked_page, page_reason = is_blocked_url(page_url)
            if blocked_page:
                run_log.append({"url": page_url, "status": "blocked", "reason": page_reason})
                continue

            try:
                result = run_ai_scraper(page_url, lead_prompt(industry, services, page_url))
                raw_leads = extract_leads_from_result(result)
                normalized = [normalize_lead(raw, page_url, industry, services) for raw in raw_leads]
                all_leads.extend(normalized)
                run_log.append(
                    {
                        "url": page_url,
                        "status": "success",
                        "leads_found": len(normalized),
                        "robots_note": robots_reason,
                    }
                )
                time.sleep(1.5)
            except Exception as exc:
                traceback.print_exc()
                run_log.append(
                    {
                        "url": page_url,
                        "status": "failed",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

        if len(all_leads) == url_leads_before:
            run_log.append({"url": url, "status": "no_leads", "reason": "No lead objects returned from this URL."})

    unique_leads, duplicate_count = dedupe_leads(all_leads)
    db_stats = save_leads_to_db(unique_leads) if save_to_db else {"inserted": 0, "updated": 0, "skipped": 0}

    return jsonify(
        {
            "summary": {
                "input_urls": len(urls),
                "leads_found_before_dedup": len(all_leads),
                "unique_leads": len(unique_leads),
                "duplicates_removed": duplicate_count,
                "saved": db_stats,
            },
            "leads": unique_leads,
            "run_log": run_log,
        }
    )


@app.route("/saved-leads", methods=["GET"])
def saved_leads():
    init_db()
    status = (request.args.get("status") or "").strip()
    query = (request.args.get("q") or "").strip().lower()

    sql = "SELECT * FROM leads"
    params: List[Any] = []
    filters = []
    if status and status != "All":
        filters.append("status = ?")
        params.append(status)
    if query:
        filters.append(
            "(LOWER(company_name) LIKE ? OR LOWER(website) LIKE ? OR LOWER(industry) LIKE ? OR LOWER(location) LIKE ?)"
        )
        like = f"%{query}%"
        params.extend([like, like, like, like])
    if filters:
        sql += " WHERE " + " AND ".join(filters)
    sql += " ORDER BY lead_score DESC, created_at DESC LIMIT 500"

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [row_to_lead(row) for row in conn.execute(sql, params).fetchall()]
    return jsonify({"leads": rows})


@app.route("/update-lead", methods=["POST"])
def update_lead():
    init_db()
    data = request.get_json(silent=True) or {}
    lead_id = data.get("id")
    status = (data.get("status") or "").strip()
    notes = (data.get("notes") or "").strip()

    if not lead_id:
        return jsonify({"error": "Lead id is required."}), 400
    if status not in ["New", "Verified", "Contacted", "Interested", "Not Interested", "Converted"]:
        return jsonify({"error": "Invalid status."}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE leads SET status = ?, notes = ?, updated_at = ? WHERE id = ?",
            (status, notes, now_iso(), lead_id),
        )
        conn.commit()
    return jsonify({"ok": True})


@app.route("/save-leads", methods=["POST"])
def save_leads():
    data = request.get_json(silent=True) or {}
    leads = data.get("leads") or []
    if not isinstance(leads, list):
        return jsonify({"error": "leads must be a list."}), 400
    stats = save_leads_to_db([lead for lead in leads if isinstance(lead, dict)])
    return jsonify({"saved": stats})


@app.route("/generate-outreach", methods=["POST"])
def outreach():
    data = request.get_json(silent=True) or {}
    lead = data.get("lead") or data
    if not isinstance(lead, dict):
        return jsonify({"error": "Please provide a lead object."}), 400
    return jsonify({"message": generate_outreach(lead)})


@app.route("/export-leads", methods=["POST", "GET"])
def export_leads():
    fmt = (request.args.get("format") or "csv").lower()

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        leads = data.get("leads") or []
        if not isinstance(leads, list):
            return jsonify({"error": "leads must be a list."}), 400
    else:
        init_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            leads = [row_to_lead(row) for row in conn.execute("SELECT * FROM leads ORDER BY lead_score DESC").fetchall()]

    if fmt in ["xlsx", "excel"]:
        return excel_response(leads)
    return csv_response(leads)


if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5000)
