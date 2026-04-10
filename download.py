#!/usr/bin/env python3
"""Substack Archive Downloader — download full archives as PDF and/or EPUB."""

import argparse
import csv
import re
import sys
import time
import shutil
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import json
import requests
import rookiepy
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup
from ebooklib import epub

try:
    import yt_dlp
    HAS_YT_DLP = True
except ImportError:
    HAS_YT_DLP = False

try:
    import markdownify as md_lib
    HAS_MARKDOWNIFY = True
except ImportError:
    HAS_MARKDOWNIFY = False


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Restart the browser every N articles to prevent memory leaks / crashes
BROWSER_RESTART_INTERVAL = 75

# Minimum valid file sizes — anything smaller is likely a rate-limit error page
MIN_VALID_PDF_SIZE = 10_000   # 10 KB — real articles are much larger
MIN_VALID_EPUB_SIZE = 5_500   # 5.5 KB — smallest legit EPUBs are ~4.5 KB but rate-limit ones don't exist
MIN_VALID_AUDIO_SIZE = 10_000  # 10 KB — real audio files are much larger

# The exact size of a "Too Many Requests" error PDF from Chromium
RATE_LIMIT_PDF_SIZE = 6331

# Rate limiting — delays in seconds
BASE_ARTICLE_DELAY = 1.0       # delay between articles
RATE_LIMIT_BACKOFF_BASE = 10   # initial backoff when rate limited
MAX_ARTICLE_RETRIES = 3        # retries per article on rate limit

# Watchdog: if no article completes in this many seconds, restart the browser
WATCHDOG_TIMEOUT = 300  # 5 minutes

# Per-publication subprocess timeout (seconds)
PUB_SUBPROCESS_TIMEOUT = 7200  # 2 hours


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def sanitize_filename(name: str, max_len: int = 100) -> str:
    """Remove filesystem-unsafe characters and truncate."""
    name = re.sub(r'[/\\:*?"<>|]', "", name)
    name = name.strip(". ")
    if len(name) > max_len:
        name = name[:max_len].rstrip(". ")
    return name


def extract_subdomain(url: str) -> str:
    """Extract the subdomain from a Substack URL (e.g. 'samkriss')."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    # Handle custom domains: if not *.substack.com, use full hostname
    if host.endswith(".substack.com"):
        return host.split(".")[0]
    if host.startswith("www."):
        host = host[4:]
    return host.replace(".", "_")


def get_substack_cookies() -> list[dict]:
    """Extract Substack cookies from Chrome using rookiepy."""
    try:
        cookies = rookiepy.chrome([".substack.com"])
    except Exception as e:
        print(f"Error extracting cookies: {e}")
        print("Make sure Chrome is fully quit (not just backgrounded) and that")
        print("you are logged into Substack in Chrome.")
        sys.exit(1)

    if not cookies:
        print("No Substack cookies found in Chrome.")
        print("Make sure you are logged into Substack in Chrome, then fully quit Chrome and retry.")
        sys.exit(1)

    return cookies


def cookies_as_request_dict(cookies: list[dict]) -> dict[str, str]:
    """Convert rookiepy cookie list to a {name: value} dict for requests."""
    return {c["name"]: c["value"] for c in cookies}


def cookies_for_playwright(cookies: list[dict]) -> list[dict]:
    """Convert rookiepy cookies into Playwright-compatible format."""
    pw_cookies = []
    for c in cookies:
        pc = {
            "name": c["name"],
            "value": c["value"],
            "domain": c.get("domain", ".substack.com"),
            "path": c.get("path", "/"),
        }
        if c.get("expires"):
            pc["expires"] = c["expires"]
        if c.get("secure"):
            pc["secure"] = True
            pc["sameSite"] = "None"
        pw_cookies.append(pc)
    return pw_cookies


def validate_pdf(path: Path) -> bool:
    """Check if a PDF file contains real content (not a rate-limit error page).
    Returns True if valid, False if corrupt/rate-limited."""
    if not path.exists():
        return False
    size = path.stat().st_size
    if size == RATE_LIMIT_PDF_SIZE:
        return False
    if size < MIN_VALID_PDF_SIZE:
        # Read first bytes to check for error indicators
        try:
            with open(path, "rb") as f:
                content = f.read(2000)
                text = content.decode("latin-1", errors="ignore")
                if "Too Many Requests" in text or "Rate limit" in text:
                    return False
        except Exception:
            pass
    return size > 0


def validate_epub(path: Path) -> bool:
    """Check if an EPUB file contains real content."""
    if not path.exists():
        return False
    return path.stat().st_size > 0


def is_page_rate_limited(page) -> bool:
    """Check if the current page is showing a rate-limit error."""
    try:
        body_text = page.inner_text("body")
        if body_text and "Too Many Requests" in body_text[:200]:
            return True
    except Exception:
        pass
    return False


def is_substack_publication(url: str, cookies: dict[str, str]) -> bool:
    """Check if a URL is a Substack publication by probing its archive API."""
    max_retries = 3
    for attempt in range(max_retries):
        try:
            resp = requests.get(
                f"{url.rstrip('/')}/api/v1/archive",
                params={"sort": "new", "offset": 0, "limit": 1},
                cookies=cookies,
                timeout=10,
            )
            if resp.status_code == 429 and attempt < max_retries - 1:
                time.sleep((2 ** attempt) * 2)  # 2s, 4s
                continue
            return resp.status_code == 200 and isinstance(resp.json(), list)
        except Exception:
            return False
    return False


# ---------------------------------------------------------------------------
# CSV bookkeeping
# ---------------------------------------------------------------------------

CSV_COLUMNS = [
    "publication", "post_id", "title", "slug", "url", "post_date",
    "author", "audience", "category", "formats_downloaded",
    "download_date", "last_checked",
]


def load_csv(path: Path) -> dict[tuple[str, str], dict]:
    """Load archive_index.csv into a dict keyed by (publication, post_id)."""
    records: dict[tuple[str, str], dict] = {}
    if not path.exists():
        return records
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            key = (row["publication"], row["post_id"])
            records[key] = row
    return records


def save_csv(path: Path, records: dict[tuple[str, str], dict]) -> None:
    """Write all records to archive_index.csv."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for row in records.values():
            writer.writerow(row)


def upsert_record(records: dict[tuple[str, str], dict], record: dict) -> None:
    """Insert or update a record by (publication, post_id) key."""
    key = (record["publication"], record["post_id"])
    if key in records:
        existing = records[key]
        for k, v in record.items():
            if v:  # Only overwrite with non-empty values
                existing[k] = v
    else:
        records[key] = record


# ---------------------------------------------------------------------------
# SQLite index
# ---------------------------------------------------------------------------

DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS archive (
    publication     TEXT NOT NULL,
    post_id         TEXT NOT NULL,
    title           TEXT,
    slug            TEXT,
    url             TEXT,
    post_date       TEXT,
    author          TEXT,
    audience        TEXT,
    category        TEXT,
    formats_downloaded TEXT,
    download_date   TEXT,
    last_checked    TEXT,
    PRIMARY KEY (publication, post_id)
);
CREATE INDEX IF NOT EXISTS idx_pub ON archive (publication);
"""


def open_db(path: Path) -> sqlite3.Connection:
    """Open (or create) the SQLite archive database with WAL mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(DB_SCHEMA)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    return conn


def load_db(path: Path) -> dict[tuple[str, str], dict]:
    """Load archive_index.db into a dict keyed by (publication, post_id)."""
    if not path.exists():
        return {}
    conn = open_db(path)
    rows = conn.execute("SELECT * FROM archive").fetchall()
    conn.close()
    return {(r["publication"], r["post_id"]): dict(r) for r in rows}


