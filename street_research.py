#!/usr/bin/env python3
"""
street_research.py — Phoenix's Street research library.

Collects public research from the big banks, asset managers and central banks
(Goldman Sachs, Morgan Stanley, JPMorgan, BlackRock, the Fed, ECB, BIS), keeps
the PDFs in a private Supabase bucket for 30 days, and publishes the document
list to outputs/street_research.json, which the app's Research page reads
(the PDFs open there through a signed link, for signed-in users only).

    python street_research.py collect   # discover + download + extract text
    python street_research.py prune     # delete stored files older than STREET_RETAIN_DAYS
    python street_research.py export    # write outputs/street_research.json
    python street_research.py all       # collect, prune, export (the workflow default)
    python street_research.py card      # AI summary cards — OFF unless STREET_CARDS=1

Storage rules (LIBRARY_METHOD §1.7): originals and full text go to the PRIVATE
Supabase bucket "street", never to a path GitHub Pages serves. The published JSON
carries titles, dates, links and storage paths only — no document content.
Originals are deleted after STREET_RETAIN_DAYS (default 30); the extracted text
is kept (small, and it is what AI cards would be written from if switched on).
The listing keeps the entry and links to the institution's own page.

Environment:
    SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   required for collect/card/export
    STREET_CARDS=1      enable the AI card step (needs ANTHROPIC_API_KEY); off by default
    STREET_RETAIN_DAYS  days a stored original is kept (default 30)
    STREET_MODEL        model for cards (default claude-sonnet-4-6, as phoenix.py uses)
    STREET_BACKFILL=1   also queue every URL in street/seed.csv (the Sept 2026 collection)
    STREET_MAX_FETCH    documents downloaded per run (default 120)
    STREET_MAX_CARDS    cards written per run (default 60)
    STREET_NO_BROWSER=1 skip the Playwright sources (Goldman/MS/BlackRock listings)
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.robotparser as robotparser
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, urldefrag, quote

import requests

HERE = Path(__file__).resolve().parent
SEED = HERE / "street" / "seed.csv"
OUT = HERE / "outputs" / "street_research.json"
RUNLOG = HERE / "outputs" / "street_run.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 PhoenixResearchBot/1.0")
TIMEOUT = 45
PAUSE = 1.2            # seconds between requests to the same host: be polite
MIN_WORDS = 350        # below this a page is a landing page / teaser, not a document
MAX_CARD_CHARS = 90_000
MIN_YEAR = 2026        # discovery ignores anything older

# --------------------------------------------------------------------------- sources
# mode "static": the listing is server-rendered, requests is enough.
# mode "browser": the listing is filled in by JavaScript, Playwright renders it.
# link: which links on a listing are documents. pdf: which links on a document
# page are the full report (fetched as a second document, parent_url set).
SOURCES = [
    dict(inst="Goldman Sachs", mode="browser",
         lists=["https://www.goldmansachs.com/insights/outlooks",
                "https://www.goldmansachs.com/insights/markets",
                "https://www.goldmansachs.com/insights/macroeconomics",
                "https://www.goldmansachs.com/insights/top-of-mind",
                "https://www.goldmansachs.com/insights/goldman-sachs-exchanges"],
         link=r"^https://www\.goldmansachs\.com/insights/(articles|the-markets|top-of-mind|outlooks|macroeconomics|goldman-sachs-exchanges)/[a-z0-9][a-z0-9-]{8,}/?$",
         pdf=r"(gspublishing\.com/content/research/.+\.pdf|cloudfront\.net/pdfs/insights/.+\.pdf)"),
    dict(inst="Morgan Stanley", mode="browser",
         lists=["https://www.morganstanley.com/insights/articles",
                "https://www.morganstanley.com/Themes/outlooks"],
         link=r"^https://www\.morganstanley\.com/insights/articles/[a-z0-9][a-z0-9-]{8,}/?$",
         pdf=r"morganstanley\.com/.+\.pdf"),
    dict(inst="JPMorgan", mode="static",
         lists=["https://www.jpmorgan.com/insights/global-research/outlook",
                "https://www.jpmorgan.com/insights/global-research"],
         link=r"^https://www\.jpmorgan\.com/insights/global-research/[a-z0-9-]+/[a-z0-9][a-z0-9-]{6,}/?$",
         pdf=r"jpmorgan\.com/content/dam/.+\.pdf",
         seeds=[("https://www.jpmorgan.com/content/dam/jpmorgan/documents/wealth-management/outlook-2027.pdf",
                 "Outlook 2027 (J.P. Morgan Wealth Management)", "outlook")]),
    dict(inst="JPMorgan Asset Management", mode="static", lists=[], link=None, pdf=None,
         seeds=[("https://am.jpmorgan.com/content/dam/jpm-am-aem/global/en/insights/market-insights/investment-outlook-2027.pdf",
                 "2027 Investment Outlook: Still up, but a bumpier path", "outlook")]),
    dict(inst="BlackRock Investment Institute", mode="browser", gate="blackrock",
         lists=["https://www.blackrock.com/corporate/insights/blackrock-investment-institute/publications",
                "https://www.blackrock.com/corporate/insights/blackrock-investment-institute/publications/outlook"],
         link=r"^https://www\.blackrock\.com/corporate/insights/blackrock-investment-institute/publications/[a-z0-9][a-z0-9-]{6,}/?$",
         pdf=r"blackrock\.com/(gls-download|corporate)/literature/.+\.pdf"),
    dict(inst="Federal Reserve", mode="static",
         lists=["https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
                "https://www.federalreserve.gov/monetarypolicy/beige-book-default.htm"],
         link=r"federalreserve\.gov/(newsevents/pressreleases/monetary20\d{6}a\.htm|monetarypolicy/fomcminutes20\d{6}\.htm|monetarypolicy/beigebook20\d{4}\.htm|monetarypolicy/fomcprojtabl20\d{6}\.htm)$",
         pdf=None),
    dict(inst="ECB", mode="static",
         lists=["https://www.ecb.europa.eu/press/financial-stability-publications/fsr/html/index.en.html",
                "https://www.ecb.europa.eu/press/economic-bulletin/html/index.en.html"],
         link=r"ecb\.europa\.eu/press/(financial-stability-publications/fsr|economic-bulletin)/.+20\d\d.*\.en\.html$",
         pdf=None),
    dict(inst="BIS", mode="constructed", lists=[], link=None, pdf=r"bis\.org/publ/qtrpdf/r_qt\d{4}\.pdf"),
]
INST_SUBTYPE = {"Federal Reserve": "central_bank", "ECB": "central_bank", "BIS": "central_bank"}


def bis_issue_urls(today: date):
    """BIS Quarterly Review: March, June, September, December issues."""
    out = []
    for y in (today.year - 1, today.year):
        for mth in (3, 6, 9, 12):
            if date(y, mth, 1) <= today:
                out.append((f"https://www.bis.org/publications/qr-{y}{mth:02d}", f"BIS Quarterly Review, {date(y, mth, 1):%B %Y}"))
    return out[-3:]


# --------------------------------------------------------------------------- helpers (pure, tested)

def norm_url(u: str) -> str:
    u = urldefrag(u.strip())[0]
    if u.endswith("/") and urlparse(u).path not in ("", "/"):
        u = u[:-1]
    return u


def find_links(html: str, base: str, pattern: str | None) -> list[str]:
    if not pattern:
        return []
    rx = re.compile(pattern, re.I)
    out, seen = [], set()
    for m in re.finditer(r'href\s*=\s*["\']([^"\'#]+)', html, re.I):
        u = norm_url(urljoin(base, m.group(1)))
        if rx.search(u) and u not in seen:
            seen.add(u); out.append(u)
    return out


def classify(inst: str, url: str, title: str) -> str:
    if inst in INST_SUBTYPE:
        return INST_SUBTYPE[inst]
    t = f"{title} {url}".lower()
    if "goldman-sachs-exchanges" in t or "podcast" in t or "transcript" in t:
        return "podcast"
    if "outlook" in t:
        return "outlook"
    if url.lower().endswith(".pdf"):
        return "report"
    return "article"


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def guess_date(url: str, html: str = "", text: str = "") -> str | None:
    """Published date: page metadata first, then the URL, then the first dated line."""
    for pat in (r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})',
                r'property=["\']article:published_time["\'][^>]*content=["\'](\d{4}-\d{2}-\d{2})',
                r'content=["\'](\d{4}-\d{2}-\d{2})[^"\']*["\'][^>]*property=["\']article:published_time',
                r'<time[^>]*datetime=["\'](\d{4}-\d{2}-\d{2})'):
        m = re.search(pat, html or "", re.I)
        if m:
            return m.group(1)
    m = re.search(r"/(20\d\d)/(\d\d)/(\d\d)/", url) or re.search(r"(20\d\d)(\d\d)(\d\d)a?\.htm", url)
    if m:
        y, mo, d = map(int, m.groups())
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"\b(\d{1,2}) (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* (20\d\d)\b", (text or "")[:3000], re.I) \
        or re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* (\d{1,2}),? (20\d\d)\b", (text or "")[:3000], re.I)
    if m:
        g = m.groups()
        if g[0].isdigit():
            d, mo, y = int(g[0]), _MONTHS[g[1][:3].lower()], int(g[2])
        else:
            mo, d, y = _MONTHS[g[0][:3].lower()], int(g[1]), int(g[2])
        if 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def html_title(html: str) -> str:
    for pat in (r'property=["\']og:title["\'][^>]*content=["\']([^"\']+)', r"<h1[^>]*>(.*?)</h1>", r"<title[^>]*>(.*?)</title>"):
        m = re.search(pat, html or "", re.I | re.S)
        if m:
            t = re.sub(r"<[^>]+>", " ", m.group(1))
            t = re.sub(r"\s+", " ", t).strip()
            t = re.sub(r"\s*[|\-–]\s*(Goldman Sachs|Morgan Stanley|J\.P\. Morgan|JPMorgan|BlackRock).*$", "", t)
            if t:
                return t[:240]
    return ""


def html_text(html: str) -> str:
    """Main text of an article page: <article>/<main> if present, chrome stripped."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "form", "aside", "iframe"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    lines = []
    for el in root.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "td"]):
        t = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
        if len(t) >= 3:
            lines.append(t)
    out, prev = [], None
    for ln in lines:                         # nested tags repeat their text: drop consecutive repeats
        if ln != prev:
            out.append(ln)
        prev = ln
    return "\n".join(out)


