"""
Heuristic parser for business data pasted/copied from directory pages such as
Justdial. The user searches manually and copies the visible listing text; this
turns that messy text into structured leads (name, phone, address, category,
rating, reviews) — no scraping, no API.

It is intentionally forgiving: directory copy varies a lot, so the parser groups
the text into per-business blocks and pulls out whatever it can recognise.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# Lines that are pure UI chrome from directory sites — dropped before parsing.
NOISE_PATTERNS = [
    r"^jd\s*verified$", r"^verified$", r"^trust stamp$", r"^claimed$", r"^sponsored$",
    r"^enquire now$", r"^send enquiry$", r"^get best deal", r"^best deal", r"^deal$",
    r"^view (number|mobile)", r"^show number", r"^click to", r"^call now$", r"^chat$",
    r"^directions$", r"^share$", r"^rate now$", r"^write (a )?review", r"^menu$",
    r"^photos?$", r"^reviews?$", r"^ratings?$", r"^open now$", r"^closed now$",
    r"^opens at", r"^closes at", r"^responsive$", r"^popular$", r"^premium$", r"^top search$",
    r"^justdial$", r"^sulekha$", r"^\d+\s*years? in business$", r"^new$", r"^trending$",
    r"^get quotes?$", r"^contact supplier$", r"^whatsapp$", r"^map$", r"^save$",
]
NOISE_RE = re.compile("|".join(NOISE_PATTERNS), re.I)

# Indian phone numbers: mobile (10 digits, optional +91/0, optional space split)
# and landlines (STD code + number).
PHONE_RE = re.compile(
    r"(?:\+?91[\s\-]?)?(?:0?\d{5}[\s\-]?\d{5}|0\d{2,4}[\s\-]?\d{6,8})"
)
# A standalone rating value 0–5, optionally with a star.
RATING_RE = re.compile(r"^\s*([0-5](?:\.\d)?)\s*[★☆\*]?\s*$")
RATING_INLINE_RE = re.compile(r"\b([0-5]\.\d)\b\s*[★☆\*]")
REVIEWS_RE = re.compile(r"([\d,]+)\s*\+?\s*(?:Ratings?|Reviews?|Votes?)", re.I)
PINCODE_RE = re.compile(r"\b(\d{6})\b")
RANK_PREFIX_RE = re.compile(r"^\s*\d{1,3}[\.\)]\s+")

ADDRESS_HINTS = re.compile(
    r"(road|rd\.?|street|st\.?|nagar|colony|layout|cross|main|sector|phase|block|"
    r"floor|near|opp\.?|behind|market|complex|tower|plaza|lane|chowk|circle|"
    r"\b\d{6}\b|,)",
    re.I,
)


def _clean_phone(text: str) -> Optional[str]:
    match = PHONE_RE.search(text)
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(0))
    # Strip country/trunk prefixes for the length check.
    core = digits
    if core.startswith("91") and len(core) > 10:
        core = core[2:]
    if core.startswith("0") and len(core) > 10:
        core = core[1:]
    if 10 <= len(core) <= 11:
        return match.group(0).strip()
    return None


def _is_noise(line: str) -> bool:
    return bool(NOISE_RE.search(line.strip()))


def _looks_like_name(line: str) -> bool:
    if not line or len(line) < 3:
        return False
    if _clean_phone(line) and len(re.sub(r"\D", "", line)) >= 10:
        # mostly a phone number
        if len(re.sub(r"[\d\s\-+()]", "", line)) < 3:
            return False
    if RATING_RE.match(line):
        return False
    if REVIEWS_RE.fullmatch(line.strip()):
        return False
    # needs some letters
    return bool(re.search(r"[A-Za-z]{3,}", line))


def _clean_name(line: str) -> str:
    line = RANK_PREFIX_RE.sub("", line).strip()
    # Drop a trailing inline rating like "Name 4.5"
    line = re.sub(r"\s+[0-5]\.\d\s*[★☆\*]?$", "", line).strip()
    return line


def _flush(record: Dict[str, Any], out: List[Dict[str, Any]]) -> None:
    if record.get("company_name"):
        # Join any collected description fragments.
        if isinstance(record.get("category"), list):
            record["category"] = " · ".join(record["category"]) or None
        out.append(record)


def _assign_address_or_category(record: Dict[str, Any], line: str) -> None:
    if not record.get("address") and ADDRESS_HINTS.search(line):
        record["address"] = line.strip()
    else:
        record.setdefault("category", [])
        if line.strip() not in record["category"]:
            record["category"].append(line.strip())


def parse_business_text(text: str, max_leads: int = 200) -> List[Dict[str, Any]]:
    """Parse raw pasted directory text into a list of business lead dicts."""
    if not text or not text.strip():
        return []

    lines = [ln.strip() for ln in text.replace("\r", "\n").split("\n")]
    out: List[Dict[str, Any]] = []
    record: Dict[str, Any] = {}

    for raw_line in lines:
        line = raw_line.strip()
        if not line or _is_noise(line):
            continue

        # Reviews count can appear on its own or attached to a rating line.
        reviews_match = REVIEWS_RE.search(line)
        if reviews_match and "reviews" not in record:
            try:
                record["reviews"] = int(reviews_match.group(1).replace(",", ""))
            except ValueError:
                pass
        # If the line is essentially just the reviews marker, move on.
        if reviews_match and len(re.sub(r"[\d,\s+]", "", REVIEWS_RE.sub("", line))) < 3:
            continue

        # Standalone rating line.
        rating_match = RATING_RE.match(line)
        if rating_match:
            record.setdefault("rating", float(rating_match.group(1)))
            continue
        inline_rating = RATING_INLINE_RE.search(line)
        if inline_rating and "rating" not in record:
            record["rating"] = float(inline_rating.group(1))

        # Phone line.
        phone = _clean_phone(line)
        if phone:
            record.setdefault("phone", phone)
            leftover = PHONE_RE.sub("", line).strip(" -|,")
            if leftover and len(re.sub(r"[\d\s\-+()]", "", leftover)) >= 3:
                _assign_address_or_category(record, leftover)
            continue

        # Name vs address/category.
        if _looks_like_name(line):
            has_payload = record.get("phone") or record.get("rating") or record.get("address")
            if record.get("company_name") and has_payload:
                _flush(record, out)
                record = {}
                if len(out) >= max_leads:
                    return out
            if "company_name" not in record:
                record["company_name"] = _clean_name(line)
            else:
                _assign_address_or_category(record, line)
        else:
            _assign_address_or_category(record, line)

    _flush(record, out)
    return out[:max_leads]
