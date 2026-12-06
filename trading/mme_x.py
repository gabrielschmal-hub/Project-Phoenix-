"""
MME-X — the extended-hours arm of the MME forward test (rules: controls/mme_x_rules_v0_1.json).

From 6 Dec 2026 US stocks trade 23 hours a day, 5 days a week. Arm X asks what MME does when it may act outside
09:30-16:00 ET. It runs every 15 minutes from 06:00 to 23:00 Italy time (nothing while we sleep), on both accounts,
with arm C's entry rules (every MME v1.5.0 rule except the SPX colour: the S&P 500 index is not calculated overnight).
There is no backtest — 23/5 data did not exist before — so this is where the evidence starts.

What changes against arm C, and only this:
  * entries: at any check in the window, if the live quote is inside the band (wall .. wall + 0.25 EM); bought at the
    quote, with an assumed extra spread outside the regular session (logged on every fill);
  * stops: watched at every check on the live quote, in every session; the exit is the quote seen, not the stop level;
  * one entry per name per US trade date (after 20:00 ET the trade date is the next trading day);
  * the morning review (R10, R11, T1) is arm C's, on official regular-session closes.
Levels (walls, flip, EM) are the latest morning map: they come from option open interest, which does not change
overnight. A price is used only when its quote is fresh; stale overnight quotes are counted, never traded.

Trades go to Supabase mme_ft_trades with arm "X"; the day log and equity to mme_ft_days kind "x_day" (one row per
trade date) and "x_review". trading/mme_ft.py never touches arm X rows (Data.trades excludes them).
"""
import json, os
from datetime import date, datetime, time as dtime, timedelta, timezone

from trading import mme_ft as ft

try:
    from zoneinfo import ZoneInfo
    ET, ROME = ZoneInfo("America/New_York"), ZoneInfo("Europe/Rome")
except Exception:                                      # pragma: no cover
    ET = ROME = None

ARM = "X"
X_FILES = [os.path.join(ft.ROOT, "controls", n) for n in ("mme_x_rules_v0.1.json", "mme_x_rules_v0_1.json")]


def load_x(path=None):
    for p in ([path] if path else X_FILES):
        if p and os.path.exists(p):
            with open(p) as f:
                return json.load(f)
    raise FileNotFoundError("MME-X rules not found: " + ", ".join(X_FILES))


# ============================================================ clock (pure, unit-tested)

def _hm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def in_window(now, X):
    """06:00-23:00 Italy time, Monday to Friday."""
    r = now.astimezone(ROME)
    w = X["window_rome"]
    return r.weekday() < 5 and _hm(w["from"]) <= r.time() < _hm(w["to"])


def session_et(now, X):
    """overnight | pre | regular | post | pause, from the New York clock."""
    t = now.astimezone(ET).time()
    for name, (a, b) in X["sessions_et"].items():
        a, b = _hm(a), _hm(b)
        if (a <= t < b) if a < b else (t >= a or t < b):
            return name
    return "pause"


def trade_date(now, R):
    """The US trade date a trade at `now` carries. Overnight (from 21:00 ET) trades carry the NEXT day's date.
    None when the market is closed (weekend, holiday, Friday evening to Sunday 21:00 ET)."""
    et = now.astimezone(ET)
    d = et.date() + (timedelta(days=1) if et.time() >= dtime(20, 0) else timedelta(0))
    return d if ft.is_trading_day(d, R) else None


def fresh(series, now, fresh_min):
    """Latest price at or before `now` whose quote is at most fresh_min old. series: [(ts, last, quote_ts|None)].
    Returns (price, age_min, None) or (None, age_min|None, reason)."""
    last = None
    for row in series or []:
        if row[0] <= now:
            last = row
        else:
            break
    if not last:
        return None, None, "no quote"
    qts = last[2] or last[0]
    age = (now - qts).total_seconds() / 60.0
    if age > fresh_min:
        return None, round(age), f"stale quote ({round(age)} min old)"
    return float(last[1]), round(age, 1), None


def spread(sess, X, R):
    return R["costs"]["slip"] if sess == "regular" else float(X["costs"]["spread_outside_rth"])