def pdf_text(data: bytes) -> tuple[str, int]:
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(data); p = f.name
    try:
        txt = subprocess.run(["pdftotext", "-q", "-layout", p, "-"], capture_output=True, timeout=120).stdout.decode("utf-8", "ignore")
        info = subprocess.run(["pdfinfo", p], capture_output=True, timeout=60).stdout.decode("utf-8", "ignore")
        m = re.search(r"Pages:\s+(\d+)", info)
        return txt, int(m.group(1)) if m else 0
    except Exception:
        return "", 0
    finally:
        os.unlink(p)


def sha16(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:16]


def slug(s: str, n: int = 70) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")[:n] or "doc"


# --------------------------------------------------------------------------- Supabase

class Supa:
    def __init__(self):
        url = os.environ.get("SUPABASE_URL", "").rstrip("/")
        key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY", "")
        if not url or not key:
            sys.exit("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required")
        self.url, self.h = url, {"apikey": key, "Authorization": f"Bearer {key}"}

    def _req(self, method, path, **kw):
        for attempt in range(3):
            try:
                r = requests.request(method, self.url + path, headers={**self.h, **kw.pop("headers", {})}, timeout=90, **kw)
            except requests.RequestException as e:
                err = e; time.sleep(2 ** attempt); continue
            if r.status_code >= 500:
                err = RuntimeError(f"{r.status_code} {r.text[:200]}"); time.sleep(2 ** attempt); continue
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {path[:80]} -> {r.status_code} {r.text[:300]}")
            return r
        raise err

    def select(self, query: str) -> list[dict]:
        rows, off = [], 0
        while True:
            r = self._req("GET", f"/rest/v1/street_docs?{query}", headers={"Range": f"{off}-{off + 999}"})
            page = r.json(); rows += page
            if len(page) < 1000:
                return rows
            off += 1000

    def upsert(self, rows: list[dict]):
        for i in range(0, len(rows), 200):
            self._req("POST", "/rest/v1/street_docs?on_conflict=url", json=rows[i:i + 200],
                      headers={"Content-Type": "application/json", "Prefer": "resolution=ignore-duplicates,return=minimal"})

    def patch(self, url: str, row: dict):
        self._req("PATCH", f"/rest/v1/street_docs?url=eq.{quote(url, safe='')}", json=row,
                  headers={"Content-Type": "application/json", "Prefer": "return=minimal"})

    def put_object(self, path: str, data: bytes, ctype: str):
        self._req("POST", f"/storage/v1/object/street/{quote(path)}", data=data,
                  headers={"Content-Type": ctype, "x-upsert": "true"})

    def delete_objects(self, paths: list[str]):
        if paths:
            self._req("DELETE", "/storage/v1/object/street", json={"prefixes": paths},
                      headers={"Content-Type": "application/json"})

    def get_object(self, path: str) -> bytes:
        return self._req("GET", f"/storage/v1/object/street/{quote(path)}").content


