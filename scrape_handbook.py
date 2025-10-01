#!/usr/bin/env python3
"""
Scrape the Handbook of Biological Statistics into local Markdown files.

- Respects robots.txt
- Uses a friendly User-Agent
- Retries with backoff on transient errors
- Converts HTML → Markdown (markdownify if available; otherwise plain text)
- Extracts a "Last revised" date when present
- Writes clean YAML front-matter + an attribution banner
"""

from __future__ import annotations

import re
import time
import json
import random
import datetime as dt
from pathlib import Path
from typing import List, Dict, Optional
from urllib.parse import urljoin, urlparse
import urllib.robotparser as robotparser

import requests
from bs4 import BeautifulSoup

try:
    # pip install markdownify
    from markdownify import markdownify as md
except Exception:
    md = None  # graceful fallback later

try:
    # pip install python-slugify
    from slugify import slugify
except Exception:
    # tiny fallback
    def slugify(s: str) -> str:
        s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
        s = re.sub(r"\s+", "-", s.strip())
        return s.lower()


BASE = "https://www.biostathandbook.com/"
DOMAIN = "biostathandbook.com"
INDEX_URL = BASE  # change if you have a more specific TOC page
OUT_DIR = Path("content/handbook")
BANNER = (
    "> **Source:** This page re-formats the original article for personal study. "
    "Please visit and cite the source: {{ source_url }}\n\n"
)
HEADERS = {
    "User-Agent": "AcademicScraper/1.0 (+https://example.org/contact) requests"
}
REQUEST_TIMEOUT = 20
RETRY_COUNT = 3
INITIAL_BACKOFF = 1.2  # seconds
POLITE_DELAY = (0.6, 1.1)  # randomized delay range between pages


def get_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    adapter = requests.adapters.HTTPAdapter(
        max_retries=requests.packages.urllib3.util.retry.Retry(
            total=RETRY_COUNT,
            backoff_factor=0.8,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "HEAD"],
        )
    )
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


session = get_session()


def can_fetch(url: str, user_agent: str = HEADERS["User-Agent"]) -> bool:
    rp = robotparser.RobotFileParser()
    rp.set_url(urljoin(BASE, "robots.txt"))
    try:
        rp.read()
    except Exception:
        # If robots.txt is unreachable, err on the safe side for non-index pages
        return url.rstrip("/").endswith("index.html") or url.rstrip("/") == BASE.rstrip("/")
    return rp.can_fetch(user_agent, url)


def to_markdown(html: str) -> str:
    """Convert HTML to Markdown (prefer markdownify, else plain text fallback)."""
    if md:
        return md(html, heading_style="ATX")
    # fallback: readable text
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)
    return text

def clean_html(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    # remove generally non-content areas
    for tag in soup.find_all(["nav", "header", "footer", "script", "style", "noscript"]):
        tag.decompose()
    # remove empty anchors or link-back elements
    for a in soup.find_all("a"):
        if not a.get_text(strip=True) and not a.find():
            a.unwrap()
    return str(soup)

def safe_frontmatter_value(s: str) -> str:
    # Escape double quotes for YAML string
    return s.replace('"', '\\"').strip()


def extract_toc(index_url: str) -> List[str]:
    if not can_fetch(index_url):
        raise RuntimeError(f"robots.txt disallows fetching {index_url}")

    r = session.get(index_url, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    # Heuristic: grab all local .html links on the domain
    seen = set()
    links: List[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "javascript:", "#")):
            continue
        full = href if href.startswith("http") else urljoin(index_url, href)
        parsed = urlparse(full)
        if parsed.netloc and not parsed.netloc.endswith(DOMAIN):
            continue
        if not parsed.path.lower().endswith(".html"):
            continue
        # de-frag
        if "#" in full:
            full = full.split("#", 1)[0]
        if full not in seen and can_fetch(full):
            seen.add(full)
            links.append(full)

    # keep homepage first if present
    links.sort()
    if index_url in links:
        links.remove(index_url)
        links.insert(0, index_url)
    return links


LAST_REVISED_RE = re.compile(
    r"""
    (?:
        [Ll]ast\s+(?:revised|updated|modified)\s*[:\-\s]*
      |
        [Uu]pdated\s*[:\-\s]*
    )
    (
        [A-Za-z]{3,9}\s+\d{1,2},\s*\d{4}   # e.g., March 3, 2021
      | \d{4}\-\d{2}\-\d{2}                # e.g., 2021-03-03
      | \d{1,2}/\d{1,2}/\d{2,4}            # e.g., 3/3/2021
    )
    """,
    re.VERBOSE,
)

def extract_article(url: str) -> Dict[str, str]:
    if not can_fetch(url):
        raise RuntimeError(f"robots.txt disallows fetching {url}")

    r = session.get(url, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    # Title
    title_tag = soup.find(["h1", "h2"])
    if not title_tag:
        title_tag = soup.title
    title = (title_tag.get_text(" ", strip=True) if title_tag else url).strip() or url

    # Body (clean + md)
    html_clean = clean_html(r.text)
    body_md = to_markdown(html_clean)
    body_md = re.sub(r"\n{3,}", "\n\n", body_md).strip()

    # Last revised
    last: Optional[str] = None
    m = LAST_REVISED_RE.search(body_md)
    if m:
        last = m.group(1)

    return {
        "title": title,
        "url": url,
        "last_revised": last or "unknown",
        "markdown": body_md,
    }


def write_markdown(item: Dict[str, str]) -> Dict[str, str]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    slug = slugify(item["title"]) or "lesson"
    path = OUT_DIR / f"{slug}.md"

    fm = [
        "---",
        f'title: "{safe_frontmatter_value(item["title"])}"',
        f"source_url: {item['url']}",
        "source_attribution: Handbook of Biological Statistics — John H. McDonald",
        f"last_revised: {item['last_revised']}",
        f"scraped_at: {dt.datetime.utcnow().isoformat(timespec='seconds')}Z",
        "---",
        "",
    ]
    path.write_text("\n".join(fm) + BANNER + item["markdown"], encoding="utf-8")
    return {"title": item["title"], "slug": slug, "url": item["url"]}



def main(limit: Optional[int] = 10) -> None:
    toc = extract_toc(INDEX_URL)
    if limit is not None:
        toc = toc[:limit]

    written: List[Dict[str, str]] = []
    for i, url in enumerate(toc, 1):
        print(f"[{i}/{len(toc)}] {url}")
        try:
            art = extract_article(url)
            rec = write_markdown(art)
            written.append(rec)
            # randomized polite delay
            time.sleep(random.uniform(*POLITE_DELAY))
        except Exception as e:
            print(" ! error:", e)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "index.json").write_text(json.dumps(written, indent=2), encoding="utf-8")
    print(f"Wrote {len(written)} markdown files to {OUT_DIR.resolve()}.")


if __name__ == "__main__":
    # start with 10 to validate
    main(limit=10)
