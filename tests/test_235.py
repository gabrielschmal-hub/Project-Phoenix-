"""23/5 trading (from 6 Dec 2026): bars and GEX spot stay on the regular session."""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import phoenix as px  # noqa: E402

UTC = dt.timezone.utc


def at(y, m, d, h, mi=0):
    return dt.datetime(y, m, d, h, mi, tzinfo=UTC)


def test_sunday_overnight_session_is_not_a_close():
    # Sun 6 Dec 21:30 ET = Mon 02:30 UTC: overnight trading for Monday is live, Friday is the last close
    assert px.last_closed_session(at(2026, 12, 7, 2, 30)) == dt.date(2026, 12, 4)


def test_morning_run_uses_previous_session():
    # Mon 05:25 UTC (00:25 ET) map run
    assert px.last_closed_session(at(2026, 12, 7, 5, 25)) == dt.date(2026, 12, 4)
    # Tue 05:25 UTC -> Monday closed
    assert px.last_closed_session(at(2026, 12, 8, 5, 25)) == dt.date(2026, 12, 7)


def test_after_the_close_same_day():
    # Mon 16:20 ET = 21:20 UTC: Monday has closed (even though Tuesday's overnight opens at 21:00 ET)
    assert px.last_closed_session(at(2026, 12, 7, 21, 20)) == dt.date(2026, 12, 7)
    # Mon 15:59 ET: still open
    assert px.last_closed_session(at(2026, 12, 7, 20, 59)) == dt.date(2026, 12, 4)


def test_holiday_skipped():
    # Fri 25 Dec 2026 is Christmas: on Sat 26 the last close is Thu 24 Dec
    assert px.last_closed_session(at(2026, 12, 26, 12)) == dt.date(2026, 12, 24)


def test_cboe_spot_prefers_official_close():
    data = {"current_price": 61.80, "close": 61.80}
    closes = {"INTC": ("2026-12-02", 62.54)}
    assert px.cboe_spot("INTC", data, closes=closes, cutoff="2026-12-02") == (62.54, "official_close")
    # a close from an older session is not used
    s, src = px.cboe_spot("INTC", data, closes={"INTC": ("2026-12-01", 59.2)}, cutoff="2026-12-02")
    assert src in ("chart_close", "current_price")
    # indexes keep current_price (not calculated overnight)
    assert px.cboe_spot("_SPX", {"current_price": 6810.5}, closes={}, cutoff="2026-12-02") == (6810.5, "current_price")
    assert px.cboe_spot("XYZ", {}, closes={}, cutoff="2026-12-02") == (None, "none")


def test_note_official_close_keeps_latest():
    px._OFFICIAL_CLOSE.clear()
    px.note_official_close("aapl", "2026-12-03", 350.0)
    px.note_official_close("AAPL", "2026-12-02", 340.0)
    assert px._OFFICIAL_CLOSE["AAPL"] == ("2026-12-03", 350.0)


def test_map_spot_is_the_live_price_with_the_close_beside_it(monkeypatch):
    """23/5: the map shows what the market shows; the official close is kept next to it."""
    monkeypatch.setattr(px, "_cboe_get", lambda sym, **k: ({"data": {"current_price": 59.33, "close": 59.33, "options": [{"x": 1}]}}, "ok"))
    monkeypatch.setattr(px, "_closed_cutoff", lambda: "2026-12-04")
    px._OFFICIAL_CLOSE.clear()
    px.note_official_close("INTC", "2026-12-04", 62.54)
    spot, chain, note = px._cboe_chain("INTC")
    assert spot == 59.33 and note == "ok"
    assert px._SPOT_CLOSE["INTC"] == (62.54, "official_close", "2026-12-04")