# --------------------------------------------------------------------------- fetching

class Fetcher:
    def __init__(self, use_browser: bool):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        self.last: dict[str, float] = {}
        self.robots: dict[str, robotparser.RobotFileParser | None] = {}
        self.use_browser = use_browser
        self._pw = self._browser = self._ctx = None
        self.gates_done: set[str] = set()

    def allowed(self, url: str) -> bool:
        host = urlparse(url).scheme + "://" + urlparse(url).netloc
        if host not in self.robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.s.get(host + "/robots.txt", timeout=20)
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except requests.RequestException:
                rp = None
            self.robots[host] = rp
        rp = self.robots[host]
        return True if rp is None else rp.can_fetch(UA, url)

    def _wait(self, url):
        host = urlparse(url).netloc
        dt = time.time() - self.last.get(host, 0)
        if dt < PAUSE:
            time.sleep(PAUSE - dt)
        self.last[host] = time.time()

    def get(self, url: str) -> tuple[int, str, bytes]:
        if not self.allowed(url):
            return 999, "robots", b""
        self._wait(url)
        try:
            r = self.s.get(url, timeout=TIMEOUT, allow_redirects=True)
        except requests.RequestException as e:
            return 0, str(e)[:120], b""
        return r.status_code, r.headers.get("content-type", ""), r.content

    # ---- Playwright, only when a source needs it
    def _browser_ctx(self):
        if self._ctx is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
            self._ctx = self._browser.new_context(user_agent=UA, locale="en-US")
        return self._ctx

    def render(self, url: str, scrolls: int = 4) -> str:
        if not self.use_browser or not self.allowed(url):
            return ""
        self._wait(url)
        page = self._browser_ctx().new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            for label in ("Accept all", "Accept All Cookies", "Accept", "I agree", "Agree", "Continue"):
                try:
                    btn = page.get_by_role("button", name=label)
                    if btn.count():
                        btn.first.click(timeout=2000); break
                except Exception:
                    pass
            for _ in range(scrolls):
                page.mouse.wheel(0, 4000); page.wait_for_timeout(900)
            for label in ("Load more", "Show more", "View more"):
                try:
                    b = page.get_by_role("button", name=re.compile(label, re.I))
                    if b.count():
                        b.first.click(timeout=3000); page.wait_for_timeout(1500)
                except Exception:
                    pass
            return page.content()
        except Exception as e:
            print(f"  render failed {url}: {str(e)[:120]}")
            return ""
        finally:
            page.close()

    def blackrock_gate(self):
        """BlackRock's literature PDFs redirect to an attestation page until a role is chosen.
        Choose 'Individual investor' / accept once in the browser; its cookies then carry."""
        if "blackrock" in self.gates_done or not self.use_browser:
            return
        self.gates_done.add("blackrock")
        page = self._browser_ctx().new_page()
        try:
            page.goto("https://www.blackrock.com/corporate/literature/whitepaper/bii-global-outlook-2026.pdf",
                      wait_until="domcontentloaded", timeout=60_000)
            for label in ("Individual Investor", "Individual investor", "I am an individual investor",
                          "Accept", "I agree", "Agree", "Continue", "Proceed"):
                try:
                    loc = page.get_by_text(label, exact=False)
                    if loc.count():
                        loc.first.click(timeout=3000); page.wait_for_timeout(1500)
                except Exception:
                    pass
        except Exception as e:
            print(f"  blackrock gate: {str(e)[:120]}")
        finally:
            page.close()

    def get_via_browser(self, url: str) -> tuple[int, str, bytes]:
        """Fetch with the browser's cookies (after a gate)."""
        if not self.use_browser:
            return 0, "no browser", b""
        self._wait(url)
        try:
            r = self._browser_ctx().request.get(url, timeout=60_000)
            return r.status, r.headers.get("content-type", ""), r.body()
        except Exception as e:
            return 0, str(e)[:120], b""

    def close(self):
        try:
            if self._browser: self._browser.close()
            if self._pw: self._pw.stop()
        except Exception:
            pass