def save_db_record(path: Path, record: dict) -> None:
    """Upsert a single record into the SQLite database (thread-safe)."""
    conn = open_db(path)
    cols = CSV_COLUMNS
    placeholders = ", ".join("?" * len(cols))
    col_names = ", ".join(cols)
    update_clause = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("publication", "post_id"))
    values = [record.get(c, "") for c in cols]
    conn.execute(
        f"INSERT INTO archive ({col_names}) VALUES ({placeholders}) "
        f"ON CONFLICT(publication, post_id) DO UPDATE SET {update_clause}",
        values,
    )
    conn.commit()
    conn.close()


def migrate_csv_to_db(csv_path: Path, db_path: Path) -> int:
    """Migrate archive_index.csv to archive_index.db. Returns migrated row count."""
    records = load_csv(csv_path)
    conn = open_db(db_path)
    count = 0
    for record in records.values():
        cols = CSV_COLUMNS
        placeholders = ", ".join("?" * len(cols))
        col_names = ", ".join(cols)
        update_clause = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("publication", "post_id"))
        values = [record.get(c, "") for c in cols]
        conn.execute(
            f"INSERT INTO archive ({col_names}) VALUES ({placeholders}) "
            f"ON CONFLICT(publication, post_id) DO UPDATE SET {update_clause}",
            values,
        )
        count += 1
    conn.commit()
    conn.close()
    return count


# ---------------------------------------------------------------------------
# Category detection
# ---------------------------------------------------------------------------

def classify_article(page, audience: str) -> str:
    """Classify an article as 'free', 'paid', or 'preview'.

    page: a Playwright page already navigated to the article URL
    audience: the 'audience' field from the archive API ('everyone' or 'only_paid')

    Uses multiple detection strategies. Safe failure mode: if uncertain,
    returns 'preview' rather than 'paid'.
    """
    if audience == "everyone":
        return "free"

    # Strategy 1: Legacy selector
    try:
        if page.query_selector('[data-testid="paywall"]'):
            return "preview"
    except Exception:
        pass

    # Strategy 2: Paywall text phrases
    try:
        body_text = page.inner_text("body")
        paywall_phrases = [
            "Subscribe to continue",
            "This post is for paid subscribers",
            "Already a paid subscriber?",
            "This post is for paying subscribers",
            "Upgrade to paid",
            "Subscribe to read",
            "This content is for paid subscribers",
        ]
        for phrase in paywall_phrases:
            if phrase.lower() in body_text.lower():
                return "preview"
    except Exception:
        pass

    # Strategy 3: CSS selector battery
    try:
        paywall_selectors = [
            '[class*="paywall"]',
            '[class*="gate"]',
            ".subscription-widget-wrap",
            ".paywall-fade",
            '[class*="truncated"]',
            '[class*="blurred-content"]',
            '[class*="paywall-bar"]',
        ]
        for selector in paywall_selectors:
            if page.query_selector(selector):
                return "preview"
    except Exception:
        pass

    # Strategy 4: Content length heuristic
    try:
        article_body = page.query_selector(".body.markup, .post-content, article")
        if article_body:
            text = article_body.inner_text()
            if len(text.strip()) < 400:
                return "preview"
    except Exception:
        pass

    return "paid"


def classify_without_page(audience: str) -> str:
    """Classify when we know audience is 'everyone' (no page visit needed)."""
    if audience == "everyone":
        return "free"
    return None  # Need a page visit to determine paid vs preview


# ---------------------------------------------------------------------------
# Archive fetching
# ---------------------------------------------------------------------------

def fetch_archive(base_url: str, cookies: dict[str, str]) -> list[dict]:
    """Fetch all posts from a Substack publication's archive API with retry logic."""
    base_url = base_url.rstrip("/")
    api_url = f"{base_url}/api/v1/archive"
    posts = []
    offset = 0
    limit = 50

    while True:
        params = {"sort": "new", "offset": offset, "limit": limit}

        # Retry with exponential backoff for rate limits
        max_retries = 5
        for attempt in range(max_retries):
            try:
                resp = requests.get(api_url, params=params, cookies=cookies, timeout=15)
                resp.raise_for_status()
                break
            except requests.exceptions.HTTPError as e:
                if e.response.status_code == 429:  # Too Many Requests
                    if attempt < max_retries - 1:
                        wait_time = (2 ** attempt) * 3  # Exponential backoff: 3s, 6s, 12s, 24s, 48s
                        print(f"  Rate limited, waiting {wait_time}s before retry {attempt + 2}/{max_retries}...")
                        time.sleep(wait_time)
                    else:
                        raise
                else:
                    raise

        batch = resp.json()
        if not batch:
            break
        posts.extend(batch)
        print(f"  Fetched {len(posts)} posts so far...")
        offset += limit
        time.sleep(2)  # Polite delay between pagination requests

    return posts


# ---------------------------------------------------------------------------
# EPUB generation
# ---------------------------------------------------------------------------

def _collect_img_urls(img) -> list[str]:
    """Return ordered list of URLs to try for an img tag (S3 first, then CDN)."""
    urls = []
    data_attrs = img.get("data-attrs")
    if data_attrs:
        try:
            attrs = json.loads(data_attrs)
            s3_src = attrs.get("src")
            if s3_src:
                urls.append(s3_src)
        except (json.JSONDecodeError, TypeError):
            pass
    cdn_src = img.get("src")
    if cdn_src and cdn_src not in urls:
        urls.append(cdn_src)
    return [("https:" + u if u.startswith("//") else u) for u in urls]


def _fetch_image(urls_to_try: list[str], req_cookies: dict[str, str]) -> tuple[bytes, str] | None:
    """Download an image, trying each URL in order. Returns (content, content_type) or None."""
    img_headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }
    for src in urls_to_try:
        try:
            resp = requests.get(src, cookies=req_cookies, headers=img_headers, timeout=15)
            resp.raise_for_status()
            return resp.content, resp.headers.get("content-type", "image/jpeg")
        except Exception:
            continue
    return None


def build_epub(post: dict, html_content: str, output_path: Path, req_cookies: dict[str, str],
               embed_images: bool = True):
    """Build an EPUB file from a post's HTML content."""
    book = epub.EpubBook()

    title = post.get("title", "Untitled")
    author = post.get("publishedBylines", [{}])
    author_name = author[0].get("name", "Unknown") if author else "Unknown"
    post_date = post.get("post_date", "")

    book.set_identifier(str(post.get("id", title)))
    book.set_title(title)
    book.set_language("en")
    book.add_author(author_name)
    if post_date:
        book.add_metadata("DC", "date", post_date[:10])

    # Parse and clean HTML for EPUB compatibility
    soup = BeautifulSoup(html_content, "html.parser")

    # Remove <source> tags (EPUB doesn't support <picture>/<source>)
    for source in soup.find_all("source"):
        source.decompose()

    # Unwrap <picture> tags — keep the inner <img>, drop the <picture> wrapper
    for picture in soup.find_all("picture"):
        picture.unwrap()

    # Remove non-content images (avatars, UI chrome)
    for img in soup.find_all("img"):
        classes = " ".join(img.get("class", []))
        if "object-fit-cover" in classes:
            img.decompose()

    imgs = soup.find_all("img")

    if embed_images and imgs:
        # Collect URLs for all images
        img_url_lists = [_collect_img_urls(img) for img in imgs]

        # Download all images in parallel
        with ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(
                lambda urls: _fetch_image(urls, req_cookies) if urls else None,
                img_url_lists,
            ))

        for image_count, (img, urls_to_try, result) in enumerate(zip(imgs, img_url_lists, results)):
            if not urls_to_try:
                continue
            if result is None:
                print(f"  Warning: failed to embed image ({urls_to_try[0][:80]})")
                img.decompose()
                continue

            content, content_type = result
            ext = content_type.split("/")[-1].split(";")[0]
            if ext not in ("jpeg", "jpg", "png", "gif", "webp", "svg+xml"):
                ext = "jpeg"
            img_filename = f"image_{image_count}.{ext}"
            img_item = epub.EpubImage()
            img_item.file_name = f"images/{img_filename}"
            img_item.media_type = content_type
            img_item.content = content
            book.add_item(img_item)

            new_attrs = {"src": f"images/{img_filename}"}
            if img.get("alt"):
                new_attrs["alt"] = img["alt"]
            img.attrs = new_attrs
    elif not embed_images:
        # Slim mode: keep CDN URLs as-is, just clean up attrs
        for img in imgs:
            urls = _collect_img_urls(img)
            if urls:
                new_attrs = {"src": urls[0]}
                if img.get("alt"):
                    new_attrs["alt"] = img["alt"]
                img.attrs = new_attrs

    chapter = epub.EpubHtml(title=title, file_name="content.xhtml", lang="en")
    chapter.content = f"<h1>{title}</h1>\n{str(soup)}"
    book.add_item(chapter)

    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", chapter]
    book.toc = [epub.Link("content.xhtml", title, "content")]

    epub.write_epub(str(output_path), book)


