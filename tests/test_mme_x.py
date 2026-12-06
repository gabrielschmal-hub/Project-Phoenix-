"""MME-X (arm X, 23/5): clock, freshness, entries in any session, stops on the live quote, the morning review,
and that the v1.5.0 engine never touches arm X. Run: python -m pytest tests/test_mme_x.py -q"""
import os, sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from trading import mme_ft as M
from trading import mme_x as XM

R = M.load_rules()
X = XM.load_x()
UTC = timezone.utc


def T(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=UTC)


# ---------------------------------------------------------------- clock

def test_window_is_italy_time():
    assert not XM.in_window(T(2026, 12, 7, 4, 59), X)        # 05:59 Rome
    assert XM.in_window(T(2026, 12, 7, 5, 0), X)             # 06:00 Rome
    assert XM.in_window(T(2026, 12, 7, 21, 59), X)           # 22:59 Rome
    assert not XM.in_window(T(2026, 12, 7, 22, 0), X)        # 23:00 Rome
    assert not XM.in_window(T(2026, 12, 12, 10, 0), X)       # Saturday


def test_sessions_and_trade_dates():
    assert XM.session_et(T(2026, 12, 7, 5, 30), X) == "overnight"     # 00:30 ET
    assert XM.session_et(T(2026, 12, 7, 10, 0), X) == "pre"           # 05:00 ET (London open)
    assert XM.session_et(T(2026, 12, 7, 15, 0), X) == "regular"
    assert XM.session_et(T(2026, 12, 7, 21, 30), X) == "post"         # 16:30 ET
    assert XM.session_et(T(2026, 12, 8, 1, 30), X) == "pause"         # 20:30 ET
    # Monday 00:30 ET belongs to Monday; Monday 22:00 ET (Tue 03:00 UTC) to Tuesday; Friday 21:00 ET to nothing
    assert XM.trade_date(T(2026, 12, 7, 5, 30), R) == date(2026, 12, 7)
    assert XM.trade_date(T(2026, 12, 8, 3, 0), R) == date(2026, 12, 8)
    assert XM.trade_date(T(2026, 12, 12, 2, 0), R) is None
    assert XM.trade_date(T(2026, 12, 25, 15, 0), R) is None           # Christmas


def test_fresh_quotes_only():
    now = T(2026, 12, 7, 6, 0)
    s = [(now - timedelta(minutes=5), 100.0, now - timedelta(minutes=6))]
    assert XM.fresh(s, now, 20)[0] == 100.0
    s = [(now - timedelta(minutes=5), 100.0, now - timedelta(hours=9))]       # the lane ran, the quote is yesterday's
    p, age, why = XM.fresh(s, now, 20)
    assert p is None and "stale" in why
    assert XM.fresh([], now, 20)[0] is None


# ---------------------------------------------------------------- engine

class FakeX(XM.XData):
    def __init__(self, rows, quotes, map_date, bars=None):
        self.rows, self.q, self.md, self.b = rows, quotes, map_date, bars or {}
        self.trs, self.days, self.nid, self.beats = [], {}, 1, []
    def map(self): return self.rows, self.md, "x"
    def chains(self):
        return {"AAA": [["2026-12-18", "P", 200, 5000, .3, .02], ["2026-12-18", "C", 206, 4000, .3, .02],
                        ["2026-12-18", "C", 210, 4000, .3, .02], ["2026-12-18", "P", 192, 4000, .3, .02],
                        ["2026-12-18", "C", 224, 4000, .3, .02]]}, "x"
    def earnings(self, tk): return "2027-02-01", False
    def bars(self, tk): return self.b.get(tk, {})
    def commit(self): return "test"
    def quotes(self, tks, since, until):
        return {k: [r for r in v if since <= r[0] <= until] for k, v in self.q.items() if k in tks}
    def x_trades(self, st=("open",)): return [dict(t) for t in self.trs if t["arm"] == "X" and t["status"] in st]
    def x_all(self): return [dict(t) for t in self.trs if t["arm"] == "X"]
    def insert_trade(self, row):
        row = dict(row); row["id"] = self.nid; self.nid += 1; self.trs.append(row); return row
    def update_trade(self, tid, patch):
        for t in self.trs:
            if t["id"] == tid: t.update(patch)
    def put_day(self, d, kind, data, dry): self.days[(d, kind)] = {"data": data}
    def get_day(self, d, kind): return self.days.get((d, kind))
    def heartbeat(self, lane, ok, note=""): self.beats.append((lane, ok, note))


ROWS = {"AAA": {"ticker": "AAA", "em": 4.0, "em_src": "atm_iv", "flip": 190.0, "support": 200.0, "resist": 206.0,
                "support_tiered": [200.0, 192.0], "stale_days": 0}}


def q(ts, px, age_min=1):
    return (ts, px, ts - timedelta(minutes=age_min))