# --------------------------------------------------------------------------- collect

def discover(fx: Fetcher, known: set[str], log: dict) -> list[dict]:
    """Walk every listing; return new document rows (not yet in the table)."""
    new, today = [], date.today()
    for src in SOURCES:
        inst, found = src["inst"], 0
        entries: list[tuple[str, str, str]] = []
        for (u, t, st) in src.get("seeds", []):
            entries.append((norm_url(u), t, st))
        if src["mode"] == "constructed":
            entries += [(norm_url(u), t, "central_bank") for u, t in bis_issue_urls(today)]
        for lst in src["lists"]:
            html = fx.render(lst) if src["mode"] == "browser" else ""
            if not html:
                code, ctype, body = fx.get(lst)
                html = body.decode("utf-8", "ignore") if code == 200 else ""
            links = find_links(html, lst, src["link"])
            log.setdefault("listings", {})[lst] = len(links)
            entries += [(u, "", "") for u in links]
        for (u, t, st) in entries:
            if u in known:
                continue
            yr = re.search(r"(20\d\d)", u)
            if yr and int(yr.group(1)) < MIN_YEAR and int(yr.group(1)) > 1990:
                continue
            known.add(u); found += 1
            new.append(dict(url=u, institution=inst, title=t or None,
                            subtype=st or classify(inst, u, t), status="new"))
        log.setdefault("discovered", {})[inst] = found
    return new