# ---------------------------------------------------------------------------
# Post content fetching via API (avoids Playwright for epub/json/markdown)
# ---------------------------------------------------------------------------

def fetch_post_body_html(pub_url: str, slug: str, req_cookies: dict[str, str]) -> str | None:
    """Fetch the full body_html for a single post via the Substack JSON API.

    This is much lighter than a Playwright page visit and not subject to
    browser-based bot detection. Returns None on failure.
    """
    pub_url = pub_url.rstrip("/")
    api_url = f"{pub_url}/api/v1/posts/{slug}"
    max_retries = 5
    for attempt in range(max_retries):
        try:
            # Proactive polite delay — avoids triggering rate limits in the first place
            time.sleep(0.8)
            resp = requests.get(api_url, cookies=req_cookies, timeout=20)
            if resp.status_code == 429:
                wait = (2 ** attempt) * 10  # 10s, 20s, 40s, 80s, 160s
                print(f"  API rate limited, waiting {wait}s...")
                time.sleep(wait)
                continue
            if resp.status_code == 200:
                data = resp.json()
                return data.get("body_html") or data.get("body_html_draft") or None
            return None
        except Exception:
            return None
    return None


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------

def detect_audio_urls(page) -> list[str]:
    """Inspect the live Playwright page DOM for audio URLs."""
    urls = []
    selectors = [
        "audio source",
        "audio[src]",
        "[class*='audio'] source",
        "[class*='player'] source",
        "[data-component*='Audio'] source",
    ]
    base_url = page.url.split("/p/")[0] if "/p/" in page.url else page.url.rstrip("/")
    for sel in selectors:
        for el in page.query_selector_all(sel):
            src = el.get_attribute("src")
            if src and src not in urls:
                # Resolve relative URLs
                if src.startswith("/"):
                    src = base_url + src
                urls.append(src)
    return urls


def download_audio(url: str, output_path: Path, req_cookies: dict) -> bool:
    """Download audio from *url* to *output_path*. Returns True on success."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Strategy 1: yt-dlp (handles HLS, DASH, and direct URLs)
    if HAS_YT_DLP:
        try:
            ydl_opts = {
                "format": "bestaudio/best",
                "outtmpl": str(output_path.with_suffix(".%(ext)s")),
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
            }
            # Only add ffmpeg postprocessor if ffmpeg is available
            if shutil.which("ffmpeg"):
                ydl_opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }]
            if req_cookies:
                import http.cookiejar
                jar = http.cookiejar.MozillaCookieJar()
                for name, value in req_cookies.items():
                    cookie = http.cookiejar.Cookie(
                        version=0, name=name, value=value,
                        port=None, port_specified=False,
                        domain=".substack.com", domain_specified=True,
                        domain_initial_dot=True,
                        path="/", path_specified=True,
                        secure=True, expires=None, discard=True,
                        comment=None, comment_url=None, rest={},
                    )
                    jar.set_cookie(cookie)
                ydl_opts["cookiejar"] = jar

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            # yt-dlp may produce a different extension; find the actual file
            for ext in (".mp3", ".m4a", ".opus", ".ogg", ".wav"):
                candidate = output_path.with_suffix(ext)
                if candidate.exists() and candidate.stat().st_size >= MIN_VALID_AUDIO_SIZE:
                    if candidate != output_path:
                        candidate.rename(output_path)
                    return True
        except Exception:
            pass  # fall through to direct download

    # Strategy 2: direct HTTP download
    try:
        resp = requests.get(url, cookies=req_cookies, stream=True, timeout=120)
        resp.raise_for_status()
        ct = resp.headers.get("content-type", "")
        # Determine extension from content-type or URL
        ext = ".mp3"
        if "audio/mp4" in ct or "audio/m4a" in ct:
            ext = ".m4a"
        elif "audio/ogg" in ct:
            ext = ".ogg"
        elif "audio/wav" in ct:
            ext = ".wav"
        else:
            for e in (".mp3", ".m4a", ".ogg", ".wav"):
                if e in url:
                    ext = e
                    break

        dest = output_path.with_suffix(ext)
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)

        if dest.stat().st_size < MIN_VALID_AUDIO_SIZE:
            dest.unlink(missing_ok=True)
            return False

        if dest != output_path:
            dest.rename(output_path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Single publication download
# ---------------------------------------------------------------------------

def _build_json(post: dict, body_html: str, category: str, output_path: Path):
    """Write a JSON export file for a post."""
    author = post.get("publishedBylines", [{}])
    author_name = author[0].get("name", "Unknown") if author else "Unknown"
    post_date = (post.get("post_date") or "")[:10]

    soup = BeautifulSoup(body_html, "html.parser")
    content_text = soup.get_text(separator="\n", strip=True)

    data = {
        "id": post.get("id"),
        "title": post.get("title", "Untitled"),
        "slug": post.get("slug", ""),
        "url": post.get("canonical_url", ""),
        "post_date": post_date,
        "author": author_name,
        "audience": post.get("audience", ""),
        "category": category,
        "subtitle": post.get("subtitle", ""),
        "description": post.get("description", ""),
        "wordcount": post.get("wordcount") or len(content_text.split()),
        "content_html": body_html,
        "content_text": content_text,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _build_markdown(post: dict, body_html: str, category: str, output_path: Path):
    """Write a Markdown export file with YAML frontmatter."""
    if not HAS_MARKDOWNIFY:
        print("  Warning: markdownify not installed; skipping markdown. Run: pip install markdownify")
        return

    author = post.get("publishedBylines", [{}])
    author_name = author[0].get("name", "Unknown") if author else "Unknown"
    post_date = (post.get("post_date") or "")[:10]
    title = post.get("title", "Untitled")
    url = post.get("canonical_url", "")
    audience = post.get("audience", "")

    markdown_body = md_lib.markdownify(body_html, heading_style="ATX", bullets="-")

    # Escape any quotes in title for YAML safety
    title_escaped = title.replace('"', '\\"')
    frontmatter = f"""---
title: "{title_escaped}"
author: "{author_name}"
date: "{post_date}"
url: "{url}"
audience: "{audience}"
category: "{category}"
---

"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(frontmatter + markdown_body)


def _setup_playwright_context(pub_url: str, cookies_list: list[dict], playwright):
    """Create a Playwright browser context with cookies for a publication.

    Includes retry logic so a single browser launch failure doesn't crash the run.
    """
    max_retries = 3
    for attempt in range(max_retries):
        try:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context()
            pw_cookies = cookies_for_playwright(cookies_list)
            parsed_pub = urlparse(pub_url)
            if not parsed_pub.hostname.endswith(".substack.com"):
                cookie_domain = parsed_pub.hostname
                if cookie_domain.startswith("www."):
                    cookie_domain = cookie_domain[4:]
                for c in cookies_list:
                    pc = {
                        "name": c["name"],
                        "value": c["value"],
                        "domain": f".{cookie_domain}",
                        "path": c.get("path", "/"),
                    }
                    if c.get("expires"):
                        pc["expires"] = c["expires"]
                    pc["sameSite"] = "None"
                    pw_cookies.append(pc)
            context.add_cookies(pw_cookies)
            return browser, context
        except Exception as e:
            if attempt < max_retries - 1:
                wait = (attempt + 1) * 5
                print(f"  Browser launch failed ({e}), retrying in {wait}s...")
                time.sleep(wait)
                # Try to kill stale browser
                try:
                    browser.close()
                except Exception:
                    pass
            else:
                raise


