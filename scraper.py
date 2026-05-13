"""
CHEF_COMPLAN scraper — comPlan Pensionskasse

Responsibility: DOWNLOAD ONLY.
  Fetches the latest "Rapport annuel (en allemand) YYYY" PDF
  from https://www.pk-complan.ch/fr/publications and saves to downloads/.

Source: https://www.pk-complan.ch/fr/publications#rapports

Usage:
  cd CHEF_COMPLAN
  python -c "import scraper; print(scraper.fetch_data())"
"""

import os
import re
import warnings
from datetime import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

PAGE_URL = "https://www.pk-complan.ch/fr/publications"


def _find_latest_pdf_url() -> str:
    """
    Scan PAGE_URL for 'Rapport annuel (en allemand)YYYY' links.
    Returns the absolute URL of the highest-year annual report PDF.
    """
    warnings.filterwarnings("ignore")
    resp = requests.get(PAGE_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30, verify=False)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    candidates = []
    for a in soup.find_all("a", href=True):
        text = a.get_text(strip=True)
        href = a["href"]
        # Match annual report links: text contains "rapport annuel" + "allemand"
        if "rapport annuel" in text.lower() and "allemand" in text.lower():
            m = re.search(r"20\d{2}", text)
            year = int(m.group()) if m else 0
            full_url = urljoin(PAGE_URL, href)
            candidates.append((year, full_url))

    if not candidates:
        raise RuntimeError("[scraper] No 'Rapport annuel (en allemand)' PDF links found on page")

    candidates.sort(reverse=True)
    best_year, best_url = candidates[0]
    print(f"[scraper] Found {len(candidates)} annual report link(s), latest year: {best_year}")
    return best_url


def fetch_data(downloads_dir: str = "downloads") -> str:
    """
    Download the latest COMPLAN annual report PDF.
    Saves to downloads_dir and returns the absolute file path.
    """
    warnings.filterwarnings("ignore")
    os.makedirs(downloads_dir, exist_ok=True)
    abs_dir = os.path.abspath(downloads_dir)

    pdf_url = _find_latest_pdf_url()
    print(f"[scraper] PDF URL: {pdf_url}")

    year_match = re.search(r"20\d{2}", pdf_url)
    year = year_match.group() if year_match else datetime.utcnow().strftime("%Y")
    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    filename = os.path.join(abs_dir, f"complan_jahresbericht_{year}_{timestamp}.pdf")

    resp = requests.get(pdf_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=60, verify=False)
    if resp.status_code != 200:
        raise RuntimeError(f"[scraper] Download failed: HTTP {resp.status_code}")

    with open(filename, "wb") as f:
        f.write(resp.content)
    print(f"[scraper] Saved: {filename} ({len(resp.content):,} bytes)")
    return filename