def seed_rows(known: set[str]) -> list[dict]:
    rows = []
    if not SEED.exists():
        return rows
    with SEED.open() as f:
        for r in csv.DictReader(f):
            u = norm_url(r["url"])
            if u in known:
                continue
            known.add(u)
            rows.append(dict(url=u, institution=r["institution"], title=r["title"] or None,
                             subtype=r["subtype"] or None, status="new"))
    return rows


def source_for(inst: str) -> dict:
    return next((s for s in SOURCES if s["inst"] == inst), {})


def fetch_one(fx: Fetcher, db: Supa, row: dict, known: set[str], log: dict) -> list[dict]:
    """Download one document, extract text, store original + text. Returns child rows (linked PDFs)."""
    url, inst = row["url"], row["institution"]
    src = source_for(inst)
    is_pdf = url.lower().split("?")[0].endswith(".pdf")
    code, ctype, body = fx.get(url)
    gated = is_pdf and (code != 200 or "pdf" not in ctype.lower() or not body.startswith(b"%PDF"))
    if gated and src.get("gate") == "blackrock":
        fx.blackrock_gate()
        code, ctype, body = fx.get_via_browser(url)
        gated = code != 200 or not body.startswith(b"%PDF")
    if code == 999:
        db.patch(url, {"status": "skipped", "error": "robots.txt disallows"}); return []
    if code != 200 or not body:
        db.patch(url, {"status": "gated" if gated and code == 200 else "failed", "error": f"HTTP {code} {ctype[:60]}"})
        return []
    children: list[dict] = []
    if is_pdf or body.startswith(b"%PDF"):
        if not body.startswith(b"%PDF"):
            db.patch(url, {"status": "gated", "error": "PDF link returned a web page (attestation or login)"}); return []
        text, pages = pdf_text(body)
        title = row.get("title") or Path(urlparse(url).path).stem.replace("-", " ").replace("_", " ")
        ext, ctype_store, html = "pdf", "application/pdf", ""
    else:
        html = body.decode("utf-8", "ignore")
        text = html_text(html)
        if len(text.split()) < MIN_WORDS and src.get("mode") == "browser":
            rendered = fx.render(url, scrolls=1)
            if rendered:
                html = rendered; text = html_text(html)
        title = row.get("title") or html_title(html)
        ext, ctype_store = "html", "text/html"
        for pu in find_links(html, url, src.get("pdf")):
            if pu not in known:
                known.add(pu)
                children.append(dict(url=pu, institution=inst, title=(title + " (full report)") if title else None,
                                     subtype=classify(inst, pu, title or ""), parent_url=url, status="new"))
    words = len(text.split())
    pub = guess_date(url, html, text)
    if pub and int(pub[:4]) < MIN_YEAR and not row.get("seeded"):
        db.patch(url, {"status": "skipped", "error": f"published {pub}", "published": pub}); return children
    h = sha16(body)
    base = f"{slug(inst, 30)}/{(pub or 'undated')[:7]}/{slug(title or h)}_{h}"
    db.put_object(f"{base}.{ext}", body, ctype_store)
    db.put_object(f"{base}.txt", text.encode("utf-8"), "text/plain; charset=utf-8")
    db.patch(url, {"status": "fetched" if words >= MIN_WORDS else "thin", "error": None, "title": title or None,
                   "published": pub, "sha256_16": h, "words": words, "storage_path": f"{base}.{ext}",
                   "text_path": f"{base}.txt", "fetched_at": datetime.now(timezone.utc).isoformat(),
                   "subtype": row.get("subtype") or classify(inst, url, title or "")})
    log["fetched"] = log.get("fetched", 0) + 1
    return children