def download_publication(
    pub_url: str,
    cookies_list: list[dict],
    req_cookies: dict[str, str],
    formats: list[str],
    downloads_dir: Path,
    overwrite: bool = False,
    batch_mode: bool = False,
    auto_confirm: bool = False,
    csv_records: dict | None = None,
    embed_images: bool = True,
    **kwargs,
) -> dict:
    """Download all posts from a single publication. Returns a stats dict."""
    pub_url = pub_url.rstrip("/")
    subdomain = extract_subdomain(pub_url)
    out_dir = downloads_dir / subdomain

    db_path = downloads_dir / "archive_index.db"
    csv_path = downloads_dir / "archive_index.csv"

    # Use SQLite as primary index; fall back to CSV for legacy compatibility
    if csv_records is None:
        if db_path.exists():
            csv_records = load_db(db_path)
        else:
            csv_records = load_csv(csv_path)

    stats = {"publication": subdomain, "downloaded": 0, "skipped_posts": 0, "failures": [],
             "formats_saved": {}}

    # Handle existing directory
    if out_dir.exists():
        if overwrite:
            print(f"Overwriting {subdomain} (removing all existing files)...")
            shutil.rmtree(out_dir)
        elif not batch_mode and not auto_confirm:
            answer = input(f'"{out_dir}" already exists. Continue and skip existing posts? (y/n): ').strip().lower()
            if answer != "y":
                print("Exiting.")
                sys.exit(0)
        else:
            print(f"Resuming {subdomain} (skipping already-downloaded posts)...")

    out_dir.mkdir(parents=True, exist_ok=True)

    # Fetch archive
    print(f"\nFetching archive for {subdomain}...")
    try:
        posts = fetch_archive(pub_url, req_cookies)
    except Exception as e:
        print(f"Error fetching archive for {subdomain}: {e}")
        stats["failures"].append(("archive", str(e)))
        return stats

    if not posts:
        print(f"No posts found for {subdomain}.")
        return stats

    total = len(posts)
    print(f"Found {total} posts.\n")

    need_pdf = "pdf" in formats
    need_epub = "epub" in formats
    need_json = "json" in formats
    need_audio = "audio" in formats
    need_markdown = "markdown" in formats
    now_iso = datetime.now(timezone.utc).isoformat()
    revalidate = kwargs.get("revalidate", False)

    # Adaptive delay — increases when rate limits are hit
    current_delay = BASE_ARTICLE_DELAY
    articles_since_restart = 0

    with sync_playwright() as p:
        browser, context = _setup_playwright_context(pub_url, cookies_list, p)

        # Watchdog: restart browser if no article completes in WATCHDOG_TIMEOUT seconds
        _last_completion = [time.time()]
        _watchdog_active = [True]

        def _watchdog_fn():
            while _watchdog_active[0]:
                time.sleep(30)
                if not _watchdog_active[0]:
                    break
                if time.time() - _last_completion[0] > WATCHDOG_TIMEOUT:
                    print(f"  Watchdog: no article completed in {WATCHDOG_TIMEOUT}s, restarting browser...")
                    restart_browser()
                    _last_completion[0] = time.time()

        _watchdog = threading.Thread(target=_watchdog_fn, daemon=True)
        _watchdog.start()

        def restart_browser():
            nonlocal browser, context, articles_since_restart
            try:
                browser.close()
            except Exception:
                pass
            time.sleep(2)
            browser, context = _setup_playwright_context(pub_url, cookies_list, p)
            articles_since_restart = 0

        for i, post in enumerate(posts, 1):
            title = post.get("title", "Untitled")
            slug = post.get("slug", "")
            post_date = (post.get("post_date") or "")[:10]
            canonical = post.get("canonical_url") or f"{pub_url}/p/{slug}"
            audience = post.get("audience", "everyone")
            post_id = str(post.get("id", ""))
            author = post.get("publishedBylines", [{}])
            author_name = author[0].get("name", "Unknown") if author else "Unknown"

            safe_title = sanitize_filename(title)
            basename = f"{post_date} - {safe_title}" if post_date else safe_title

            # Check which formats already exist (and are valid)
            pdf_path = out_dir / f"{basename}.pdf"
            epub_path = out_dir / f"{basename}.epub"
            json_path = out_dir / f"{basename}.json"
            audio_path = out_dir / f"{basename}.mp3"

            md_path = out_dir / f"{basename}.md"

            pdf_exists = pdf_path.exists() if need_pdf else True
            epub_exists = epub_path.exists() if need_epub else True
            json_exists = json_path.exists() if need_json else True
            audio_exists = audio_path.exists() if need_audio else True
            md_exists = md_path.exists() if need_markdown else True

            # In revalidate mode, treat invalid files as non-existent
            if revalidate and pdf_exists and need_pdf and not validate_pdf(pdf_path):
                print(f"[{i}/{total}] Removing invalid PDF: {basename}.pdf")
                pdf_path.unlink()
                pdf_exists = False
            if revalidate and epub_exists and need_epub and not validate_epub(epub_path):
                print(f"[{i}/{total}] Removing invalid EPUB: {basename}.epub")
                epub_path.unlink()
                epub_exists = False

            csv_key = (subdomain, post_id)
            existing_record = csv_records.get(csv_key)

            if not overwrite and pdf_exists and epub_exists and json_exists and audio_exists and md_exists:
                # Skipped — but still ensure DB entry exists
                if not existing_record:
                    category = classify_without_page(audience)
                    if category is None:
                        # Need a page visit to classify paid vs preview
                        page = context.new_page()
                        page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                        category = classify_article(page, audience)
                        page.close()
                    # Determine which formats are on disk
                    existing_formats = []
                    if (out_dir / f"{basename}.pdf").exists():
                        existing_formats.append("pdf")
                    if (out_dir / f"{basename}.epub").exists():
                        existing_formats.append("epub")
                    if (out_dir / f"{basename}.json").exists():
                        existing_formats.append("json")
                    if (out_dir / f"{basename}.mp3").exists():
                        existing_formats.append("audio")
                    if (out_dir / f"{basename}.md").exists():
                        existing_formats.append("markdown")
                    rec = {
                        "publication": subdomain, "post_id": post_id, "title": title,
                        "slug": slug, "url": canonical, "post_date": post_date,
                        "author": author_name, "audience": audience, "category": category,
                        "formats_downloaded": ",".join(existing_formats),
                        "download_date": now_iso, "last_checked": now_iso,
                    }
                    upsert_record(csv_records, rec)
                    save_db_record(db_path, rec)
                print(f"[{i}/{total}] Skipping (already exists): {basename}")
                stats["skipped_posts"] += 1
                continue

            # Periodically restart browser to prevent memory leaks
            articles_since_restart += 1
            if articles_since_restart >= BROWSER_RESTART_INTERVAL:
                print(f"[{i}/{total}] Restarting browser (every {BROWSER_RESTART_INTERVAL} articles)...")
                restart_browser()

            # Retry loop for rate limiting
            for attempt in range(MAX_ARTICLE_RETRIES):
                try:
                    body_html = None
                    category = None
                    formats_saved = []
                    page_opened = False
                    page = None
                    rate_limited = False
                    captured_audio_urls = []

                    def _on_response(response):
                        ct = response.headers.get("content-type", "")
                        rurl = response.url
                        if "audio/" in ct or any(rurl.endswith(e) for e in (".mp3", ".m4a", ".wav", ".ogg")):
                            captured_audio_urls.append(rurl)

                    # PDF — requires a page visit
                    if need_pdf and (overwrite or not pdf_exists):
                        page = context.new_page()
                        if need_audio:
                            page.on("response", _on_response)
                        page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                        page_opened = True

                        # Check for rate limiting before saving
                        if is_page_rate_limited(page):
                            rate_limited = True
                            page.close()
                            page = None
                            page_opened = False
                            raise Exception("rate limited by Substack")

                        # Classify while we have the page open
                        category = classify_article(page, audience)
                        page.pdf(path=str(pdf_path), format="A4", print_background=True)

                        # Validate the saved PDF
                        if not validate_pdf(pdf_path):
                            pdf_path.unlink(missing_ok=True)
                            rate_limited = True
                            if page:
                                page.close()
                            page = None
                            page_opened = False
                            raise Exception("PDF validation failed (likely rate limited)")

                        formats_saved.append("pdf")
                        print(f"[{i}/{total}] Saved: {basename}.pdf")

                    # EPUB / JSON / Markdown — need body_html
                    need_html_content = (
                        (need_epub and (overwrite or not epub_exists)) or
                        (need_json and (overwrite or not json_exists)) or
                        (need_markdown and (overwrite or not md_exists))
                    )
                    if need_html_content:
                        body_html = post.get("body_html")

                        # Try the post API before opening a browser — lighter, no bot detection
                        if not body_html and slug:
                            body_html = fetch_post_body_html(pub_url, slug, req_cookies)

                        # Last resort: Playwright page scrape
                        if not body_html:
                            if not page_opened:
                                page = context.new_page()
                                if need_audio:
                                    page.on("response", _on_response)
                                page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                                page_opened = True
                                if is_page_rate_limited(page):
                                    rate_limited = True
                                    page.close()
                                    page = None
                                    page_opened = False
                                    raise Exception("rate limited by Substack")
                            el = page.query_selector(".available-content, .post-content, article")
                            body_html = el.inner_html() if el else None

                        if body_html:
                            if need_epub and (overwrite or not epub_exists):
                                build_epub(post, body_html, epub_path, req_cookies,
                                           embed_images=embed_images)
                                formats_saved.append("epub")
                                print(f"[{i}/{total}] Saved: {basename}.epub")

                            if need_json and (overwrite or not json_exists):
                                if category is None:
                                    if not page_opened:
                                        page = context.new_page()
                                        page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                                        page_opened = True
                                    category = classify_article(page, audience)
                                _build_json(post, body_html, category or "free", json_path)
                                formats_saved.append("json")
                                print(f"[{i}/{total}] Saved: {basename}.json")

                            if need_markdown and (overwrite or not md_exists):
                                if category is None:
                                    category = classify_without_page(audience) or "free"
                                _build_markdown(post, body_html, category, md_path)
                                if md_path.exists():
                                    formats_saved.append("markdown")
                                    print(f"[{i}/{total}] Saved: {basename}.md")
                        else:
                            msg = "no HTML content"
                            for fmt, flag in [("epub", need_epub), ("json", need_json), ("markdown", need_markdown)]:
                                if flag:
                                    print(f"[{i}/{total}] No content found for {fmt.upper()}: {title}")
                                    stats["failures"].append((title, f"{msg} for {fmt}"))

                    # Audio — detect and download
                    if need_audio and (overwrite or not audio_exists):
                        # If we haven't opened a page yet, open one for audio detection
                        if not page_opened:
                            page = context.new_page()
                            page.on("response", _on_response)
                            page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                            # Poll briefly for audio elements instead of a fixed wait
                            for _ in range(5):
                                if captured_audio_urls or page.query_selector("audio[src], audio source[src]"):
                                    break
                                page.wait_for_timeout(1000)
                            page_opened = True
                        audio_urls = detect_audio_urls(page) if page_opened else []
                        # Network captures first (more reliable), then DOM
                        audio_urls = list(dict.fromkeys(captured_audio_urls + audio_urls))
                        if audio_urls:
                            # Retry audio download with backoff — CDN rate limits quickly
                            audio_saved = False
                            for audio_attempt in range(4):
                                if audio_attempt > 0:
                                    wait = (2 ** audio_attempt) * 5  # 10s, 20s, 40s
                                    print(f"  Audio rate limited, waiting {wait}s (attempt {audio_attempt + 1}/4)...")
                                    time.sleep(wait)
                                if download_audio(audio_urls[0], audio_path, req_cookies):
                                    audio_saved = True
                                    break
                            if audio_saved:
                                formats_saved.append("audio")
                                print(f"[{i}/{total}] Saved: {basename}.mp3")
                            else:
                                print(f"[{i}/{total}] Audio detected but download failed: {title}")
                                stats["failures"].append((title, "audio download failed"))

                    # Classify if we haven't yet
                    if category is None:
                        if page_opened and page:
                            category = classify_article(page, audience)
                        else:
                            category = classify_without_page(audience)
                            if category is None:
                                # Try to infer from body_html length (avoids browser visit)
                                if body_html and len(body_html) > 800:
                                    category = "paid"
                                elif body_html:
                                    category = "preview"
                                else:
                                    # Only open browser as last resort
                                    page = context.new_page()
                                    page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                                    page_opened = True
                                    category = classify_article(page, audience)

                    if page_opened and page:
                        page.close()

                    # Track existing formats on disk too
                    all_formats = set(formats_saved)
                    if pdf_path.exists():
                        all_formats.add("pdf")
                    if epub_path.exists():
                        all_formats.add("epub")
                    if json_path.exists():
                        all_formats.add("json")
                    if audio_path.exists():
                        all_formats.add("audio")
                    if md_path.exists():
                        all_formats.add("markdown")

                    rec = {
                        "publication": subdomain, "post_id": post_id, "title": title,
                        "slug": slug, "url": canonical, "post_date": post_date,
                        "author": author_name, "audience": audience, "category": category,
                        "formats_downloaded": ",".join(sorted(all_formats)),
                        "download_date": now_iso, "last_checked": now_iso,
                    }
                    upsert_record(csv_records, rec)
                    save_db_record(db_path, rec)

                    if formats_saved:
                        stats["downloaded"] += 1
                        for fmt in formats_saved:
                            stats["formats_saved"][fmt] = stats["formats_saved"].get(fmt, 0) + 1

                    # Signal watchdog that an article completed
                    _last_completion[0] = time.time()

                    # Success — decay delay back toward baseline
                    current_delay = max(BASE_ARTICLE_DELAY, current_delay * 0.9)
                    break  # exit retry loop

                except Exception as e:
                    error_str = str(e)
                    is_browser_crash = "Target page, context or browser has been closed" in error_str

                    if is_browser_crash:
                        print(f"[{i}/{total}] Browser crashed, restarting...")
                        restart_browser()

                    if rate_limited or "rate limit" in error_str.lower():
                        backoff = RATE_LIMIT_BACKOFF_BASE * (2 ** attempt)
                        current_delay = min(current_delay * 2, 15)  # increase ongoing delay, cap at 15s
                        if attempt < MAX_ARTICLE_RETRIES - 1:
                            print(f"[{i}/{total}] Rate limited, waiting {backoff}s (attempt {attempt + 1}/{MAX_ARTICLE_RETRIES})...")
                            time.sleep(backoff)
                            continue  # retry
                        else:
                            print(f"[{i}/{total}] FAILED after {MAX_ARTICLE_RETRIES} retries: {title} ({e})")
                            stats["failures"].append((title, error_str))
                    elif is_browser_crash and attempt < MAX_ARTICLE_RETRIES - 1:
                        print(f"[{i}/{total}] Retrying after browser restart...")
                        continue  # retry
                    else:
                        print(f"[{i}/{total}] FAILED: {title} ({e})")
                        stats["failures"].append((title, error_str))
                        break  # don't retry non-rate-limit errors

            time.sleep(current_delay)

        _watchdog_active[0] = False
        browser.close()

    # Save CSV (legacy) and SQLite after this publication
    save_csv(csv_path, csv_records)
    return stats


