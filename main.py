"""
Command-line version of AI Surfer.

For the full upgraded UI with Lead Extractor, Website Scanner, CRM, and export,
run app.py instead.
"""

import json
import os

try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

from dotenv import load_dotenv
from scrapegraphai.graphs import SmartScraperGraph

load_dotenv()

TARGET_URL = "https://example.com"
PROMPT = "Extract the company name, summary, contact email, and phone number as JSON."
OUTPUT_FILE = "output.json"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")


def build_config():
    api_key = os.environ.get("GOOGLE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY is missing. Add it to your .env file.")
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


def main() -> None:
    scraper = SmartScraperGraph(prompt=PROMPT, source=TARGET_URL, config=build_config())
    result = scraper.run()

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)

    print(f"\nDone. Extracted data written to {OUTPUT_FILE}")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