def cmd_collect(db: Supa, log: dict):
    use_browser = os.environ.get("STREET_NO_BROWSER") != "1"
    fx = Fetcher(use_browser)
    try:
        existing = db.select("select=url")
        known = {r["url"] for r in existing}
        rows = discover(fx, known, log)
        if os.environ.get("STREET_BACKFILL") == "1":
            rows += seed_rows(known)
        if rows:
            db.upsert(rows)
        print(f"collect: {len(rows)} new rows queued")
        todo = db.select("select=url,institution,title,subtype&status=eq.new&order=discovered_at.asc")
        cap = int(os.environ.get("STREET_MAX_FETCH", "120"))
        seeded = {norm_url(r["url"]) for r in csv.DictReader(SEED.open())} if SEED.exists() else set()
        i = 0
        while i < len(todo) and i < cap:
            row = todo[i]; i += 1
            row["seeded"] = row["url"] in seeded
            try:
                kids = fetch_one(fx, db, row, known, log)
                if kids:
                    db.upsert(kids)
                    todo.extend(kids)       # same run picks up the full report
                    cap += len(kids)
            except Exception as e:
                print(f"  ! {row['url']}: {str(e)[:160]}")
                try:
                    db.patch(row["url"], {"status": "failed", "error": str(e)[:300]})
                except Exception:
                    pass
            if i % 20 == 0:
                print(f"  processed {i}/{min(len(todo), cap)}")
    finally:
        fx.close()


# --------------------------------------------------------------------------- cards

ASSETS = ["US equities", "Europe equities", "Japan equities", "EM equities", "China equities",
          "US 10y yield", "Fed policy", "ECB policy", "BoJ policy", "US dollar", "EUR/USD", "USD/JPY",
          "Gold", "Oil", "Copper", "Credit", "US GDP", "US inflation", "Global GDP", "Other"]
VIEWS = ["bullish", "bearish", "neutral"]
SUBTYPES = ["outlook", "report", "article", "podcast", "central_bank"]

CARD_PROMPT = """You are filing a research document into a trader's library. Read it and return ONE JSON object, nothing else.

Rules:
- Paraphrase everything in your own words. Never copy a sentence; no quotation longer than 8 words.
- Only report what the document says. No outside knowledge, no opinions of your own.
- Numbers (targets, forecasts) exactly as the document gives them, with their horizon.
- Empty lists are fine when the document has nothing for a field.

Schema:
{
 "title": "document title",
 "published": "YYYY-MM-DD or null",
 "subtype": one of %s,
 "summary": "2-3 sentences: the main argument",
 "takeaways": ["3 to 6 short points, the most decision-relevant first"],
 "calls": [{"asset": one of %s, "view": one of %s, "target": "level or forecast with horizon, or null", "detail": "under 20 words"}],
 "sectors": [{"sector": "GICS sector or industry", "view": "overweight|underweight|neutral", "why": "under 15 words"}],
 "tickers": ["US tickers of companies the document names explicitly, max 12"],
 "themes": ["2 to 5 short theme tags, e.g. AI capex, tariffs, fiscal"],
 "risks": ["up to 4 risks the document names"],
 "relevance": "one sentence: what this means for a systematic, long-only US equity swing-trading book"
}

Institution: %s
URL: %s
Hint title: %s

DOCUMENT TEXT:
%s"""


def parse_card(raw: str) -> dict:
    """Pull the JSON object out of a model reply and coerce it to the schema."""
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise ValueError("no JSON object in reply")
    c = json.loads(m.group(0))
    out = {
        "title": str(c.get("title") or "")[:240],
        "published": c.get("published") if re.match(r"^\d{4}-\d{2}-\d{2}$", str(c.get("published") or "")) else None,
        "subtype": c.get("subtype") if c.get("subtype") in SUBTYPES else None,
        "summary": str(c.get("summary") or "")[:900],
        "takeaways": [str(x)[:300] for x in (c.get("takeaways") or [])][:6],
        "calls": [], "sectors": [],
        "tickers": [t for t in (str(x).upper().strip() for x in (c.get("tickers") or [])) if re.match(r"^[A-Z]{1,5}(\.[A-Z])?$", t)][:12],
        "themes": [str(x)[:40] for x in (c.get("themes") or [])][:5],
        "risks": [str(x)[:200] for x in (c.get("risks") or [])][:4],
        "relevance": str(c.get("relevance") or "")[:400],
    }
    for k in c.get("calls") or []:
        if not isinstance(k, dict):
            continue
        a = k.get("asset") if k.get("asset") in ASSETS else "Other"
        v = str(k.get("view") or "").lower()
        out["calls"].append({"asset": a, "view": v if v in VIEWS else "neutral",
                             "target": (str(k["target"])[:120] if k.get("target") else None),
                             "detail": str(k.get("detail") or "")[:200]})
    out["calls"] = out["calls"][:12]
    for s in c.get("sectors") or []:
        if isinstance(s, dict) and s.get("sector"):
            v = str(s.get("view") or "").lower()
            out["sectors"].append({"sector": str(s["sector"])[:60],
                                   "view": v if v in ("overweight", "underweight", "neutral") else "neutral",
                                   "why": str(s.get("why") or "")[:150]})
    out["sectors"] = out["sectors"][:10]
    return out