# ---------------------------------------------------------------------------
# Batch mode — subscriptions
# ---------------------------------------------------------------------------

_EXCLUDED_DOMAINS = frozenset({
    "substack.com", "www.substack.com", "open.substack.com",
    "support.substack.com", "on.substack.com",
    "twitter.com", "www.twitter.com", "x.com", "www.x.com",
    "facebook.com", "www.facebook.com", "m.facebook.com",
    "instagram.com", "www.instagram.com",
    "youtube.com", "www.youtube.com", "m.youtube.com",
    "linkedin.com", "www.linkedin.com",
    "github.com", "www.github.com",
    "google.com", "www.google.com",
    "apple.com", "apps.apple.com", "itunes.apple.com",
    "play.google.com",
    "t.co", "bit.ly",
    "spotify.com", "open.spotify.com",
    "podcasts.apple.com",
})


def fetch_subscriptions(subs_url: str, cookies_list: list[dict]) -> list[str]:
    """Use Playwright to scrape the user's subscriptions page and extract publication URLs.

    Detects both *.substack.com publications and custom-domain Substack
    publications (e.g. slowboring.com) by collecting all outbound links and
    verifying custom domains against the Substack archive API.
    """
    req_cookies = cookies_as_request_dict(cookies_list)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        context.add_cookies(cookies_for_playwright(cookies_list))

        page = context.new_page()
        page.goto(subs_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)  # Let dynamic content load

        # Scroll to load all subscriptions
        substack_pubs: set[str] = set()
        custom_candidates: set[str] = set()
        prev_count = 0
        for _ in range(100):  # safety cap
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.5)

            links = page.eval_on_selector_all(
                "a[href]",
                "els => els.map(e => e.href)",
            )

            for link in links:
                parsed = urlparse(link)
                hostname = parsed.hostname
                if not hostname or hostname in _EXCLUDED_DOMAINS:
                    continue
                base = f"{parsed.scheme}://{hostname}"
                if hostname.endswith(".substack.com"):
                    substack_pubs.add(base)
                elif "." in hostname:
                    custom_candidates.add(base)

            total = len(substack_pubs) + len(custom_candidates)
            if total == prev_count:
                break
            prev_count = total

        browser.close()

    # All *.substack.com links are known-good; verify custom domains
    verified = sorted(substack_pubs)
    if custom_candidates:
        print(f"  Checking {len(custom_candidates)} potential custom-domain publications...")
        for url in sorted(custom_candidates):
            if is_substack_publication(url, req_cookies):
                print(f"    {url} — verified Substack")
                verified.append(url)
    return sorted(verified)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def interactive_mode():
    """Run the downloader with an interactive prompt flow."""
    print("=== Substack Archive Downloader ===\n")

    # URL
    print("Target URL")
    print("  Enter a publication URL (e.g. https://samkriss.substack.com/)")
    print("  or a subscriptions page (e.g. https://substack.com/@mj97/reads)")
    url = input("> ").strip()
    if not url:
        print("No URL provided. Exiting.")
        sys.exit(1)
    print()

    # Formats
    print("Formats [pdf, epub, json, markdown, audio] (press Enter for epub, json)")
    fmt_input = input("> ").strip().lower()
    if not fmt_input:
        formats = ["epub", "json"]
    else:
        formats = [f.strip() for f in re.split(r"[,\s]+", fmt_input)
                   if f.strip() in ("pdf", "epub", "json", "markdown", "audio")]
        if not formats:
            print("No valid formats specified. Using epub and json.")
            formats = ["epub", "json"]
    print()

    # Save directory
    print("Save directory [downloads] (press Enter for default)")
    dir_input = input("> ").strip()
    downloads_dir = Path(dir_input) if dir_input else Path("downloads")
    print()

    # Detect mode from URL
    is_subscriptions = "substack.com/@" in url

    # Extract cookies
    print("Extracting cookies from Chrome...")
    cookies_list = get_substack_cookies()
    req_cookies = cookies_as_request_dict(cookies_list)
    print(f"Got {len(cookies_list)} cookies.\n")

    if is_subscriptions:
        run_batch_mode(url, cookies_list, req_cookies, formats, downloads_dir, overwrite=False)
    else:
        download_publication(
            url, cookies_list, req_cookies, formats,
            downloads_dir, overwrite=False, batch_mode=False,
        )
        print("\nDone.")


