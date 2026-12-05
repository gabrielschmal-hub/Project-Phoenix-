"""Offline tests for street_research.py: parsing, cards, export. No network."""
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import street_research as sr  # noqa: E402


def test_find_links_filters_and_dedupes():
    html = ('<a href="/insights/articles/why-us-stocks-may-grind-higher">x</a>'
            '<a href="/insights/articles/why-us-stocks-may-grind-higher/#top">dup</a>'
            '<a href="/insights/articles/short">too short</a>'
            '<a href="https://other.com/insights/articles/abcdefghijk">other host</a>')
    src = sr.source_for("Goldman Sachs")
    out = sr.find_links(html, "https://www.goldmansachs.com/insights/markets", src["link"])
    assert out == ["https://www.goldmansachs.com/insights/articles/why-us-stocks-may-grind-higher"]


def test_fed_links():
    html = ('<a href="/newsevents/pressreleases/monetary20261209a.htm">s</a>'
            '<a href="/monetarypolicy/fomcminutes20261028.htm">m</a>'
            '<a href="/monetarypolicy/beigebook202611.htm">b</a>'
            '<a href="/newsevents/pressreleases/other20261209a.htm">no</a>')
    out = sr.find_links(html, "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", sr.source_for("Federal Reserve")["link"])
    assert len(out) == 3


def test_pdf_links_goldman():
    html = '<a href="https://www.gspublishing.com/content/research/en/reports/2026/11/14/abc.pdf">Read</a>'
    out = sr.find_links(html, "https://www.goldmansachs.com/insights/outlooks/x", sr.source_for("Goldman Sachs")["pdf"])
    assert out and out[0].endswith("abc.pdf")


def test_guess_date_order():
    assert sr.guess_date("u", '<meta property="article:published_time" content="2026-11-14T08:00:00Z">') == "2026-11-14"
    assert sr.guess_date("https://www.gspublishing.com/content/research/en/reports/2025/12/18/x.pdf") == "2025-12-18"
    assert sr.guess_date("https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm") == "2026-12-09"
    assert sr.guess_date("u", "", "Published Nov 18, 2026 by the team") == "2026-11-18"
    assert sr.guess_date("u", "", "London, 14 November 2026") == "2026-11-14"
    assert sr.guess_date("u", "", "no date here") is None


def test_classify():
    assert sr.classify("Goldman Sachs", "https://www.goldmansachs.com/insights/goldman-sachs-exchanges/x", "") == "podcast"
    assert sr.classify("Morgan Stanley", "https://x/insights/articles/stock-market-investment-outlook-2027", "") == "outlook"
    assert sr.classify("ECB", "https://x", "") == "central_bank"
    assert sr.classify("JPMorgan", "https://x/a.pdf", "Notes") == "report"


def test_html_text_strips_chrome():
    html = "<html><nav>Menu Menu</nav><main><h1>Title</h1><p>First paragraph of the piece.</p><p>First paragraph of the piece.</p></main><footer>Legal</footer></html>"
    t = sr.html_text(html)
    assert "Menu" not in t and "Legal" not in t
    assert t.count("First paragraph") == 1


def test_parse_card_coerces():
    raw = "Here you go:\n" + json.dumps({
        "title": "Macro Outlook 2027", "published": "2026-11-14", "subtype": "outlook", "summary": "s",
        "takeaways": ["a", "b"], "calls": [{"asset": "US equities", "view": "Bullish", "target": "S&P 500 8,000 end-2027"},
                                           {"asset": "Bitcoin", "view": "up"}],
        "sectors": [{"sector": "Utilities", "view": "overweight"}], "tickers": ["nvda", "not a ticker", "BRK.B"],
        "themes": ["AI capex"], "risks": ["AI capex peak"], "relevance": "r"})
    c = sr.parse_card(raw)
    assert c["calls"][0] == {"asset": "US equities", "view": "bullish", "target": "S&P 500 8,000 end-2027", "detail": ""}
    assert c["calls"][1]["asset"] == "Other" and c["calls"][1]["view"] == "neutral"
    assert c["tickers"] == ["NVDA", "BRK.B"]
    assert c["published"] == "2026-11-14"