def extract_card(text: str, title: str | None) -> dict:
    """No API key: a plain card from the opening paragraphs, clearly marked."""
    paras = [p.strip() for p in text.split("\n") if len(p.split()) >= 12][:4]
    summ = " ".join(paras[:2])
    return {"title": title or "", "published": None, "subtype": None,
            "summary": (summ[:400] + "…") if len(summ) > 400 else summ,
            "takeaways": [], "calls": [], "sectors": [], "tickers": [], "themes": [], "risks": [],
            "relevance": "", "extract_only": True}


def call_claude(prompt: str, key: str, model: str) -> str:
    for attempt in range(4):
        r = requests.post("https://api.anthropic.com/v1/messages",
                          headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": model, "max_tokens": 1800, "messages": [{"role": "user", "content": prompt}]},
                          timeout=180)
        if r.status_code in (429, 500, 502, 503, 529):
            time.sleep(15 * (attempt + 1)); continue
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json().get("content", []))
    raise RuntimeError("Claude API kept failing")


def cmd_card(db: Supa, log: dict):
    key, model = os.environ.get("ANTHROPIC_API_KEY", ""), os.environ.get("STREET_MODEL", "claude-sonnet-4-6")
    cap = int(os.environ.get("STREET_MAX_CARDS", "60"))
    # newest first, so a capped run spends its budget on what matters now
    todo = db.select("select=url,institution,title,text_path,published&status=eq.fetched&card=is.null"
                     "&order=published.desc.nullslast")
    if not key:
        print("card: ANTHROPIC_API_KEY not set — writing plain extract cards")
    n = 0
    for row in todo[:cap]:
        try:
            text = db.get_object(row["text_path"]).decode("utf-8", "ignore")
            if key:
                prompt = CARD_PROMPT % (SUBTYPES, ASSETS, VIEWS, row["institution"], row["url"],
                                        row.get("title") or "", text[:MAX_CARD_CHARS])
                card = parse_card(call_claude(prompt, key, model)); used = model
            else:
                card = extract_card(text, row.get("title")); used = "extract"
            patch = {"card": card, "card_model": used, "carded_at": datetime.now(timezone.utc).isoformat()}
            if card.get("published") and not row.get("published"):
                patch["published"] = card["published"]
            if card.get("title") and not row.get("title"):
                patch["title"] = card["title"]
            db.patch(row["url"], patch); n += 1
        except Exception as e:
            print(f"  ! card {row['url']}: {str(e)[:160]}")
            log.setdefault("card_errors", []).append(row["url"])
    log["carded"] = n
    print(f"card: {n} cards written ({max(0, len(todo) - cap)} left for the next run)")


# --------------------------------------------------------------------------- retention

RETAIN_DAYS = int(os.environ.get("STREET_RETAIN_DAYS", "30"))


def expired_rows(rows: list[dict], now: datetime, days: int) -> list[dict]:
    """Pure: rows whose stored original is older than `days` (by when we fetched it)."""
    out = []
    for r in rows:
        f = r.get("fetched_at")
        if not f or not r.get("storage_path"):
            continue
        t = datetime.fromisoformat(f.replace("Z", "+00:00"))
        if (now - t).days >= days:
            out.append(r)
    return out


def cmd_prune(db: Supa, log: dict):
    """Delete originals past retention. The row stays (status 'expired', source link kept);
    the extracted .txt stays. Archiving to Google Drive instead would slot in here."""
    rows = db.select("select=url,storage_path,fetched_at&status=eq.fetched&storage_path=not.is.null")
    old = expired_rows(rows, datetime.now(timezone.utc), RETAIN_DAYS)
    for i in range(0, len(old), 100):
        chunk = old[i:i + 100]
        db.delete_objects([r["storage_path"] for r in chunk])
        for r in chunk:
            db.patch(r["url"], {"status": "expired", "storage_path": None})
    log["pruned"] = len(old)
    print(f"prune: {len(old)} originals older than {RETAIN_DAYS} days deleted")


# --------------------------------------------------------------------------- export

TYPE_LABEL = {"outlook": "Outlook", "report": "Report", "article": "Article", "podcast": "Podcast", "central_bank": "Central bank"}
SHORT = {"Goldman Sachs": "GS", "Morgan Stanley": "MS", "JPMorgan": "JPM", "JPMorgan Asset Management": "JPM AM",
         "BlackRock Investment Institute": "BLK", "Federal Reserve": "Fed", "ECB": "ECB", "BIS": "BIS"}