def _run_single_publication_subprocess(pub_url, formats, downloads_dir, overwrite, revalidate, embed_images, timeout):
    """Spawn download_publication for one pub as a child process. Returns (status, subdomain)."""
    subdomain = extract_subdomain(pub_url)
    cmd = [
        sys.executable, __file__,
        pub_url,
        "--format", *formats,
        "--yes",
        "--_subprocess",
    ]
    if overwrite:
        cmd.append("--overwrite")
    if revalidate:
        cmd.append("--revalidate")
    if not embed_images:
        cmd.append("--no-embed-images")

    try:
        result = subprocess.run(cmd, timeout=timeout)
        return ("ok" if result.returncode == 0 else "failed"), subdomain
    except subprocess.TimeoutExpired:
        return "timeout", subdomain
    except Exception as e:
        print(f"  Subprocess error for {subdomain}: {e}")
        return "failed", subdomain


def run_batch_mode(subs_url, cookies_list, req_cookies, formats, downloads_dir, overwrite,
                   auto_confirm=False, revalidate=False, workers=1, embed_images=True,
                   pub_timeout=PUB_SUBPROCESS_TIMEOUT):
    """Fetch subscriptions and download all publications using per-pub subprocess isolation."""
    print(f"Fetching subscriptions from {subs_url}...")
    pub_urls = fetch_subscriptions(subs_url, cookies_list)

    if not pub_urls:
        print("No subscriptions found.")
        sys.exit(1)

    print(f"\nFound {len(pub_urls)} subscriptions:")
    for u in pub_urls:
        print(f"  - {u}")

    if not auto_confirm:
        confirm = input(f"\nProceed with downloading {len(pub_urls)} publications? (y/n): ").strip().lower()
        if confirm != "y":
            print("Aborted.")
            sys.exit(0)
    else:
        print(f"\nProceeding with {len(pub_urls)} publications (auto-confirmed)...")

    # Batch state file — tracks completed publications for resume-on-restart
    downloads_dir.mkdir(parents=True, exist_ok=True)
    state_path = downloads_dir / "batch_state.json"
    if state_path.exists():
        with open(state_path) as f:
            state = json.load(f)
    else:
        state = {"completed": [], "failed": [], "timed_out": []}

    completed_set = set(state["completed"])
    pending = [u for u in pub_urls if extract_subdomain(u) not in completed_set]
    if len(pending) < len(pub_urls):
        print(f"  Resuming: {len(pub_urls) - len(pending)} already completed, {len(pending)} remaining.")

    batch_start = time.time()
    results = {"ok": [], "failed": [], "timeout": []}

    def _process(pub_url):
        subdomain = extract_subdomain(pub_url)
        print(f"\n[batch] Starting {subdomain}...")
        status, sub = _run_single_publication_subprocess(
            pub_url, formats, downloads_dir, overwrite, revalidate, embed_images, pub_timeout)
        print(f"[batch] {subdomain}: {status}")
        state[{"ok": "completed", "failed": "failed", "timeout": "timed_out"}[status]].append(subdomain)
        with open(state_path, "w") as f:
            json.dump(state, f, indent=2)
        return status, subdomain

    if workers <= 1:
        for pub_url in pending:
            status, subdomain = _process(pub_url)
            results[status].append(subdomain)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for status, subdomain in ex.map(_process, pending):
                results[status].append(subdomain)

    # Print structured summary
    elapsed = time.time() - batch_start
    h, m = divmod(int(elapsed), 3600)
    m, s = divmod(m, 60)
    duration_str = f"{h}h {m}m {s}s" if h else f"{m}m {s}s"

    # Tally new posts by reading batch_state (subprocess stats not available in parent)
    n_completed = len(results["ok"]) + len(completed_set)
    n_failed = len(results["failed"])
    n_timeout = len(results["timeout"])

    print(f"""
╔══════════════════════════════════════════╗
  Batch run complete
  publications: {n_completed} completed, {n_failed} failed, {n_timeout} timed out
  formats: {', '.join(formats)}
  duration: {duration_str}
╚══════════════════════════════════════════╝""")

    if results["failed"]:
        print("  Failed:", ", ".join(results["failed"]))
    if results["timeout"]:
        print("  Timed out:", ", ".join(results["timeout"]))

    # Clean up state file on full success
    if not results["failed"] and not results["timeout"]:
        state_path.unlink(missing_ok=True)