def test_overnight_entry_then_stop_seen_in_premarket(monkeypatch):
    sent = []
    monkeypatch.setattr(M, "notify", lambda *a, **k: sent.append(a) or True)
    t1 = T(2026, 12, 7, 6, 0)                      # 07:00 Rome, 01:00 ET, overnight session of Monday 7 Dec
    F = FakeX(ROWS, {"AAA": [q(t1 - timedelta(minutes=3), 200.6)]}, "2026-12-04")
    out = XM.run_check(t1, R, X, F)
    assert out["session"] == "overnight" and out["entries"] == ["AAA"]
    a = [t for t in F.trs if t["acct"] == 2000][0]
    assert a["arm"] == "X" and a["d_open"] == "2026-12-07" and a["stop"] == 196.0
    assert abs(a["fill"] - 200.6 * 1.0015) < 1e-6                   # assumed overnight spread
    assert a["entry"]["session"] == "overnight"
    assert sent and "MME-X" in sent[0][0]
    # same trade date: no second entry on the same name
    t2 = t1 + timedelta(minutes=15)
    F.q["AAA"].append(q(t2 - timedelta(minutes=2), 200.4))
    out = XM.run_check(t2, R, X, F)
    assert out["entries"] == [] and len([t for t in F.trs if t["acct"] == 2000]) == 1
    # 05:00 ET (London): the quote is under the stop -> sold at the quote seen, not at the stop
    t3 = T(2026, 12, 7, 10, 0)
    F.q["AAA"].append(q(t3 - timedelta(minutes=2), 195.0))
    out = XM.run_check(t3, R, X, F)
    a = [t for t in F.trs if t["acct"] == 2000][0]
    assert a["status"] == "closed" and a["exits"][0]["session"] == "pre"
    assert a["exits"][0]["px"] < 196.0 and a["r"] < -1.0
    day = F.days[(date(2026, 12, 7), "x_day")]["data"]
    assert day["by_session"]["overnight"]["entries"] == 1 and day["by_session"]["pre"]["exits"] == 1
    assert day["equity"]["X"]["2000"]["n_closed"] == 1


def test_stale_quotes_are_never_traded():
    t1 = T(2026, 12, 7, 6, 0)
    F = FakeX(ROWS, {"AAA": [q(t1 - timedelta(minutes=3), 200.6, age_min=600)]}, "2026-12-04")
    out = XM.run_check(t1, R, X, F)
    assert out["entries"] == [] and out["stale"] == 1 and not F.trs


def test_above_the_band_waits():
    t1 = T(2026, 12, 7, 6, 0)
    F = FakeX(ROWS, {"AAA": [q(t1 - timedelta(minutes=3), 203.0)]}, "2026-12-04")
    assert XM.run_check(t1, R, X, F)["entries"] == []


def test_outside_window_and_weekend_do_nothing():
    F = FakeX(ROWS, {}, "2026-12-04")
    assert "skipped" in XM.run_check(T(2026, 12, 7, 23, 0), R, X, F)          # midnight Rome
    assert "skipped" in XM.run_check(T(2026, 12, 12, 12, 0), R, X, F)         # Saturday


def test_morning_review_raises_with_the_official_close(monkeypatch):
    monkeypatch.setattr(M, "notify", lambda *a, **k: True)
    t1 = T(2026, 12, 7, 15, 0)                       # 10:00 ET Monday: regular session entry
    F = FakeX(ROWS, {"AAA": [q(t1 - timedelta(minutes=3), 200.8)]}, "2026-12-07",
              bars={"AAA": {"2026-12-07": {"o": 200.8, "h": 211.0, "l": 200.5, "c": 210.5}}})
    XM.run_check(t1, R, X, F)
    a = [t for t in F.trs if t["acct"] == 2000][0]
    assert a["status"] == "open" and a["stop"] == 196.0
    # Tuesday 06:30 Rome (00:30 ET): Monday's session has closed and its bar exists -> R10 / T1 review once
    t2 = T(2026, 12, 8, 5, 30)
    F.md = "2026-12-08"
    F.q["AAA"].append(q(t2 - timedelta(minutes=3), 209.0))
    out = XM.run_check(t2, R, X, F)
    a = [t for t in F.trs if t["acct"] == 2000][0]
    assert a["stop"] > 196.0 and out["review"]["session"] == "2026-12-07"
    assert F.days[(date(2026, 12, 7), "x_review")]["data"]["done"] is True
    again = XM.run_check(t2 + timedelta(minutes=15), R, X, F)
    assert again["review"] is None                     # once per session


def test_v150_engine_ignores_arm_x():
    """Data.trades (the v1.5.0 engine's query) excludes arm X; its 5-minute prices are regular-session only."""
    seen = {}
    class D(M.Data):
        def get(self, table, params):
            seen.update(params); return []
    D().trades()
    assert seen.get("arm") == "neq.X"
    et_pre = T(2026, 12, 7, 13, 0)     # 08:00 ET
    assert not M.in_rth(et_pre) and M.in_rth(T(2026, 12, 7, 14, 30)) and M.in_rth(T(2026, 12, 7, 21, 0))
    assert not M.in_rth(T(2026, 12, 7, 21, 5))