def build_export(rows: list[dict], today: date | None = None, retain_days: int = 30) -> dict:
    """Pure: table rows -> the JSON the app reads. Every fetched or expired document, newest first."""
    today = today or date.today()
    docs = []
    for r in rows:
        if r.get("status") not in ("fetched", "expired"):
            continue
        c = r.get("card") or {}
        sub = r.get("subtype") or c.get("subtype") or "article"
        path = r.get("storage_path")
        fetched = (r.get("fetched_at") or "")[:16] or None      # UTC "YYYY-MM-DDTHH:MM": the app's "new since last visit"
        docs.append({
            "id": r.get("sha256_16") or sha16(r["url"].encode()),
            "inst": r["institution"], "short": SHORT.get(r["institution"], r["institution"][:6]),
            "title": r.get("title") or c.get("title") or Path(urlparse(r["url"]).path).stem,
            "published": r.get("published") or c.get("published"),
            "type": sub, "type_label": TYPE_LABEL.get(sub, sub.title()),
            "fmt": "pdf" if r["url"].lower().split("?")[0].endswith(".pdf") or (path or "").endswith(".pdf") else "html",
            "source": r.get("parent_url") or r["url"], "doc_url": r["url"],
            "file": path if r.get("status") == "fetched" else None,
            "fetched": fetched,
            "expires": (date.fromisoformat(fetched[:10]).toordinal() + retain_days) if fetched else None,
            "words": r.get("words"),
            "summary": c.get("summary") if c and not c.get("extract_only") else None,
        })
    for d in docs:      # ordinal -> ISO date (kept as an int above to stay pure-arithmetic)
        if d["expires"]:
            d["expires"] = date.fromordinal(d["expires"]).isoformat()
    # an article page whose full report (PDF) was also collected: list the report, link the page
    has_child = {d["source"] for d in docs if d["source"] != d["doc_url"]}
    docs = [d for d in docs if d["source"] != d["doc_url"] or d["doc_url"] not in has_child]
    # one entry per sha (the same PDF reached from two pages)
    seen, uniq = set(), []
    for d in sorted(docs, key=lambda d: (d["published"] or "0000", d["title"]), reverse=True):
        if d["id"] in seen:
            continue
        seen.add(d["id"]); uniq.append(d)
    counts_inst, counts_type = {}, {}
    for d in uniq:
        counts_inst[d["inst"]] = counts_inst.get(d["inst"], 0) + 1
        counts_type[d["type"]] = counts_type.get(d["type"], 0) + 1
    return {"asof": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "n": len(uniq), "retain_days": retain_days,
            "counts": {"institution": counts_inst, "type": counts_type}, "docs": uniq}


def cmd_export(db: Supa, log: dict):
    rows = db.select("select=url,institution,title,subtype,parent_url,published,words,sha256_16,card,status,storage_path,fetched_at"
                     "&status=in.(fetched,expired)")
    out = build_export(rows, retain_days=RETAIN_DAYS)
    status = db.select("select=status")
    out["pipeline"] = {s: sum(1 for r in status if r["status"] == s) for s in sorted({r["status"] for r in status})}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    log["exported"] = out["n"]
    print(f"export: {out['n']} documents -> {OUT.relative_to(HERE)} · pipeline {out['pipeline']}")


# --------------------------------------------------------------------------- main

def main(argv=None) -> int:
    mode = (argv or sys.argv[1:] or ["all"])[0]
    if mode not in ("collect", "card", "prune", "export", "all"):
        sys.exit(__doc__)
    db, log = Supa(), {"started": datetime.now(timezone.utc).isoformat(), "mode": mode}
    try:
        if mode in ("collect", "all"):
            cmd_collect(db, log)
        if mode == "card" or (mode == "all" and os.environ.get("STREET_CARDS") == "1"):
            if os.environ.get("STREET_CARDS") != "1":
                print("card: switched off (set STREET_CARDS=1 to enable)")
            else:
                cmd_card(db, log)
        if mode in ("prune", "all"):
            cmd_prune(db, log)
        if mode in ("export", "all"):
            cmd_export(db, log)
    finally:
        log["finished"] = datetime.now(timezone.utc).isoformat()
        RUNLOG.parent.mkdir(exist_ok=True)
        RUNLOG.write_text(json.dumps(log, indent=1))
        print("run log:", json.dumps({k: v for k, v in log.items() if k != "listings"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