def run_refresh_mode(cookies_list, req_cookies, formats, downloads_dir, subs_url=None, auto_confirm=False):
    """Refresh mode: check for new articles and re-check preview articles."""
    db_path = downloads_dir / "archive_index.db"
    csv_path = downloads_dir / "archive_index.csv"
    csv_records = load_db(db_path) if db_path.exists() else load_csv(csv_path)

    # Determine publications to check
    if subs_url:
        print(f"Fetching subscriptions from {subs_url}...")
        pub_urls = fetch_subscriptions(subs_url, cookies_list)
        print(f"Found {len(pub_urls)} subscriptions.")
    elif csv_records:
        # Use distinct publications from CSV
        pub_set = set()
        for (pub, _pid) in csv_records:
            pub_set.add(pub)
        # We need to reconstruct URLs — try substack.com first
        pub_urls = []
        for pub in sorted(pub_set):
            # Check if any record has a canonical URL we can derive the base from
            sample_url = None
            for key, rec in csv_records.items():
                if key[0] == pub and rec.get("url"):
                    sample_url = rec["url"]
                    break
            if sample_url:
                parsed = urlparse(sample_url)
                pub_urls.append(f"{parsed.scheme}://{parsed.hostname}")
            else:
                pub_urls.append(f"https://{pub}.substack.com")
        print(f"Found {len(pub_urls)} publications in existing CSV.")
    else:
        print("No CSV found and no --subscriptions provided. Nothing to refresh.")
        return

    if not pub_urls:
        print("No publications to refresh.")
        return

    print(f"\nPublications to refresh:")
    for u in pub_urls:
        print(f"  - {u}")

    if not auto_confirm:
        confirm = input(f"\nProceed with refreshing {len(pub_urls)} publications? (y/n): ").strip().lower()
        if confirm != "y":
            print("Aborted.")
            return

    now_iso = datetime.now(timezone.utc).isoformat()
    total_new = 0
    total_upgraded = 0
    total_skipped = 0

    for idx, pub_url in enumerate(pub_urls, 1):
        if idx > 1:
            print(f"\nWaiting 3 seconds before next publication...")
            time.sleep(3)

        pub_url = pub_url.rstrip("/")
        subdomain = extract_subdomain(pub_url)
        out_dir = downloads_dir / subdomain
        out_dir.mkdir(parents=True, exist_ok=True)

        print(f"\n[{idx}/{len(pub_urls)}] Refreshing {subdomain}...")
        try:
            posts = fetch_archive(pub_url, req_cookies)
        except Exception as e:
            print(f"  Error fetching archive: {e}")
            continue

        if not posts:
            print(f"  No posts found.")
            continue

        # Separate into new articles and preview re-checks
        new_posts = []
        preview_posts = []
        for post in posts:
            post_id = str(post.get("id", ""))
            csv_key = (subdomain, post_id)
            if csv_key not in csv_records:
                new_posts.append(post)
            elif csv_records[csv_key].get("category") == "preview":
                preview_posts.append(post)

        if not new_posts and not preview_posts:
            print(f"  No new or preview articles to process. Skipping.")
            total_skipped += len(posts)
            continue

        print(f"  {len(new_posts)} new, {len(preview_posts)} preview to re-check, {len(posts) - len(new_posts) - len(preview_posts)} unchanged.")

        # Process new + preview posts with Playwright
        with sync_playwright() as p:
            browser, context = _setup_playwright_context(pub_url, cookies_list, p)

            # Download new articles
            for ni, post in enumerate(new_posts, 1):
                title = post.get("title", "Untitled")
                slug = post.get("slug", "")
                post_date = (post.get("post_date") or "")[:10]
                canonical = post.get("canonical_url") or f"{pub_url}/p/{slug}"
                audience = post.get("audience", "everyone")
                post_id = str(post.get("id", ""))
                author = post.get("publishedBylines", [{}])
                author_name = author[0].get("name", "Unknown") if author else "Unknown"

                safe_title = sanitize_filename(title)
                basename = f"{post_date} - {safe_title}" if post_date else safe_title

                print(f"  New [{ni}/{len(new_posts)}] {title}")

                try:
                    body_html = None
                    category = None
                    formats_saved = []
                    page = None
                    page_opened = False
                    captured_audio_urls = []

                    need_pdf = "pdf" in formats
                    need_epub = "epub" in formats
                    need_json = "json" in formats
                    need_audio = "audio" in formats

                    pdf_path = out_dir / f"{basename}.pdf"
                    epub_path = out_dir / f"{basename}.epub"
                    json_path = out_dir / f"{basename}.json"
                    audio_path = out_dir / f"{basename}.mp3"

                    def _on_resp_new(response):
                        ct = response.headers.get("content-type", "")
                        rurl = response.url
                        if "audio/" in ct or any(rurl.endswith(e) for e in (".mp3", ".m4a", ".wav", ".ogg")):
                            captured_audio_urls.append(rurl)

                    if need_pdf:
                        page = context.new_page()
                        if need_audio:
                            page.on("response", _on_resp_new)
                        page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                        page_opened = True
                        category = classify_article(page, audience)
                        page.pdf(path=str(pdf_path), format="A4", print_background=True)
                        formats_saved.append("pdf")

                    if need_epub or need_json:
                        body_html = post.get("body_html")
                        if not body_html and slug:
                            body_html = fetch_post_body_html(pub_url, slug, req_cookies)
                        if not body_html:
                            if not page_opened:
                                page = context.new_page()
                                if need_audio:
                                    page.on("response", _on_resp_new)
                                page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                                page_opened = True
                            el = page.query_selector(".available-content, .post-content, article")
                            body_html = el.inner_html() if el else None
                        if body_html:
                            if need_epub:
                                build_epub(post, body_html, epub_path, req_cookies)
                                formats_saved.append("epub")
                            if need_json:
                                if category is None:
                                    if not page_opened:
                                        page = context.new_page()
                                        page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                                        page_opened = True
                                    category = classify_article(page, audience)
                                _build_json(post, body_html, category, json_path)
                                formats_saved.append("json")

                    if need_audio:
                        if not page_opened:
                            page = context.new_page()
                            page.on("response", _on_resp_new)
                            page.goto(canonical, wait_until="domcontentloaded", timeout=60000)
                            for _ in range(5):
                                if captured_audio_urls or page.query_selector("audio[src], audio source[src]"):
                                    break
                                page.wait_for_timeout(1000)
                            page_opened = True
                        audio_urls = detect_audio_urls(page)
                        audio_urls = list(dict.fromkeys(captured_audio_urls + audio_urls))
                        if audio_urls:
                            if download_audio(audio_urls[0], audio_path, req_cookies):
                                formats_saved.append("audio")

                    if category is None:
                        if page_opened and page:
                            category = classify_article(page, audience)
                        else:
                            category = classify_without_page(audience)
                            if category is None:
                                page = context.new_page()
                                page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                                page_opened = True
                                category = classify_article(page, audience)

                    if page_opened and page:
                        page.close()

                    upsert_record(csv_records, {
                        "publication": subdomain, "post_id": post_id, "title": title,
                        "slug": slug, "url": canonical, "post_date": post_date,
                        "author": author_name, "audience": audience, "category": category,
                        "formats_downloaded": ",".join(sorted(formats_saved)),
                        "download_date": now_iso, "last_checked": now_iso,
                    })
                    total_new += 1
                    print(f"    → {category}, saved: {', '.join(formats_saved)}")

                except Exception as e:
                    print(f"    FAILED: {e}")

                time.sleep(0.5)

            # Re-check preview articles
            for pi, post in enumerate(preview_posts, 1):
                title = post.get("title", "Untitled")
                slug = post.get("slug", "")
                post_date = (post.get("post_date") or "")[:10]
                canonical = post.get("canonical_url") or f"{pub_url}/p/{slug}"
                audience = post.get("audience", "everyone")
                post_id = str(post.get("id", ""))
                author = post.get("publishedBylines", [{}])
                author_name = author[0].get("name", "Unknown") if author else "Unknown"

                safe_title = sanitize_filename(title)
                basename = f"{post_date} - {safe_title}" if post_date else safe_title

                print(f"  Re-check [{pi}/{len(preview_posts)}] {title}")

                try:
                    captured_audio_urls_preview = []

                    def _on_resp_preview(response):
                        ct = response.headers.get("content-type", "")
                        rurl = response.url
                        if "audio/" in ct or any(rurl.endswith(e) for e in (".mp3", ".m4a", ".wav", ".ogg")):
                            captured_audio_urls_preview.append(rurl)

                    page = context.new_page()
                    if "audio" in formats:
                        page.on("response", _on_resp_preview)
                    page.goto(canonical, wait_until="domcontentloaded", timeout=30000)
                    new_category = classify_article(page, audience)

                    if new_category == "paid":
                        print(f"    → Upgraded to paid! Downloading full content...")
                        formats_saved = []

                        if "pdf" in formats:
                            pdf_path = out_dir / f"{basename}.pdf"
                            page.pdf(path=str(pdf_path), format="A4", print_background=True)
                            formats_saved.append("pdf")

                        body_html = post.get("body_html")
                        if not body_html:
                            el = page.query_selector(".available-content, .post-content, article")
                            body_html = el.inner_html() if el else None

                        if body_html:
                            if "epub" in formats:
                                epub_path = out_dir / f"{basename}.epub"
                                build_epub(post, body_html, epub_path, req_cookies)
                                formats_saved.append("epub")
                            if "json" in formats:
                                json_path = out_dir / f"{basename}.json"
                                _build_json(post, body_html, new_category, json_path)
                                formats_saved.append("json")

                        if "audio" in formats:
                            audio_path = out_dir / f"{basename}.mp3"
                            audio_urls = detect_audio_urls(page)
                            audio_urls = list(dict.fromkeys(captured_audio_urls_preview + audio_urls))
                            if audio_urls:
                                if download_audio(audio_urls[0], audio_path, req_cookies):
                                    formats_saved.append("audio")

                        csv_key = (subdomain, post_id)
                        existing = csv_records.get(csv_key, {})
                        old_formats = set(existing.get("formats_downloaded", "").split(",")) if existing.get("formats_downloaded") else set()
                        old_formats.update(formats_saved)
                        old_formats.discard("")

                        upsert_record(csv_records, {
                            "publication": subdomain, "post_id": post_id, "title": title,
                            "slug": slug, "url": canonical, "post_date": post_date,
                            "author": author_name, "audience": audience, "category": "paid",
                            "formats_downloaded": ",".join(sorted(old_formats)),
                            "download_date": now_iso, "last_checked": now_iso,
                        })
                        total_upgraded += 1
                        print(f"    → Re-downloaded as paid: {', '.join(formats_saved)}")
                    else:
                        # Still preview
                        upsert_record(csv_records, {
                            "publication": subdomain, "post_id": post_id,
                            "category": "preview", "last_checked": now_iso,
                        })
                        print(f"    → Still preview")

                    page.close()

                except Exception as e:
                    print(f"    FAILED: {e}")

                time.sleep(0.5)

            browser.close()

        # Save index after each publication
        save_csv(csv_path, csv_records)
        for rec in csv_records.values():
            save_db_record(db_path, rec)

    print(f"\nRefresh complete. {total_new} new articles downloaded, {total_upgraded} upgraded from preview to paid.")


