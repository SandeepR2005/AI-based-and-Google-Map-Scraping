# 🏄 AI Surfer — AI Scraper + B2B Lead Generator

AI Surfer started as a simple AI scraper:

```text
URL + prompt → AI-extracted JSON
```

It is now upgraded into a safer **B2B lead-generation tool for service-based IT startups**.

## Features added

- **Free Map Lead Finder** — find real businesses by industry + location from **OpenStreetMap** (Overpass API). No API key, no billing. Optional AI website enrichment to pull missing emails/weaknesses.
- **Google Maps Lead Finder** — higher-coverage businesses via the Google Places API (name, address, phone, website, rating, reviews). Requires Google Cloud billing. Auto-scored, gap-analysed, de-duplicated, and saved to the CRM.
- **IndiaMART Lead Manager** — pull the buyer enquiries (warm, high-intent leads) sent to your IndiaMART seller account via the official Lead Manager Pull API. Each lead has name, phone, email, company, and the product asked for.
- Normal AI scraper mode
- Lead Extractor mode for public B2B/company pages
- Multi-URL lead extraction
- Contact/about/service page auto-detection
- Social/profile URL blocking: LinkedIn, Facebook, Instagram, X/Twitter, etc.
- Basic robots.txt check before scraping
- Lead scoring from 0 to 100
- Website weakness detection
- Possible IT need detection
- Recommended service suggestion
- Duplicate lead removal
- Evidence/source URL stored for every lead
- SQLite lead database
- Saved Leads CRM with statuses:
  - New
  - Verified
  - Contacted
  - Interested
  - Not Interested
  - Converted
- Outreach message generator
- CSV export
- Excel export

## Setup

```powershell
pip install -r requirements.txt
python -m playwright install chromium
```

Create your `.env` file:

```powershell
copy .env.example .env
```

Then open `.env` and add your keys:

```env
GOOGLE_API_KEY=your_gemini_key_here
GEMINI_MODEL=gemini-2.5-flash
GOOGLE_MAPS_API_KEY=your_google_maps_key_here
```

> Keep `.env` private. Do not upload or share it.

### Free Map Lead Finder (no setup)

The **🆓 Free Maps** tab works out of the box — it uses public OpenStreetMap /
Overpass data and needs **no key and no billing**. Enter an industry and a city
and click **Find Free Leads**. Coverage is lower than Google Maps, and not every
listing has a phone/website, but it is completely free. Tick **AI-enrich
websites** to let Gemini visit each listing's site and fill in missing emails and
weaknesses (slower; needs `GOOGLE_API_KEY`).

## Automated batch lead generation (no UI, no human intervention)

Give it a CSV of industry/location rows and it fetches leads for every row in
order, de-duplicates across the whole run, and **auto-writes a CSV every 500
leads** (`leads_batch_001.csv`, `_002.csv`, …) plus a final file for the
remainder.

Input CSV (a header row is required; `limit` is optional):

```csv
industry,location,limit
Coaching centers,Chennai,50
Dental clinics,Bangalore,40
Restaurants,Mumbai,50
```

Run it:

```powershell
# Google Places source (needs Google Cloud billing active)
python batch_leads.py queries.csv

# Free OpenStreetMap source — works right now, no key/billing
python batch_leads.py queries.csv --source osm

# Tune behaviour
python batch_leads.py queries.csv --per-query 50 --batch-size 500 --out-dir output --delay 2 --save-db
```

Options: `--source google|osm`, `--per-query N` (default 50, max 60),
`--batch-size N` (default 500), `--out-dir FOLDER` (default `output`),
`--delay SECONDS` between rows, `--save-db` to also store leads in the CRM.
A sample input file is included: `queries_sample.csv`.

> Each output CSV has 24 columns including lead score, quality, suggested IT
> service, source, and the originating query (`query_industry`,
> `query_location`). The runner logs progress per row and can be stopped any time
> (already-written batch files are kept).

### IndiaMART Lead Manager

The **🏭 IndiaMART** tab pulls the buyer enquiries sent to *your* IndiaMART
seller account using the official Lead Manager Pull API. You need a free **CRM
key**:

1. Log in to the IndiaMART **Seller** panel.
2. Go to **Lead Manager → Settings → CRM API** (a.k.a. "Push & Pull API").
3. Copy the key (`glusr_crm_key`) and either paste it into the tab or set
   `INDIAMART_CRM_KEY` in `.env`.

Limits enforced by IndiaMART: about **one pull every 5 minutes** per key, and a
maximum **7-day window** per call. The leads are inbound (someone already
enquired), so they are scored as high-intent.

> Note: IndiaMART's *public supplier directory* is JavaScript-rendered and
> bot-protected, so it cannot be scraped. The Lead Manager API above is the
> supported way to get IndiaMART leads. To prospect *other* businesses outbound,
> use the Free Maps tab.

### Enabling Google Maps Lead Finder

The Google Maps tab uses the **Places API (New)**. In the
[Google Cloud Console](https://console.cloud.google.com/):

1. Create/select a project and enable billing.
2. Under **APIs & Services → Library**, enable **"Places API (New)"**
   (this is required — the older "Places API" will not work).
3. Also enable the **"Maps JavaScript API"** — this powers the live interactive
   map that plots the leads on the Google Maps tab.
4. Create an API key under **APIs & Services → Credentials** and put it in
   `GOOGLE_MAPS_API_KEY`.
5. If you restrict the key, allow both the **Places API (New)** and the
   **Maps JavaScript API**. Because the JS map key is sent to the browser,
   add an **HTTP referrer** restriction (e.g. `http://127.0.0.1:5000/*`).

> If you see `PERMISSION_DENIED ... are blocked`, the Places API (New) is not
> enabled (or the key is restricted) for your project — fix steps 2–5 above.
> If lead search works but the map stays blank, the **Maps JavaScript API** is
> not enabled (or the referrer restriction blocks your URL).

## Run

```powershell
python app.py
```

Open:

```text
http://127.0.0.1:5000
```

## How to use Lead Extractor

1. Open **Lead Extractor** tab.
2. Enter your target industry, for example:

```text
Coaching centers and training institutes in Chennai
```

3. Enter your startup services, for example:

```text
Website development, mobile app, CRM, automation, AI chatbot, LMS
```

4. Paste public company/directory URLs, one per line.
5. Click **Extract Leads**.
6. Review the table.
7. Export CSV/Excel or open the **Saved Leads CRM** tab.

## Safe usage rules

Use this app for public business/company pages only.

Avoid scraping:

- LinkedIn profiles
- Facebook/Instagram/X profiles
- Login-protected pages
- Private personal information
- Any site that blocks scraping in robots.txt

## Database

The app creates this file automatically:

```text
ai_surfer_leads.db
```

This stores saved leads and CRM statuses.

## Notes

- AI extraction can be slow because each URL may trigger one or more LLM calls.
- Start with 3 to 5 URLs while testing.
- If Gemini gives quota errors, reduce URLs/pages or retry later.
- The scraper should be used respectfully with low volume and delays.