def equity_x(trades, R, accounts):
    """Arm X per account: realised, open at the last price seen, equity, counts (mme_ft.equity's shape)."""
    out = {}
    for a in accounts:
        ts = [t for t in trades if t["arm"] == ARM and int(t["acct"]) == int(a) and t["status"] in ("open", "closed")]
        real = sum(float(t.get("pnl") or 0) for t in ts if t["status"] == "closed")
        opn = 0.0
        for t in ts:
            if t["status"] == "open":
                last = float((t.get("entry") or {}).get("last_px") or t.get("fill") or 0)
                opn += (last - float(t["fill"])) * ft.remaining(t) + sum(float(x["pnl"]) for x in (t.get("exits") or [])) \
                       - ft.commission(float(t["qty"] or 0), "buy", R)
        closed = [t for t in ts if t["status"] == "closed"]
        rs = [float(t["r"]) for t in closed if t.get("r") is not None]
        out[str(a)] = {"realised": round(real, 2), "open": round(opn, 2), "equity": round(a + real + opn, 2),
                       "n_open": sum(1 for t in ts if t["status"] == "open"), "n_closed": len(closed),
                       "sum_r": round(sum(rs), 2), "wins": sum(1 for r in rs if r > 0)}
    return {ARM: out}


# ============================================================ data

class XData(ft.Data):
    def x_trades(self, statuses=("open",)):
        return self.get("mme_ft_trades", {"select": "*", "arm": f"eq.{ARM}", "status": "in.(" + ",".join(statuses) + ")", "order": "id.asc"})

    def x_all(self):
        return self.get("mme_ft_trades", {"select": "*", "arm": f"eq.{ARM}", "order": "id.asc"})

    def quotes(self, tickers, since, until):
        """{tk: [(ts, last, quote_ts|None), ...]} from prices_intraday (quote_ts: the quote's own time, when stored)."""
        if not tickers:
            return {}
        q = {"ticker": "in.(" + ",".join(sorted(set(tickers))) + ")", "ts": f"gte.{since.isoformat()}",
             "and": f"(ts.lte.{until.isoformat()})", "order": "ts.asc"}
        try:
            rows = self.get("prices_intraday", dict(q, select="ticker,ts,last,quote_ts"))
        except RuntimeError:                       # before the quote_ts column exists
            rows = self.get("prices_intraday", dict(q, select="ticker,ts,last"))
        out = {}
        for r in rows:
            try:
                ts = datetime.fromisoformat(str(r["ts"]).replace("Z", "+00:00"))
                qts = datetime.fromisoformat(str(r["quote_ts"]).replace("Z", "+00:00")) if r.get("quote_ts") else None
                out.setdefault(r["ticker"], []).append((ts, float(r["last"]), qts))
            except Exception:
                pass
        return out


# ============================================================ one check