def main():
    # If no CLI arguments, run interactive mode
    if len(sys.argv) == 1:
        interactive_mode()
        return

    parser = argparse.ArgumentParser(description="Download Substack archives as EPUB/JSON/PDF/Markdown.")
    parser.add_argument("url", nargs="?", help="Publication URL (e.g. https://samkriss.substack.com/)")
    parser.add_argument("--subscriptions", metavar="URL", help="Subscriptions page URL for batch mode")
    parser.add_argument(
        "--format",
        nargs="+",
        choices=["pdf", "epub", "json", "markdown", "audio"],
        default=["epub", "json"],
        dest="formats",
        help="Output format(s) (default: epub json). Use --lean for json-only.",
    )
    parser.add_argument("--lean", action="store_true",
                        help="JSON-only mode — fastest, smallest. Ideal for large full-library runs.")
    parser.add_argument("--no-embed-images", action="store_true", dest="no_embed_images",
                        help="EPUB slim mode: keep CDN image URLs instead of embedding (much smaller files).")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing files")
    parser.add_argument("--refresh", action="store_true", help="Check for new articles and re-check preview articles")
    parser.add_argument("--revalidate", action="store_true", help="Re-check and re-download invalid/corrupt files")
    parser.add_argument("-y", "--yes", action="store_true", dest="auto_confirm", help="Skip confirmation prompts")
    parser.add_argument("--workers", type=int, default=1, metavar="N",
                        help="Number of publications to download in parallel (default: 1). Each uses a Playwright instance (~200-400MB RAM).")
    parser.add_argument("--pub-timeout", type=int, default=PUB_SUBPROCESS_TIMEOUT, metavar="SEC",
                        help=f"Per-publication subprocess timeout in seconds (default: {PUB_SUBPROCESS_TIMEOUT})")
    parser.add_argument("--migrate-db", action="store_true",
                        help="Migrate archive_index.csv to archive_index.db (SQLite) and exit.")
    # Internal flag: used when this script spawns itself as a subprocess for one publication
    parser.add_argument("--_subprocess", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.lean:
        args.formats = ["json"]

    if not args.url and not args.subscriptions and not args.refresh and not args.migrate_db:
        parser.error("Provide a publication URL, --subscriptions URL, --refresh, or --migrate-db.")

    downloads_dir = Path("downloads")

    if args.migrate_db:
        csv_path = downloads_dir / "archive_index.csv"
        db_path = downloads_dir / "archive_index.db"
        if not csv_path.exists():
            print(f"No CSV found at {csv_path}")
            sys.exit(1)
        print(f"Migrating {csv_path} → {db_path}...")
        count = migrate_csv_to_db(csv_path, db_path)
        print(f"Done. Migrated {count} records.")
        return

    # Extract cookies
    print("Extracting cookies from Chrome...")
    cookies_list = get_substack_cookies()
    req_cookies = cookies_as_request_dict(cookies_list)
    print(f"Got {len(cookies_list)} cookies.\n")

    embed_images = not args.no_embed_images

    if args.refresh:
        run_refresh_mode(cookies_list, req_cookies, args.formats, downloads_dir,
                        subs_url=args.subscriptions, auto_confirm=args.auto_confirm)
    elif args.subscriptions:
        if args._subprocess:
            # Should not happen, but guard against it
            parser.error("--_subprocess cannot be used with --subscriptions")
        run_batch_mode(args.subscriptions, cookies_list, req_cookies, args.formats, downloads_dir,
                      overwrite=args.overwrite, auto_confirm=args.auto_confirm,
                      revalidate=args.revalidate, workers=args.workers,
                      embed_images=embed_images, pub_timeout=args.pub_timeout)
    else:
        # Single publication mode (also used by subprocess isolation)
        download_publication(
            args.url, cookies_list, req_cookies, args.formats,
            downloads_dir, overwrite=args.overwrite, batch_mode=args._subprocess,
            auto_confirm=args.auto_confirm, revalidate=args.revalidate,
            embed_images=embed_images,
        )
        if not args._subprocess:
            print("\nDone.")


if __name__ == "__main__":
    main()
