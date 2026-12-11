import hashlib
import os
import re
import requests
from datetime import datetime, timezone

# 1. Load secrets from environment variables
JOOBLE_KEY = os.environ["JOOBLE_KEY"]
CF_ACCOUNT_ID = os.environ["CF_ACCOUNT_ID"]
CF_DB_ID = os.environ["CF_DB_ID"]
CF_API_TOKEN = os.environ["CF_API_TOKEN"]

JOOBLE_URL = f"https://qa.jooble.org/api/{JOOBLE_KEY}"
D1_QUERY_URL = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/d1/database/{CF_DB_ID}/query"

# 2. Keyword rules for Qatar Municipalities & Sectors
MUNICIPALITIES = {
    "Lusail": ["lusail", "fox hills", "energy city", "marina district"],
    "Al Rayyan": ["al rayyan", "rayyan", "education city", "muaither", "gharafa", "al waab", "abu hamour"],
    "Al Wakrah": ["wakrah", "wakra", "wukair"],
    "Al Khor": ["al khor", "khor", "thakhira"],
    "Ras Laffan": ["ras laffan", "rlc"],
    "Dukhan": ["dukhan"],
    "Mesaieed": ["mesaieed", "ummsaid", "umm said"],
    "Doha": ["doha", "west bay", "msheireb", "pearl", "industrial area", "salwa", "airport", "hamad"],
}

SECTORS = {
    "IT": ["software", "developer", "android", "ios", "data", "network", "cyber", "cloud", "it ", "system admin", "devops", "erp", "dynamics"],
    "Oil & Gas": ["oil", "gas", "petroleum", "offshore", "rig", "drilling", "piping", "instrumentation", "refinery", "lng", "qatarenergy"],
    "Healthcare": ["nurse", "doctor", "physician", "medical", "pharmacist", "dental", "hospital", "clinic", "icu", "radiolog", "therapist"],
    "Construction & Engineering": ["civil", "architect", "mep", "hvac", "qa/qc", "quantity surveyor", "site engineer", "structural", "electrical", "mechanical", "project manager"],
    "Hospitality & Tourism": ["hotel", "chef", "waiter", "barista", "housekeeping", "receptionist", "front office", "restaurant", "hospitality", "concierge"],
    "Banking & Finance": ["accountant", "finance", "audit", "bank", "tax", "payroll", "treasury", "credit", "financial"],
    "Education": ["teacher", "professor", "lecturer", "school", "tutor", "academic", "principal", "coordinator"],
    "Sales & Marketing": ["sales", "marketing", "business development", "seo", "social media", "account manager", "retail", "merchandiser"],
}


def detect_municipality(text: str) -> str:
    lower = text.lower()
    for city, keywords in MUNICIPALITIES.items():
        if any(kw in lower for kw in keywords):
            return city
    return "Doha"  # Default for Qatar listings that only say "Qatar"


def detect_sector(text: str, default_sector: str) -> str:
    lower = text.lower()
    for sector, keywords in SECTORS.items():
        if any(kw in lower for kw in keywords):
            return sector
    return default_sector


def detect_visa_status(text: str) -> str:
    lower = text.lower()
    if any(k in lower for k in ["noc", "local hire", "locally available", "in qatar", "transferable visa"]):
        return "NOC Required"
    if any(k in lower for k in ["visa provided", "sponsorship", "relocation", "overseas"]):
        return "Sponsorship"
    return "Unspecified"


def parse_salary_qar(salary_str: str):
    if not salary_str:
        return None, None
    numbers = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", salary_str)]
    # Ignore annual/hourly anomalies; focus on realistic monthly QAR figures
    monthly = [n for n in numbers if 1500 <= n <= 150000]
    if len(monthly) >= 2:
        return min(monthly[0], monthly[1]), max(monthly[0], monthly[1])
    if len(monthly) == 1:
        return monthly[0], monthly[0]
    return None, None


def make_job_id(title: str, company: str, link: str) -> str:
    raw = f"{title.strip().lower()}|{company.strip().lower()}|{link.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def fetch_from_jooble(keywords: str, page: int = 1) -> list:
    payload = {
        "keywords": keywords,
        "location": "Qatar",
        "page": page,
        "ResultOnPage": 20,
    }
    try:
        resp = requests.post(JOOBLE_URL, json=payload, timeout=20)
        resp.raise_for_status()
        return resp.json().get("jobs", [])
    except Exception as exc:
        print(f"[WARN] Jooble query failed for '{keywords}': {exc}")
        return []


def insert_into_d1(job: dict) -> bool:
    sql = """
    INSERT INTO jobs (
        id, title, company, municipality, sector, employment_type,
        visa_status, salary_qar_min, salary_qar_max, source_portal,
        apply_url, posted_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
        posted_at = excluded.posted_at,
        apply_url = excluded.apply_url;
    """
    params = [
        job["id"],
        job["title"],
        job["company"],
        job["municipality"],
        job["sector"],
        job["employment_type"],
        job["visa_status"],
        job["salary_qar_min"],
        job["salary_qar_max"],
        job["source_portal"],
        job["apply_url"],
        job["posted_at"],
    ]

    headers = {
        "Authorization": f"Bearer {CF_API_TOKEN}",
        "Content-Type": "application/json",
    }
    resp = requests.post(D1_QUERY_URL, headers=headers, json={"sql": sql, "params": params}, timeout=15)
    data = resp.json()
    if not data.get("success"):
        print(f"[ERROR] D1 insert failed for {job['title']}: {data.get('errors')}")
        return False
    return True


def main():
    # Search batches covering major Qatar job categories (uses only 6 of 100 daily free API calls)
    search_batches = [
        ("Software Engineer OR Developer OR IT", "IT"),
        ("Oil Gas OR Petroleum OR Instrumentation", "Oil & Gas"),
        ("Nurse OR Doctor OR Pharmacist", "Healthcare"),
        ("Civil Engineer OR Architect OR MEP", "Construction & Engineering"),
        ("Hotel OR Chef OR Hospitality", "Hospitality & Tourism"),
        ("Accountant OR Sales OR Admin", "Banking & Finance"),
    ]

    seen_ids = set()
    inserted_count = 0

    for query_terms, fallback_sector in search_batches:
        print(f"Fetching Qatar jobs for: {query_terms}")
        raw_jobs = fetch_from_jooble(query_terms, page=1)

        for item in raw_jobs:
            title = (item.get("title") or "").strip()
            link = (item.get("link") or "").strip()
            if not title or not link:
                continue

            company = (item.get("company") or "Confidential Employer").strip()
            location = item.get("location") or ""
            snippet = item.get("snippet") or ""
            combined_text = f"{title} {location} {snippet}"

            job_id = make_job_id(title, company, link)
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            sal_min, sal_max = parse_salary_qar(item.get("salary") or "")
            posted_at = item.get("updated") or datetime.now(timezone.utc).isoformat()

            normalized_job = {
                "id": job_id,
                "title": title,
                "company": company,
                "municipality": detect_municipality(f"{location} {snippet}"),
                "sector": detect_sector(combined_text, fallback_sector),
                "employment_type": item.get("type") or "Full-time",
                "visa_status": detect_visa_status(combined_text),
                "salary_qar_min": sal_min,
                "salary_qar_max": sal_max,
                "source_portal": item.get("source") or "Jooble",
                "apply_url": link,
                "posted_at": posted_at,
            }

            if insert_into_d1(normalized_job):
                inserted_count += 1

    print(f"Done! Upserted {inserted_count} Qatar vacancies into Cloudflare D1.")


if __name__ == "__main__":
    main()