def run_check(now=None, R=None, X=None, data=None, write=True):
    R = R or ft.load_rules(); X = X or load_x(); data = data or XData()
    now = now or datetime.now(timezone.utc)
    if now.date() < date.fromisoformat(X["start"]) - timedelta(days=1):
        return {"skipped": "before the start"}
    if not in_window(now, X):
        return {"skipped": "outside 06:00-23:00 Italy time"}
    td = trade_date(now, R)
    sess = session_et(now, X)
    if td is None or sess == "pause":
        return {"skipped": "US market closed" if td is None else "20:00-21:00 ET pause"}
    acc = X["accounts"]
    rows, map_date, map_asof = data.map()
    chains, chain_date = data.chains()
    trades = data.x_trades(("open",))
    tks = sorted(set(rows) | {t["ticker"] for t in trades})
    q = data.quotes(tks, now - timedelta(minutes=X["quotes"]["fresh_min"] + 10), now)
    px, stale = {}, {}
    for tk in tks:
        p, age, why = fresh(q.get(tk), now, X["quotes"]["fresh_min"])
        if p is not None:
            px[tk] = p
        else:
            stale[tk] = why
    et = now.astimezone(ET)
    stamp = f"{et:%H:%M} ET"
    events, exits, entries = [], [], []

    # 1. morning review, once per closed regular session (R10/R11/T1 on the official close, today's walls and EM)
    review = review_open(now, td, R, data, rows, chains, trades, write)

    # 2. stops: on the live quote, any session
    for t in trades:
        if t["status"] != "open":
            continue
        p = px.get(t["ticker"])
        if p is None:
            continue
        t["entry"] = t.get("entry") or {}; t["exits"] = t.get("exits") or []
        t["entry"]["last_px"] = p; t["entry"]["last_at"] = now.isoformat()
        t["entry"]["hh_x"] = max(float(t["entry"].get("hh_x") or 0), p)
        if p <= float(t["stop"]):
            x = ft._exit(t, p, ft.remaining(t), f"stop seen at {p:.2f} ({sess}, {stamp})", td, R, slip=spread(sess, X, R))
            x["session"] = sess
            t["exits"].append(x)
            pnl, rr = ft._finalise(t, R)
            patch = {"status": "closed", "exits": t["exits"], "pnl": pnl, "r": rr, "d_close": td.isoformat(),
                     "exit_reason": x["reason"], "entry": t["entry"]}
            t.update(status="closed", pnl=pnl, r=rr)
            exits.append(f"{t['acct']} {t['ticker']} {x['reason']}: {pnl:+.2f} ({rr}R)")
            if int(t["acct"]) == acc[0]:
                events.append(f"STOP {t['ticker']} · sold {x['px']:.2f} ({sess}) · {pnl:+.2f} ({rr}R)")
        else:
            patch = {"entry": t["entry"]}
        if write:
            data.update_trade(t["id"], patch)

    # 3. entries: arm C's rules on the live quote, band only, one per name per trade date
    prev = ft.prev_trading_day(td, R)
    data_ok = bool(map_date) and map_date >= ft.prev_trading_day(prev, R).isoformat()
    if write:
        try:
            alltx = data.x_all()
        except Exception:
            alltx = trades
    else:
        alltx = trades
    held = {t["ticker"] for t in alltx if t["status"] == "open" or str(t.get("d_open")) == td.isoformat()}
    spx = {"price": None, "vix": None, "flip": None, "em": None, "dist": None, "colour": None,
           "note": "not used by arm X (the S&P 500 is not calculated overnight)"}
    new_rows = []
    funnel_n = {"priced": 0, "pass": 0}
    cands = []
    for tk in sorted(rows):
        p = px.get(tk)
        if p is None or tk in held:
            continue
        funnel_n["priced"] += 1
        e = ft.evaluate(tk, rows[tk], p, chains.get(tk, []), spx, R, data.earnings(tk), td, data_ok)
        if e["blocked_c"] is None and e["band"].startswith("in the band"):
            funnel_n["pass"] += 1
            cands.append(e)
    cands.sort(key=lambda e: (-e["points"], -(e["dist_em"] or 0)))
    sl = spread(sess, X, R)
    for e in cands:
        fill = round(e["price"] * (1 + sl), 4)
        stop = e["stop"]
        for a in acc:
            sz = ft.size_position(fill, stop, e["em"], a, e["points"], R, ft.book_cost(trades + new_rows, ARM, a))
            if not sz["qty"]:
                continue
            up = [w for w in (e.get("walls") or []) if w > fill]
            entry = {"kind": "x", "rules": "MME-X v" + X["version"], "decided_at": now.isoformat(), "check": stamp,
                     "session": sess, "trade_date": td.isoformat(), "price_seen": e["price"], "spread_assumed": sl,
                     "wall": e.get("wall"), "band_hi": e.get("band_hi"), "next_wall": min(up) if up else None,
                     "stop0": round(stop, 4), "em": e["em"], "em_src": e.get("em_src"), "flip": e.get("flip"),
                     "dist_em": e.get("dist_em"), "spacing_em": e.get("spacing_em"), "walls": e.get("walls"),
                     "points": e["points"], "tier_pct": sz["tier_pct"], "risk_usd": sz["risk_usd"], "cost": sz["cost"],
                     "earnings": e.get("earnings"), "map_date": map_date, "map_asof": map_asof, "chain_date": chain_date,
                     "commit": data.commit(), "hh": e["price"], "hh_x": e["price"], "last_px": e["price"],
                     "why": (f"MME-X: {e['ticker']} {e['price']:.2f} in the band of the {e.get('wall')} wall ({sess}, {stamp}); "
                             f"{e['dist_em']} EM above its flip; stop wall - 1 EM {stop:.2f}; {sz['tier_pct']}% risk")}
            new_rows.append({"arm": ARM, "acct": a, "ticker": e["ticker"], "d_open": td.isoformat(), "status": "open",
                             "dry": False, "entry": entry, "qty": sz["qty"], "fill": fill, "stop": round(stop, 4),
                             "stop_hist": [], "exits": [], "marks": [], "emlog": []})
        if any(r["ticker"] == e["ticker"] and int(r["acct"]) == acc[0] for r in new_rows):
            r0 = next(r for r in new_rows if r["ticker"] == e["ticker"] and int(r["acct"]) == acc[0])
            events.append(f"BUY {e['ticker']} · {r0['fill']:.2f} ({sess}, {stamp}) · SL {r0['stop']:.2f} · "
                          f"next wall {r0['entry']['next_wall'] or '—'} · {r0['entry']['tier_pct']}% risk")
            entries.append(e["ticker"])

    # 4. the day log: what was priced, by session, so liquidity and data coverage can be read later
    out = {"at": now.isoformat(), "session": sess, "trade_date": td.isoformat(), "data_ok": data_ok, "map_date": map_date,
           "fresh": len(px), "stale": len(stale), "candidates": funnel_n, "entries": entries, "exits": exits,
           "review": review}
    if write:
        for r in new_rows:
            data.insert_trade(r)
        day = (data.get_day(td, "x_day") or {}).get("data") or {}
        by = day.get("by_session") or {}
        s = by.setdefault(sess, {"checks": 0, "fresh": 0, "stale": 0, "entries": 0, "exits": 0})
        s["checks"] += 1; s["fresh"] += len(px); s["stale"] += len(stale)
        s["entries"] += len(entries); s["exits"] += len({x.split()[1] for x in exits})     # names, not accounts
        log = (day.get("log") or [])[-200:]
        if entries or exits:
            log.append({"at": stamp, "session": sess, "entries": entries, "exits": exits})
        eq = equity_x(data.x_all(), R, acc)
        data.put_day(td, "x_day", {"by_session": by, "log": log, "equity": eq, "last": out, "rules": "MME-X v" + X["version"]}, False)
        if events:
            nx = len({x.split()[1] for x in exits})
            ft.notify(f"MME-X · {len(entries)} buy{'s' if len(entries) != 1 else ''} · {nx} stop{'s' if nx != 1 else ''}",
                      events + [f"{sess} session · {stamp} · experimental 23/5 arm, $2,000 account shown"])
        data.heartbeat("mme_x", data_ok, f"{stamp} {sess} · fresh {len(px)}/{len(tks)} · buys {len(entries)} · stops {len(exits)}")
    out["_new"] = new_rows
    return out


