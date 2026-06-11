import re


def clean_text(value):
    if not value:
        return None
    return str(value).strip()


def extract_phone_numbers(text):
    pattern = r"(?:\+91[\s-]?)?[6-9]\d{9}"
    phones = re.findall(pattern, text)
    return list(dict.fromkeys([phone.strip() for phone in phones]))


def extract_websites(text):
    pattern = r"https?://[^\s]+|www\.[^\s]+"
    websites = re.findall(pattern, text)
    return list(dict.fromkeys(websites))


def guess_service_need(raw_text):
    text = raw_text.lower()

    if "clinic" in text or "doctor" in text or "hospital" in text:
        return "May need appointment booking system, clinic website, WhatsApp automation, or patient enquiry form."

    if "restaurant" in text or "hotel" in text or "cafe" in text:
        return "May need online ordering system, digital menu, table booking, or restaurant website."

    if "school" in text or "coaching" in text or "institute" in text or "academy" in text:
        return "May need admission form, LMS, student portal, payment system, or education website."

    if "real estate" in text or "builder" in text:
        return "May need property listing website, lead capture form, CRM, or WhatsApp automation."

    if "manufacturer" in text or "supplier" in text or "dealer" in text:
        return "May need product catalogue website, enquiry form, inventory system, or B2B CRM."

    return "May need website improvement, CRM, chatbot, lead form, or business automation."


def calculate_lead_score(lead):
    score = 40

    if lead.get("business_name"):
        score += 15
    if lead.get("phone"):
        score += 15
    if lead.get("address"):
        score += 10
    if lead.get("website"):
        score += 10
    else:
        score += 10

    return min(score, 100)


def generate_outreach_message(lead):
    business_name = lead.get("business_name") or "your business"
    service_need = lead.get("possible_it_need") or "website and automation services"

    return f"""Hi {business_name} team,

I found your business while researching local companies.

We help businesses with website development, CRM, automation, mobile apps, AI chatbots, and lead management systems.

Based on your business category, {service_need}

Would you be open to a short discussion?

Regards,
Sandeep"""


def parse_justdial_pasted_text(raw_text):
    """
    This does not scrape Justdial.
    It only processes text manually pasted by the user.
    """

    if not raw_text or not raw_text.strip():
        return []

    blocks = re.split(r"\n\s*\n", raw_text.strip())

    leads = []

    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]

        if not lines:
            continue

        phones = extract_phone_numbers(block)
        websites = extract_websites(block)

        business_name = lines[0]

        address_lines = []
        for line in lines[1:]:
            lower = line.lower()

            if any(phone in line for phone in phones):
                continue

            if "call" in lower or "enquire" in lower or "rating" in lower:
                continue

            if "http" in lower or "www." in lower:
                continue

            address_lines.append(line)

        address = ", ".join(address_lines[:3]) if address_lines else None

        lead = {
            "source": "Justdial Manual Import",
            "business_name": clean_text(business_name),
            "phone": phones[0] if phones else None,
            "website": websites[0] if websites else None,
            "address": address,
            "raw_text": block,
            "status": "New"
        }

        lead["possible_it_need"] = guess_service_need(block)
        lead["lead_score"] = calculate_lead_score(lead)
        lead["outreach_message"] = generate_outreach_message(lead)

        leads.append(lead)

    return leads