def _row(url, inst, pub, sub, parent=None, sha=None, status="fetched", path="x/y.pdf", fetched="2026-12-01T06:00:00+00:00"):
    return {"url": url, "institution": inst, "title": url[-12:], "subtype": sub, "parent_url": parent, "status": status,
            "published": pub, "words": 5000, "sha256_16": sha, "storage_path": path if status == "fetched" else None,
            "fetched_at": fetched, "card": None}


def test_export_lists_documents_and_dedupes():
    rows = [
        _row("https://gs/a.pdf", "Goldman Sachs", "2026-11-14", "outlook", sha="a1"),
        _row("https://ms/page", "Morgan Stanley", "2026-11-18", "article", sha="b0", path="x/p.html"),   # parent of the pdf below
        _row("https://ms/r.pdf", "Morgan Stanley", "2026-11-18", "outlook", parent="https://ms/page", sha="b1"),
        _row("https://dup/r.pdf", "Morgan Stanley", "2026-11-18", "outlook", sha="b1"),                   # same bytes, other link
        _row("https://fed/old", "Federal Reserve", "2026-10-28", "central_bank", sha="c1", status="expired"),
        _row("https://x/thin", "ECB", "2026-11-01", "central_bank", sha="d1", status="thin"),
        _row("https://gs/blocked", "Goldman Sachs", "2026-11-20", "article", sha="e1", status="blocked"),
    ]
    out = sr.build_export(rows, today=date(2026, 12, 5), retain_days=30)
    assert out["n"] == 4
    gs = [d for d in out["docs"] if d["doc_url"] == "https://gs/blocked"][0]
    assert gs["link_only"] and gs["file"] is None                # refused by the site: a link, never a download
    ms = [d for d in out["docs"] if d["inst"] == "Morgan Stanley"][0]
    assert ms["doc_url"] == "https://ms/r.pdf" and ms["source"] == "https://ms/page" and ms["fmt"] == "pdf"
    fed = [d for d in out["docs"] if d["inst"] == "Federal Reserve"][0]
    assert fed["file"] is None                                    # expired: listed, links to the source only
    assert ms["expires"] == "2026-12-31"
    assert [d["published"] for d in out["docs"]] == sorted([d["published"] for d in out["docs"]], reverse=True)
    assert "summary" in ms and ms["summary"] is None              # no AI cards


def test_expired_rows():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    rows = [{"url": "a", "storage_path": "p", "fetched_at": "2026-12-01T06:00:00+00:00"},
            {"url": "b", "storage_path": "p", "fetched_at": "2026-12-20T06:00:00Z"},
            {"url": "c", "storage_path": None, "fetched_at": "2026-10-01T06:00:00Z"}]
    assert [r["url"] for r in sr.expired_rows(rows, now, 30)] == ["a"]


def test_seed_file_is_clean():
    rows = list(__import__("csv").DictReader(sr.SEED.open()))
    assert len(rows) >= 150
    assert all(r["url"].startswith("http") and r["institution"] for r in rows)
    assert len({r["url"] for r in rows}) == len(rows)


def test_bis_issue_urls():
    u = sr.bis_issue_urls(date(2026, 12, 5))
    assert u[-1][0].endswith("qr-202612") and len(u) == 3


def test_queue_interleaves_institutions():
    rows = [{"url": f"g{i}", "institution": "Goldman Sachs"} for i in range(5)] + \
           [{"url": "f1", "institution": "Federal Reserve"}, {"url": "e1", "institution": "ECB"}]
    assert [r["url"] for r in sr.queue_order(rows)][:3] == ["g0", "f1", "e1"]