def review_open(now, td, R, data, rows, chains, trades, write=True):
    """Arm C's morning review for arm X, once per closed regular session: R10, R11, T1 with the official close and
    high of that session (daily bars), today's walls and EM. Also the mark at the close."""
    last_closed = ft.prev_trading_day(td, R) if now.astimezone(ET).time() < dtime(16, 15) or td > now.astimezone(ET).date() \
        else td
    if write:
        done = (data.get_day(last_closed, "x_review") or {}).get("data") or {}
        if done.get("done"):
            return None
    log, any_bar = [], False
    for t in trades:
        if t["status"] != "open" or str(t["d_open"]) > last_closed.isoformat():
            continue
        bar = data.bars(t["ticker"]).get(last_closed.isoformat())
        if not bar:
            continue
        any_bar = True
        row = rows.get(t["ticker"]) or {}
        em = row.get("em"); em_ok = bool(em) and row.get("em_src") == "atm_iv"
        t["entry"] = t.get("entry") or {}; t["stop_hist"] = t.get("stop_hist") or []; t["marks"] = t.get("marks") or []
        hh = max(float(t["entry"].get("hh") or 0), float(t["entry"].get("hh_x") or 0), float(bar["h"]))
        t["entry"]["hh"] = hh
        stop = float(t["stop"]); patch = {}
        if em_ok:
            walls = ft.major_walls(chains.get(t["ticker"], []), bar["c"], row.get("support"), row.get("resist"), R)
            new, rule = ft.review_stop(stop, walls, bar["c"], bar["h"], em, R, trail=True, fill=float(t["fill"]),
                                       stop0=float(t["entry"]["stop0"]), hh=hh)
            if rule:
                t["stop_hist"].append({"d": last_closed.isoformat(), "from": stop, "to": new, "rule": rule, "em": em})
                patch.update({"stop": new, "stop_hist": t["stop_hist"]}); t["stop"] = new
                log.append(f"{t['acct']} {t['ticker']} {rule}: {stop:.2f} -> {new:.2f}")
        t["marks"].append({"d": last_closed.isoformat(), "close": bar["c"],
                           "open_pnl": round((bar["c"] - float(t["fill"])) * ft.remaining(t), 2)})
        patch.update({"entry": t["entry"], "marks": t["marks"]})
        if write:
            data.update_trade(t["id"], patch)
    has_open = any(t["status"] == "open" and str(t["d_open"]) <= last_closed.isoformat() for t in trades)
    if write and (any_bar or not has_open):
        data.put_day(last_closed, "x_review", {"done": True, "raised": log, "at": now.isoformat()}, False)
    return {"session": last_closed.isoformat(), "raised": log} if (any_bar or not has_open) else {"waiting": "no daily bar yet"}


def run():
    R = ft.load_rules(); X = load_x(); d = XData()
    if not d.ok():
        print("[mme_x] no Supabase credentials — skipped"); return None
    try:
        out = run_check(None, R, X, d)
    except Exception as e:
        d.heartbeat("mme_x", False, f"{type(e).__name__}: {e}"); raise
    print("[mme_x] " + json.dumps({k: v for k, v in (out or {}).items() if k != "_new"}, default=str)[:1500])
    return out


if __name__ == "__main__":
    run()
