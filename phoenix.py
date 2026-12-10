#!/usr/bin/env python3
"""
PROJECT PHOENIX — single-file edition (v0 flat).
Everything in one file so it runs on GitHub with zero folder structure.
We split this into the proper package layout later (Working Copy / a computer).

Run:
  python phoenix.py --full          full daily pipeline
  python phoenix.py --engine gex    one engine
"""
import argparse, json, os, sys
from datetime import datetime, timezone

# ============================================================
# CONFIG — every threshold in one place
# ============================================================
FRED_API_KEY = os.environ.get("FRED_API_KEY", "")   # set as a GitHub secret

STOCK = {
    "min_market_cap": 300e6,
    "fundamentals_min_cap": 2e9,
    "high_lookback_weeks": 104,
    "breakout_vol_surge_pct": 70,
    "accum_surge_pct": 30,
    "trade_weights":  {"rs_mkt": .30, "vol_surge": .25, "tightness": .20, "rs12": .15, "base": .10},
    "invest_weights": {"long_rs": .35, "durability": .25, "fundamentals": .25, "rs12": .15},
}
# ============================================================
# SCORING SYSTEM v2 — TWO-BOOK CONFIG (Trade / Investment)
# Spec: PHOENIX_REVIEW.md Part 3. v2 runs IN PARALLEL with v1:
# stocks.json keeps its v1 "stocks" list untouched and gains
# "trade_ranked" / "invest_ranked" / "v2_meta".
# EVERY weight and threshold below is ASSERTED until the Part 3.6
# backtest flips "validated" — starting points, not conclusions.
# ============================================================
STOCK_V2 = {
    "trade_gates":  {"min_mcap": 1e9, "min_dollar_vol": 10e6,
                     "near_high_floor": -8.0, "ext_hard_cap": 25.0},
    "trade_weights": {"rs_mkt": .25, "vol_surge": .20, "tightness": .20,
                      "rs12": .15, "base_quality": .10, "trigger_prox": .10},
    "invest_gates": {"min_mcap": 2e9, "rev_pos_quarters": 3, "roe_floor": 10.0,
                     "margin_tolerance_pts": 2.0, "stage2_min_weeks": 26},
    "invest_weights": {"fundamentals": .40, "long_rs": .20,
                       "durability": .20, "dd_resilience": .10, "rs12": .10},
    "fund_composite": {"rev_yoy": .35, "margin_trend": .25, "roe": .25, "fcf_margin": .15},
    "promotion": {"min_r_multiple": 1.0, "invest_score_floor": 70,
                  "streak_weeks": 4, "stage2_min_weeks": 26},
    "validated": False,   # flips True only after the Part 3.6 backtest
}

GEX = {
    "source": "SPY_x10", "risk_free": 0.045, "div_yield": 0.013,
    "otm_band": 0.15, "max_expiries": 16,
    # a strike qualifies as a WALL if its side-OI is >= this fraction of the
    # largest side-OI on that side of spot. Tactical walls are then the
    # NEAREST qualifying strike to spot, not the largest (which can sit far
    # away and is kept separately as the "magnet"). ASSERTED — tune on use.
    "wall_threshold": 0.30,
    # tactical walls are searched within +/-5% of spot. Beyond that a strike is
    # a magnet, not a level dealers defend intraday.
    "wall_band": 0.05,
    # a wall must still be a real cluster; gamma decides WHICH cluster
    "wall_min_oi": 15000,
    # bump whenever the LEVEL math changes: the session lock invalidates on a
    # version change, so a fix takes effect on the next run instead of waiting
    # for tomorrow
    # Bump this tag on ANY change to how levels are computed — the freeze
    # compares it and recomputes rather than serving the old method's numbers.
    # On 10 Aug the MME spec shipped WITHOUT a bump, so the first run held the
    # morning's legacy walls (7,775 — not even a multiple of 50, ineligible
    # under the spec) over the fresh spec walls all day. Exactly the failure
    # this tag exists to prevent.
    "levels_engine": "2026-08-10.mme-spec.bs-resolve-flip+closest-wall",
    # per-greek calibration. Left at 1.0 and uncalibrated: on the real CBOE
    # chain net gamma reads ~20% above the coach's figure, but until the flip
    # method is settled a fudge factor would only hide the discrepancy.
    # These get FIT from paired engine-vs-source readings. 1.0 = uncalibrated (raw).
    "calib_net_gex": 1.0,
    "calib_vanna": 1.0,
    "calib_charm": 1.0,
    "calibrated": False,   # flips True once we've fit real factors
}
RISK = {
    "risk_conservative": 0.01, "risk_aggressive": 0.02, "atr_stop_mult": 2.0,
    "max_position_pct": 0.35, "max_heat_R": 3, "cooloff_losses": 6, "cooloff_days": 5,
}
REGIME = {
    "policy_tightening_2y_3m_bp": 40, "cpi_goldilocks_ceiling": 3.0, "hy_spread_stress_bp": 500,
}
OUTPUTS_DIR = "outputs"
PUBLISH_HOLDS = []   # files the publish gate refused to overwrite this run


# ============================================================
# OUTPUTS — the JSON the frontend reads
# ============================================================
def _json_safe(o, _stats=None):
    """
    Replace NaN/Infinity with None, recursively. PURE.

    json.dump happily writes bare NaN, which is NOT valid JSON: the browser's
    JSON.parse rejects the whole file ("The string did not match the expected
    pattern"), so one bad float from a rate-limited Yahoo pull takes down an
    entire panel. Every writer goes through this now.
    """
    import math
    if isinstance(o, float):
        if math.isnan(o) or math.isinf(o):
            if _stats is not None:
                _stats[0] += 1
            return None
        return o
    if isinstance(o, dict):
        return {k: _json_safe(v, _stats) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_json_safe(v, _stats) for v in o]
    return o


def _congress_finalize(data):
    """Applied to every write of congress_trades.json, whichever of the four steps wrote it.

    Validation: a transaction dated after its own filing date or after today is a parse error
    (the live file carried a trade dated 26 Dec 2026) and is dropped, counted, and reported.
    Freshness: per source, the newest transaction and filing date and how many rows landed
    in the last 30 days — so a source that has gone quiet (Senate: zero rows for months;
    House: frozen since 12 Aug) shows as quiet instead of hiding inside a green run.
    """
    import datetime as _dt
    if not isinstance(data, dict) or not isinstance(data.get("tickers"), dict):
        return data
    today = _dt.date.today().isoformat()
    cut30 = (_dt.date.today() - _dt.timedelta(days=30)).isoformat()
    dropped = 0
    per = {}
    for tk, rows in list(data["tickers"].items()):
        keep = []
        for r in rows or []:
            d = str(r.get("date") or "")[:10]
            f = str(r.get("reported") or r.get("filed") or "")[:10]
            # a string compare only means anything on ISO dates: "09/02/2026" sorts
            # before "2026-08-13" and silently dropped every Senate row on 8 Sep
            _iso = lambda x: len(x) == 10 and x[4] == "-" and x[7] == "-"
            if _iso(d) and (d > today or (_iso(f) and d > f)):
                dropped += 1
                continue
            keep.append(r)
            src = r.get("source") or r.get("chamber") or "unknown"
            p = per.setdefault(src, {"rows": 0, "last_30d": 0, "newest_tx": None, "newest_filed": None})
            p["rows"] += 1
            if d >= cut30:
                p["last_30d"] += 1
            if len(d) == 10 and (p["newest_tx"] is None or d > p["newest_tx"]):
                p["newest_tx"] = d
            if len(f) == 10 and (p["newest_filed"] is None or f > p["newest_filed"]):
                p["newest_filed"] = f
        if keep:
            data["tickers"][tk] = keep
        else:
            data["tickers"].pop(tk, None)
    data["ticker_count"] = len(data["tickers"])
    data["trade_count"] = sum(len(v) for v in data["tickers"].values())
    data["status"] = {"written": today, "dropped_impossible_dates": dropped, "sources": per,
                      "quiet": [k for k, v in per.items() if v["last_30d"] == 0]}
    if dropped:
        print(f"[congress] dropped {dropped} row(s) dated after filing or after today")
    for k, v in per.items():
        print(f"[congress] {k}: {v['rows']} rows, {v['last_30d']} in the last 30 days, newest {v['newest_tx']}"
              + ("  <-- QUIET" if v["last_30d"] == 0 else ""))
    missing = [c for c in ("Senate",) if not any(c.lower() in k.lower() for k in per)]
    if missing:
        print(f"[congress] NO ROWS AT ALL from: {', '.join(missing)} — every source for that chamber is failing")
        data["status"]["absent_chambers"] = missing
    return data


def write_json(name, data):
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    path = os.path.join(OUTPUTS_DIR, f"{name}.json")
    if name == "congress_trades":
        data = _congress_finalize(data)
    stats = [0]
    clean = _json_safe(data, stats)
    if stats[0]:
        print(f"[json] {name}.json: {stats[0]} NaN/Inf value(s) written as null "
              f"— upstream data was incomplete (rate limit or partial bar)")
    with open(path, "w") as f:
        json.dump(clean, f, indent=1, allow_nan=False)
    return path

def write_json_guarded(name, data, validator, warnings=None):
    """
    C3 PUBLISH GATE: validate a payload BEFORE writing it. If validation fails
    AND a previous good file exists, KEEP the previous file instead of
    publishing a broken snapshot the dashboard would silently trust.
    validator(data) -> list of problem strings (empty = valid).
    Returns True if written, False if held back.
    """
    problems = validator(data) or []
    path = os.path.join(OUTPUTS_DIR, f"{name}.json")
    if problems and os.path.exists(path):
        msg = f"{name}.json HELD BACK (kept previous good file): " + "; ".join(problems)
        print(f"[guard] {msg}")
        PUBLISH_HOLDS.append(msg)
        if warnings is not None:
            warnings.append(msg)
        return False
    if problems:
        # no previous file to protect — write anyway, but say so loudly
        print(f"[guard] {name}.json written DESPITE problems (no previous file): "
              + "; ".join(problems))
        if warnings is not None:
            warnings.append(f"{name}.json written with problems: " + "; ".join(problems))
    write_json(name, data)
    return True


# ============================================================
# TRADES — the book is DATA, served like gex.json, not localStorage.
#
# WHY: trades used to live in each browser's localStorage, so Gabriel and
# Aldemar saw different books off the same URL, Safari's ITP could evict the lot
# after 7 idle days, and a profile-cache guard silently dropped saves.
# outputs/trades.json is now the single source of truth: one file, in git,
# identical for everyone, versioned so an edit shows in the diff.
#
# The engine does NOT write this file — Gabriel commits it. The engine's job is
# to refuse to let a bad row through quietly, because every portfolio analytic
# (expectancy, payoff, heat, projection, the Council) reads it, and a wrong row
# renders as a confident number rather than an error.
# ============================================================

# ---- Supabase (service role) — the engine's read path into the app's tables ----
# The app writes the trade book to Supabase (save_trade RPC, since 27 Aug 2026).
# The engine reads outputs/trades.json. Nothing joined them, so every engine
# consumer of the book froze at the 27 Aug seed. This pulls trade_book -> file
# at the top of the run. One direction only: Supabase is the truth, the file is
# a derived artifact. With no credentials it leaves the file untouched and says so.
# Filled by the filing steps during a run (house/senate/executive/insider). The
# filings_alert step at the end of run_full writes outputs/filings_new.json and
# pushes a notification — "Phoenix tells me when there are new filings".
NEW_FILINGS = []


def _note_new_filing(source, member, ticker, side, date, reported="", amount="", extra=None):
    rec = {"source": source, "member": member, "ticker": ticker, "side": side,
           "date": date, "reported": reported, "amount": amount}
    if extra:
        rec.update(extra)
    NEW_FILINGS.append(rec)


def _sb_env():
    import os
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = None
    for k in ("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SERVICE_KEY", "SUPABASE_KEY", "SUPABASE_ANON_KEY"):
        if os.environ.get(k):
            key = os.environ[k]; break
    return url, key


def _sb_get(table, params, limit=5000):
    import requests
    url, key = _sb_env()
    if not (url and key):
        return None
    H = {"apikey": key, "Authorization": f"Bearer {key}", "Accept": "application/json"}
    out, off = [], 0
    while True:
        q = dict(params); q.update({"limit": str(min(1000, limit)), "offset": str(off)})
        r = requests.get(f"{url}/rest/v1/{table}", headers=H, params=q, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f"{table} HTTP {r.status_code}: {r.text[:200]}")
        rows = r.json() or []
        out.extend(rows)
        if len(rows) < 1000 or len(out) >= limit:
            break
        off += 1000
    return out


def sb_heartbeat(lane, ok, note=""):
    """
    One row per lane in `heartbeats` (lane, ts, ok, note) — the fast lane already
    writes here; the engine's silent-return steps now do too, so a stalled feed
    shows up as a stale row instead of a 27-day-old asof nobody sees.
    Best effort: never raises.
    """
    import requests, json, os
    from datetime import datetime, timezone
    body = {"lane": lane, "ts": datetime.now(timezone.utc).isoformat(), "ok": bool(ok), "note": str(note)[:400]}
    # local copy first: outputs/heartbeats.json is served by Vercel, so a lane's
    # last word is readable even when the run has no database credentials
    try:
        hp = os.path.join(OUTPUTS_DIR, "heartbeats.json")
        cur = {}
        try:
            cur = json.load(open(hp))
        except Exception:
            pass
        cur[lane] = body
        os.makedirs(OUTPUTS_DIR, exist_ok=True)
        json.dump(cur, open(hp, "w"), indent=1)
    except Exception as e:
        print(f"[heartbeat] local write failed: {e}")
    url, key = _sb_env()
    if not (url and key):
        return False
    H = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
         "Prefer": "resolution=merge-duplicates,return=minimal"}
    try:
        r = requests.post(f"{url}/rest/v1/heartbeats", headers=H, params={"on_conflict": "lane"},
                          json=body, timeout=30)
        if r.status_code >= 300:      # no unique(lane)? fall back to a plain insert
            H["Prefer"] = "return=minimal"
            r = requests.post(f"{url}/rest/v1/heartbeats", headers=H, json=body, timeout=30)
        return r.status_code < 300
    except Exception as e:
        print(f"[heartbeat] {lane}: {e}")
        return False


def pull_trade_book():
    """
    Pipeline step 0: Supabase trade_book -> outputs/trades.json.
    Row shape matches what the app persists: the jsonb body plus the columns
    it mirrors (id, account, status, ticker). Deleted rows are dropped. Runs
    BEFORE run_trades so the validator checks the live book, not the seed.
    """
    import json, os
    from datetime import datetime, timezone
    url, key = _sb_env()
    path = os.path.join(OUTPUTS_DIR, "trades.json")
    if not (url and key):
        print("[trade_book] no SUPABASE_URL / service key in env — trades.json left as committed")
        sb_heartbeat("trade_book", False, "no SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY in the workflow env")
        return None
    try:
        rows = _sb_get("trade_book", {"select": "id,account,status,ticker,ord,body,updated_at,updated_by,deleted",
                                      "deleted": "eq.false", "order": "ord.asc,updated_at.asc"})
    except Exception as e:
        print(f"[trade_book] pull failed: {e} — trades.json left as committed")
        sb_heartbeat("trade_book", False, f"pull failed: {e}")
        return None
    trades, meta = [], {}
    for r in rows or []:
        b = r.get("body") if isinstance(r.get("body"), dict) else {}
        if r.get("id") == "_meta":          # schema, accounts, lessons, execution — the file's header
            meta = dict(b)
            continue
        t = dict(b)
        for k in ("id", "account", "status", "ticker"):
            if r.get(k) is not None:
                t[k] = r[k]
        if not t.get("id") or not t.get("ticker"):
            continue
        # The app's save path (27 Aug -> 8 Sep) set initial_stop without the
        # matching history entry; the validator rightly refuses those rows.
        # Reconstruct it, labelled, rather than fail every downstream step.
        if not t.get("stop_history") and t.get("initial_stop") is not None:
            t["stop_history"] = [{"date": t.get("entry_date") or t.get("plan_date"),
                                  "stop": t["initial_stop"],
                                  "note": "initial (reconstructed from initial_stop by pull_trade_book)"}]
        trades.append(t)
    if not trades:
        print("[trade_book] 0 rows returned — refusing to overwrite trades.json with an empty book")
        sb_heartbeat("trade_book", False, "0 rows")
        return None
    prev = None
    try:
        prev = json.load(open(path))
        prev = prev.get("trades") if isinstance(prev, dict) else prev
    except Exception:
        pass
    out = dict(meta)                        # phoenix.trades/2 header first, so nothing that read it breaks
    out.update({"asof": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "source": "supabase trade_book (read-only mirror; the app writes via save_trade)",
                "count": len(trades), "trades": trades})
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    json.dump(out, open(path, "w"), indent=1, default=str)
    import collections
    c = collections.Counter((t.get("account"), t.get("status")) for t in trades)
    parts = " · ".join(f"{a} {st}:{n}" for (a, st), n in sorted(c.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))))
    delta = (f", was {len(prev)}" if isinstance(prev, list) else "")
    print(f"[trade_book] trades.json <- {len(trades)} rows{delta} · {parts}")
    _fx = [t["id"] for t in trades if any("reconstructed" in str(h.get("note", "")) for h in (t.get("stop_history") or []))]
    if _fx:
        print(f"[trade_book] {len(_fx)} row(s) had no stop_history — initial entry reconstructed: {', '.join(_fx)}")
    sb_heartbeat("trade_book", True, f"{len(trades)} rows · {parts}")
    return out


def _load_trades():
    """
    The trade book, from the single source of truth.

    Prefers trades.json; falls back to the legacy trades_log.json so the engine
    keeps working during the transition and on any checkout that predates the
    move. Returns [] rather than raising — callers here are best-effort.
    """
    import json, os
    for fn in ("trades.json", "trades_log.json"):
        p = os.path.join(OUTPUTS_DIR, fn)
        if not os.path.exists(p):
            continue
        try:
            d = json.load(open(p))
        except Exception as e:
            print(f"[trades] {fn} unreadable: {e}")
            continue
        rows = d.get("trades") if isinstance(d, dict) else d
        if isinstance(rows, list):
            return rows
    return []


def _open_trades(rows=None):
    """Live positions only. 'open' plus legacy rows with no exit recorded."""
    rows = _load_trades() if rows is None else rows
    return [t for t in rows if t.get("ticker")
            and str(t.get("status", "open")).lower() not in
                ("closed", "exited", "stopped", "cancelled", "plan")
            and not t.get("exit_date")]


def validate_trades(path=None):
    """Check outputs/trades.json. Returns (errors, warnings, rows)."""
    import json, os
    path = path or os.path.join(OUTPUTS_DIR, "trades.json")
    errs, warns = [], []
    if not os.path.exists(path):
        return [f"{os.path.basename(path)} not found"], [], None
    try:
        d = json.load(open(path))
    except Exception as e:
        return [f"cannot parse {os.path.basename(path)}: {e}"], [], None

    accts = set((d.get("accounts") or {}).keys())
    rows = d.get("trades") or []
    if not accts:
        errs.append("no accounts block")
    seen = set()

    for t in rows:
        tid = t.get("id") or "<no id>"
        tag = f"{tid} {t.get('ticker', '?')}"
        if tid in seen:
            errs.append(f"{tag}: duplicate id")
        seen.add(tid)

        if t.get("account") not in accts:
            errs.append(f"{tag}: unknown account {t.get('account')!r}")

        st = t.get("status")
        if st not in ("plan", "open", "closed"):
            errs.append(f"{tag}: bad status {st!r}")
            continue
        if st == "plan":
            continue                                # a plan may be incomplete

        for k in ("entry", "initial_stop", "qty", "entry_date"):
            if t.get(k) in (None, ""):
                errs.append(f"{tag}: {st} trade missing {k}")

        e, s = t.get("entry"), t.get("initial_stop")
        if e is not None and s is not None:
            # initial_stop is what 1R is measured against and must NEVER be
            # overwritten by a trailed stop — that bug understates every
            # trailed winner and is invisible once it ships.
            if s >= e:
                warns.append(f"{tag}: initial_stop {s} >= entry {e} (zero/negative 1R)")
            if e > 0 and (e - s) / e > 0.35:
                warns.append(f"{tag}: stop {round((e - s) / e * 100, 1)}% below entry — check")

        hist = t.get("stop_history")
        if not isinstance(hist, list) or not hist:
            errs.append(f"{tag}: stop_history missing or empty")
        elif s is not None and hist[0].get("stop") != s:
            errs.append(f"{tag}: stop_history[0] {hist[0].get('stop')} != initial_stop {s}")

        if st == "closed":
            for k in ("exit_price", "exit_date"):
                if t.get(k) in (None, ""):
                    errs.append(f"{tag}: closed trade missing {k}")
            if t.get("entry_date") and t.get("exit_date") and t["exit_date"] < t["entry_date"]:
                errs.append(f"{tag}: exit_date before entry_date")
            if t.get("current_stop") is not None:
                warns.append(f"{tag}: closed trade carries current_stop")
        else:                                        # open
            if t.get("current_stop") is None:
                # A MANAGED position (bank/mandate account) cannot carry a stop
                # order — flagging it as an error would force fake data into the
                # file. It must say so explicitly via managed:true, and it still
                # needs initial_stop as the reference for R.
                if t.get("managed"):
                    warns.append(f"{tag}: managed position, no live stop — "
                                 f"excluded from stop-based heat")
                else:
                    errs.append(f"{tag}: open trade missing current_stop")
            if t.get("exit_price") is not None:
                errs.append(f"{tag}: open trade has an exit_price")

    return errs, warns, rows


def run_trades():
    """
    Pipeline step: validate the committed trade book.

    Raises on errors. run_full()'s step() wrapper catches it, marks the step
    failed in meta.json and prints it in the run report — loud and visible,
    but non-fatal to the other steps.
    """
    import collections
    errs, warns, rows = validate_trades()
    if rows is not None:
        c = collections.Counter((t.get("account"), t.get("status")) for t in rows)
        parts = [f"{a} {s}:{n}" for (a, s), n in sorted(c.items())]
        print(f"[trades] {len(rows)} rows · " + " · ".join(parts) +
              f" · {len(errs)} errors · {len(warns)} warnings")
    for w in warns:
        print(f"[trades] WARN  {w}")
    for e in errs:
        print(f"[trades] ERROR {e}")
    if errs:
        raise ValueError(f"trades.json has {len(errs)} error(s) — first: {errs[0]}")
    return len(rows or [])


# ============================================================
# GEX DIAGNOSTIC — the DTE sweep. READ-ONLY: writes nothing, changes nothing.
#
# WHY: Phoenix captures ~63% of the open interest Elliott's briefing reports,
# uniformly across strikes (59-73% at 11 of 12 published strikes). That
# uniformity says a SLICE of the chain is missing, not that the feed is broken.
# The prime suspect is the expiry window — GEX_MAX_DTE caps at 90 days.
#
# This fetches the chain ONCE and re-counts it at several cutoffs. Three
# outcomes, all useful:
#   - OI matches the briefing at some cutoff  -> the window was the bug
#   - it overshoots between two cutoffs       -> the real window sits between
#   - it never reaches the briefing at any    -> something ELSE is filtering
#                                                (strike band, missing series,
#                                                 a parse dropping rows)
#
# It also prints BOTH flip candidates at every cutoff, so one run answers the
# second question too: does the cumulative crossing or the per-strike crossing
# converge on the briefing's flip as coverage improves?
#
# THE SHIPPED FLIP IS NOT TOUCHED. Per the handover rule, the calculation does
# not change until it is measured — this is the measurement.
# ============================================================

# Reference OI from Elliott's briefing, 7 Aug 2026. Override with a JSON dict
# in GEX_SWEEP_REF to compare against any other session.
GEX_SWEEP_REF = {
    7400: 324472, 7450: 231443, 7500: 470909, 7550: 246839, 7600: 364076,
    7700: 195000, 7750: 106141, 7800: 202030, 7850: 73875, 7900: 183402,
    8000: 1661050,
}
GEX_SWEEP_REF_FLIP = 7580.49
GEX_SWEEP_REF_NET_B = 66.63


def _flip_candidates(profile):
    """Both crossing methods from one profile. Returns (cumulative, per_strike_25pt)."""
    import collections
    prof = sorted(profile, key=lambda p: p["strike"])

    def cross(pairs):
        out = []
        for i in range(1, len(pairs)):
            (s0, v0), (s1, v1) = pairs[i - 1], pairs[i]
            if v0 == 0 or (v0 < 0) != (v1 < 0):
                out.append(s0 + (s1 - s0) * (-v0) / (v1 - v0) if v1 != v0 else s0)
        return out

    cum, pairs = 0.0, []
    for p in prof:
        cum += p["net_gex_B"]
        pairs.append((p["strike"], cum))
    cumulative = cross(pairs)

    # Raw per-strike crossings are far too noisy to be a rule (27 of them on the
    # 7 Aug chain). Bucketing to 25pt — the granularity the histogram already
    # draws — collapses that to one.
    buck = collections.defaultdict(float)
    for p in prof:
        buck[int(p["strike"] // 25 * 25)] += p["net_gex_B"]
    per_strike = cross(sorted(buck.items()))
    return cumulative, per_strike


def run_gex_sweep(symbol="_SPX"):
    """Sweep GEX_MAX_DTE against the briefing's published OI. Prints only."""
    import os, json
    ref = GEX_SWEEP_REF
    try:
        env = os.environ.get("GEX_SWEEP_REF")
        if env:
            ref = {int(k): int(v) for k, v in json.loads(env).items()}
    except Exception as e:
        print(f"[sweep] GEX_SWEEP_REF unusable ({e}) — using the built-in 7 Aug table")

    try:
        spot, chain, note = _cboe_chain(symbol)
    except Exception as e:
        print(f"[sweep] fetch failed: {e}")
        return None
    if not spot or not chain:
        print(f"[sweep] {note}")
        return None

    band = float(os.environ.get("GEX_BAND", "0.10"))
    cuts = [int(x) for x in os.environ.get("GEX_SWEEP_CUTS", "30,60,90,120,180,365,3650").split(",")]
    print(f"[sweep] {len(chain)} contracts, spot {spot:,.2f}, band +/-{band*100:.0f}%")
    print(f"[sweep] reference: {len(ref)} strikes, flip {GEX_SWEEP_REF_FLIP}, "
          f"net {GEX_SWEEP_REF_NET_B}B")
    print()
    hdr = "  ".join(f"{k:>9,}" for k in sorted(ref))
    print(f"{'DTE':>5}  {'rows':>6}  {'capt%':>6}  {'netB':>8}  {'cum flip':>9}  {'25pt flip':>9}")
    print("-" * 60)

    best = None
    for dte in cuts:
        rows, _ = _cboe_rows(chain, spot, band, dte, int(os.environ.get("GEX_MIN_DTE", "1")))
        if len(rows) < 40:
            print(f"{dte:>5}  {len(rows):>6}  (too thin)")
            continue
        res = gex_engine(rows, spot, scale=1.0)
        if res.get("error"):
            print(f"{dte:>5}  {len(rows):>6}  engine: {res['error']}")
            continue
        prof = res.get("profile") or []
        oi = {}
        for p in prof:
            oi[p["strike"]] = oi.get(p["strike"], 0) + p.get("coi", 0) + p.get("poi", 0)
        got = sum(oi.get(k, 0) for k in ref)
        want = sum(ref.values())
        capt = 100.0 * got / want if want else 0.0
        netb = (res.get("overview") or {}).get("net_gex_B")
        cum, per = _flip_candidates(prof)
        near = lambda xs: min(xs, key=lambda x: abs(x - spot)) if xs else None
        c, p25 = near(cum), near(per)
        print(f"{dte:>5}  {len(rows):>6}  {capt:>5.0f}%  {netb:>8}  "
              f"{(f'{c:,.2f}' if c else '-'):>9}  {(f'{p25:,.2f}' if p25 else '-'):>9}")
        if best is None or abs(capt - 100) < abs(best[1] - 100):
            best = (dte, capt, netb, c, p25, oi)

    if not best:
        print("[sweep] no usable cutoff — the problem is not the expiry window")
        return None

    dte, capt, netb, c, p25, oi = best
    print()
    print(f"[sweep] closest coverage at DTE<={dte}: {capt:.0f}% of the reference OI")
    print(f"{'strike':>7}  {'reference':>11}  {'phoenix':>11}  {'capt':>6}")
    for k in sorted(ref):
        g = oi.get(k, 0)
        print(f"{k:>7}  {ref[k]:>11,}  {g:>11,}  {100.0*g/ref[k]:>5.0f}%")
    print()
    print(f"[sweep] net gamma  {netb}B  vs reference {GEX_SWEEP_REF_NET_B}B")
    for label, v in (("cumulative", c), ("per-strike 25pt", p25)):
        if v:
            print(f"[sweep] flip {label:<16} {v:>9,.2f}  vs {GEX_SWEEP_REF_FLIP} "
                  f"({v - GEX_SWEEP_REF_FLIP:+.2f}, "
                  f"{'below' if v < spot else 'ABOVE'} spot)")
    print("[sweep] nothing written — this is a diagnostic")
    return best


# ============================================================
# SIGNAL LOG — the experiment. APPEND-ONLY, NEVER OVERWRITTEN.
#
# WHY THIS EXISTS: the screener shows today's list and forgets it. So when a
# name we passed on runs 40%, or one we took stalls, there is no record it was
# ever on the list. Without that record there is no backtest, and without a
# backtest there is no answer to the only question that matters — do the six
# gates beat buying MTUM, net of costs?
#
# The mechanical 20-day-high breakout proxy used in phoenix_backtest.py is NOT
# equivalent to a real Phoenix signal. This file is what makes
# `--entry-source screener` possible.
#
# ONE FILE PER TRADING DAY, written by the FIRST run of that day and never
# rewritten. Two runs a day would otherwise give two different snapshots of
# "the signal" and we would not know which one we would have acted on. The
# 05:00 UTC run is pre-market, which is the decision point, so it wins.
# Set PHOENIX_SIGNALS_FORCE=1 to overwrite deliberately.
#
# Its value is a function of how long ago it started. A day not logged is gone.
# ============================================================

SIGNALS_DIR = "outputs/history"

# Recorded per candidate. Kept deliberately WIDE: adding a field later cannot
# retro-fill days already written, so anything plausibly useful goes in now.
SIGNAL_FIELDS = [
    "ticker", "name", "sector", "industry", "rank",
    "passer", "gates_passed", "missing_gate", "breakout",
    "trade_score", "invest_score",
    "price", "pos_vs_high", "surge", "dollar_vol_M", "atr14_pct", "mcap_B",
    "industry_mom_3m", "entry", "stop", "target", "rr",
    # profitability: recorded from day one so the gate-or-not decision can be
    # made on evidence in three months instead of on instinct today
    "profitability", "profitability_why", "net_margin", "gross_margin",
    "op_margin", "roe_ttm", "ocf_ttm_B", "fcf_ttm_B", "capex_ttm_B",
    "capex_pct_of_ocf", "debt_equity", "current_ratio", "pe_ttm",
    # persistence: builds forward, cannot be backfilled
    "first_seen", "days_on_list", "appearances", "continuous",
]


def _signal_row(c, book):
    row = {"book": book}
    for k in SIGNAL_FIELDS:
        if k in c:
            row[k] = c[k]
    lv = c.get("levels") or {}
    for k in ("support", "resistance"):
        if lv.get(k) is not None:
            row[k] = lv[k]
    return row


def _signal_market_context():
    """The market state on the day the signal was generated, read from outputs already
    written earlier in the same run (macro, spx_daily, gex all run before stocks).

    2 Sep 2026: every snapshot since the log began carried regime=null and spx_close=null,
    because run_stocks passed result.get("regime") and the stocks result never had that key.
    A regime cut over old signals is impossible to reconstruct honestly, so this is read at
    signal time and frozen in the file. A day not captured is gone.
    """
    import os, json
    def _read(name):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, name + ".json")))
        except Exception:
            return {}
    macro, spx, gex = _read("macro"), _read("spx_daily"), _read("gex")
    bars = spx.get("bars") or []
    def _c(b):                                   # spx_daily.json bars are o/h/l/c/v, not "close"
        v = b.get("c", b.get("close"))
        return float(v) if v is not None else None
    last = bars[-1] if bars else {}
    prev = bars[-2] if len(bars) > 1 else {}
    closes = [x for x in (_c(b) for b in bars) if x is not None]
    def _ma(n):
        return (sum(closes[-n:]) / n) if len(closes) >= n else None
    c = _c(last) if last else None; ma50, ma200 = _ma(50), _ma(200)
    ov = gex.get("overview") or {}
    return {
        "regime": macro.get("regime"),
        "regime_held_weeks": ((macro.get("explain") or {}).get("held_weeks")
                              if isinstance(macro.get("explain"), dict) else None),
        "spx_close": c, "spx_date": last.get("date"),
        "spx_chg_pct": (round((c / _c(prev) - 1) * 100, 2)
                        if c and prev and _c(prev) else None),
        "spx_vs_50d_pct": (round((c / ma50 - 1) * 100, 2) if c and ma50 else None),
        "spx_vs_200d_pct": (round((c / ma200 - 1) * 100, 2) if c and ma200 else None),
        "gex_regime": ov.get("regime"), "gex_net_B": ov.get("net_gex_B"),
        "gex_flip": ov.get("gamma_flip"),
        "gex_dist_to_flip_pct": ov.get("dist_to_flip_pct"),
        "vix": (macro.get("inputs") or {}).get("vix") if isinstance(macro.get("inputs"), dict) else None,
    }


def _easter(year):
    """Anonymous Gregorian algorithm — needed only for Good Friday."""
    import datetime
    a = year % 19; b, c = divmod(year, 100); d, e = divmod(b, 4)
    f = (b + 8) // 25; g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return datetime.date(year, month, day + 1)


def _nyse_holidays(year):
    """
    NYSE full-day closures, with the Saturday->Friday / Sunday->Monday observance rule.
    Half-days (the 1pm closes around Thanksgiving and Christmas) are still trading
    days and stay in.
    """
    import datetime
    D = datetime.date
    def nth_weekday(y, month, weekday, n):        # n=-1 for last
        if n > 0:
            d = D(y, month, 1)
            d += datetime.timedelta((weekday - d.weekday()) % 7)
            return d + datetime.timedelta(7 * (n - 1))
        d = D(y, month + 1, 1) - datetime.timedelta(1) if month < 12 else D(y, 12, 31)
        return d - datetime.timedelta((d.weekday() - weekday) % 7)
    def observed(d):
        if d.weekday() == 5: return d - datetime.timedelta(1)
        if d.weekday() == 6: return d + datetime.timedelta(1)
        return d
    out = {
        observed(D(year, 1, 1)),                       # New Year's Day
        nth_weekday(year, 1, 0, 3),                    # MLK, 3rd Monday of January
        nth_weekday(year, 2, 0, 3),                    # Washington's Birthday
        _easter(year) - datetime.timedelta(2),         # Good Friday
        nth_weekday(year, 5, 0, -1),                   # Memorial Day
        observed(D(year, 6, 19)),                      # Juneteenth
        observed(D(year, 7, 4)),                       # Independence Day
        nth_weekday(year, 9, 0, 1),                    # Labor Day
        nth_weekday(year, 11, 3, 4),                   # Thanksgiving, 4th Thursday
        observed(D(year, 12, 25)),                     # Christmas
    }
    return out


def is_trading_day(d=None):
    """True when the US equity market holds a full session on date `d` (UTC date by default)."""
    import datetime
    if d is None:
        d = datetime.datetime.now(datetime.timezone.utc).date()
    if isinstance(d, str):
        d = datetime.date.fromisoformat(d[:10])
    if d.weekday() >= 5:
        return False
    return d not in _nyse_holidays(d.year)


def last_trading_day(d=None):
    import datetime
    if d is None:
        d = datetime.datetime.now(datetime.timezone.utc).date()
    if isinstance(d, str):
        d = datetime.date.fromisoformat(d[:10])
    while not is_trading_day(d):
        d -= datetime.timedelta(1)
    return d


# ============================================================
# 23/5 TRADING (from Sunday 6 Dec 2026, 21:00 ET)
# Nasdaq, NYSE Arca, Cboe EDGX, MEMX and 24X now trade US stocks 23 hours a day:
# an overnight session 21:00-04:00 ET, then pre-market, the regular session, after-hours,
# and a one-hour pause 20:00-21:00 ET. Overnight trades carry the NEXT day's trade date.
# Phoenix's rules (walls, flips, stops, R10/R11, gates) are all defined on REGULAR-session
# prices, so two things must hold:
#   1. a daily bar is only kept once its regular session has closed - a vendor can now show
#      a "Monday" bar at 02:00 UTC on Monday built from overnight trades;
#   2. the map SHOWS the live market price (overnight prints included, labelled), and keeps the
#      official regular-session close next to it ("close", "close_date"): the price on screen is
#      the market's, the rules that are defined on closes read the close.
# ============================================================
SESSION_CLOSE_ET = (16, 15)     # 16:00 close + a 15-minute settle for the official close


def last_closed_session(now=None):
    """The most recent US trading day whose regular session (09:30-16:00 ET) has closed."""
    import datetime
    from zoneinfo import ZoneInfo
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    et = now.astimezone(ZoneInfo("America/New_York"))
    d = et.date()
    if is_trading_day(d) and (et.hour, et.minute) >= SESSION_CLOSE_ET:
        return d
    d -= datetime.timedelta(1)
    while not is_trading_day(d):
        d -= datetime.timedelta(1)
    return d


def _closed_cutoff():
    """ISO date of the last closed session; bars dated after it are not closes yet."""
    try:
        return last_closed_session().isoformat()
    except Exception:
        return "9999-12-31"          # never let the guard itself break a run


# GEX spot: official regular-session closes seen earlier in this run, {TICKER: (date, close)}.
_OFFICIAL_CLOSE = {}


def note_official_close(ticker, date_s, close):
    if ticker and date_s and close:
        cur = _OFFICIAL_CLOSE.get(ticker.upper())
        if cur is None or date_s >= cur[0]:
            _OFFICIAL_CLOSE[ticker.upper()] = (date_s, float(close))


# ============================================================
# GROUP STRENGTH — is the signal's sector and industry actually leading?
# The industry gate asks whether a group ranks well inside our own universe. It
# let through Major banks (1 win in 14) and Other metals (0 in 8) while Marine
# shipping went 25 of 28. This measures the thing the gate does not: the group's
# return AGAINST THE INDEX, whether it sits above its 50-day, whether that
# average is rising, and where it ranks. Stamped on every signal at write time
# so the forward test can be cut by it, and published daily for the app.
# ============================================================
def _spx_returns():
    """SPX 1-month and 3-month % returns from the daily macro series."""
    import os, json
    try:
        d = json.load(open(os.path.join(OUTPUTS_DIR, "macro_series.json")))
        ser = [r for r in (d.get("series") or []) if r.get("spx") is not None]
        ser.sort(key=lambda r: r.get("date", ""))
        c = [float(r["spx"]) for r in ser]
        if len(c) < 64:
            return None, None
        return round((c[-1] / c[-22] - 1) * 100, 2), round((c[-1] / c[-64] - 1) * 100, 2)
    except Exception:
        return None, None


def _group_strength_from(ind_rows, sec_rows, spx_m1=None, spx_m3=None):
    """Turn industry.json / sector_perf.json rows into a lookup with vs-SPX and rank."""
    def build(rows, key):
        rows = [r for r in (rows or []) if r.get(key)]
        # rank by 3-month return, best = 1
        by3 = sorted([r for r in rows if r.get("m3") is not None], key=lambda r: -r["m3"])
        rank3 = {r[key]: i + 1 for i, r in enumerate(by3)}
        by1 = sorted([r for r in rows if r.get("m1") is not None], key=lambda r: -r["m1"])
        rank1 = {r[key]: i + 1 for i, r in enumerate(by1)}
        out = {}
        for r in rows:
            m1, m3 = r.get("m1"), r.get("m3")
            vs1 = round(m1 - spx_m1, 2) if (m1 is not None and spx_m1 is not None) else None
            vs3 = round(m3 - spx_m3, 2) if (m3 is not None and spx_m3 is not None) else None
            above, rising = bool(r.get("above")), bool(r.get("rising"))
            # the gate the Colab run validated: above its trend and beating the index
            ok = above and (vs1 is not None and vs1 > 0)
            out[r[key]] = {"m1": m1, "m3": m3, "w1": r.get("w1"),
                           "vs_spx_m1": vs1, "vs_spx_m3": vs3,
                           "above_50": above, "rising_50": rising,
                           "rank_m3": rank3.get(r[key]), "rank_m1": rank1.get(r[key]),
                           "of": len(rows), "n": r.get("n"), "ok": ok,
                           "sector": r.get("sector")}
        return out
    return {"industries": build(ind_rows, "industry"), "sectors": build(sec_rows, "sector"),
            "spx_m1": spx_m1, "spx_m3": spx_m3}


def group_strength_today():
    import os, json
    try:
        ind = json.load(open(os.path.join(OUTPUTS_DIR, "industry.json"))).get("industries") or []
    except Exception:
        ind = []
    try:
        sec = json.load(open(os.path.join(OUTPUTS_DIR, "sector_perf.json"))).get("sectors") or []
    except Exception:
        sec = []
    m1, m3 = _spx_returns()
    return _group_strength_from(ind, sec, m1, m3)


def _stamp_group(row, gs):
    """Add the industry/sector strength fields to one signal row (in place)."""
    gi = (gs.get("industries") or {}).get(row.get("industry") or "", {})
    gsec = (gs.get("sectors") or {}).get(row.get("sector") or "", {})
    row["ind_m1"] = gi.get("m1"); row["ind_m3"] = gi.get("m3")
    row["ind_vs_spx_m1"] = gi.get("vs_spx_m1"); row["ind_vs_spx_m3"] = gi.get("vs_spx_m3")
    row["ind_above_50"] = gi.get("above_50"); row["ind_rising_50"] = gi.get("rising_50")
    row["ind_rank"] = gi.get("rank_m3"); row["ind_of"] = gi.get("of")
    row["sec_m1"] = gsec.get("m1"); row["sec_vs_spx_m1"] = gsec.get("vs_spx_m1")
    row["sec_above_50"] = gsec.get("above_50"); row["sec_rank"] = gsec.get("rank_m3")
    row["group_ok"] = (bool(gi.get("ok")) and bool(gsec.get("ok"))) if (gi and gsec) else None
    return row


# signal_log has an append-only trigger: some columns are FROZEN, some are LATCHED
# (fill once, never change). A PATCH that touches a latched column already holding a
# value is rejected as a whole — which is how the first backfill wrote nothing.
SAFE_COLS = ["ind_m1", "ind_m3", "ind_vs_spx_m1", "ind_vs_spx_m3", "ind_above_50", "ind_rising_50",
             "ind_rank", "ind_of", "sec_m1", "sec_vs_spx_m1", "sec_above_50", "sec_rank", "group_ok",
             "gex_net_B", "gex_flip", "gex_dist_to_flip_pct", "spx_chg_pct", "atr_suspect", "atr14_pct_raw"]
LATCHED_CTX = ["regime", "regime_held_weeks", "gex_regime", "vix", "spx_vs_50d_pct", "spx_vs_200d_pct"]
# spx_close is latched and already filled on every row — never sent.


def _sb_patch_signal_rows(day, rows):
    """Write group/context columns to Supabase signal_log for (date, ticker).
    Safe columns go unconditionally; latched context goes only to rows whose
    regime is still null (PostgREST filter), so the trigger never fires. Best effort."""
    import requests
    url, key = _sb_env()
    if not (url and key):
        return 0
    H = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
         "Prefer": "return=minimal"}
    n = 0; first_err = None
    for r in rows:
        if not r.get("ticker"):
            continue
        base = {"date": f"eq.{day}", "ticker": f"eq.{r['ticker']}"}
        safe = {c.lower(): r.get(c) for c in SAFE_COLS if c in r}
        latch = {c.lower(): r.get(c) for c in LATCHED_CTX if r.get(c) is not None}
        ok = False
        try:
            if safe:
                x = requests.patch(f"{url}/rest/v1/signal_log", headers=H, params=base, json=safe, timeout=20)
                ok = x.status_code < 300
                if not ok and first_err is None:
                    first_err = f"{x.status_code} {x.text[:160]}"
            if latch:
                x = requests.patch(f"{url}/rest/v1/signal_log", headers=H,
                                   params=dict(base, regime="is.null"), json=latch, timeout=20)
                ok = ok or x.status_code < 300
                if x.status_code >= 300 and first_err is None:
                    first_err = f"{x.status_code} {x.text[:160]}"
        except Exception as e:
            if first_err is None:
                first_err = f"{type(e).__name__}: {e}"
        n += 1 if ok else 0
    if first_err:
        print(f"[signals] patch: first error was {first_err}")
    return n


def _context_at_commit(day):
    """Rebuild the market context for `day` from the outputs as the bot committed them
    that morning. git history is the only honest source for a day nobody stamped."""
    import subprocess, json
    try:
        sha = subprocess.run(["git", "log", "--format=%H", "-1", f"--before={day} 23:59", "--",
                              "outputs/gex.json"], capture_output=True, text=True, timeout=30).stdout.strip()
        if not sha:
            return None, None
        def show(path):
            r = subprocess.run(["git", "show", f"{sha}:{path}"], capture_output=True, text=True, timeout=30)
            return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
        macro, gex, spx = show("outputs/macro.json"), show("outputs/gex.json"), show("outputs/spx_daily.json")
    except Exception:
        return None, None
    bars = spx.get("bars") or []
    def _c(b):
        v = b.get("c", b.get("close")); return float(v) if v is not None else None
    closes = [x for x in (_c(b) for b in bars) if x is not None]
    # the close ON that day, not the last bar the file happened to hold
    dayc = next((_c(b) for b in reversed(bars) if str(b.get("date", ""))[:10] == day), None)
    c = dayc if dayc is not None else (closes[-1] if closes else None)
    ma50 = (sum(closes[-50:]) / 50) if len(closes) >= 50 else None
    ma200 = (sum(closes[-200:]) / 200) if len(closes) >= 200 else None
    ov = gex.get("overview") or {}
    ctx = {"regime": macro.get("regime"),
           "regime_held_weeks": ((macro.get("explain") or {}).get("held_weeks") if isinstance(macro.get("explain"), dict) else None),
           "gex_regime": ov.get("regime"), "gex_net_B": ov.get("net_gex_B"), "gex_flip": ov.get("gamma_flip"),
           "gex_dist_to_flip_pct": ov.get("dist_to_flip_pct"),
           "spx_close": c,
           "spx_vs_50d_pct": (round((c / ma50 - 1) * 100, 2) if c and ma50 else None),
           "spx_vs_200d_pct": (round((c / ma200 - 1) * 100, 2) if c and ma200 else None),
           "vix": (macro.get("inputs") or {}).get("vix") if isinstance(macro.get("inputs"), dict) else None}
    return sha[:8], ctx


def _sb_signal_rows_needing(select, filt):
    """(date, ticker, ...) rows from Supabase signal_log. The runner's checkout does not
    reliably carry the per-day history files, so backfills key off the database itself."""
    try:
        rows = _sb_get("signal_log", dict({"select": select, "is_new": "eq.true", "order": "date.asc"}, **filt), limit=5000) or []
    except Exception as e:
        print(f"[signals] cannot read signal_log ({e})")
        return []
    return rows


def backfill_signal_context(days=90):
    """Stamp regime / GEX / VIX / SPX onto signals that have none, from the files as they
    stood on each signal's own day (git history). Direct to Supabase."""
    rows = _sb_signal_rows_needing("date,ticker", {"regime": "is.null"})
    by_day = {}
    for r in rows:
        by_day.setdefault(str(r["date"])[:10], []).append(r)
    n_rows = n_days = 0
    for day in sorted(by_day)[-days:]:
        sha, ctx = _context_at_commit(day)
        if not ctx or not ctx.get("regime"):
            print(f"[signals] {day}: no context in git history — skipped")
            continue
        stamped = []
        for r in by_day[day]:
            x = {"ticker": r["ticker"]}
            for k in ("regime", "regime_held_weeks", "gex_regime", "gex_net_B", "gex_flip",
                      "gex_dist_to_flip_pct", "spx_chg_pct", "spx_vs_50d_pct", "spx_vs_200d_pct", "vix"):
                if ctx.get(k) is not None:
                    x[k] = ctx[k]
            stamped.append(x)
        n = _sb_patch_signal_rows(day, stamped); n_rows += n; n_days += 1
        print(f"[signals] {day}: context from git {sha} -> {n}/{len(stamped)} rows")
    print(f"[signals] context backfill: {n_rows} rows over {n_days} days")
    sb_heartbeat("context_backfill", (n_rows > 0) or (len(rows) == 0), f"{n_rows} rows over {n_days} days · {len(rows)} were missing context")
    return n_rows


def run_group_strength():
    """Publish outputs/group_strength.json — today's sector and industry strength."""
    gs = group_strength_today()
    ind, sec = gs["industries"], gs["sectors"]
    ok_i = sum(1 for v in ind.values() if v["ok"]); ok_s = sum(1 for v in sec.values() if v["ok"])
    write_json("group_strength", {
        "asof": _now(), "spx_m1": gs["spx_m1"], "spx_m3": gs["spx_m3"],
        "note": "m1/m3 = cap-weighted 1-month / 3-month return. vs_spx = that minus SPX over the same "
                "window. above_50 = the group's index is above its 10-week average (~50 trading days). "
                "ok = above its trend AND beating the index over a month — the gate the ten-year "
                "test validated. rank_m3 = 1 is the strongest.",
        "industry_count": len(ind), "sector_count": len(sec),
        "industries_ok": ok_i, "sectors_ok": ok_s,
        "industries": ind, "sectors": sec})
    lead = sorted(ind.items(), key=lambda kv: (kv[1]["rank_m3"] or 999))[:5]
    lag = sorted(ind.items(), key=lambda kv: -(kv[1]["rank_m3"] or 0))[:3]
    print(f"[group] {ok_i}/{len(ind)} industries and {ok_s}/{len(sec)} sectors pass · "
          f"SPX 1m {gs['spx_m1']} 3m {gs['spx_m3']} · leaders: "
          + ", ".join(f"{k} ({v['vs_spx_m1']:+.1f} vs SPX)" for k, v in lead if v.get("vs_spx_m1") is not None)
          + " · laggards: " + ", ".join(k for k, _ in lag))
    sb_heartbeat("group_strength", bool(ind), f"{ok_i}/{len(ind)} industries ok · {ok_s}/{len(sec)} sectors ok")
    return gs


def backfill_group_strength(days=90):
    """
    Stamp group strength onto logged signals. outputs/history/rotation_daily.jsonl stores one
    DAILY return per sector and industry ({"date", "sectors": {name: d1}, "industries": {...}}),
    not the m1/m3/above-50 fields — so they are rebuilt here from those returns: compound each
    group into an index, 1-month = last 21 sessions on or before the signal date, above-50 only
    when 50 sessions of history exist (otherwise left null and said so).
    """
    import os, json
    log_path = os.path.join(OUTPUTS_DIR, "history", "rotation_daily.jsonl")
    days_rows = []
    try:
        for ln in open(log_path):
            ln = ln.strip()
            if ln:
                days_rows.append(json.loads(ln))
    except Exception as e:
        print(f"[group] no rotation history ({log_path}: {e})")
        sb_heartbeat("group_backfill", False, f"no rotation history: {e}")
        return 0
    days_rows.sort(key=lambda r: str(r.get("date")))
    dates = [str(r.get("date"))[:10] for r in days_rows]
    spx_by = {}
    try:
        d = json.load(open(os.path.join(OUTPUTS_DIR, "macro_series.json")))
        ser = sorted([r for r in (d.get("series") or []) if r.get("spx") is not None], key=lambda r: r["date"])
        for i, r in enumerate(ser):
            spx_by[str(r["date"])[:10]] = round((ser[i]["spx"] / ser[i - 21]["spx"] - 1) * 100, 2) if i >= 21 else None
    except Exception:
        pass

    def strength(kind, name, upto):
        idx = [i for i, dd in enumerate(dates) if dd <= upto]
        if not idx:
            return None
        series, lvl = [], 100.0
        for i in idx:
            v = (days_rows[i].get(kind) or {})
            v = v.get(name) if isinstance(v, dict) else None
            if v is None:
                continue
            lvl *= 1 + float(v) / 100.0
            series.append(lvl)
        if len(series) < 22:
            return None
        m1 = round((series[-1] / series[-22] - 1) * 100, 2)
        above = None
        if len(series) >= 50:
            ma = sum(series[-50:]) / 50.0
            above = series[-1] > ma
        return {"m1": m1, "above": above, "n": len(series)}

    rows = _sb_signal_rows_needing("date,ticker,industry,sector", {"group_ok": "is.null"})
    by_day = {}
    for r in rows:
        by_day.setdefault(str(r["date"])[:10], []).append(r)
    n_rows = n_days = short = 0
    for day in sorted(by_day)[-days:]:
        spx1 = spx_by.get(day) or spx_by.get(max((k for k in spx_by if k <= day), default=""), None)
        stamped = []
        for r in by_day[day]:
            gi, gs = strength("industries", r.get("industry") or "", day), strength("sectors", r.get("sector") or "", day)
            if not gi or not gs:
                short += 1
                continue
            vi = round(gi["m1"] - spx1, 2) if spx1 is not None else None
            vs = round(gs["m1"] - spx1, 2) if spx1 is not None else None
            ok_i = (vi is not None and vi > 0) and (gi["above"] is not False)
            ok_s = (vs is not None and vs > 0) and (gs["above"] is not False)
            stamped.append({"ticker": r["ticker"], "ind_m1": gi["m1"], "ind_vs_spx_m1": vi, "ind_above_50": gi["above"],
                            "sec_m1": gs["m1"], "sec_vs_spx_m1": vs, "sec_above_50": gs["above"],
                            "group_ok": bool(ok_i and ok_s)})
        if stamped:
            n = _sb_patch_signal_rows(day, stamped); n_rows += n; n_days += 1
    note = (f"{n_rows} rows over {n_days} days rebuilt from daily group returns · {short} rows lacked 22 sessions "
            f"of history · log {dates[0] if dates else '-'} -> {dates[-1] if dates else '-'} ({len(dates)} sessions)")
    print(f"[group] {note}")
    sb_heartbeat("group_backfill", n_rows > 0 or not rows, note)
    return n_rows


def write_signal_log(v2, regime=None, spx=None, market=None):
    """
    Append today's ranked screener output to outputs/history/signals_<date>.json.

    Returns the path written, or None if today is already logged.
    """
    import os, json
    from datetime import datetime, timezone

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        _gs = group_strength_today()          # stamped on every row below
    except Exception as _e:
        print(f"[signals] group strength unavailable ({_e}) — rows carry no group fields today")
        _gs = {"industries": {}, "sectors": {}}
    # A signal cohort must be dated on a day the market actually traded. The cron
    # is Mon-Fri and does not know about holidays: on Labor Day 2026 the screener
    # re-scored Friday's closes and wrote a 60-row cohort dated 2026-09-07, a date
    # with no bar. Those rows can never take an entry price and would pollute any
    # forward test. Skip the day instead.
    if not is_trading_day(day):
        print(f"[signals] {day} is not a trading day (weekend or NYSE holiday) — nothing logged")
        try:
            sb_heartbeat("signal_log", True, f"{day} not a trading day — skipped")
        except Exception:
            pass
        return None
    os.makedirs(SIGNALS_DIR, exist_ok=True)
    path = os.path.join(SIGNALS_DIR, f"signals_{day}.json")

    if os.path.exists(path) and os.environ.get("PHOENIX_SIGNALS_FORCE") != "1":
        print(f"[signals] {day} already logged — not overwriting "
              f"(PHOENIX_SIGNALS_FORCE=1 to replace)")
        return None

    trade = [_stamp_group(_signal_row(c, "trade"), _gs) for c in (v2.get("trade_ranked") or [])]
    invest = [_stamp_group(_signal_row(c, "invest"), _gs) for c in (v2.get("invest_ranked") or [])]
    # ATR floor. GBTG was logged with ATR 0.10% -> a 2.4-cent "stop" that turned a 1% drift
    # into "+3R". A row whose ATR cannot be real keeps its price but loses its stop, and
    # says why, rather than writing a level that cannot exist.
    _atr_bad = 0
    for _r in trade + invest:
        _a = _r.get("atr14_pct")
        if _a is not None and (_a < 1.0 or _a > 40.0):
            _r["atr_suspect"] = True
            _r["atr14_pct_raw"] = _a
            _r["stop"] = None
            _r["atr14_pct"] = None
            _atr_bad += 1
    if _atr_bad:
        print(f"[signals] {_atr_bad} row(s) had an ATR outside 1-40% — stop withheld, atr_suspect=true")
    meta = v2.get("meta") or {}

    doc = {
        "schema": "phoenix.signals/1",
        "date": day,
        "asof": _now(),
        # The market state the signal was generated in. Without this a future
        # backtest cannot ask "does the screener work better in some regimes?"
        "context": {
            "regime": (regime or {}).get("regime") if isinstance(regime, dict) else regime,
            "spx_close": spx,
            # everything the signal_log needs to cut results by market state, frozen today
            "market": market or {},
            "gates": {k: meta.get(k) for k in
                      ("trade_candidates", "trade_near_misses", "trade_breakouts",
                       "ext_hard_capped", "invest_candidates")},
            "industries_passing": meta.get("industries_passing_v2"),
        },
        # The gate definitions AS THEY WERE TODAY, in full — thresholds AND the
        # scoring weights. If the rules are ever tuned, a backtest over old
        # signals must know which ruleset produced each day, or it silently
        # mixes two different strategies and reports the average as one edge.
        # Deep-copied via json round-trip so a later mutation of the module
        # constants cannot reach back into a file already written.
        "ruleset": {
            "stock": json.loads(json.dumps(STOCK)),
            "stock_v2": json.loads(json.dumps(STOCK_V2)),
            "validated": meta.get("validated"),
        },
        "counts": {"trade": len(trade), "invest": len(invest)},
        "trade": trade,
        "invest": invest,
    }

    with open(path, "w") as f:
        json.dump(_json_safe(doc), f, separators=(",", ":"), allow_nan=False)
    kb = os.path.getsize(path) / 1024
    print(f"[signals] {day}: {len(trade)} trade + {len(invest)} invest rows "
          f"-> {path} ({kb:.0f}KB)")
    return path



# ============================================================
# TIER 0 CHARTS — a weekly chart for EVERY universe name
#
# The 2-year weekly history for the whole universe already sits committed in
# stock_weekly.csv. This step cuts it into one tiny JSON per ticker
# (outputs/charts_w/<TK>.json) so a ticker page can render a real chart for
# ANY name — including ones the daily-coverage tiers never touch. Hash-gated:
# the ~2,900 files are written only when the CSV actually changes (weekly),
# so the daily run normally skips in milliseconds.
# ============================================================
CHARTS_W_DIR = os.path.join("outputs", "charts_w")


def run_universe_charts():
    """Cut stock_weekly.csv into per-ticker weekly chart JSONs (hash-gated)."""
    import hashlib, json as _json, os as _os
    src = "stock_weekly.csv"
    if not _os.path.exists(src):
        print("[chartsw] stock_weekly.csv not in repo — skipped")
        return
    h = hashlib.sha256(open(src, "rb").read()).hexdigest()[:16]
    _os.makedirs(CHARTS_W_DIR, exist_ok=True)
    man_path = _os.path.join(CHARTS_W_DIR, "_manifest.json")
    try:
        man = _json.load(open(man_path))
    except Exception:
        man = {}
    if man.get("csv_sha") == h and man.get("files"):
        print(f"[chartsw] unchanged (sha {h}) — {man['files']} files stand")
        return
    weekly = load_weekly_from_csv(src)
    n = 0
    n_fail = 0
    for tk, bars in weekly.items():
        try:
            safe = tk.replace("/", "-").replace(".", "-")   # same rule as charts/
            t = [b[0] for b in bars]
            c = [b[1] for b in bars]
            _json.dump(_json_safe({"tk": tk, "w": {"t": t, "c": c}}),
                       open(_os.path.join(CHARTS_W_DIR, f"{safe}.json"), "w"),
                       separators=(",", ":"))
            n += 1
        except Exception as e:
            n_fail += 1
            if n_fail == 1:
                print(f"[chartsw] first write failure ({tk}): {e}")
            continue
    if n_fail:
        print(f"[chartsw] {n_fail} tickers failed to write")
    _json.dump({"csv_sha": h, "files": n, "asof": _now()}, open(man_path, "w"))
    print(f"[chartsw] wrote {n} weekly chart files (csv sha {h})")


# ============================================================
# SENATE eFD — the official source, at last
#
# The community mirrors froze years ago (12 commits, total); every "Senate"
# row they can still serve dies on the lookback cutoff, and the merge's
# keep-on-zero defence then politely preserves the seed forever. This step
# goes to efdsearch.senate.gov itself: session cookie -> agreement POST ->
# the DataTables search endpoint -> each ELECTRONIC PTR parsed from its HTML
# table. Paper-scanned filings are counted as coverage gaps, loudly, never
# silently skipped. Results merge into congress_trades.json through the same
# dedupe as the House Clerk step; a cursor file stops re-parsing old PTRs.
#
# UNTESTED IN THE BUILD SANDBOX (no outbound POST here) — instrumented so its
# first Actions run tells the whole story in the log.
# ============================================================
SENATE_EFD = {
    "base": "https://efdsearch.senate.gov",
    "lookback_days": 120,        # PTRs to sweep per run (45-day filing lag + slack)
    "max_reports_per_run": 60,   # politeness cap; cursor carries the rest forward
    "timeout": 30,
}


def _senate_parse_ptr_rows(html):
    """
    Pull transactions out of an eFD electronic PTR page.

    The eFD table is NINE columns: #, Transaction Date, Owner, Ticker, Asset Name,
    Asset Type, Type, Amount, Comment. The old reader assumed eight and read
    "Asset Type" (Stock / Stock Option / ...) as the transaction type, so
    "purchase"/"sale" never matched and every report parsed to zero rows — then
    the zero-row report was marked seen and never retried. Columns are now
    found by content, not position, so a layout change degrades to a counted
    reject instead of a silent zero.
    Returns (rows, rejects) where rejects is a Counter of reasons.
    """
    import re as _re, collections
    from datetime import datetime
    def _clean(x):
        x = _re.sub(r"<[^>]+>", " ", x or "")
        return _re.sub(r"\s+", " ", x).strip()
    rows, rej = [], collections.Counter()
    DATE = _re.compile(r"^\d{2}/\d{2}/\d{4}$")
    for tr in _re.findall(r"<tr[^>]*>(.*?)</tr>", html, _re.S):
        tds = [_clean(td) for td in _re.findall(r"<td[^>]*>(.*?)</td>", tr, _re.S)]
        if len(tds) < 7:
            continue                                   # header / spacer rows
        tdate = next((c for c in tds if DATE.match(c)), None)
        if not tdate:
            rej["no_date"] += 1; continue
        ttype = next((c for c in tds if _re.search(r"purchase|sale", c, _re.I)), None)
        if not ttype:
            rej["no_type"] += 1; continue
        amount = next((c for c in tds if "$" in c), "")
        # ticker is the cell right before the asset name; "--" when the asset has none
        di = tds.index(tdate)
        owner = tds[di + 1] if di + 1 < len(tds) else ""
        tk = (tds[di + 2] if di + 2 < len(tds) else "").upper().strip()
        asset = tds[di + 3] if di + 3 < len(tds) else ""
        atype = tds[di + 4] if di + 4 < len(tds) else ""
        side = "buy" if "purchase" in ttype.lower() else "sell"
        try:
            d = datetime.strptime(tdate, "%m/%d/%Y").strftime("%Y-%m-%d")
        except Exception:
            rej["bad_date"] += 1; continue
        rows.append({"date": d, "owner": owner, "ticker": tk, "asset": asset,
                     "asset_type": atype or "Stock", "side": side, "amount": amount,
                     "partial": "partial" in ttype.lower()})
    return rows, rej


def run_senate_efd():
    """Official Senate PTRs from efdsearch.senate.gov into congress_trades.json."""
    import json as _json, os as _os, re as _re, requests, collections
    from datetime import datetime, timedelta

    cfg = SENATE_EFD
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 phoenix-smartmoney/1.1",
                      "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"})
    base = cfg["base"]

    # -- 1) session + agreement ------------------------------------------------
    try:
        r0 = s.get(f"{base}/search/home/", timeout=cfg["timeout"])
        csrf = s.cookies.get("csrftoken") or ""
        m = _re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', r0.text)
        tok = m.group(1) if m else csrf
        r1 = s.post(f"{base}/search/home/",
                    data={"prohibition_agreement": "1", "csrfmiddlewaretoken": tok},
                    headers={"Referer": f"{base}/search/home/"}, timeout=cfg["timeout"])
        if r1.status_code not in (200, 302):
            print(f"[senate] agreement POST returned HTTP {r1.status_code} — aborting")
            sb_heartbeat("senate_efd", False, f"agreement HTTP {r1.status_code}")
            return
        print("[senate] session established, agreement accepted")
    except Exception as e:
        print(f"[senate] cannot reach efdsearch ({e}) — keeping existing file")
        sb_heartbeat("senate_efd", False, f"unreachable: {e}")
        return

    # -- 2) search: electronic PTRs in the lookback window ----------------------
    start = (datetime.now() - timedelta(days=cfg["lookback_days"])).strftime("%m/%d/%Y")
    csrf = s.cookies.get("csrftoken") or ""
    rows = []
    try:
        for offset in range(0, 1000, 100):
            rq = s.post(f"{base}/search/report/data/",
                        data={"start": str(offset), "length": "100",
                              "report_types": "[11]", "filer_types": "[1]",
                              "submitted_start_date": f"{start} 00:00:00",
                              "submitted_end_date": "", "candidate_state": "",
                              "senator_state": "", "office_id": "",
                              "first_name": "", "last_name": ""},
                        headers={"Referer": f"{base}/search/", "X-CSRFToken": csrf},
                        timeout=cfg["timeout"])
            if rq.status_code != 200:
                print(f"[senate] search HTTP {rq.status_code} at offset {offset}")
                break
            batch = (rq.json() or {}).get("data") or []
            rows.extend(batch)
            if len(batch) < 100:
                break
        print(f"[senate] search window {start} -> today: {len(rows)} filings listed")
    except Exception as e:
        print(f"[senate] search failed ({e}) — keeping existing file")
        sb_heartbeat("senate_efd", False, f"search failed: {e}")
        return
    if not rows:
        print("[senate] zero filings listed — nothing to do")
        sb_heartbeat("senate_efd", False, "0 filings listed in window")
        return

    # -- 3) parse each ELECTRONIC ptr; count paper as gaps ----------------------
    # seen-file v2: a report is only "seen" once it yielded rows. The v1 list
    # had swallowed every zero-row report (the column bug), so it is ignored.
    seen_path = _os.path.join(OUTPUTS_DIR, "senate_efd_seen.json")
    seen = set()
    try:
        _sv = _json.load(open(seen_path))
        if isinstance(_sv, dict) and _sv.get("v") == 3:
            seen = set(_sv.get("ids") or [])
        else:
            print("[senate] seen-file is not v3 — discarded (v1 marked zero-row reports seen; "
                  "v2 rows carried US-format filing dates and were dropped on write)")
    except Exception:
        pass
    by_ticker, n_new, n_paper, n_parsed, n_zero = {}, 0, 0, 0, 0
    rej_total = collections.Counter()
    rej_assets = collections.Counter()          # what the no-ticker rows actually were
    _names = _sec_name_ticker_map()

    def _clean(x):
        return _re.sub(r"<[^>]+>", "", x or "").strip()

    for row in rows:
        try:
            first, last = _clean(row[0]), _clean(row[1])
            link_html, filed = row[3], _clean(row[4])
        except Exception:
            continue
        m = _re.search(r'href="([^"]+)"', link_html or "")
        if not m:
            continue
        href = m.group(1)
        if "/paper/" in href:
            n_paper += 1
            continue
        rid = href.rstrip("/").split("/")[-1]
        if rid in seen:
            continue
        if n_parsed >= cfg["max_reports_per_run"]:
            break
        member = _re.sub(r"[\s,]+$", "", f"{first} {last}".strip())
        try:
            filed = datetime.strptime(filed.strip(), "%m/%d/%Y").strftime("%Y-%m-%d")
        except Exception:
            pass                                  # already ISO or blank — keep as is
        try:
            rp = s.get(base + href, timeout=cfg["timeout"])
            if rp.status_code != 200:
                print(f"[senate] PTR {rid}: HTTP {rp.status_code}")
                continue
            n_parsed += 1
            parsed, rej = _senate_parse_ptr_rows(rp.text)
            rej_total.update(rej)
            got = 0
            for t in parsed:
                tk = t["ticker"]
                if tk in ("--", "N/A", ""):
                    m2 = _re.search(r"\(([A-Z][A-Z0-9.\-]{0,5})\)", t["asset"] or "")
                    tk = m2.group(1) if m2 else (_cusip_ticker_from_universe(t["asset"], _names) or "")
                if not tk:
                    rej_total["no_ticker"] += 1
                    rej_assets[(t.get("asset_type") or "?") + ": " + (t["asset"] or "")[:40]] += 1
                    continue
                by_ticker.setdefault(tk, []).append({
                    "member": member, "chamber": "Senate", "date": t["date"],
                    "reported": filed, "side": t["side"], "amount": t["amount"],
                    "owner": t["owner"], "asset_type": t["asset_type"],
                    "source": "Senate eFD", "ptr": rid})
                got += 1; n_new += 1
            if got:
                seen.add(rid)
            else:
                n_zero += 1
            print(f"[senate] {member}: PTR {rid} -> {got} transactions"
                  + (f" (rejects {dict(rej)})" if rej else ""))
        except Exception as e:
            print(f"[senate] PTR {rid} failed ({e})")
            continue

    summary = (f"{n_parsed} PTRs parsed · {n_new} rows · {n_zero} zero-row · {n_paper} paper · "
               f"rejects {dict(rej_total)}")
    if rej_assets:
        summary += " · no-ticker sample: " + "; ".join(f"{k} x{v}" for k, v in rej_assets.most_common(4))
    print(f"[senate] {summary}")
    if n_new == 0:
        _json.dump({"v": 3, "ids": sorted(seen)}, open(seen_path, "w"))
        print("[senate] no new transactions — congress_trades.json untouched")
        sb_heartbeat("senate_efd", n_parsed == 0, summary)
        return

    # -- 4) merge into congress_trades.json (same dedupe as house_ptr) ----------
    ep = _os.path.join(OUTPUTS_DIR, "congress_trades.json")
    try:
        existing = _json.load(open(ep)).get("tickers", {})
    except Exception:
        existing = {}
    merged = {tk: list(rw) for tk, rw in existing.items()}
    added = 0
    for tk, rws in by_ticker.items():
        have = {(r.get("member"), r.get("date"), r.get("side"), r.get("amount"), r.get("asset_type") or "Stock")
                for r in merged.get(tk, [])}
        for r in rws:
            k = (r["member"], r["date"], r["side"], r["amount"], r.get("asset_type") or "Stock")
            if k not in have:
                merged.setdefault(tk, []).append(r); have.add(k); added += 1
                _note_new_filing("Senate eFD", r["member"], tk, r["side"], r["date"], r["reported"], r["amount"])
    for tk in merged:
        merged[tk].sort(key=lambda x: x.get("date", ""), reverse=True)
    write_json("congress_trades", {
        "asof": _now(),
        "source": "House Clerk PTR (official) + Senate eFD (official) + OGE 278-T via Open Cabinet + committed history",
        "note": "45-day disclosure lag; amounts are ranges as filed. Display and "
                "backtests scope to large caps; collection keeps every ticker a "
                "filing yields.",
        "ticker_count": len(merged),
        "trade_count": sum(len(v) for v in merged.values()),
        "tickers": merged})
    _json.dump({"v": 3, "ids": sorted(seen)}, open(seen_path, "w"))
    print(f"[senate] merged {added} new Senate trades "
          f"({sum(len(v) for v in merged.values())} total on file)")
    sb_heartbeat("senate_efd", True, f"{summary} · merged {added}")


# ============================================================
# INSIDER TRANSACTIONS — SEC Form 4 via Finnhub (free tier)
# The one filing type Phoenix did not have. Officers and directors, filed within
# two business days of the trade. Only open-market purchases (P) and sales (S)
# are kept for the signal: awards (A), option exercises (M), tax withholding (F)
# and gifts (G) are recorded in the raw count but say nothing about conviction.
# ============================================================
INSIDER = {"lookback_days": 180, "max_tickers": 140, "max_filings_per_ticker": 40, "req_gap": 0.12}


def _insider_tickers():
    """Names worth the request budget: the book, plans, watchlist, screener leaders, smart-money names."""
    out = []
    def add(x):
        for t in x or []:
            t = (t or "").upper().strip()
            if t and t not in out and "." not in t and "-" not in t:
                out.append(t)
    try:
        add(t.get("ticker") for t in _load_trades())
    except Exception:
        pass
    for fn in (_watchlist_tickers, _pinned_tickers, _ranked_candidates):
        try:
            v = fn()
            add(v if isinstance(v, (list, tuple, set)) else list(v))
        except Exception:
            pass
    try:
        import json, os
        sm = json.load(open(os.path.join(OUTPUTS_DIR, "institutional_holdings.json")))
        add(list((sm.get("tickers") or {}).keys())[:60])
    except Exception:
        pass
    return out[:INSIDER["max_tickers"]]


def _sec_ticker_cik_map():
    """ticker -> CIK from SEC's company_tickers.json (cached a day, same file _sec_name_ticker_map uses)."""
    import os, json, time, requests
    cache = os.path.join(OUTPUTS_DIR, "sec_cik_map.json")
    try:
        if os.path.exists(cache) and (time.time() - os.path.getmtime(cache)) < 86400:
            return json.load(open(cache))
    except Exception:
        pass
    ident = os.environ.get("SEC_IDENTITY", "Phoenix Research phoenix@example.com")
    out = {}
    try:
        r = requests.get("https://www.sec.gov/files/company_tickers.json", headers={"User-Agent": ident}, timeout=60)
        r.raise_for_status()
        data = r.json()
        for row in (data.values() if isinstance(data, dict) else data):
            tk = (row.get("ticker") or "").strip().upper()
            if tk and row.get("cik_str") is not None:
                out[tk] = int(row["cik_str"])
        json.dump(out, open(cache, "w"))
    except Exception as e:
        print(f"[insider] company_tickers.json failed ({e})")
    return out


def _form4_parse(xml):
    """
    One Form 4 XML -> list of non-derivative transactions.
    Codes: P open-market purchase, S sale, A award, M option exercise, F tax withholding, G gift.
    Only P and S carry a side. Derivative-table rows (options) are not returned.
    """
    import re as _re
    def tag(block, name):
        m = _re.search(r"<%s>\s*(?:<value>)?\s*([^<]*?)\s*(?:</value>)?\s*</%s>" % (name, name), block, _re.S)
        return (m.group(1) or "").strip() if m else ""
    # "See Remarks" is common (Palantir's filings, among others): the real title
    # sits in <remarks> as "Officer title: Chief Financial Officer and Treasurer."
    remarks = tag(xml, "remarks")
    mrem = _re.search(r"Officer title:\s*([^.;\n]+)", remarks, _re.I)
    remark_title = mrem.group(1).strip() if mrem else ""
    plan = tag(xml, "aff10b5One") in ("1", "true")      # sold under a pre-set 10b5-1 plan
    owners = []
    for ob in _re.findall(r"<reportingOwner>(.*?)</reportingOwner>", xml, _re.S):
        nm = tag(ob, "rptOwnerName")
        rel = []
        if tag(ob, "isDirector") in ("1", "true"): rel.append("Director")
        if tag(ob, "isOfficer") in ("1", "true"):
            t = tag(ob, "officerTitle") or "Officer"
            if t.lower().startswith("see remark") and remark_title: t = remark_title
            rel.append(t)
        if tag(ob, "isTenPercentOwner") in ("1", "true"): rel.append("10% owner")
        owners.append((nm, ", ".join(rel)))
    name = "; ".join(o[0] for o in owners if o[0]) or "unknown"
    role = "; ".join(o[1] for o in owners if o[1])
    rows = []
    for tb in _re.findall(r"<nonDerivativeTransaction>(.*?)</nonDerivativeTransaction>", xml, _re.S):
        code = tag(tb, "transactionCode").upper()
        ad = tag(tb, "transactionAcquiredDisposedCode").upper()
        try: sh = float(tag(tb, "transactionShares") or 0)
        except Exception: sh = None
        try: px = float(tag(tb, "transactionPricePerShare") or 0) or None
        except Exception: px = None
        try: after = float(tag(tb, "sharesOwnedFollowingTransaction") or 0)
        except Exception: after = None
        side = {"P": "buy", "S": "sell"}.get(code)
        rows.append({"name": name, "role": role, "date": tag(tb, "transactionDate"), "code": code,
                     "acq_disp": ad, "side": side, "shares": sh, "price": px,
                     "value": (sh * px) if (sh and px) else None, "held_after": after,
                     "plan_10b5_1": plan})
    return rows


def run_insider_transactions():
    """SEC Form 4 (insider transactions) straight from EDGAR — no key, primary source, officer titles included."""
    import os, json, time, requests
    from datetime import datetime, timedelta
    ident = os.environ.get("SEC_IDENTITY", "Phoenix Research phoenix@example.com")
    H = {"User-Agent": ident, "Accept-Encoding": "gzip, deflate"}
    path = os.path.join(OUTPUTS_DIR, "insider_trades.json")
    seen_path = os.path.join(OUTPUTS_DIR, "form4_seen.json")
    tickers = _insider_tickers()
    if not tickers:
        print("[insider] no tickers to query"); return None
    ciks = _sec_ticker_cik_map()
    prev = {}
    try:
        prev = json.load(open(path)).get("tickers", {}) or {}
    except Exception:
        pass
    try:
        seen = set(json.load(open(seen_path)))
    except Exception:
        seen = set()
    since = (datetime.utcnow() - timedelta(days=INSIDER["lookback_days"])).strftime("%Y-%m-%d")
    gap = INSIDER["req_gap"]
    out, n_filings, n_rows, n_fail, n_new, n_nocik = {}, 0, 0, 0, 0, 0
    for tk in tickers:
        cik = ciks.get(tk)
        if not cik:
            n_nocik += 1; continue
        rows = list((prev.get(tk) or {}).get("rows") or [])
        try:
            time.sleep(gap)
            sub = requests.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers=H, timeout=30)
            if sub.status_code != 200:
                n_fail += 1
                if n_fail <= 3: print(f"[insider] {tk}: submissions HTTP {sub.status_code}")
                continue
            rc = (sub.json().get("filings") or {}).get("recent") or {}
            forms, accs, dates, docs = rc.get("form") or [], rc.get("accessionNumber") or [], rc.get("filingDate") or [], rc.get("primaryDocument") or []
        except Exception as e:
            n_fail += 1
            if n_fail <= 3: print(f"[insider] {tk}: {type(e).__name__}: {e}")
            continue
        got = 0
        for form, acc, fdate, doc in zip(forms, accs, dates, docs):
            if form not in ("4", "4/A") or fdate < since or acc in seen:
                continue
            if got >= INSIDER["max_filings_per_ticker"]:
                break
            # primaryDocument is the styled view (xslF345X05/form4.xml); the raw XML is the same name without the xsl folder
            raw = doc.split("/")[-1]
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{raw}"
            try:
                time.sleep(gap)
                fx = requests.get(url, headers=H, timeout=30)
                if fx.status_code != 200 or "<ownershipDocument" not in fx.text:
                    n_fail += 1; continue
                for r in _form4_parse(fx.text):
                    r["filed"] = fdate; r["accession"] = acc; r["amended"] = form == "4/A"
                    r["url"] = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{doc}"
                    rows.append(r); n_rows += 1
                    if r["side"]:
                        n_new += 1
                        _note_new_filing("SEC Form 4", f"{r['name']}" + (f" ({r['role']})" if r["role"] else ""),
                                         tk, r["side"], r["date"], fdate,
                                         (f"${r['value']:,.0f}" if r["value"] else ""), {"shares": r["shares"]})
                seen.add(acc); got += 1; n_filings += 1
            except Exception as e:
                n_fail += 1
                if n_fail <= 3: print(f"[insider] {tk} {acc}: {type(e).__name__}: {e}")
        # de-dupe (an amendment re-lists the original's rows), keep the window, sort newest first
        uniq = {}
        for r in rows:
            k = (r.get("name"), r.get("date"), r.get("code"), r.get("shares"), r.get("price"))
            if k not in uniq or (r.get("filed") or "") > (uniq[k].get("filed") or ""):
                uniq[k] = r
        rows = sorted([r for r in uniq.values() if (r.get("date") or "") >= since],
                      key=lambda x: (x.get("filed") or "", x.get("date") or ""), reverse=True)
        cut90 = (datetime.utcnow() - timedelta(days=90)).strftime("%Y-%m-%d")
        buys = [x for x in rows if x["side"] == "buy" and (x.get("date") or "") >= cut90]
        sells = [x for x in rows if x["side"] == "sell" and (x.get("date") or "") >= cut90]
        out[tk] = {"rows": rows[:80],
                   "n_buy_90d": len(buys), "n_sell_90d": len(sells),
                   "buy_usd_90d": round(sum(x["value"] or 0 for x in buys)),
                   "sell_usd_90d": round(sum(x["value"] or 0 for x in sells)),
                   "buyers_90d": sorted({x["name"] for x in buys}),
                   "officer_buys_90d": len([x for x in buys if x.get("role")]),
                   "discretionary_sells_90d": len([x for x in sells if not x.get("plan_10b5_1")]),
                   "last_filed": rows[0]["filed"] if rows else None}
    try:
        json.dump(sorted(seen), open(seen_path, "w"))
    except Exception:
        pass
    if not out:
        print(f"[insider] nothing fetched · {n_nocik} without CIK · {n_fail} failures — file untouched")
        sb_heartbeat("insider", False, f"0 of {len(tickers)} tickers · {n_nocik} no CIK · {n_fail} failures")
        return None
    write_json("insider_trades", {
        "asof": _now(), "source": "SEC Form 4 via EDGAR (data.sec.gov submissions + raw XML)",
        "note": "Non-derivative transactions only. Open-market purchases (P) and sales (S) carry a side; "
                "awards (A), option exercises (M), tax withholding (F) and gifts (G) are listed with a blank "
                "side. Filed within two business days of the trade — the most timely of the disclosure feeds. "
                "Role comes from the filing itself (director / officer title / 10% owner).",
        "lookback_days": INSIDER["lookback_days"], "ticker_count": len(out), "row_count": sum(len(v["rows"]) for v in out.values()),
        "tickers": out})
    msg = f"{len(out)} tickers · {n_filings} new Form 4s · {n_rows} rows · {n_new} new P/S · {n_nocik} no CIK · {n_fail} failures"
    print(f"[insider] {msg}")
    sb_heartbeat("insider", True, msg)
    return out


# ============================================================
# EXECUTIVE BRANCH — OGE 278-T via Open Cabinet's exports
# Trump files 278-Ts (8,940 transactions Jan 2025–Jun 2026 across 19 filings,
# equities included). The PDFs are 100-page scans; our pdftotext parser cannot
# read them, which is why the oge step has run in 0.0s. Open Cabinet (MIT,
# github.com/tbrown034/open-cabinet) OCRs and audits them and publishes CSV/JSON.
# Provenance is stamped on every row: the source filing is OGE's, the parse is theirs.
# ============================================================
EXEC_TRADES = {"dataset": "https://open-cabinet.org/data/full-dataset.json",
               "officials": ["trump-donald"],       # slug prefixes; add cabinet slugs when wanted
               "all_officials": False,              # True = every official in the dataset
               "min_date": "2025-01-01"}


def _exec_fetch_dataset():
    """Open Cabinet's full export: {exportedAt, officials:[{name, slug, title, agency,
    transactions:[{ticker, resolvedTicker, type, date, amount, lateFilingFlag, sourceUrl,
    instrumentType, verificationState, ...}]}]}. Verified against the live file 2026-09-08."""
    import requests
    H = {"User-Agent": "phoenix-smartmoney/1.1 (personal research)", "Accept": "application/json"}
    r = requests.get(EXEC_TRADES["dataset"], headers=H, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"dataset HTTP {r.status_code}")
    d = r.json()
    if not isinstance(d, dict) or "officials" not in d:
        raise RuntimeError("dataset shape changed: no 'officials' key")
    return d


def _exec_display_name(n):
    """'Trump, Donald J.' -> 'Donald J. Trump' so the roster reads like the House/Senate rows."""
    if "," in (n or ""):
        last, first = [x.strip() for x in n.split(",", 1)]
        return f"{first} {last}".strip()
    return (n or "").strip()


def _exec_asset_type(t):
    return {"common_stock": "Stock", "etf": "ETF", "mutual_fund": "Mutual Fund", "bond": "Bond",
            "municipal_bond": "Municipal Bond", "corporate_bond": "Corporate Bond",
            "option": "Stock Option", "private": "Private", "crypto": "Crypto"}.get(
        (t or "").lower(), (t or "Other").replace("_", " ").title())


def run_executive_trades():
    """OGE Form 278-T transactions (executive branch) into congress_trades.json."""
    import os, json
    try:
        d = _exec_fetch_dataset()
    except Exception as e:
        print(f"[exec] Open Cabinet dataset not fetched: {type(e).__name__}: {e} — congress_trades.json untouched")
        sb_heartbeat("executive", False, f"fetch failed: {type(e).__name__}: {str(e)[:160]}")
        return None
    want = [w.lower() for w in EXEC_TRADES["officials"]]
    rows, n_seen, n_skip = [], 0, {}
    for off in d.get("officials") or []:
        slug = (off.get("slug") or "").lower()
        if not EXEC_TRADES["all_officials"] and not any(slug.startswith(w) for w in want):
            continue
        member = _exec_display_name(off.get("name"))
        title = off.get("title") or ""
        for t in off.get("transactions") or []:
            n_seen += 1
            tk = (t.get("resolvedTicker") or t.get("ticker") or "").upper().strip()
            typ = (t.get("type") or "").lower()
            side = "buy" if typ.startswith("purch") else ("sell" if typ.startswith("sale") else None)
            date = (t.get("date") or "")[:10]
            if not tk:
                n_skip["no_ticker"] = n_skip.get("no_ticker", 0) + 1; continue
            if not side:
                n_skip[typ or "untyped"] = n_skip.get(typ or "untyped", 0) + 1; continue
            if not date or date < EXEC_TRADES["min_date"]:
                n_skip["old"] = n_skip.get("old", 0) + 1; continue
            src = t.get("sourceUrl") or ""
            # filing date is not a field; the PDF name carries it: ...-08.12.2026-278T.pdf
            import re as _re
            m = _re.search(r"-(\d{2})\.(\d{2})\.(\d{4})-278", src)
            reported = f"{m.group(3)}-{m.group(1)}-{m.group(2)}" if m else ""
            rows.append({"member": member, "title": title, "chamber": "Executive", "ticker": tk,
                         "date": date, "reported": reported, "side": side,
                         "amount": t.get("amount") or "", "asset": t.get("description") or "",
                         "asset_type": _exec_asset_type(t.get("instrumentType")),
                         "late": bool(t.get("lateFilingFlag")),
                         "verification": t.get("verificationState") or "",
                         "source": "OGE 278-T via Open Cabinet", "source_url": src})
    print(f"[exec] Open Cabinet export {d.get('exportedAt','')[:10]} · {n_seen} transactions for "
          f"{'all officials' if EXEC_TRADES['all_officials'] else '/'.join(EXEC_TRADES['officials'])} · "
          f"{len(rows)} tickered buy/sell rows · skipped {n_skip}")
    if not rows:
        sb_heartbeat("executive", False, f"{n_seen} rows, 0 usable · {n_skip}")
        return None
    ep = os.path.join(OUTPUTS_DIR, "congress_trades.json")
    try:
        cur = json.load(open(ep)); existing = cur.get("tickers", {}) or {}
    except Exception:
        cur, existing = {}, {}
    merged = {tk: list(v) for tk, v in existing.items()}
    added = 0
    for n in rows:
        tk = n.pop("ticker")
        have = {(x.get("member"), x.get("date"), x.get("side"), x.get("amount")) for x in merged.get(tk, [])}
        k = (n["member"], n["date"], n["side"], n["amount"])
        if k in have:
            continue
        merged.setdefault(tk, []).append(n); added += 1
        _note_new_filing("OGE 278-T", n["member"], tk, n["side"], n["date"], n["reported"], n["amount"],
                         {"late": n.get("late"), "asset_type": n.get("asset_type")})
    for tk in merged:
        merged[tk].sort(key=lambda x: x.get("date", ""), reverse=True)
    write_json("congress_trades", {
        "asof": _now(),
        "source": "House Clerk PTR (official) + Senate eFD (official) + OGE 278-T via Open Cabinet + committed history",
        "note": cur.get("note", ""), "exec_export": d.get("exportedAt", ""),
        "ticker_count": len(merged), "trade_count": sum(len(v) for v in merged.values()),
        "tickers": merged})
    print(f"[exec] merged {added} new executive-branch trades")
    sb_heartbeat("executive", True, f"{len(rows)} rows · merged {added} · export {d.get('exportedAt','')[:10]}")
    return added


# ============================================================
# NEW FILINGS — the thing Gabriel asked for: tell me when something new landed
# ============================================================
def run_filings_alert():
    import os, json, collections
    path = os.path.join(OUTPUTS_DIR, "filings_new.json")
    hist = []
    try:
        hist = json.load(open(path)).get("history", []) or []
    except Exception:
        pass
    new = list(NEW_FILINGS)
    by_src = collections.Counter(r["source"] for r in new)
    by_member = collections.Counter(r["member"] for r in new)
    entry = {"run": _now(), "count": len(new), "by_source": dict(by_src),
             "top_members": by_member.most_common(8),
             "rows": sorted(new, key=lambda r: (r.get("reported") or r.get("date") or ""), reverse=True)[:400]}
    hist = ([entry] + hist)[:14]          # two weeks of runs
    write_json("filings_new", {"asof": _now(), "latest": entry, "history": hist,
                               "note": "Rows added to congress_trades.json / insider_trades.json this run. "
                                       "Empty means the sources were reached and had nothing new — "
                                       "check heartbeats when a lane is not ok."})
    if new:
        top = ", ".join(f"{m} ({n})" for m, n in by_member.most_common(4))
        msg = f"{len(new)} new filings: " + ", ".join(f"{k} {v}" for k, v in by_src.items()) + f". {top}"
        print(f"[filings] {msg}")
        _notify("Phoenix · new filings", msg, tags="page_facing_up")
    else:
        print("[filings] nothing new this run")
    return entry


# ============================================================
# THE WIRE — the 7am news briefing, committed like Elliott's PDF
#
# The morning chat writes one HTML file per account into wire/
# (phoenix-wire-<account>-YYYY-MM-DD.html). This step turns the newest
# file per account into outputs/wire.json for the Edition's two news
# sections. ADDITIVE by design: the wire never replaces an engine
# section — the tape, the map (GEX histogram + VIX term), the calendar
# all stay engine-owned.
#
# Parse order: (1) an embedded <script type="application/json"
# id="wire-data"> payload if the morning chat provides one — the robust
# contract; (2) best-effort HTML parsing of the known wire markup;
# (3) if nothing parses, the publish gate KEEPS the previous wire.json
# rather than shipping an empty one. A wire from a previous day still
# publishes with its own date — the app renders the stale badge.
# ============================================================
WIRE_DIR = "wire"


def _wire_strip(s):
    """Tags out, entities resolved. PURE."""
    import re as _re
    from html import unescape
    return unescape(_re.sub(r"<[^>]+>", "", s or "")).strip()


def _wire_keep_b(s):
    """Reduce inner HTML to text plus <b>/<i>/<em> only. PURE."""
    import re as _re
    from html import unescape
    s = _re.sub(r"<(?!/?(?:b|i|em)\b)[^>]+>", "", s or "")
    return unescape(s).strip()


def _wire_from_embedded_json(raw):
    """The preferred contract: a JSON payload inside the wire HTML."""
    import re as _re, json as _json
    m = _re.search(r'<script type="application/json" id="wire-data">(.*?)</script>',
                   raw, _re.S)
    if not m:
        return None
    try:
        d = _json.loads(m.group(1))
        return d if isinstance(d, dict) else None
    except Exception as e:
        print(f"[wire] embedded JSON present but unreadable ({e}) — "
              f"falling back to HTML parse")
        return None


def _wire_parse_html(raw):
    """Best-effort parse of the known phoenix-wire markup. PURE."""
    import re as _re
    # Mission Control is this document. Cowork writes it every morning against Phoenix's own
    # fact_pack.json and commits it to wire/; the parser routes each section to a named slot so
    # the page can lay it out rather than dumping a list of blocks. An unrecognised kicker still
    # comes through as a theme, so a new section never disappears silently.
    out = {"headline": None, "standfirst": None, "positions": None,
           "themes": [], "world": None, "ondeck": None,
           "recap": None, "stance": None, "markets": None, "macro": None, "smart_money": None,
           "screener": None, "changed": None, "invalidation": None}
    m = _re.search(r'class="ed-call"[^>]*>(.*?)</div>', raw, _re.S)
    if m:
        out["headline"] = _wire_strip(m.group(1))
    m = _re.search(r'class="ed-vwhy"[^>]*>(.*?)</div>', raw, _re.S)
    if m:
        out["standfirst"] = _wire_strip(m.group(1))
    m = _re.search(r'<p class="ed-body">\s*<b>On deck\.?</b>(.*?)</p>', raw, _re.S)
    if m:
        out["ondeck"] = _wire_keep_b(m.group(1))
    for ch in _re.split(r'<div class="ed-sec">', raw)[1:]:
        k = _re.search(r'<div class="ed-k"><span>(.*?)</span>'
                       r'<span class="ed-n">(.*?)</span>', ch, _re.S)
        kicker = _wire_strip(k.group(1)) if k else ""
        right = _wire_strip(k.group(2)) if k else ""
        t = _re.search(r'<h2 class="ed-hl[^"]*">(.*?)</h2>', ch, _re.S)
        title = _wire_strip(t.group(1)) if t else ""
        items = []
        # The wire is written by hand each morning and its rows are not uniform: some
        # carry a <span class="w-when">, most do not, and calendar rows use a different
        # shape entirely. The old pattern required all three spans, so on 16 Sep it
        # matched 0 of 18 rows and every bullet vanished while the headings survived —
        # "only pieces". Match what is actually written.
        for im in _re.finditer(
                r'<div class="ed-w"[^>]*><span class="w-tag ?([a-z\- ]*)"[^>]*>(.*?)</span>'
                r'\s*<span(?![^>]*class="w-when")[^>]*>(.*?)</span>'
                r'(?:\s*<span class="w-when"[^>]*>(.*?)</span>)?\s*</div>',
                ch, _re.S):
            it = {"tone": im.group(1).strip(), "tag": _wire_strip(im.group(2)),
                  "html": _wire_keep_b(im.group(3)), "when": _wire_strip(im.group(4) or "")}
            tk = _re.match(r'<b>([A-Z][A-Z0-9.\-]{0,6})</b>', im.group(3).strip())
            if tk:
                it["ticker"] = tk.group(1)
            items.append(it)
        # calendar rows: <span class="c-tag ..">TAG</span><span class="c-l">what</span>
        #               <span class="c-w">Fri</span><span class="c-d">2026-09-18</span>
        for im in _re.finditer(
                r'<div class="ed-cal"[^>]*><span class="c-tag ?([a-z\- ]*)"[^>]*>(.*?)</span>'
                r'\s*<span class="c-l"[^>]*>(.*?)</span>'
                r'(?:\s*<span class="c-w"[^>]*>(.*?)</span>)?'
                r'(?:\s*<span class="c-d"[^>]*>(.*?)</span>)?', ch, _re.S):
            when = " \u00b7 ".join(x for x in (_wire_strip(im.group(4) or ""),
                                           _wire_strip(im.group(5) or "")) if x)
            items.append({"tone": im.group(1).strip(), "tag": _wire_strip(im.group(2)),
                          "html": _wire_keep_b(im.group(3)), "when": when, "kind": "calendar"})
        # instrument rows: <div class="i-k"><span>Dow</span><span class="i-sig">1.6s</span>
        for im in _re.finditer(
                r'<div class="ed-ins"[^>]*>\s*<div class="i-k"[^>]*><span[^>]*>(.*?)</span>'
                r'\s*<span class="i-sig"[^>]*>(.*?)</span>.*?'
                r'(?:<span class="i-v"[^>]*>(.*?)</span>)?'
                r'(?:\s*<span class="i-c"[^>]*>(.*?)</span>)?', ch, _re.S):
            val = " ".join(x for x in (_wire_strip(im.group(3) or ""),
                                       _wire_strip(im.group(4) or "")) if x)
            items.append({"tone": "", "tag": _wire_strip(im.group(1)),
                          "html": _wire_keep_b(val or im.group(2)),
                          "when": _wire_strip(im.group(2)), "kind": "instrument"})
        note = None
        n = _re.search(r'<p class="ed-body">(?!\s*<b>On deck)(.*?)</p>', ch, _re.S)
        if n:
            note = _wire_keep_b(n.group(1))
        low = kicker.lower()
        SLOTS = (("in five minutes", "recap"), ("five minutes", "recap"), ("the recap", "recap"),
                 ("the stance", "stance"), ("phoenix's stance", "stance"),
                 ("the market", "markets"), ("markets", "markets"),
                 ("the tape today", "markets"), ("the tape", "markets"),
                 ("the macro", "macro"), ("macro", "macro"), ("rates and the dollar", "macro"),
                 ("smart money", "smart_money"), ("positioning", "smart_money"),
                 ("the screener", "screener"), ("opportunities", "screener"),
                 ("what changed", "changed"), ("what actually mattered", "changed"),
                 ("what would change", "invalidation"), ("invalidation", "invalidation"),
                 # the shapes the morning wire actually uses
                 ("the book", "positions"), ("the wire \u00b7 your positions", "positions"),
                 ("the wire", "positions"),
                 ("the war", "world"), ("the world", "world"),
                 ("what's next", "ondeck"), ("whats next", "ondeck"), ("on deck", "ondeck"),
                 ("the map", "map"), ("the dealer map", "map"), ("dealer map", "map"), ("the names", "map"))
        slot = next((v for k, v in SLOTS if low.startswith(k)), None)
        if slot:
            if slot == "ondeck":                 # ondeck is a string slot, not a block
                out["ondeck"] = out["ondeck"] or note or title
                out["themes"].append({"kicker": kicker, "right": right,
                                      "title": title, "items": items, "note": note})
                continue
            if slot == "positions":
                out["positions"] = {"right": right, "title": title,
                                    "items": items, "note": note}
                continue
            prev = out.get(slot)
            if prev and (prev.get("items") or prev.get("note")) and not (items or note):
                continue                          # keep the fuller of two same-slot sections
            out[slot] = {"kicker": kicker, "right": right, "title": title,
                         "items": items, "note": note}
            continue
        if low.startswith("your positions"):
            body = None
            if not items:
                b = _re.search(r'</h2>\s*<p[^>]*>(.*?)</p>', ch, _re.S)
                body = _wire_keep_b(b.group(1)) if b else note
            out["positions"] = {"right": right, "title": title,
                                "items": items, "note": note if items else body}
        elif low.startswith("the world"):
            out["world"] = {"kicker": kicker, "right": right, "title": title,
                            "items": items, "note": note}
        elif not kicker:
            continue
        else:
            out["themes"].append({"kicker": kicker, "right": right,
                                  "title": title, "items": items, "note": note})
    return out


def _wire_sanitize(s):
    """
    Strip anything executable or style-bearing from committed HTML before the
    app injects it. The weekly is written in the Edition's own class language,
    so its section markup renders natively — but its <style> block carries a
    LIGHT :root and would repaint the app if it ever came along for the ride.
    PURE.
    """
    import re as _re
    s = s or ""
    # <svg> is allowed: the weekly's sparklines and tape charts are inline SVG and carry half its
    # value. Anything executable inside one is removed by the script/handler rules below, and
    # <foreignObject> — the one SVG element that can embed arbitrary HTML — is stripped with it.
    for tag in ("script", "style", "iframe", "object", "embed", "foreignObject"):
        s = _re.sub(rf"<{tag}\b.*?</{tag}>", "", s, flags=_re.S | _re.I)
        s = _re.sub(rf"<{tag}\b[^>]*/?>", "", s, flags=_re.I)
    s = _re.sub(r"<(link|meta)\b[^>]*>", "", s, flags=_re.I)
    s = _re.sub(r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", s, flags=_re.I)
    s = _re.sub(r"(href|src)\s*=\s*([\"'])\s*javascript:[^\"']*\2", r'\1="#"',
                s, flags=_re.I)
    return s.strip()


def _wire_parse_weekly(raw):
    """
    Parse a weekly brief into ORDERED sections, keeping each section's markup
    verbatim (sanitized) rather than reducing it to items.

    The weekly carries element types the daily never uses — tape cards, book
    rows with R-multiples, a calendar strip. Reducing those to a fixed schema
    would silently drop the richest parts, and would break again every time the
    Saturday brief gains a new block. Capturing the section body instead means
    the app renders whatever was written, and a format change costs nothing.
    PURE.
    """
    import re as _re
    out = {"headline": None, "standfirst": None, "sections": []}
    m = _re.search(r'class="ed-call"[^>]*>(.*?)</div>', raw, _re.S)
    if m:
        out["headline"] = _wire_strip(m.group(1))
    m = _re.search(r'class="ed-vwhy"[^>]*>(.*?)</div>', raw, _re.S)
    if m:
        out["standfirst"] = _wire_strip(m.group(1))
    chunks = _re.split(r'<div class="ed-sec"[^>]*>', raw)[1:]
    for ch in chunks:
        # the last section runs to the page furniture — cut it there
        for stop in ('<div class="ed-jump"', '<div class="ed-colophon"'):
            i = ch.find(stop)
            if i > 0:
                ch = ch[:i]
        k = _re.search(r'<div class="ed-k">\s*<span>(.*?)</span>\s*'
                       r'<span class="ed-n">(.*?)</span>\s*</div>', ch, _re.S)
        kicker = _wire_strip(k.group(1)) if k else ""
        right = _wire_strip(k.group(2)) if k else ""
        body = ch[k.end():] if k else ch
        body = _wire_sanitize(body)
        if not (kicker or body):
            continue
        out["sections"].append({"kicker": kicker, "right": right, "html": body})
    return out


def run_wire():
    """Publish outputs/wire.json: the newest daily wire AND weekly brief per account."""
    import glob as _g, re as _re, os as _os
    # Glob everything and let the regex decide, so a name that does not match is REPORTED.
    # 4 Sep 2026: the glob was "phoenix-*-*.html" and the morning chat began writing
    # phoenix_wire_gabriel_2026-09-04.html with underscores. Those files did not match the
    # glob, so they were never even listed as skipped — the step published the 1 Sep brief
    # for three days and said nothing. Both separators are accepted now.
    files = [f for f in _g.glob(_os.path.join(WIRE_DIR, "*.html"))
             if _os.path.basename(f).lower().startswith("phoenix")]
    if not files:
        print(f"[wire] no files under {WIRE_DIR}/ — nothing to publish. Commit "
              f"phoenix-wire-<account>-YYYY-MM-DD.html (daily) or "
              f"phoenix-weekly-<account>-YYYY-MM-DD.html (weekend) to feed it.")
        return
    best, best_wk, skipped = {}, {}, []
    for p in sorted(files):
        # 17 Nov 2026: files saved from the phone arrived as "phoenix wire gabriel 2026-11-16.html" (spaces)
        # and were skipped, so the app kept showing the 12 Nov brief. Spaces are accepted too now.
        m = _re.search(r"phoenix[-_ ]+(wire|weekly)[-_ ]+([a-z0-9]+)[-_ ]+"
                       r"(\d{4}-\d{2}-\d{2})\.html$", _os.path.basename(p), _re.I)
        if not m:
            skipped.append(p)
            print(f"[wire] SKIPPED {p} — name must be phoenix-wire-<account>-"
                  f"YYYY-MM-DD.html or phoenix-weekly-<account>-YYYY-MM-DD.html "
                  f"(hyphens or underscores, either is fine)")
            continue
        kind, acct, d = m.group(1).lower(), m.group(2).lower(), m.group(3)
        tgt = best if kind == "wire" else best_wk
        if acct not in tgt or d > tgt[acct][0]:
            tgt[acct] = (d, p)
    print(f"[wire] {len(files)} file(s) in {WIRE_DIR}/, {len(skipped)} unparseable, "
          f"daily accounts {sorted(best)}, weekly accounts {sorted(best_wk)}")
    for _a, (_d, _p) in sorted(best.items()):
        print(f"[wire] {_a}: newest daily is {_d} ({_os.path.basename(_p)})")
    if not best:
        print("[wire] NO DAILY BRIEF MATCHED A NAME — the previous wire.json is being kept. "
              "This is a naming problem, not an empty week; see the SKIPPED lines above.")
    accounts = {}
    for acct, (d, p) in sorted(best.items()):
        try:
            raw = open(p, encoding="utf-8", errors="ignore").read()
        except Exception as e:
            print(f"[wire] {acct}: cannot read {p}: {e}")
            continue
        payload = _wire_from_embedded_json(raw)
        parser = "embedded-json"
        if payload is None:
            payload = _wire_parse_html(raw)
            parser = "html-parse"
        n_items = (len((payload.get("positions") or {}).get("items") or [])
                   + sum(len(t.get("items") or []) for t in payload.get("themes") or [])
                   + len((payload.get("world") or {}).get("items") or []))
        payload.update({"date": d, "file": p, "parser": parser})
        # The daily used to be reduced to a fixed schema (title, items, one note per section) — every
        # block Cowork added since (position cards, tape rows with z-scores, multi-paragraph sections,
        # the calendar strip) was dropped, which is why the daily looked broken next to the weekly.
        # Keep each section's markup verbatim too, exactly as the weekly does, and render from that.
        try:
            vs = _wire_parse_weekly(raw)
            payload["sections"] = [x for x in (vs.get("sections") or [])
                                   if not str(x.get("kicker", "")).lower().startswith(("the names", "the map", "dealer map"))]
            for x in payload["sections"]:                # balance the fragment: the split leaves the section's own closer
                h = x.get("html") or ""
                extra = len(_re.findall(r"</div>", h)) - len(_re.findall(r"<div\b", h))
                while extra > 0 and h.rstrip().endswith("</div>"):
                    h = h.rstrip()[:-len("</div>")]; extra -= 1
                x["html"] = h
            payload["headline"] = payload.get("headline") or vs.get("headline")
            payload["standfirst"] = payload.get("standfirst") or vs.get("standfirst")
        except Exception as e:
            print(f"[wire] {acct}: verbatim sections unavailable ({e})")
        accounts[acct] = payload
        print(f"[wire] {acct}: daily {d} via {parser} — "
              f"headline {'ok' if payload.get('headline') else 'MISSING'}, "
              f"{len(payload.get('themes') or [])} themes, {n_items} items")

    # ---- the weekly brief: same folder, its own cadence --------------------
    for acct, (d, p) in sorted(best_wk.items()):
        try:
            raw = open(p, encoding="utf-8", errors="ignore").read()
        except Exception as e:
            print(f"[wire] {acct} weekly: cannot read {p}: {e}")
            continue
        wk = _wire_parse_weekly(raw)
        wk.update({"date": d, "file": p})
        if not wk["sections"] and not wk.get("headline"):
            print(f"[wire] {acct} weekly: nothing recognised in {p} — skipped")
            continue
        accounts.setdefault(acct, {"date": None, "parser": "weekly-only"})
        accounts[acct]["weekly"] = wk
        print(f"[wire] {acct}: weekly {d} — {len(wk['sections'])} sections "
              f"({', '.join(s['kicker'] for s in wk['sections'][:4])})")
    data = {"asof": _now(),
            "date": max((v["date"] for v in accounts.values()), default=None),
            "accounts": accounts}

    def _validate_wire(pl):
        probs = []
        if not pl.get("accounts"):
            probs.append("no accounts parsed from wire/")
        for a, v in (pl.get("accounts") or {}).items():
            n = (len((v.get("positions") or {}).get("items") or [])
                 + sum(len(t.get("items") or []) for t in (v.get("themes") or []))
                 + len((v.get("world") or {}).get("items") or []))
            if not v.get("headline") and n == 0 and not v.get("weekly"):
                probs.append(f"{a}: no headline and no items — the parser found "
                             f"nothing it recognises in {v.get('file')}")
        return probs

    write_json_guarded("wire", data, _validate_wire)


# ============================================================
# THE DAY SCORE — the coach's #1 ask, built under two non-negotiables:
#   1. AUDITABLE BY CONSTRUCTION. The score never renders without its
#      components. A composite that hides its inputs is the black box this
#      system was praised for not being.
#   2. LOGGED FROM DAY ONE. Weights are provisional; the daily log is the
#      asset — in three months it can be tested against what the days
#      actually did. Same start-the-clock property as the signal log.
#
# It reads only committed outputs (macro, gex, vix_term, trades), so it can
# never disagree with what the tiles show. If the gamma data is stale, the
# score is CAPPED, not silently computed on yesterday's structure — that
# exact failure produced a bad SNOW call on 6 Aug.
# ============================================================

def run_dayscore():
    import os, json
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _read(name):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, name + ".json")))
        except Exception:
            return {}

    macro, gex, vix, trades = _read("macro"), _read("gex"), _read("vix_term"), _read("trades")
    comps, flags = [], []

    def comp(name, pts, mx, why):
        pts = max(0.0, min(float(pts), mx))
        comps.append({"name": name, "pts": round(pts, 1), "max": mx, "why": why})
        return pts

    total = 0.0

    # ---- 1. Regime (0-25): a named regime plus its confidence ----------------
    regime = macro.get("regime")
    conf = float(macro.get("confidence") or 0)
    if regime and regime != "UNKNOWN":
        total += comp("Regime", 10 + conf / 100.0 * 15, 25,
                      f"{regime}, confidence {conf:.0f}/100")
    else:
        total += comp("Regime", 0, 25, "no named regime")
        flags.append("regime unknown")

    # ---- 2. Gamma structure (0-30): sign, room to the flip, corridor ---------
    ov = gex.get("overview") or {}
    lv = gex.get("levels") or {}
    net = ov.get("net_gex_B")
    spot = ov.get("spx_spot")
    flip = ov.get("gamma_flip")
    cw, pw = lv.get("call_wall"), lv.get("put_wall")
    if net is not None and net > 0 and spot:
        pts, why = 14.0, [f"positive gamma {net:+.1f}B"]
        if flip:
            dist = abs(spot / flip - 1) * 100
            pts += min(dist, 1.5) / 1.5 * 10
            why.append(f"{dist:.1f}% above the flip")
        if cw and pw and cw > pw:
            corridor = (cw - pw) / spot * 100
            pts += min(corridor, 1.0) / 1.0 * 6
            why.append(f"corridor {pw:.0f}-{cw:.0f} ({corridor:.1f}%)")
        total += comp("Gamma", pts, 30, ", ".join(why))
    elif net is not None and spot:
        total += comp("Gamma", 3, 30, f"NEGATIVE gamma {net:+.1f}B — moves extend")
        flags.append("negative gamma")
    else:
        total += comp("Gamma", 0, 30, "no gamma data")
        flags.append("gamma missing")

    # ---- 3. Volatility (0-20): level and term shape --------------------------
    vspot = vix.get("spot")
    fut = vix.get("futures") or []
    if vspot:
        lvl = 10 if vspot < 16 else 7 if vspot < 20 else 3 if vspot < 25 else 0
        shape, spts = "term shape unknown", 5
        if len(fut) >= 2:
            front, back = fut[0]["value"], fut[-1]["value"]
            if front < back:
                shape, spts = f"contango {front:.1f}->{back:.1f}", 10
            else:
                shape, spts = f"BACKWARDATION {front:.1f}->{back:.1f}", 0
                flags.append("vix backwardation")
        total += comp("Volatility", lvl + spts, 20, f"VIX {vspot:.1f}, {shape}")
    else:
        total += comp("Volatility", 5, 20, "no vix data — neutral")

    # ---- 4. Book state (0-25): heat headroom and the loss streak -------------
    rows = (trades.get("trades") or [])
    open_risk_R = 0.0
    for t in rows:
        if t.get("status") != "open" or t.get("managed"):
            continue
        if (t.get("account") or "gabriel") != "gabriel":
            continue
        e, s0 = t.get("entry"), t.get("current_stop") or t.get("initial_stop")
        q = t.get("qty") or 0
        rd = ((t.get("account_size") or 2000) * 0.01) or 20
        if e and s0 and q:
            open_risk_R += max(0.0, (e - s0) * q) / rd
    head = max(0.0, (3.0 - open_risk_R) / 3.0) * 15
    closed = sorted([t for t in rows if t.get("status") == "closed"
                     and (t.get("account") or "gabriel") == "gabriel"],
                    key=lambda t: t.get("exit_date") or "")
    streak = 0
    for t in reversed(closed):
        e, s0, x = t.get("entry"), t.get("initial_stop"), t.get("exit_price")
        if not (e and s0 and x and e > s0):
            break
        if (x - e) / (e - s0) < 0:
            streak += 1
        else:
            break
    spts = 10 if streak < 3 else 0
    if streak >= 3:
        flags.append(f"{streak}-loss streak — cool-off")
    total += comp("Book", head + spts,
                  25, f"heat {open_risk_R:.2f}R of 3R, loss streak {streak}")

    # ---- staleness cap -------------------------------------------------------
    capped = None
    gex_day = (gex.get("asof") or "")[:10]
    if gex_day and gex_day != today:
        if total > 45:
            capped = f"gamma data is from {gex_day} — score capped at 45"
            total = 45.0
            flags.append("stale gamma")

    verdict = ("CLEAR" if total >= 70 else
               "TRADE CAREFULLY" if total >= 45 else "STAND DOWN")
    out = {"asof": _now(), "date": today, "score": round(total, 1),
           "verdict": verdict, "capped": capped, "flags": flags,
           "components": comps,
           "weights_note": "provisional weights — the daily log exists so they "
                           "can be validated against outcomes, not defended"}
    write_json("dayscore", out)

    # one line per day, first run wins (PHOENIX_DAYSCORE_FORCE=1 to replace)
    try:
        os.makedirs(os.path.join(OUTPUTS_DIR, "history"), exist_ok=True)
        lp = os.path.join(OUTPUTS_DIR, "history", "dayscore_log.jsonl")
        seen = False
        if os.path.exists(lp) and os.environ.get("PHOENIX_DAYSCORE_FORCE") != "1":
            with open(lp) as f:
                seen = any(json.loads(l).get("date") == today
                           for l in f if l.strip())
        if not seen:
            with open(lp, "a") as f:
                f.write(json.dumps({"date": today, "score": out["score"],
                                    "verdict": verdict,
                                    "c": {c["name"]: c["pts"] for c in comps},
                                    "flags": flags}) + "\n")
    except Exception as e:
        print(f"[dayscore] log append failed: {e}")

    print(f"[dayscore] {out['score']:.0f}/100 {verdict}"
          + (f" (CAPPED: {capped})" if capped else "")
          + (f" · flags: {', '.join(flags)}" if flags else ""))
    return out


def run_signals_index():
    """
    Rebuild outputs/history/signals_index.json — one line per logged day.

    Cheap, and it means the app or a backtest can see the span of the record
    without reading every file.
    """
    import os, json, glob
    os.makedirs(SIGNALS_DIR, exist_ok=True)
    days = []
    for p in sorted(glob.glob(os.path.join(SIGNALS_DIR, "signals_*.json"))):
        try:
            d = json.load(open(p))
        except Exception as e:
            print(f"[signals] {os.path.basename(p)} unreadable: {e}")
            continue
        days.append({"date": d.get("date"), "file": os.path.basename(p),
                     "trade": (d.get("counts") or {}).get("trade"),
                     "invest": (d.get("counts") or {}).get("invest"),
                     "regime": (d.get("context") or {}).get("regime")})
    out = {"schema": "phoenix.signals.index/1", "asof": _now(),
           "days": len(days), "first": days[0]["date"] if days else None,
           "last": days[-1]["date"] if days else None, "log": days}
    with open(os.path.join(SIGNALS_DIR, "signals_index.json"), "w") as f:
        json.dump(out, f, indent=1)
    if days:
        print(f"[signals] index: {len(days)} days, {days[0]['date']} -> {days[-1]['date']}")
    else:
        print("[signals] index: no days logged yet")
    return len(days)


# ============================================================
# PROFITABILITY FLAG — DISPLAYED AND LOGGED, NEVER GATED.
#
# The six trade gates contain no financial data at all: `tradability` checks
# market cap and dollar volume, which is LIQUIDITY, not quality. A company
# burning cash with no revenue passes all six if the chart is right.
#
# That is defensible — momentum arguably works BECAUSE it ignores fundamentals
# — but it was never visible. So: compute it, show it, log it, gate on nothing.
# In three months the signal log can answer whether profitable names actually
# outperformed IN THIS SCREENER, and the decision to gate gets made on evidence
# instead of instinct.
#
# "unknown" is a real answer and is never silently treated as either pass or
# fail: fundamentals_min_cap is $2B while the trade gate is $1B, so a slice of
# trade candidates genuinely has no financial data.
# ============================================================

def profitability_flag(qs):
    """
    Returns {"state": ..., ...evidence}. DISPLAYED AND LOGGED, NEVER GATED.

    THE TEST IS OPERATING CASH FLOW, NOT FREE CASH FLOW.

    FCF = operating cash flow - capex. A hyperscaler putting $50B into AI data
    centres prints negative FCF while being hugely profitable, and that spending
    is growth investment, not distress. Judging on FCF would rank META or MSFT
    mid-buildout below a company with no ambitions, which is the opposite of the
    truth. Only OCF separates the two cases:

        OCF positive, FCF negative  -> INVESTING. Earning cash, choosing to
                                       spend more than it earns on capacity.
        OCF negative                -> BURNING. No choice in the matter.

    States (descriptive, not a ranking):
      profitable  earning on the income statement, generating operating cash
      investing   same, but capex exceeds OCF - a capex cycle, NOT a downgrade
      marginal    thin, inconsistent, or profit WITHOUT operating cash (the
                  earnings-quality red flag: accounting profit, no cash behind it)
      lossmaking  negative margins and negative operating cash
      unknown     no data - a real third answer, never silently pass or fail
    """
    qs = qs or []
    if not qs:
        return {"state": "unknown", "why": "no quarterly data"}

    def tail(key, n=4):
        return [q.get(key) for q in qs[-n:] if q.get(key) is not None]

    margins = tail("net_margin")
    op_margins = tail("op_margin")
    ocf = tail("ocf_B")
    fcf = tail("fcf_B")
    roe_q = tail("roe")

    # ROE in the CSV is QUARTERLY; the invest gates annualise before comparing
    # to an annual floor, and so must we or the number means nothing.
    if len(roe_q) >= 4:
        roe_ttm = sum(roe_q[-4:])
    elif len(roe_q) >= 2:
        roe_ttm = sum(roe_q) / len(roe_q) * 4
    else:
        roe_ttm = None

    ocf_ttm = sum(ocf) if len(ocf) >= 2 else None
    fcf_ttm = sum(fcf) if len(fcf) >= 2 else None
    latest_margin = margins[-1] if margins else None
    pos_margin_q = sum(1 for v in margins if v > 0)

    # implied capex, and how much of operating cash it consumes
    capex_ttm = (ocf_ttm - fcf_ttm) if (ocf_ttm is not None and fcf_ttm is not None) else None
    capex_intensity = (round(100.0 * capex_ttm / ocf_ttm, 0)
                       if (capex_ttm is not None and ocf_ttm and ocf_ttm > 0) else None)

    gross_margins = tail("gross_margin")
    ni = tail("net_income_B")
    ni_ttm = sum(ni) if len(ni) >= 4 else None
    de = [q.get("debt_equity") for q in qs[-2:] if q.get("debt_equity") is not None]
    cr = [q.get("current_ratio") for q in qs[-2:] if q.get("current_ratio") is not None]

    ev = {
        "net_margin": latest_margin,
        "gross_margin": gross_margins[-1] if gross_margins else None,
        "op_margin": op_margins[-1] if op_margins else None,
        "net_income_ttm_B": round(ni_ttm, 2) if ni_ttm is not None else None,
        "debt_equity": de[-1] if de else None,
        "current_ratio": cr[-1] if cr else None,
        "margin_pos_quarters": pos_margin_q if margins else None,
        "margin_quarters_known": len(margins),
        "roe_ttm": round(roe_ttm, 1) if roe_ttm is not None else None,
        "ocf_ttm_B": round(ocf_ttm, 2) if ocf_ttm is not None else None,
        "fcf_ttm_B": round(fcf_ttm, 2) if fcf_ttm is not None else None,
        "capex_ttm_B": round(capex_ttm, 2) if capex_ttm is not None else None,
        "capex_pct_of_ocf": capex_intensity,
    }

    if latest_margin is None and ocf_ttm is None:
        return dict(ev, state="unknown", why="no margin or cash-flow data")

    earning = (latest_margin is not None and latest_margin > 0
               and pos_margin_q >= max(1, len(margins) - 1))
    cash_positive = ocf_ttm is not None and ocf_ttm > 0
    cash_negative = ocf_ttm is not None and ocf_ttm <= 0

    if earning and cash_positive:
        if fcf_ttm is not None and fcf_ttm < 0:
            state = "investing"
            why = (f"profitable, OCF {ocf_ttm:+.1f}B, but capex {capex_ttm:.1f}B "
                   f"({capex_intensity:.0f}% of OCF) takes FCF negative "
                   f"- spending, not struggling")
        else:
            state = "profitable"
            why = f"positive margin, OCF {ocf_ttm:+.1f}B"
            if capex_intensity is not None and capex_intensity >= 50:
                why += f", heavy capex ({capex_intensity:.0f}% of OCF)"
    elif earning and cash_negative:
        # Accounting profit with no operating cash behind it. This one IS a
        # warning: it is an earnings-quality problem, not a capex cycle.
        state = "marginal"
        why = f"positive margin but OCF {ocf_ttm:+.1f}B - profit without cash"
    elif earning:
        state, why = "profitable", "positive margin; no cash-flow data"
    elif latest_margin is not None and latest_margin <= 0 and pos_margin_q == 0:
        state = "lossmaking"
        why = f"negative net margin in all {len(margins)} known quarters"
        if cash_positive:
            state = "marginal"
            why += f", though OCF is {ocf_ttm:+.1f}B"
    elif latest_margin is None and ocf_ttm is not None:
        state = "marginal" if ocf_ttm > 0 else "lossmaking"
        why = f"no margin data; TTM operating cash {ocf_ttm:+.1f}B"
    else:
        state, why = "marginal", "profitability inconsistent across quarters"
    return dict(ev, state=state, why=why)


# ============================================================
# DAYS ON LIST — how long has this name been saying the same thing?
#
# Every gate is slow by construction (40-week MA, 30-week MA, 104-week high,
# 3-month industry momentum) and the screener scores weekly bars, so the same
# names persist for months. That is what a trend screen SHOULD do. The problem
# is that a name in its twelfth week renders identically to one that appeared
# this morning, so "still valid" and "stale" look the same.
#
# Read from the signal log. It is empty today, so every name reads day 1 and
# the history builds forward — there is no way to backfill it.
# ============================================================

def _signal_history_appearances(lookback_days=180):
    """{ticker: [dates it passed all six gates]}, oldest first."""
    import os, json, glob
    out = {}
    files = sorted(glob.glob(os.path.join(SIGNALS_DIR, "signals_*.json")))[-lookback_days:]
    for p in files:
        try:
            d = json.load(open(p))
        except Exception:
            continue
        day = d.get("date")
        for r in (d.get("trade") or []):
            if r.get("passer") and r.get("ticker"):
                out.setdefault(r["ticker"], []).append(day)
    return out


def annotate_persistence(trade_ranked):
    """Add first_seen / days_on_list / appearances / continuous to each row."""
    from datetime import datetime, timezone
    hist = _signal_history_appearances()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for c in trade_ranked:
        days = hist.get(c.get("ticker")) or []
        if not days:
            c["first_seen"] = today if c.get("passer") else None
            c["days_on_list"] = 1 if c.get("passer") else 0
            c["appearances"] = 1 if c.get("passer") else 0
            c["continuous"] = True
            continue
        first = days[0]
        try:
            span = (datetime.strptime(today, "%Y-%m-%d")
                    - datetime.strptime(first, "%Y-%m-%d")).days + 1
        except Exception:
            span = len(days)
        c["first_seen"] = first
        c["days_on_list"] = span
        c["appearances"] = len(days) + (1 if c.get("passer") else 0)
        # A name that dropped off and came back is a NEW signal, not an old one
        # still running. Without this they would be indistinguishable.
        c["continuous"] = (len(days) >= span - 1)
    return trade_ranked




def _validate_stocks(result):
    p = []
    n = len((result or {}).get("stocks") or [])
    if n < 50:
        p.append(f"only {n} candidates (<50) — pull likely broken")
    return p


def _validate_macro(result):
    p = []
    r = (result or {}).get("regime")
    if r in (None, "", "UNKNOWN") or (result or {}).get("error"):
        p.append(f"regime={r!r} err={(result or {}).get('error')!r}")
    return p


def _validate_spx(payload):
    p = []
    n = len((payload or {}).get("bars") or [])
    if n < 50:
        p.append(f"only {n} SPX bars (<50)")
    return p


def write_meta(source_flags=None, warnings=None, progress=None):
    return write_json("meta", {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "source_flags": source_flags or {}, "warnings": warnings or [],
        "progress": progress or [], "publish_holds": list(PUBLISH_HOLDS),
    })

# ============================================================
# ENGINES — pure functions (logic ported in Track 1 / Track 2)
# ============================================================
def compute_greeks(S, K, T, r, q, sigma):
    """Black-Scholes gamma, vanna, charm per share. Pure math."""
    import math
    if T <= 0 or sigma <= 0:
        return 0.0, 0.0, 0.0
    sqrtT = math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrtT)
    d2 = d1 - sigma * sqrtT
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    eqT = math.exp(-q * T)
    gamma = eqT * pdf / (S * sigma * sqrtT)
    vanna = -eqT * pdf * d2 / sigma
    charm = -eqT * pdf * (2 * (r - q) * T - d2 * sigma * sqrtT) / (2 * T * sigma * sqrtT)
    return gamma, vanna, charm


def gex_engine(chain, spot, scale=1.0):
    """
    PURE FUNCTION. Compute dealer gamma/vanna/charm exposure from an options chain.

    Inputs:
      chain: list of dicts, each: {strike, T_years, kind('call'|'put'), open_interest, iv}
             (strike already in the SAME price space as `spot`)
      spot:  underlying price in SPX-equivalent terms
      scale: de-scaling factor for $ notional (10 if SPY x10 proxy, else 1)

    Returns the full GEX analysis dict (overview, levels, profile, confidence).
    No network, no file I/O — fully testable with synthetic chains.
    """
    r = GEX["risk_free"]
    q = GEX["div_yield"]
    otm = GEX["otm_band"]

    agg = {}  # strike -> exposures + OI
    for row in chain:
        K = row["strike"]
        if abs(K / spot - 1) > otm:
            continue
        oi = row.get("open_interest") or 0
        iv = row.get("iv") or 0
        # NaN-safe
        oi = 0.0 if oi != oi else float(oi)
        iv = 0.0 if iv != iv else float(iv)
        if oi <= 0 or iv <= 0:
            continue
        T = max(row.get("T_years", 0), 1e-6)
        g, vn, cm = compute_greeks(spot, K, T, r, q, iv)
        sign = 1.0 if row["kind"] == "call" else -1.0  # dealers long calls, short puts
        d = agg.setdefault(round(K), {"gex": 0.0, "vex": 0.0, "cex": 0.0,
                                      "coi": 0.0, "poi": 0.0,
                                      "cgex": 0.0, "pgex": 0.0})
        _dg = g * oi * 100 * (spot ** 2) * 0.01 / scale     # unsigned dollar gamma
        d["gex"] += _dg * sign
        d["vex"] += vn * oi * 100 * spot * 0.01 * sign / scale
        d["cex"] += (cm * oi * 100 * spot * sign / scale) / 365.0
        if row["kind"] == "call":
            d["coi"] += oi
            d["cgex"] += _dg
        else:
            d["poi"] += oi
            d["pgex"] += _dg

    strikes = sorted(agg)
    if not strikes:
        return {"error": "no strikes within OTM band", "asof": _now(),
                "confidence": {"levels": "INVALID", "regime_sign": "INVALID",
                               "note": "Empty option chain — data pull failed/throttled."}}

    # --- DATA QUALITY GUARD: detect a degenerate (throttled/empty) pull ---
    total_oi = sum(v["coi"] + v["poi"] for v in agg.values())
    total_put_oi = sum(v["poi"] for v in agg.values())
    n_strikes = len(strikes)
    # A healthy SPX/SPY chain has hundreds of strikes and millions of OI near spot.
    # If we have very few strikes, tiny OI, or zero puts, the pull is broken.
    bad_pull = (n_strikes < 20) or (total_oi < 50000) or (total_put_oi < 1000)
    if bad_pull:
        return {
            "asof": _now(),
            "source": GEX["source"],
            "error": "degenerate_chain",
            "overview": {"spx_spot": round(spot, 2), "net_gex_B": None, "regime": "UNKNOWN",
                         "gamma_flip": None, "dist_to_flip_pct": None,
                         "net_vanna_B_per_volpt": None, "net_charm_B_per_day": None},
            "levels": {"pin": None, "call_wall": None, "put_wall": None, "gamma_flip": None},
            "profile": [],
            "confidence": {"levels": "INVALID", "regime_sign": "INVALID",
                "note": f"Bad data pull: only {n_strikes} strikes, {int(total_oi)} total OI, "
                        f"{int(total_put_oi)} put OI. Yahoo likely throttled the options chain. "
                        f"NOT a valid reading — do not use."},
            "diagnostics": {"n_strikes": n_strikes, "total_oi": int(total_oi),
                            "total_put_oi": int(total_put_oi)},
        }

    net_gex = sum(v["gex"] for v in agg.values())
    net_vanna = sum(v["vex"] for v in agg.values())
    net_charm = sum(v["cex"] for v in agg.values())

    profile = []
    for K in strikes:
        v = agg[K]
        profile.append({
            "strike": K,
            "net_gex_B": round(v["gex"] / 1e9, 3),
            "call_gex_B": round(v.get("cgex", 0.0) / 1e9, 3),
            "put_gex_B": round(v.get("pgex", 0.0) / 1e9, 3),
            "coi": 0 if v["coi"] != v["coi"] else int(v["coi"]),
            "poi": 0 if v["poi"] != v["poi"] else int(v["poi"]),
        })

    # GAMMA FLIP - solved, not approximated.
    #
    # WHAT WAS WRONG: cumulating net gamma across strikes and looking for a sign
    # change answers "at which strike does the running total cross zero". That is
    # a different question from the one the flip asks, which is: at what SPOT
    # PRICE would total dealer gamma be zero? The two coincide only by accident,
    # which is why the approximation kept returning levels above spot in positive
    # gamma, and why the consistency guard then had to paper over it with a
    # meaningless window edge.
    #
    # Correct method: re-evaluate TOTAL gamma at candidate spot levels and find
    # where it crosses zero. Greeks are recomputed at each candidate, so the
    # answer is the real boundary rather than an artefact of strike ordering.
    def _total_gamma_at(S):
        tot = 0.0
        for row in chain:
            K = row["strike"]
            iv = row.get("iv") or 0
            oi = row.get("open_interest") or 0
            if iv <= 0 or oi <= 0:
                continue
            T = max(row.get("T_years", 0), 1e-6)
            g, _v, _c = compute_greeks(S, K, T, r, q, iv)
            sign = 1.0 if row["kind"] == "call" else -1.0
            tot += g * oi * 100 * (S ** 2) * 0.01 * sign / scale
        return tot

    total_net = sum(p["net_gex_B"] for p in profile)
    lo_s, hi_s = strikes[0], strikes[-1]
    steps = 24
    grid = [lo_s + (hi_s - lo_s) * t / steps for t in range(steps + 1)]
    vals = [_total_gamma_at(S) for S in grid]
    flip = None
    for t in range(1, len(grid)):
        a, b = vals[t - 1], vals[t]
        if (a < 0 <= b) or (a > 0 >= b):
            lo_b, hi_b, fa = grid[t - 1], grid[t], a
            for _ in range(40):
                mid = (lo_b + hi_b) / 2
                fm = _total_gamma_at(mid)
                if (fa < 0) == (fm < 0):
                    lo_b, fa = mid, fm
                else:
                    hi_b = mid
            cand = round((lo_b + hi_b) / 2, 2)
            if flip is None or abs(cand - spot) < abs(flip - spot):
                flip = cand
    if flip is None:
        print(f"[gex] total gamma never crosses zero between {lo_s} and {hi_s} "
              f"(net {total_net:+.1f}B) - no flip exists in the listed range")


    above = [p for p in profile if p["strike"] > spot]
    below = [p for p in profile if p["strike"] < spot]
    # WALL SELECTION (fixed 2026-07-20): the old rule picked the LARGEST
    # put-OI/call-OI strike in the whole search window regardless of distance,
    # so "support" could print a far-away strike. Tactical walls are now the
    # NEAREST qualifying strike: primary support = highest strike BELOW spot
    # whose put OI clears the threshold; primary resistance = lowest strike
    # ABOVE spot whose call OI clears it. Multiple levels are ordered by price
    # distance from spot (support nearest-below -> deepest; resistance
    # nearest-above -> highest), NOT by GEX magnitude. The largest-OI strike
    # per side is kept separately as the "magnet" (deep support / deep target),
    # never as the tactical level. Selection only — the GEX math is untouched.
    call_magnet = max(above, key=lambda p: p["coi"]) if above else None
    # (magnet computed over the FULL window, so it may sit outside the band)
    put_magnet = max(below, key=lambda p: p["poi"]) if below else None
    thr = GEX.get("wall_threshold", 0.30)
    # The ordering rule below was already right, but the THRESHOLD was computed
    # against the whole search window. Round strikes (7000, 8000) carry huge
    # LEAP open interest, so 0.30 x that max set a bar nothing near spot could
    # clear - leaving only the far strike qualifying, which then printed as the
    # tactical wall. Search for tactical walls inside a near-spot band; the far
    # strikes stay available as magnets.
    wb = GEX.get("wall_band", 0.05)
    near_above = [p for p in above if p["strike"] <= spot * (1 + wb)] or above
    near_below = [p for p in below if p["strike"] >= spot * (1 - wb)] or below
    max_coi = max((p["coi"] for p in near_above), default=0)
    max_poi = max((p["poi"] for p in near_below), default=0)
    # "Nearest strike clearing 30% of the local max" breaks when the chain is
    # fine-grained: with 5-point SPX strikes the strike ADJACENT to spot can
    # clear the bar, giving support 7,600 / resistance 7,610 against spot 7,601
    # - true, useless, and not what the briefing means. The briefing states it
    # plainly: "the largest single-strike dealer position above spot". So take
    # the LARGEST OI inside the tactical band, and require a real cluster.
    # THIRD attempt, and the first that matches what the chart shows. Ranking on
    # raw open interest picked 7,900 - a far-OTM round strike holding cheap
    # lottery calls with almost no per-contract gamma, i.e. no hedging pressure
    # at all. Ranking on nearest-qualifying picked the strike adjacent to spot.
    # The quantity dealers actually hedge is DOLLAR GAMMA (OI x per-contract
    # gamma), so rank on that and keep the OI as reporting. This also makes the
    # walls land on the tall bars in the histogram, which is what a reader
    # expects when a line is drawn on a chart.
    min_oi = GEX.get("wall_min_oi", 0.0)
    # The magnet strike must be excluded from wall candidacy, not merely
    # out-ranked. Leaving it in makes thr * max unreachable for every other
    # strike, so it becomes the ONLY qualifier and therefore also the "nearest"
    # one - which is how 8,000 kept taking the call wall.
    _mag = {p["strike"] for p in (call_magnet, put_magnet) if p}
    cand_r = [p for p in near_above if p["coi"] >= min_oi and p["strike"] not in _mag]
    cand_s = [p for p in near_below if p["poi"] >= min_oi and p["strike"] not in _mag]
    if not cand_r:
        cand_r = [p for p in near_above if p["coi"] >= thr * max_coi] or near_above
    if not cand_s:
        cand_s = [p for p in near_below if p["poi"] >= thr * max_poi] or near_below
    # Rank by gamma to find what COUNTS as a wall, then take the NEAREST one to
    # spot - which is the rule as originally specified. Taking the largest hands
    # every wall to whichever round strike (7000, 7500, 8000) sits inside the
    # band: on 2026-08-04 the 8,000 strike was simultaneously call wall, pin and
    # deep magnet, which tells you nothing. The biggest stays available as the
    # magnet; the tactical wall is the first real cluster price meets.
    def _pick(cands, key):
        if not cands:
            return []
        top = max(abs(p.get(key, 0.0)) for p in cands) or 0.0
        qual = [p for p in cands if abs(p.get(key, 0.0)) >= thr * top] or cands
        return sorted(qual, key=lambda p: abs(p["strike"] - spot))   # nearest first

    resistances = _pick(cand_r, "call_gex_B")
    supports = _pick(cand_s, "put_gex_B")
    call_wall = resistances[0] if resistances else (max(above, key=lambda p: p["coi"]) if above else None)
    put_wall = supports[0] if supports else (max(below, key=lambda p: p["poi"]) if below else None)
    # pin is a magnet price gravitates to, so it only means anything near spot
    near_all = [p for p in profile if abs(p["strike"] - spot) <= spot * wb] or profile
    # exclude the deep magnets: a pin that is also the magnet carries no extra
    # information, and the round strike would win every time
    mag_strikes = {p["strike"] for p in (call_magnet, put_magnet) if p}
    pin_pool = [p for p in near_all if p["strike"] not in mag_strikes] or near_all
    pin = max(pin_pool, key=lambda p: p["coi"] + p["poi"]) if pin_pool else None

    return {
        "asof": _now(),
        "source": GEX["source"],
        "overview": {
            "spx_spot": round(spot, 2),
            "net_gex_B": round(net_gex / 1e9 * GEX["calib_net_gex"], 2),
            "regime": "Positive Gamma" if net_gex > 0 else "Negative Gamma",
            "gamma_flip": (round(flip, 2) if flip is not None else None),
            "dist_to_flip_pct": (round((flip / spot - 1) * 100, 2) if flip is not None else None),
            "net_vanna_B_per_volpt": round(net_vanna / 1e9 * GEX["calib_vanna"], 2),
            "net_charm_B_per_day": round(net_charm / 1e9 * GEX["calib_charm"], 2),
        },
        "raw": {
            # uncalibrated values — kept for transparency + refitting calibration
            "net_gex_B": round(net_gex / 1e9, 3),
            "net_vanna_B": round(net_vanna / 1e9, 3),
            "net_charm_B": round(net_charm / 1e9, 3),
            "calibrated": GEX["calibrated"],
        },
        "levels": {
            "pin": pin,
            "call_wall": call_wall,      # TACTICAL: nearest qualifying above spot
            "put_wall": put_wall,        # TACTICAL: nearest qualifying below spot
            "gamma_flip": (round(flip, 2) if flip is not None else None),
            # ordered by distance from spot, not by GEX magnitude
            "supports": supports[:5],        # nearest-below -> deepest
            "resistances": resistances[:5],  # nearest-above -> highest
            # largest-OI strike per side: the deep magnet, not the tactical level
            "magnets": {"put": put_magnet, "call": call_magnet},
            "wall_threshold": thr,
        },
        "profile": profile,
        "confidence": {
            "levels": "high",
            "regime_sign": "high",
            "note": "Real SPX chain (CBOE delayed). Open interest matches the coach's "
                    "published figures; the gamma flip METHOD is still under review.",
        },
    }


def _isnan(v):
    """
    True if v is NaN/None/non-numeric.

    NOTE: this was CALLED in several places but never defined — every call raised
    NameError, which the surrounding try/except swallowed. In the old per-field
    code that just nulled a field; in the bar parser it would silently drop EVERY
    bar and leave charts empty. Defining it properly is load-bearing.
    """
    if v is None:
        return True
    try:
        f = float(v)
    except (TypeError, ValueError):
        return True
    return f != f   # NaN is the only value not equal to itself


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

def _sma(vals, n):
    """Simple moving average of the last n values."""
    return sum(vals[-n:]) / n if len(vals) >= n else None

def _pct_rank(sorted_arr, v):
    """Cross-sectional percentile (0-100) of v within a sorted array."""
    if not sorted_arr:
        return 50.0
    return 100.0 * sum(1 for x in sorted_arr if x <= v) / len(sorted_arr)

def _cap_weight(info):
    """
    The weight a ticker carries in a cap-weighted index: its market cap on the
    issuer's primary line, ZERO on a secondary share class (universe v3
    cap_primary=0). Before this, GOOG and GOOGL each carried Alphabet's full
    cap, so Alphabet was 2x its true weight in Internet software/Services, and
    101 preferreds with Yahoo bars did the same for their parents (+69% on
    that industry, +13% on Major banks, measured 25 Aug 2026 on the weekly
    index; 3x / 2x on the daily rotation panel). A universe without the column
    (the old 4-column file) weights every line as before.
    """
    if not info:
        return 0.0
    if not info.get("cap_primary", True):
        return 0.0
    return float(info.get("market_cap") or 0)


def _is_etf(info):
    """An ETF has no industry: the industry gate is not applicable, not failed."""
    return bool(info) and (info.get("asset_type") == "etf")


def _cap_weighted_index(series_list, caps_now, bars=60):
    """
    Cap-weighted index with TIME-VARYING weights.

    THE BUG THIS FIXES: universe.csv carries one static market_cap per ticker.
    Weighting 60 weeks of history by today's cap gives a name that doubled over
    the year its post-run weight all the way back through that year, so the
    index systematically overstates whatever has already moved - precisely
    backwards for a rotation tool, whose job is to show what is STARTING to move.

    Shares outstanding are not in the universe file, but they can be derived:
        shares = cap_now / price_now
    and then the cap at any earlier bar is shares * price_then. That assumes the
    share count is roughly stable, which is true within a few percent for most
    names over a year - far smaller than the error it removes.

    Returns the index rebased to 100 at the first bar, or None.
    """
    n = len(series_list)
    if n < 2:
        return None
    shares = []
    for i in range(n):
        px_now = series_list[i][-1]
        if not px_now or px_now <= 0 or not caps_now[i] or caps_now[i] <= 0:
            shares.append(0.0)
        else:
            shares.append(caps_now[i] / px_now)
    if not any(shares):
        return None
    idx = []
    for t in range(bars):
        mcap_t = sum(shares[i] * series_list[i][t] for i in range(n))
        idx.append(mcap_t)
    base = idx[0] or 1.0
    return [round(v / base * 100.0, 3) for v in idx]


def compute_sector_performance(stock_data, universe, daily_ret=None):
    """
    Cap-weighted SECTOR returns, built from the same universe constituents as
    the industry numbers.

    WHY THIS EXISTS: run_sectors() reads the SPDR ETFs, which are GICS. The
    universe uses a different taxonomy (20 sectors, 125 industries). Only one
    name overlaps between them. So a sector line from XLK and an industry line
    from the universe could not be compared - "tech is weak but software is
    strong" was literally unanswerable, because the two lines came from
    different classification systems.

    Building sectors from the universe's own constituents makes the hierarchy
    hold: a sector series IS the aggregate of its industries, and a ticker rolls
    into exactly one of each. The ETFs stay available as a market-standard
    cross-check, not as the primary.
    """
    from collections import defaultdict
    daily_ret = daily_ret or {}
    members = defaultdict(list)
    for tk, info in universe.items():
        sec = (info.get("sector") or "").strip()
        if sec and tk in stock_data and len(stock_data[tk]) >= 60:
            members[sec].append(tk)

    out = []
    for sec, tickers in members.items():
        series, weights, d1s, d1w, inds = [], [], [], [], set()
        for tk in tickers:
            closes = [x[1] for x in stock_data[tk]]
            mc = _cap_weight(universe[tk])   # 0 on a secondary share class
            if len(closes) < 60 or mc <= 0:
                continue
            series.append(closes[-60:]); weights.append(mc)
            ind = (universe[tk].get("industry") or "").strip()
            if ind:
                inds.add(ind)
            if daily_ret.get(tk) is not None:
                d1s.append(daily_ret[tk] * mc); d1w.append(mc)
        if len(series) < 3:
            continue
        W = sum(weights)
        idx_norm = _cap_weighted_index(series, weights)
        if not idx_norm:
            continue
        idx = idx_norm

        def ret(nbars):
            return round((idx[-1] / idx[-1 - nbars] - 1) * 100, 2) if len(idx) > nbars else None

        out.append({
            "sector": sec, "series": idx_norm, "n": len(series),
            "n_industries": len(inds), "mcap_B": round(W / 1e9, 1),
            "d1": (round(sum(d1s) / sum(d1w), 2) if d1w else None),
            "w1": ret(1), "m1": ret(4), "m3": ret(13),
        })
    out.sort(key=lambda r: -(r.get("mcap_B") or 0))
    return out


def compute_industry_performance(stock_data, universe, daily_ret=None):
    """
    Cap-weighted industry returns across 4 timeframes for the Screener industry tile.
    Returns list of {industry, n, mcap_B, d1, w1, m1, m3, above, rising} sorted by d1 desc.
    - d1: cap-weighted 1-day return (from daily_ret map, if available)
    - w1/m1/m3: cap-weighted 1-week / ~1-month / 3-month return from weekly index
    PURE except it reads the passed-in daily_ret dict.
    """
    from collections import defaultdict
    daily_ret = daily_ret or {}
    members = defaultdict(list)
    ind_sector = {}
    for tk, info in universe.items():
        if tk in stock_data and len(stock_data[tk]) >= 60:
            members[info["industry"]].append(tk)
            # every industry belongs to exactly one sector in this universe -
            # verified across all 2,893 names - so carrying the parent through
            # lets the app roll a ticker up to its industry and its sector
            # without a second lookup table
            if info.get("sector"):
                ind_sector.setdefault(info["industry"], info["sector"])

    out = []
    for ind, tickers in members.items():
        series, weights, d1s, d1w = [], [], [], []
        for tk in tickers:
            closes = [x[1] for x in stock_data[tk]]
            mc = _cap_weight(universe[tk])   # 0 on a secondary share class
            if len(closes) < 60 or mc <= 0:
                continue
            series.append(closes[-60:]); weights.append(mc)
            # accumulate cap-weighted 1-day return where we have it
            if tk in daily_ret and daily_ret[tk] is not None:
                d1s.append(daily_ret[tk] * mc); d1w.append(mc)
        if len(series) < 2:
            continue
        W = sum(weights)
        # time-varying cap weights: see _cap_weighted_index. The old line here
        # weighted 60 weeks of history by TODAY's market cap.
        idx_norm = _cap_weighted_index(series, weights)
        if not idx_norm:
            continue
        idx = idx_norm
        def ret(nbars):
            return round((idx[-1] / idx[-1 - nbars] - 1) * 100, 2) if len(idx) > nbars else None
        w1 = ret(1); m1 = ret(4); m3 = ret(13)
        d1 = round(sum(d1s) / sum(d1w), 2) if d1w else None
        ma10 = _sma(idx, 10); ma10_prev = _sma(idx[:-4], 10)
        above = ma10 is not None and idx[-1] > ma10
        rising = ma10 is not None and ma10_prev is not None and ma10 > ma10_prev
        out.append({"industry": ind, "sector": ind_sector.get(ind, ""),
                    "series": idx_norm,
                    "n": len(series), "mcap_B": round(W / 1e9, 1),
                    "d1": d1, "w1": w1, "m1": m1, "m3": m3, "above": above, "rising": rising})
    out.sort(key=lambda r: (r["d1"] if r["d1"] is not None else -999), reverse=True)
    return out


def compute_breakout_levels(closes, vols, hi, ma10):
    """
    Real price levels for a breakout pick's thesis. PURE.
    Returns {last, resistance, support, base_high, swing_low, ma50, atr_pct}.
    - base_high / resistance: the level being broken (recent high the stock is clearing)
    - support / swing_low: most recent meaningful pullback low
    - ma50: dynamic support (10-week / ~50-day MA)
    - atr_pct: rough weekly volatility as % of price (for stop sizing)
    """
    if not closes:
        return None
    last = closes[-1]
    # base high: highest close in the ~26 weeks before the last 2 (the level being cleared)
    lookback = closes[-27:-1] if len(closes) >= 27 else closes[:-1] or closes
    base_high = max(lookback) if lookback else last
    # swing low: lowest close in the last ~8 weeks (recent pullback support)
    recent = closes[-8:] if len(closes) >= 8 else closes
    swing_low = min(recent)
    # rough weekly ATR% from last ~10 weeks of |week-over-week| moves
    diffs = [abs(closes[i] - closes[i-1]) for i in range(max(1, len(closes)-10), len(closes))]
    atr = (sum(diffs) / len(diffs)) if diffs else 0
    atr_pct = round(atr / last * 100, 1) if last else 0
    return {
        "last": round(last, 2),
        "resistance": round(base_high, 2),
        "support": round(swing_low, 2),
        "ma50": round(ma10, 2) if ma10 else None,
        "atr_pct": atr_pct,
    }


def compute_industry_scores(stock_data, universe):
    """
    Cap-weighted industry momentum. PURE.
    stock_data: {ticker: [(date, close, volume), ...]} weekly bars (sorted)
    universe:   {ticker: {sector, industry, market_cap}}
    Returns: {industry: {momentum_3m, above_ma, rising}} and the set of 'passing' industries.
    """
    from collections import defaultdict
    members = defaultdict(list)
    for tk, info in universe.items():
        if tk in stock_data and len(stock_data[tk]) >= 60:
            members[info["industry"]].append(tk)

    scores, passing = {}, set()
    for ind, tickers in members.items():
        series, weights = [], []
        for tk in tickers:
            closes = [x[1] for x in stock_data[tk]]
            mc = _cap_weight(universe[tk])   # 0 on a secondary share class
            if len(closes) < 60 or mc <= 0:
                continue
            series.append(closes[-60:]); weights.append(mc)
        if len(series) < 2:
            continue
        W = sum(weights)
        # cap-weighted normalized index
        idx = [sum((series[i][t] / series[i][0]) * weights[i] for i in range(len(series))) / W
               for t in range(60)]
        ma10 = _sma(idx, 10)
        ma10_prev = _sma(idx[:-4], 10)
        mom_3m = round((idx[-1] / idx[-13] - 1) * 100, 1) if len(idx) >= 13 else 0
        above = ma10 is not None and idx[-1] > ma10
        rising = ma10 is not None and ma10_prev is not None and ma10 > ma10_prev
        scores[ind] = {"momentum_3m": mom_3m, "above_ma": above, "rising": rising}
        if above and rising:
            passing.add(ind)
    return scores, passing

def stock_engine(stock_data, universe, fundamentals=None, daily_ret=None):
    daily_ret = daily_ret or {}
    """
    PURE FUNCTION. The 6-gate + two-score (Trade/Investment) selection.
    Ports the validated MacroFlow selection logic.

    stock_data:   {ticker: [(date, close, volume), ...]} WEEKLY bars, sorted
    universe:     {ticker: {sector, industry, market_cap}}
    fundamentals: {ticker: {rev_yoy, net_margin, roe, fcf_positive}} or None

    Returns: {asof, meta, stocks: [ {...scored...} ]}
    No I/O, no network — testable with synthetic data.
    """
    fundamentals = fundamentals or {}
    ind_scores, passing = compute_industry_scores(stock_data, universe)

    candidates = []
    for tk, bars in stock_data.items():
        if tk not in universe or len(bars) < 40:
            continue
        closes = [x[1] for x in bars]
        vols = [x[2] for x in bars]
        last = closes[-1]
        mc = universe[tk]["market_cap"]
        ind = universe[tk]["industry"]
        if mc < STOCK["min_market_cap"]:
            continue

        ma40 = _sma(closes, 40)      # ~200-day
        ma10 = _sma(closes, 10)      # ~50-day
        ma30 = _sma(closes, 30)      # Weinstein 30-week
        if not (ma40 and ma10 and ma30):
            continue
        ma30_prev = _sma(closes[:-4], 30)
        stage2 = last > ma30 and ma30_prev is not None and ma30 > ma30_prev

        # GATES
        g1 = last > ma40
        g2 = last > ma10
        g3 = ind in passing               # industry above rising MA
        if _is_etf(universe[tk]):
            g3 = True                      # an ETF is its own industry: T3 is n/a, not failed
        g6 = stage2                        # Weinstein stage 2
        win = closes[-STOCK["high_lookback_weeks"]:] if len(closes) >= STOCK["high_lookback_weeks"] else closes
        hi = max(win)
        pos_vs_high = (last / hi - 1) * 100
        at_high = pos_vs_high > -1.0
        near_high = -8 <= pos_vs_high <= -1
        g5 = at_high or near_high          # near or at 104wk high
        # g4 (market cap) already applied above
        # Count gates passed. Full passers clear all 5; near-misses clear exactly 4.
        gate_flags = {"trend200": g1, "trend50": g2, "industry": g3, "near_high": g5, "stage2": g6}
        gates_passed = sum(1 for v in gate_flags.values() if v)
        is_passer = gates_passed == 5
        is_near = gates_passed == 4
        if not (is_passer or is_near):
            continue
        missing_gate = None if is_passer else [k for k, v in gate_flags.items() if not v][0]

        # volume state
        rv = _sma(vols, 3)
        pv = _sma(vols[-13:-3], 10) if len(vols) >= 13 else None
        surge = (rv / pv - 1) * 100 if (rv and pv and pv > 0) else 0
        rising_px = last > closes[-4] if len(closes) >= 4 else False
        ma10_prev2 = _sma(closes[:-4], 10)
        ma10_rising = ma10_prev2 is not None and ma10 > ma10_prev2
        if surge >= STOCK["accum_surge_pct"] and rising_px:
            vstate = "ACCUM"
        elif surge >= STOCK["accum_surge_pct"]:
            vstate = "DISTRIB"
        else:
            vstate = "NEUTRAL"
        breakout = (is_passer and at_high and surge >= STOCK["breakout_vol_surge_pct"]
                    and vstate == "ACCUM" and ma10_rising and surge <= 1000)

        # return features for scoring
        ret4 = (last / closes[-5] - 1) * 100 if len(closes) >= 5 else 0
        ret12 = (last / closes[-13] - 1) * 100 if len(closes) >= 13 else 0
        ret52 = (last / closes[-53] - 1) * 100 if len(closes) >= 53 else 0
        ext = (last / ma10 - 1) * 100          # extension above 50d
        weeks_in = 0
        for j in range(len(closes) - 1, max(29, len(closes) - 105), -1):
            m = _sma(closes[:j + 1], 30)
            if m and closes[j] > m:
                weeks_in += 1
            else:
                break

        candidates.append({
            "ticker": tk, "name": universe[tk].get("name", ""),
            "industry": ind, "mcap_B": round(mc / 1e9, 2),
            "surge": round(surge), "vol_state": vstate, "breakout": breakout,
            "passer": is_passer, "gates_passed": gates_passed, "missing_gate": missing_gate,
            "pos_vs_high": round(pos_vs_high, 1), "industry_mom_3m": ind_scores.get(ind, {}).get("momentum_3m", 0),
            "_ret4": ret4, "_ret12": ret12, "_ret52": ret52, "_ext": ext, "_weeks_in": weeks_in,
            "_fund": fundamentals.get(tk),
            # Price levels for EVERY candidate — the plan panel needs entry/support/
            # resistance for anything you click, not just breakouts. ~5 floats each;
            # at ~550 candidates that's negligible file weight.
            "levels": compute_breakout_levels(closes, vols, hi, ma10),
        })

    # cross-sectional arrays for percentile scoring
    def arr(key):
        return sorted(c[key] for c in candidates)
    A = {k: arr(k) for k in ["_ret4", "_ret12", "_ret52", "_ext", "surge", "_weeks_in"]}
    from collections import defaultdict
    fvals = defaultdict(list)
    for c in candidates:
        f = c["_fund"]
        if f:
            for k in ["rev_yoy", "net_margin", "roe"]:
                if f.get(k) is not None:
                    fvals[k].append(f[k])
    for k in fvals:
        fvals[k] = sorted(fvals[k])

    def fund_score(f):
        if not f:
            return None
        parts, wts = [], []
        if f.get("rev_yoy") is not None:
            parts.append(_pct_rank(fvals["rev_yoy"], f["rev_yoy"])); wts.append(.35)
        if f.get("net_margin") is not None:
            parts.append(_pct_rank(fvals["net_margin"], f["net_margin"])); wts.append(.30)
        if f.get("roe") is not None:
            parts.append(_pct_rank(fvals["roe"], f["roe"])); wts.append(.25)
        parts.append(100 if f.get("fcf_positive") else 30); wts.append(.10)
        return sum(p * w for p, w in zip(parts, wts)) / sum(wts) if parts else None

    tw = STOCK["trade_weights"]
    iw = STOCK["invest_weights"]
    for c in candidates:
        rs_mkt = _pct_rank(A["_ret4"], c["_ret4"])
        rs12 = _pct_rank(A["_ret12"], c["_ret12"])
        long_rs = _pct_rank(A["_ret52"], c["_ret52"])
        tightness = 100 - _pct_rank(A["_ext"], c["_ext"])
        vol_p = _pct_rank(A["surge"], c["surge"])
        durability = _pct_rank(A["_weeks_in"], c["_weeks_in"])
        ext_pen = max(0, c["_ext"] - 15) * 0.8

        trade = (rs_mkt * tw["rs_mkt"] + vol_p * tw["vol_surge"] + tightness * tw["tightness"]
                 + rs12 * tw["rs12"] + 50 * tw["base"] + (3 if c["breakout"] else 0) - ext_pen)
        c["trade_score"] = round(max(0, min(100, trade)))

        fs = fund_score(c["_fund"])
        if fs is not None:
            invest = long_rs * iw["long_rs"] + durability * iw["durability"] + fs * iw["fundamentals"] + rs12 * iw["rs12"]
            c["fund_score"] = round(fs)
        else:
            # redistribute fundamentals weight when no data
            invest = long_rs * 0.47 + durability * 0.33 + rs12 * 0.20
            c["fund_score"] = None
        c["invest_score"] = round(max(0, min(100, invest)))

        t, i = c["trade_score"], c["invest_score"]
        c["label"] = "BOTH" if (t >= 70 and i >= 70) else ("TRADE" if t >= 70 else ("INVEST" if i >= 70 else "WATCH"))
        # opportunity score: blend of trade + invest (rebalanced after your call).
        # full passers get a small edge over near-misses so they rank first when scores tie.
        c["opp_score"] = round((t * 0.5 + i * 0.5) + (2 if c.get("passer") else 0), 1)
        # daily % change (from the 2-day daily pull); null if unavailable
        c["daily_pct"] = daily_ret.get(c["ticker"])
        # clean up internal fields
        for k in list(c.keys()):
            if k.startswith("_"):
                del c[k]

    # rank by opportunity score (best = rank 1)
    ranked = sorted(candidates, key=lambda c: -c["opp_score"])
    for idx, c in enumerate(ranked):
        c["rank"] = idx + 1

    breakouts = [c for c in candidates if c["breakout"]]
    passers = [c for c in candidates if c.get("passer")]
    near = [c for c in candidates if not c.get("passer")]
    return {
        "asof": _now(),
        "meta": {
            "gate_passers": len(passers),
            "near_misses": len(near),
            "total": len(candidates),
            "breakouts": len(breakouts),
            "industries_passing": len(passing),
        },
        "stocks": ranked,
    }


# ============================================================
# SCORING SYSTEM v2 — TWO-BOOK ENGINE (pure functions)
# Spec: PHOENIX_REVIEW.md Part 3. Design decisions worth knowing:
#   - The blend is dead: each book has its own gates and its own score.
#   - Volume surge uses the last COMPLETE week only (B1 fix — the merged
#     current week's volume is scaled x5/n, which inflated Monday surges).
#   - Industry gate T3 adds member breadth (>50% above own 10wk MA) so one
#     mega-cap can't keep a dead industry "passing" (B3 fix).
#   - Hard extension cap: >25% above the 10wk MA is ineligible for the
#     trade book regardless of score. High scores can't justify chasing.
#   - Missing fundamental data FAILS an investment gate. Conservative, same
#     convention as the regime engine.
# ============================================================

def _max_drawdown_pct(closes):
    """Max peak-to-trough drawdown (%, negative) of a close series. PURE."""
    peak, mdd = None, 0.0
    for c in closes:
        if c is None:
            continue
        if peak is None or c > peak:
            peak = c
        elif peak > 0:
            dd = (c / peak - 1) * 100
            if dd < mdd:
                mdd = dd
    return mdd


def _weeks_in_stage2(closes):
    """Consecutive weeks (from the latest bar backwards) above the 30wk MA."""
    weeks_in = 0
    for j in range(len(closes) - 1, max(29, len(closes) - 105), -1):
        m = _sma(closes[:j + 1], 30)
        if m and closes[j] > m:
            weeks_in += 1
        else:
            break
    return weeks_in


def _complete_weeks(vals):
    """
    Drop the final weekly value — after the daily merge it's the in-progress
    week (volume scaled x5/n: the exact Monday-inflation defect, B1).
    Deterministic: always uses the last FULLY CLOSED week. On weekend runs
    this lags at most one week and never inflates.
    """
    return vals[:-1] if len(vals) > 1 else vals


def _surge_complete_week(vols):
    """v2 volume surge: 3wk avg vs prior 10wk avg, on COMPLETE weeks only."""
    cw = _complete_weeks(vols)
    rv = _sma(cw, 3)
    pv = _sma(cw[-13:-3], 10) if len(cw) >= 13 else None
    return (rv / pv - 1) * 100 if (rv and pv and pv > 0) else 0


def _base_quality_raw(closes):
    """
    Base quality (replaces v1's fixed-50 filler): consecutive COMPLETE weeks
    holding within 15% of the recent high, rewarded for tightness.
    raw = tight_weeks * (15 - depth_pct). Longer + tighter base = higher.
    ASSERTED formula — validate per Part 3.6.
    """
    cw = _complete_weeks(closes)
    if len(cw) < 6:
        return 0.0
    win = cw[-27:]
    hi = max(win)
    if hi <= 0:
        return 0.0
    tight = 0
    for c in reversed(win):
        if c >= hi * 0.85:
            tight += 1
        else:
            break
    if not tight:
        return 0.0
    seg = win[-tight:]
    depth = (max(seg) - min(seg)) / max(seg) * 100
    return tight * (15.0 - min(depth, 15.0))


def compute_industry_breadth(stock_data, universe):
    """
    v2 industry gate (T3): v1's cap-weighted condition (index above rising
    10wk MA) AND >50% of members above their OWN 10wk MA.
    Returns (scores, passing_v2, breadth_map). Reuses compute_industry_scores.
    """
    from collections import defaultdict
    scores, passing_v1 = compute_industry_scores(stock_data, universe)
    tot, above = defaultdict(int), defaultdict(int)
    for tk, info in universe.items():
        if not info.get("cap_primary", True):
            continue          # one vote per issuer: GOOG must not second GOOGL
        bars = stock_data.get(tk)
        if not bars or len(bars) < 60:
            continue
        closes = [x[1] for x in bars]
        ma10 = _sma(closes, 10)
        if ma10 is None:
            continue
        ind = info["industry"]
        tot[ind] += 1
        if closes[-1] > ma10:
            above[ind] += 1
    breadth = {ind: round(above[ind] / tot[ind] * 100, 1) for ind in tot if tot[ind]}
    passing_v2 = {ind for ind in passing_v1 if breadth.get(ind, 0) > 50}
    return scores, passing_v2, breadth


def _investment_gate_check(qs, mcap, weeks_in):
    """
    Gates I1–I6 (Part 3.4) from quarterly history. Missing data FAILS the
    gate — conservative by design.
      growth   I1: rev_yoy > 0 in >=3 of last 4 reported quarters
      cash     I2: FCF positive summed over trailing 4 quarters
      margins  I3: latest net margin >= margin 4 quarters ago - tolerance
      returns  I4: latest ROE >= floor
      trend_age I5: stage-2 age >= 26 weeks
      size     I6: mcap >= $2B
    """
    g = STOCK_V2["invest_gates"]
    qs = qs or []
    flags = {}
    # I1 GROWTH — ADAPTIVE to data depth. rev_yoy needs 4 quarters of lookback,
    # and the committed CSV starts at ~6 quarters/ticker, so early on only ~2
    # YoY readings exist ("3 of 4" was mathematically impossible — found by the
    # smoke test on real data). Rule: at least 2 known readings, and positives
    # >= min(rev_pos_quarters, known). Tightens to the full 3-of-4 automatically
    # as the earnings auto-updater deepens the CSV.
    # Data-depth reality (measured, not assumed): the committed CSV's first
    # quarter row lacks revenue for ~92% of tickers, so most names have exactly
    # ONE computable YoY reading today. Requiring 2+ empties the invest book
    # for ~2 more quarters. Rule: >=1 known reading, positives >= min(target,
    # known). Self-tightens to the full 3-of-4 as the earnings auto-updater
    # deepens history. The other I-gates (margins/cash/returns) still confirm
    # independently. yoy_readings is exposed per entry as a data-confidence
    # signal.
    yy_known = [q.get("rev_yoy") for q in qs[-4:] if q.get("rev_yoy") is not None]
    need = min(g["rev_pos_quarters"], len(yy_known))
    flags["growth"] = (len(yy_known) >= 1 and
                       sum(1 for v in yy_known if v > 0) >= need)
    fcf = [q.get("fcf_B") for q in qs[-4:]]
    fcf_known = [v for v in fcf if v is not None]
    flags["cash"] = len(fcf_known) >= 2 and sum(fcf_known) > 0
    if (len(qs) >= 5 and qs[-1].get("net_margin") is not None
            and qs[-5].get("net_margin") is not None):
        flags["margins"] = qs[-1]["net_margin"] >= qs[-5]["net_margin"] - g["margin_tolerance_pts"]
    else:
        flags["margins"] = False
    # I4 RETURNS — the CSV's roe is QUARTERLY (NI/equity per quarter). The floor
    # is an ANNUAL number, so annualize to TTM first: sum of 4 known quarterly
    # readings, or mean*4 when 2-3 are known. (Comparing quarterly vs annual
    # demanded ~40% annualized ROE — second smoke-test finding.)
    roe_q = [q.get("roe") for q in qs[-4:] if q.get("roe") is not None]
    if len(roe_q) >= 4:
        roe_ttm = sum(roe_q[-4:])
    elif len(roe_q) >= 2:
        roe_ttm = sum(roe_q) / len(roe_q) * 4
    else:
        roe_ttm = None
    flags["returns"] = roe_ttm is not None and roe_ttm >= g["roe_floor"]
    flags["trend_age"] = weeks_in >= g["stage2_min_weeks"]
    flags["size"] = (mcap or 0) >= g["min_mcap"]
    return flags


def stock_engine_v2(stock_data, universe, quarterly=None, daily_ret=None,
                    dollar_vol=None, atr14=None):
    """
    PURE FUNCTION. The two-book engine (PHOENIX_REVIEW.md Part 3).

    stock_data: {ticker: [(date, close, volume), ...]} weekly bars, merged
    universe:   {ticker: {sector, industry, market_cap, name}}
    quarterly:  {ticker: [quarter_dict, ...]} from load_quarterly_fundamentals
    dollar_vol: {ticker: avg daily $ volume} (from the daily OHLC pull);
                missing tickers estimated from weekly volume/5 * close
    atr14:      {ticker: true 14-day ATR%} from daily OHLC (B2 fix)

    Returns {"trade_ranked": [...], "invest_ranked": [...], "meta": {...}}.
    No I/O, no network — testable with synthetic data.
    """
    quarterly = quarterly or {}
    daily_ret = daily_ret or {}
    dollar_vol = dollar_vol or {}
    atr14 = atr14 or {}
    tg = STOCK_V2["trade_gates"]

    ind_scores, passing_v2, breadth = compute_industry_breadth(stock_data, universe)

    trade_pool, invest_pool = [], []
    ext_capped = 0
    ledger = {}   # EVERY evaluated ticker, not just candidates (universe ledger)

    for tk, bars in stock_data.items():
        if tk not in universe or len(bars) < 40:
            continue
        closes = [x[1] for x in bars]
        vols = [x[2] for x in bars]
        last = closes[-1]
        mc = universe[tk]["market_cap"]
        ind = universe[tk]["industry"]

        ma40 = _sma(closes, 40)
        ma10 = _sma(closes, 10)
        ma30 = _sma(closes, 30)
        if not (ma40 and ma10 and ma30 and last):
            continue
        ma30_prev = _sma(closes[:-4], 30)
        ma10_prev = _sma(closes[:-4], 10)
        stage2 = last > ma30 and ma30_prev is not None and ma30 > ma30_prev
        ma10_rising = ma10_prev is not None and ma10 > ma10_prev
        weeks_in = _weeks_in_stage2(closes)

        win = (closes[-STOCK["high_lookback_weeks"]:]
               if len(closes) >= STOCK["high_lookback_weeks"] else closes)
        hi = max(win)
        pos_vs_high = (last / hi - 1) * 100
        ext = (last / ma10 - 1) * 100

        # dollar volume: daily pull if we have it, else weekly estimate
        dv = dollar_vol.get(tk)
        if dv is None and vols:
            wk_v = [v for v in vols[-4:] if v]
            dv = (sum(wk_v) / len(wk_v) / 5.0) * last if wk_v else 0

        # shared features
        surge_cw = _surge_complete_week(vols)
        ret4 = (last / closes[-5] - 1) * 100 if len(closes) >= 5 else 0
        ret12 = (last / closes[-13] - 1) * 100 if len(closes) >= 13 else 0
        ret52 = (last / closes[-53] - 1) * 100 if len(closes) >= 53 else 0
        levels = compute_breakout_levels(closes, vols, hi, ma10)
        base = {
            "ticker": tk, "name": universe[tk].get("name", ""),
            "industry": ind, "mcap_B": round(mc / 1e9, 2),
            "daily_pct": daily_ret.get(tk),
            "atr14_pct": atr14.get(tk),
            "levels": levels, "weeks_in_stage2": weeks_in,
        }

        # ---------------- TRADE BOOK ----------------
        gates = {
            "trend_long": last > ma40,
            "trend_med": last > ma10 and ma10_rising,
            "industry": True if _is_etf(universe[tk]) else (ind in passing_v2),
            "near_high": pos_vs_high >= tg["near_high_floor"],
            "stage2": stage2,
            "tradability": mc >= tg["min_mcap"] and (dv or 0) >= tg["min_dollar_vol"],
        }
        n_pass = sum(1 for v in gates.values() if v)
        over_ext = ext > tg["ext_hard_cap"]
        # ---- universe ledger row: the gates verdict for THIS name today ----
        # Compact by design (~2,900 rows ship in one file). "miss" carries the
        # by-how-much for the distance-bearing gates so a dropped name's page
        # can say "near_high -28.6% vs -8% band" instead of just "failed".
        _miss = []
        if not gates["trend_long"]:
            _miss.append({"g": "trend200", "by": round((last/ma40-1)*100, 1)})
        if not gates["trend_med"]:
            _miss.append({"g": "trend50",
                          "by": round((last/ma10-1)*100, 1) if last <= ma10 else 0,
                          "note": None if last <= ma10 else "10w not rising"})
        if not gates["industry"]:
            _miss.append({"g": "industry", "by": None})
        if not gates["near_high"]:
            _miss.append({"g": "near_high", "by": round(pos_vs_high, 1)})
        if not gates["stage2"]:
            _miss.append({"g": "stage2", "by": None})
        if not gates["tradability"]:
            _miss.append({"g": "tradability", "by": None})
        ledger[tk] = {
            "st": ("passer" if n_pass == 6 else
                   "near_miss" if n_pass == 5 and not over_ext else "dropped"),
            "gp": n_pass, "miss": _miss,
            "last": round(last, 2), "pvh": round(pos_vs_high, 1),
            "ext": round(ext, 1), "sec": universe[tk].get("sector", ""),
            "ind": ind, "mc": round(mc / 1e9, 2),
            "brk": bool(n_pass == 6 and pos_vs_high > -1.0),
        }
        if n_pass == 6 and over_ext:
            ext_capped += 1   # would have qualified; blocked from chasing
        if n_pass >= 5 and not over_ext:
            at_high = pos_vs_high > -1.0
            rising_px = last > closes[-4] if len(closes) >= 4 else False
            breakout = (n_pass == 6 and at_high
                        and surge_cw >= STOCK["breakout_vol_surge_pct"]
                        and rising_px and ma10_rising and surge_cw <= 1000)
            e = dict(base)
            e.update({
                "passer": n_pass == 6, "gates_passed": n_pass,
                "missing_gate": (None if n_pass == 6 else
                                 [k for k, v in gates.items() if not v][0]),
                "breakout": breakout, "surge": round(surge_cw),
                "pos_vs_high": round(pos_vs_high, 1),
                "dollar_vol_M": round((dv or 0) / 1e6, 1),
                "_ret4": ret4, "_ret12": ret12, "_ext": ext,
                "_bq": _base_quality_raw(closes),
                "_trig": (max(0.0, (levels["resistance"] / last - 1) * 100)
                          if levels and levels.get("resistance") and last else 0.0),
            })
            # Shown and logged. NOT a gate - see profitability_flag().
            pf = profitability_flag(quarterly.get(tk) if quarterly else None)
            e["profitability"] = pf["state"]
            e["profitability_why"] = pf.get("why")
            for _k in ("net_margin", "gross_margin", "op_margin", "roe_ttm",
                       "ocf_ttm_B", "fcf_ttm_B", "capex_ttm_B",
                       "capex_pct_of_ocf", "debt_equity", "current_ratio"):
                e[_k] = pf.get(_k)
            # Trailing P/E. Negative earnings give None, not a negative P/E —
            # a "P/E under 20" filter must never quietly admit lossmakers.
            _ni = pf.get("net_income_ttm_B")
            e["pe_ttm"] = (round((mc / 1e9) / _ni, 1)
                           if (_ni and _ni > 0 and mc) else None)
            trade_pool.append(e)

        # ---------------- INVESTMENT BOOK ----------------
        qs = quarterly.get(tk)
        iflags = _investment_gate_check(qs, mc, weeks_in)
        if all(iflags.values()):
            latest = qs[-1]
            e = dict(base)
            e.update({
                "rev_yoy": latest.get("rev_yoy"),
                "yoy_readings": sum(1 for x in qs[-4:]
                                    if x.get("rev_yoy") is not None),
                "net_margin": latest.get("net_margin"),
                "roe": latest.get("roe"),
                "fcf_margin": latest.get("fcf_margin"),
                "_margin_trend": ((latest.get("net_margin") or 0)
                                  - (qs[-5].get("net_margin") or 0)),
                "_ret12": ret12, "_ret52": ret52,
                "_mdd": abs(_max_drawdown_pct(
                    closes[-min(max(weeks_in, 13), 104):])),
            })
            invest_pool.append(e)

    # ---------- TRADE SCORING (cross-sectional within the pool) ----------
    tw = STOCK_V2["trade_weights"]
    if trade_pool:
        A = {k: sorted(c[k] for c in trade_pool)
             for k in ["_ret4", "_ret12", "_ext", "surge", "_bq", "_trig"]}
        for c in trade_pool:
            rs_mkt = _pct_rank(A["_ret4"], c["_ret4"])
            rs12 = _pct_rank(A["_ret12"], c["_ret12"])
            tightness = 100 - _pct_rank(A["_ext"], c["_ext"])
            vol_p = _pct_rank(A["surge"], c["surge"])
            bq = _pct_rank(A["_bq"], c["_bq"])
            trig = 100 - _pct_rank(A["_trig"], c["_trig"])
            ext_pen = max(0, c["_ext"] - 15) * 0.8
            score = (rs_mkt * tw["rs_mkt"] + vol_p * tw["vol_surge"]
                     + tightness * tw["tightness"] + rs12 * tw["rs12"]
                     + bq * tw["base_quality"] + trig * tw["trigger_prox"]
                     + (3 if c["breakout"] else 0) - ext_pen)
            c["trade_score"] = round(max(0, min(100, score)))
            c["ext_pct"] = round(c["_ext"], 1)
            # PUBLISH THE PARTS. Every component above was computed and then
            # thrown away, so the app could only show a bare number. The ticker
            # page now explains a score instead of asserting it.
            c["trade_parts"] = [
                {"k": "Relative strength vs market", "w": tw["rs_mkt"],
                 "s": round(rs_mkt), "why": f"4-week return ranks {round(rs_mkt)}/100 in the pool"},
                {"k": "Volume surge", "w": tw["vol_surge"], "s": round(vol_p),
                 "why": f"surge {c.get('surge', 0)}% vs the 60-day average"},
                {"k": "Base tightness", "w": tw["tightness"], "s": round(tightness),
                 "why": f"{c['ext_pct']}% extended from the base"},
                {"k": "12-month RS", "w": tw["rs12"], "s": round(rs12),
                 "why": f"12-week return ranks {round(rs12)}/100"},
                {"k": "Base quality", "w": tw["base_quality"], "s": round(bq),
                 "why": "shape and depth of the base"},
                {"k": "Trigger proximity", "w": tw["trigger_prox"], "s": round(trig),
                 "why": "distance to the entry trigger"},
            ]
            if c.get("breakout"):
                c["trade_parts"].append({"k": "Breakout bonus", "w": 0.0, "s": 100,
                                         "why": "+3 flat, breaking out today"})
            if ext_pen > 0:
                c["trade_parts"].append({"k": "Extension penalty", "w": 0.0, "s": 0,
                                         "why": f"\u2212{ext_pen:.1f} for being {c['ext_pct']}% extended"})
            for k in list(c.keys()):
                if k.startswith("_"):
                    del c[k]
    try:
        annotate_persistence(trade_pool)
    except Exception as e:
        print(f"[persist] FAILED (non-fatal): {e}")
    trade_ranked = sorted(trade_pool,
                          key=lambda c: (-int(c["passer"]), -c["trade_score"]))
    for i, c in enumerate(trade_ranked):
        c["rank"] = i + 1

    # ---------- INVEST SCORING ----------
    iw = STOCK_V2["invest_weights"]
    fw = STOCK_V2["fund_composite"]
    if invest_pool:
        F = {k: sorted(c[k] for c in invest_pool if c.get(k) is not None)
             for k in ["rev_yoy", "roe", "fcf_margin"]}
        F["_margin_trend"] = sorted(c["_margin_trend"] for c in invest_pool)
        A = {k: sorted(c[k] for c in invest_pool)
             for k in ["_ret12", "_ret52", "weeks_in_stage2", "_mdd"]}
        for c in invest_pool:
            fparts = [
                (_pct_rank(F["rev_yoy"], c["rev_yoy"]), fw["rev_yoy"]),
                (_pct_rank(F["_margin_trend"], c["_margin_trend"]), fw["margin_trend"]),
                (_pct_rank(F["roe"], c["roe"]), fw["roe"]),
                (_pct_rank(F["fcf_margin"], c["fcf_margin"] or 0), fw["fcf_margin"]),
            ]
            fund = sum(p * w for p, w in fparts) / sum(w for _p, w in fparts)
            long_rs = _pct_rank(A["_ret52"], c["_ret52"])
            rs12 = _pct_rank(A["_ret12"], c["_ret12"])
            dur = _pct_rank(A["weeks_in_stage2"], c["weeks_in_stage2"])
            ddr = 100 - _pct_rank(A["_mdd"], c["_mdd"])
            score = (fund * iw["fundamentals"] + long_rs * iw["long_rs"]
                     + dur * iw["durability"] + ddr * iw["dd_resilience"]
                     + rs12 * iw["rs12"])
            c["invest_score"] = round(max(0, min(100, score)))
            c["fund_score"] = round(fund)
            c["invest_parts"] = [
                {"k": "Fundamentals composite", "w": iw["fundamentals"], "s": round(fund),
                 "why": f"rev {c.get('rev_yoy', 0):+.1f}% YoY, ROE {c.get('roe', 0):.1f}%"},
                {"k": "Long relative strength", "w": iw["long_rs"], "s": round(long_rs),
                 "why": "52-week return vs the pool"},
                {"k": "Durability", "w": iw["durability"], "s": round(dur),
                 "why": f"{c.get('weeks_in_stage2', 0)} weeks in stage 2"},
                {"k": "Drawdown resilience", "w": iw["dd_resilience"], "s": round(ddr),
                 "why": "shallower falls than the pool"},
                {"k": "12-month RS", "w": iw["rs12"], "s": round(rs12),
                 "why": "12-week return vs the pool"},
            ]
            c["max_dd_pct"] = round(-c["_mdd"], 1)
            for k in list(c.keys()):
                if k.startswith("_"):
                    del c[k]
    invest_ranked = sorted(invest_pool, key=lambda c: -c["invest_score"])
    for i, c in enumerate(invest_ranked):
        c["rank"] = i + 1

    return {
        "ledger": ledger,
        "trade_ranked": trade_ranked,
        "invest_ranked": invest_ranked,
        "meta": {
            "asof": _now(),
            "trade_candidates": sum(1 for c in trade_ranked if c["passer"]),
            "trade_near_misses": sum(1 for c in trade_ranked if not c["passer"]),
            "trade_breakouts": sum(1 for c in trade_ranked if c.get("breakout")),
            "ext_hard_capped": ext_capped,
            "invest_candidates": len(invest_ranked),
            "industries_passing_v2": sorted(passing_v2),
            "validated": STOCK_V2["validated"],
        },
    }


# ============================================================
# TRADE METRICS — the measured book. Writes outputs/trade_metrics.json.
#
# WHY THIS EXISTS: run_trades() validates the book but measures nothing, so
# every performance number lived in a chat transcript and died there. This
# step makes the measurement a build artifact that the dashboard reads and
# git tracks, so it is reproducible and cannot drift.
#
# THREE EXPECTANCIES, deliberately:
#   E_price    (exit-entry)/(entry-initial_stop)   -> does the SETUP work
#   E_account  dollar P&L / (risk_pct * equity)    -> did the ACCOUNT grow
#   sizing_tax E_account - E_price                 -> the cost of the gap
# They diverge when position size does not track stop width. Measured
# 2026-08-21: E_price +0.115R, E_account -0.076R, sizing_tax -0.216R/trade.
#
# MAE/MFE degrade honestly. They need intraday high/low; stock_daily.csv is
# close-only until build_stock_daily.ipynb is widened. Until then the fields
# are null and "mae_source" says "unavailable" — never a silent zero.
# ============================================================
# 1R = risk_conservative x equity. Read from RISK, never re-declared here:
# a second copy of the same constant is a second thing to forget to update.
TM_RISK_PCT = RISK["risk_conservative"]
TM_COMMISSION_R = 0.054     # round-trip commission in R (PAPER_TARGET.md)


def _tm_ohlc(path="stock_daily.csv", only=None):
    """
    {ticker: {date: (high, low, close)}} when the daily CSV carries high/low.

    Returns ({}, reason) when it does not, so the caller can null the MAE/MFE
    fields and say why instead of reporting zeros.
    """
    import csv, os, gzip, glob as _glob
    stem = os.path.basename(path).rsplit(".", 1)[0]
    cands = [path] + sorted(_glob.glob(f"{stem}*"))
    for p in cands:
        if not os.path.exists(p):
            continue
        try:
            op = gzip.open if open(p, "rb").read(2) == b"\x1f\x8b" else open
            with op(p, "rt") as f:
                rd = csv.DictReader(f)
                cols = {c.strip().lower() for c in (rd.fieldnames or [])}
                if not {"high", "low"} <= cols:
                    return {}, f"{os.path.basename(p)} has no high/low columns"
                # `only` matters: the daily file carries the whole universe,
                # and the trade book needs about twenty names. Loading every
                # ticker built a dict of hundreds of thousands of tuples for
                # nothing, on a runner shared with the rest of the pipeline.
                out = {}
                for r in rd:
                    try:
                        tk = r["ticker"].strip().upper()
                        if only is not None and tk not in only:
                            continue
                        out.setdefault(tk, {})[r["date"].strip()] = (
                            float(r["high"]), float(r["low"]), float(r["close"]))
                    except (KeyError, ValueError, TypeError):
                        continue
                return out, f"{os.path.basename(p)} ({len(out)} tickers)"
        except Exception as e:
            return {}, f"{os.path.basename(p)} unreadable: {e}"
    return {}, "stock_daily.csv not found"


def _tm_excursions(t, ohlc):
    """MAE, MFE and deepest recovered pullback for one closed trade, in R."""
    tk = (t.get("ticker") or "").upper()
    series = ohlc.get(tk)
    if not series or not t.get("entry_date") or not t.get("exit_date"):
        return None
    risk = t["entry"] - t["initial_stop"]
    if risk <= 0:
        return None
    win = sorted(d for d in series if t["entry_date"] <= d <= t["exit_date"])
    if not win:
        return None
    hi = max(series[d][0] for d in win)
    lo = min(series[d][1] for d in win)
    run, cur, recovered = t["entry"], 0.0, []
    for d in win:
        h, l, _ = series[d]
        if h > run:
            if cur > 0:
                recovered.append(cur)
            run, cur = h, 0.0
        cur = max(cur, (run - l) / risk)
    return {
        "mae_r": round((lo - t["entry"]) / risk, 3),
        "mfe_r": round((hi - t["entry"]) / risk, 3),
        "max_recovered_pullback_r": round(max(recovered), 3) if recovered else None,
        "sessions_held": len(win),
    }


def compute_trade_metrics():
    """Measure the committed book. Pure function — returns the payload."""
    import statistics as _st
    from datetime import datetime, timezone

    rows = _load_trades()
    _need = {(t.get("ticker") or "").upper() for t in rows if t.get("status") == "closed"}
    ohlc, ohlc_src = _tm_ohlc(only=_need or None)
    per_trade, problems = [], []

    for t in rows:
        if t.get("status") != "closed":
            continue
        e, s, x = t.get("entry"), t.get("initial_stop"), t.get("exit_price")
        if e is None or s is None or x is None:
            problems.append(f"{t.get('id')}: missing entry/stop/exit")
            continue
        risk = e - s
        if risk <= 0:
            problems.append(f"{t.get('id')}: entry <= initial_stop (short or bad data)")
            continue
        equity = t.get("account_size")
        if not equity:
            problems.append(f"{t.get('id')}: no account_size — excluded from E_account")
        unit = TM_RISK_PCT * equity if equity else None
        qty = t.get("qty") or 0
        rec = {
            "id": t.get("id"), "account": t.get("account"), "ticker": t.get("ticker"),
            "entry_date": t.get("entry_date"), "exit_date": t.get("exit_date"),
            "r_price": round((x - e) / risk, 4),
            "r_account": round(((x - e) * qty) / unit, 4) if unit else None,
            "pnl_usd": round((x - e) * qty, 2),
            "risk_per_share": round(risk, 4),
            "dollar_risk": round(risk * qty, 2),
            "sizing_multiple": round((risk * qty) / unit, 3) if unit else None,
            "stop_pct_of_entry": round(risk / e * 100, 2),
        }
        exc = _tm_excursions(t, ohlc) if ohlc else None
        rec.update(exc or {"mae_r": None, "mfe_r": None,
                           "max_recovered_pullback_r": None, "sessions_held": None})
        per_trade.append(rec)

    def agg(sel, label):
        rs = [r for r in per_trade if sel(r)]
        if not rs:
            return None
        rp = [r["r_price"] for r in rs]
        ra = [r["r_account"] for r in rs if r["r_account"] is not None]
        W = [v for v in rp if v > 0]
        L = [v for v in rp if v <= 0]
        gw, gl = sum(W), -sum(L)
        Ep = sum(rp) / len(rp)
        Ea = (sum(ra) / len(ra)) if ra else None
        sz = [r["sizing_multiple"] for r in rs if r["sizing_multiple"] is not None]
        wins = sorted(W, reverse=True)
        maeW = [r["mae_r"] for r in rs if r["mae_r"] is not None and r["r_price"] > 0]
        return {
            "label": label,
            "n_closed": len(rs),
            "n_wins": len(W), "n_losses": len(L),
            "win_rate": round(len(W) / len(rs), 4),
            "e_price": round(Ep, 4),
            "e_price_after_commission": round(Ep - TM_COMMISSION_R, 4),
            "e_account": round(Ea, 4) if Ea is not None else None,
            "sizing_tax": round(Ea - Ep, 4) if Ea is not None else None,
            "payoff": round((gw / len(W)) / (gl / len(L)), 3) if W and L else None,
            "profit_factor": round(gw / gl, 3) if gl else None,
            "net_r": round(sum(rp), 3),
            "net_usd": round(sum(r["pnl_usd"] for r in rs), 2),
            "breakeven_win_rate_real": round((1 + TM_COMMISSION_R) /
                                             (1 + (gw / len(W)) / (gl / len(L))), 4) if W and L else None,
            "winners_below_1r": round(sum(1 for v in W if v < 1.0) / len(W), 4) if W else None,
            "top3_share_of_gross_profit": round(sum(wins[:3]) / gw, 4) if gw else None,
            "sizing_multiple_median": round(_st.median(sz), 3) if sz else None,
            "sizing_multiple_min": round(min(sz), 3) if sz else None,
            "sizing_multiple_max": round(max(sz), 3) if sz else None,
            "sizing_out_of_band": sum(1 for v in sz if v < 0.9 or v > 1.1),
            "mae_winners_median": round(_st.median(maeW), 3) if maeW else None,
            "sample_size_warning": len(rs) < 50,
        }

    accounts = sorted({r["account"] for r in per_trade if r.get("account")})
    return {
        "schema": "phoenix-trade-metrics/1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "risk_pct": TM_RISK_PCT,
        "commission_r": TM_COMMISSION_R,
        "mae_source": ohlc_src if ohlc else f"unavailable — {ohlc_src}",
        "mae_available": bool(ohlc),
        "problems": problems,
        "overall": agg(lambda r: True, "all books"),
        "by_account": {a: agg(lambda r, a=a: r["account"] == a, a) for a in accounts},
        "trades": per_trade,
    }


def run_trade_metrics():
    """Pipeline step: measure the book and write outputs/trade_metrics.json."""
    p = compute_trade_metrics()
    o = p.get("overall")
    if not o:
        print("[trade_metrics] no closed trades to measure")
    else:
        print(f"[trade_metrics] {o['n_closed']} closed · WR {o['win_rate']*100:.1f}% · "
              f"E_price {o['e_price']:+.4f}R · E_account "
              f"{('%+.4f' % o['e_account']) if o['e_account'] is not None else 'n/a'}R · "
              f"sizing_tax {('%+.4f' % o['sizing_tax']) if o['sizing_tax'] is not None else 'n/a'}R")
        print(f"[trade_metrics] MAE/MFE: {p['mae_source']}")
        if o["sample_size_warning"]:
            print(f"[trade_metrics] SAMPLE SIZE {o['n_closed']} < 50 — not decision-grade")
    for w in p["problems"]:
        print(f"[trade_metrics] WARN {w}")
    write_json("trade_metrics", p)
    return p


# ============================================================
# RESEARCH LIBRARY — indexes research/*.html into outputs/research_index.json
#
# TWO RULES, decided 2026-08-24:
#
# 1. SECTOR/INDUSTRY IS REPLACED, ALWAYS. The report may carry whatever
#    taxonomy its sources used; Phoenix's universe.csv (20 sectors, 125
#    industries) is the one the `industry` gate runs on. A card showing a
#    different classification than the gate stack is reading the wrong peer
#    group. Classification has no publication date, so refreshing it is
#    correcting it, not rewriting history.
#
# 2. GEX IS FROZEN ON FIRST INDEX, NEVER AFTER. The report is a dated
#    document: its gamma panel describes one session. Re-snapshotting on
#    every run would put today's flip under an argument written weeks ago —
#    the numbers would move and the reasoning would not. So the first run
#    that sees a report copies Phoenix's per-ticker GEX into the index and
#    stamps frozen_at; every later run leaves it alone. Same mechanic as
#    _gex_freeze_levels. Set RESEARCH_REFREEZE=1 to force a re-snapshot.
#
# Reports should carry <script type="application/json" id="px-report-meta">.
# Where they do not, the fields below are recovered from the fixed structure
# the method mandates (filename, <title>, .stamp) and meta_source says so.
# Nothing is guessed: unknown fields are null.
# ============================================================
RESEARCH_DIR = "research"


def _rl_unescape(s):
    """Strip tags to plain text. Tags become a SPACE, not nothing: <br> inside
    a headline is a line break, and deleting it joins two sentences without
    one ("works.The chart"). Collapse runs afterwards."""
    import html as _h, re as _re
    t = _h.unescape(_re.sub(r"<[^>]+>", " ", s or ""))
    t = _re.sub(r"\s+", " ", t).strip()
    return _re.sub(r"\s+([.,;:!?])", r"\1", t)   # no space before punctuation


def _rl_parse_report(path):
    """Pull what the report can be trusted to state about itself."""
    import re, json, os
    raw = open(path, "r", encoding="utf-8", errors="replace").read()
    base = os.path.basename(path)

    # 1 — the embedded block, if the report carries one
    m = re.search(r'<script[^>]+id="px-report-meta"[^>]*>(.*?)</script>', raw, re.S)
    if m:
        try:
            meta = json.loads(m.group(1))
            meta["meta_source"] = "px-report-meta"
            meta.setdefault("file", base)
            return meta
        except Exception as e:
            print(f"[research] {base}: px-report-meta present but unparseable ({e})")

    # 2 — recovered from the structure the method fixes
    meta = {"file": base, "meta_source": "recovered"}
    fm = re.match(r"([A-Z\.]+)_Phoenix_Research_(\d{4}-\d{2}-\d{2})\.html$", base)
    if fm:
        meta["ticker"], meta["date"] = fm.group(1), fm.group(2)
    t = re.search(r"<title>(.*?)</title>", raw, re.S)
    meta["title"] = _rl_unescape(t.group(1)) if t else base

    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", raw, re.S)
    meta["headline"] = _rl_unescape(h1.group(1)) if h1 else None

    mast = re.search(r'<div class="mast"><div class="t">(.*?)</div>', raw, re.S)
    meta["masthead"] = _rl_unescape(mast.group(1)) if mast else None
    d = re.search(r"\b(L1|L2|L3|R)\b[ &]", meta.get("masthead") or "")
    meta["depth"] = d.group(1) if d else None

    st = re.search(r'<div class="stamp"[^>]*>\s*<div class="x">(.*?)</div>\s*'
                   r'<div class="o"[^>]*>(.*?)</div>', raw, re.S)
    if st:
        meta["gate_note"] = _rl_unescape(st.group(1))
        meta["verdict"] = _rl_unescape(st.group(2))
        counts = {}
        for n, lab in re.findall(r"(\d+)\s+(PASS|FAIL|UNVERIFIED)", meta["gate_note"].upper()):
            counts[lab.lower()] = int(n)
        meta["gates"] = counts or None
    else:
        meta["gate_note"] = meta["verdict"] = meta["gates"] = None

    meta["sections"] = sorted(set(re.findall(r'<section[^>]+id="([a-z0-9\-]+)"', raw)))
    meta["bytes"] = len(raw.encode("utf-8"))
    return meta


# What KIND of report this is, as opposed to how deep it goes. The method's
# depth tags (L1/L2/L3/R) only describe equity work; macro, asset and rates
# pieces have no ticker and no depth tag, so they must declare themselves in
# px-report-meta. Depth is the fallback, never the definition.
RESEARCH_KINDS = {
    "single-name": "Single name",
    "sector":      "Sector",
    "theme":       "Theme",
    "rotation":    "Rotation",
    "macro":       "Macro",
    "asset":       "Asset",
}
_DEPTH_TO_KIND = {"L3": "single-name", "L2": "sector", "L1": "theme", "R": "rotation"}


def _rl_kind(meta):
    """Explicit kind wins. Depth is a fallback. Never guess from the prose."""
    k = (meta.get("kind") or "").strip().lower()
    if k in RESEARCH_KINDS:
        return k, "declared"
    d = (meta.get("depth") or "").upper()
    if d in _DEPTH_TO_KIND:
        return _DEPTH_TO_KIND[d], "from depth"
    return None, "uncategorised"


def _rl_universe():
    """{TICKER: (sector, industry)} from universe.csv — Phoenix's taxonomy."""
    import csv, os
    for p in ("universe.csv", os.path.join("data", "universe.csv")):
        if os.path.exists(p):
            out = {}
            with open(p, newline="", encoding="utf-8-sig", errors="replace") as f:
                for r in csv.DictReader(f):
                    tk = (r.get("ticker") or "").strip().upper()
                    if tk:
                        out[tk] = ((r.get("sector") or "").strip(),
                                   (r.get("industry") or "").strip())
            return out, f"{p} ({len(out)} tickers)"
    return {}, "universe.csv not found"


def _rl_gex_snapshot(ticker):
    """Phoenix's own per-ticker GEX, or None if Phoenix does not cover it."""
    import json, os
    p = os.path.join(OUTPUTS_DIR, "gex_stocks", f"{ticker}.json")
    if not os.path.exists(p):
        return None
    try:
        g = json.load(open(p))
    except Exception:
        return None
    pick = ("spot", "flip", "net_gex", "regime", "oi_res", "oi_sup",
            "call_wall", "put_wall", "deep_magnet", "asof", "source",
            "stock_validity")
    snap = {k: g.get(k) for k in pick if g.get(k) is not None}
    return snap or None


def company_of(r):
    """Company name out of the masthead line: 'NYSE : UBER - Uber Technologies, Inc. - L3'."""
    parts = [p.strip() for p in (r.get("masthead") or "").split("\u00b7")]
    return parts[1] if len(parts) > 1 else ""


def _research_tickers():
    """Tickers that have a report. Read from the index, else from filenames."""
    import os, json, glob, re
    try:
        idx = json.load(open(os.path.join(OUTPUTS_DIR, "research_index.json")))
        out = [r["ticker"] for r in idx.get("reports", []) if r.get("ticker")]
        if out:
            return out
    except Exception:
        pass
    out = []
    for p in glob.glob(os.path.join(RESEARCH_DIR, "*.html")):
        m = re.match(r"([A-Z\.]+)_", os.path.basename(p))
        if m:
            out.append(m.group(1))
    return out


def _rl_gex_drift(frozen, live):
    """
    Has the gamma structure moved since the report argued from it?

    The report is NOT repriced. Its prose is welded to its numbers - SOFI's
    ladder reads "18.63 THE FLIP - only 1.5% below spot", and swapping 18.63
    for today's value leaves the 1.5% behind and makes the sentence false.
    That is worse than stale, because stale is at least dated.

    So instead of overwriting, measure the gap and say what it means:
      held     - structure intact, the report still describes the tape
      moved    - a wall changed strike or spot crossed the flip
      inverted - the regime changed sign; the report's mechanics are backwards
    """
    if not frozen or not live:
        return None
    out = {"checked_at": None, "state": "held", "notes": []}
    fz_reg = (frozen.get("regime") or "").lower()
    lv_reg = (live.get("regime") or "").lower()
    if fz_reg and lv_reg and fz_reg != lv_reg:
        out["state"] = "inverted"
        out["notes"].append(f"regime {fz_reg} -> {lv_reg}")
    for k, lab in (("flip", "flip"), ("oi_res", "OI resistance"), ("oi_sup", "OI support")):
        a, b = frozen.get(k), live.get(k)
        if a is None or b is None:
            continue
        try:
            if abs(float(b) - float(a)) > max(0.005 * float(a), 0.01):
                if out["state"] == "held":
                    out["state"] = "moved"
                out["notes"].append(f"{lab} {a} -> {b}")
        except (TypeError, ValueError):
            continue
    # spot crossing the flip is the one that changes the mechanics
    try:
        fz_side = float(frozen["spot"]) >= float(frozen["flip"])
        lv_side = float(live["spot"]) >= float(live["flip"])
        if fz_side != lv_side:
            out["state"] = "inverted"
            out["notes"].append("spot crossed the flip")
    except (KeyError, TypeError, ValueError):
        pass
    return out


def compute_research_index():
    import os, glob, json
    from datetime import datetime, timezone

    prev = {}
    if os.environ.get("RESEARCH_REFREEZE") != "1":
        try:
            for r in json.load(open(os.path.join(OUTPUTS_DIR, "research_index.json")))["reports"]:
                prev[r["file"]] = r
        except Exception:
            pass

    uni, uni_src = _rl_universe()
    files = sorted(glob.glob(os.path.join(RESEARCH_DIR, "*.html")))
    reports, notes = [], []
    frozen_new = frozen_kept = 0

    for path in files:
        r = _rl_parse_report(path)
        # The filename is the record of when a report was written. Reports whose meta block has no
        # date, and every file named with spaces ("AAPL Phoenix Research 2026-08-23.html") rather than
        # underscores, came through undated and the Research page filed them all under "Undated".
        _b = os.path.basename(path)
        _fd = __import__("re").search(r"(\d{4}-\d{2}-\d{2})", _b)
        if _fd and not r.get("date"):
            r["date"] = _fd.group(1)
        if not r.get("ticker"):
            _ft = __import__("re").match(r"([A-Z][A-Z0-9\.\-]{0,9})[ _]", _b)
            if _ft:
                r["ticker"] = _ft.group(1)
        tk = (r.get("ticker") or "").upper()
        r["ticker"] = tk or None
        r["url"] = f"{RESEARCH_DIR}/{r['file']}"

        # --- rule 1: sector/industry always Phoenix's ---
        sec, ind = uni.get(tk, ("", ""))
        r["sector"] = sec or None
        r["industry"] = ind or None
        r["taxonomy_source"] = "universe.csv" if sec else "not in universe"
        if tk and not sec:
            notes.append(f"{tk}: not in universe.csv — sector/industry null")

        # --- rule 2: GEX frozen on first index ---
        old = prev.get(r["file"], {})
        if old.get("phoenix_gex"):
            r["phoenix_gex"] = old["phoenix_gex"]
            r["gex_frozen_at"] = old.get("gex_frozen_at")
            frozen_kept += 1
        else:
            snap = _rl_gex_snapshot(tk) if tk else None
            r["phoenix_gex"] = snap
            r["gex_frozen_at"] = (datetime.now(timezone.utc).isoformat(timespec="seconds")
                                  if snap else None)
            if snap:
                frozen_new += 1
            elif tk:
                notes.append(f"{tk}: no outputs/gex_stocks/{tk}.json — GEX shows NOT COVERED")
        r["gex_status"] = ("frozen" if r["phoenix_gex"] else "not covered")

        # frozen stays frozen; the drift line says whether it still holds
        live = _rl_gex_snapshot(tk) if tk else None
        drift = _rl_gex_drift(r.get("phoenix_gex"), live)
        if drift:
            from datetime import datetime as _dt, timezone as _tz
            drift["checked_at"] = _dt.now(_tz.utc).isoformat(timespec="seconds")
            drift["live_flip"] = live.get("flip")
            drift["live_spot"] = live.get("spot")
            drift["live_regime"] = live.get("regime")
        r["gex_drift"] = drift
        if drift and drift["state"] == "inverted":
            notes.append(f"{tk}: gamma INVERTED since publication "
                         f"({'; '.join(drift['notes'])}) — reissue the report")

        kind, how = _rl_kind(r)
        r["kind"] = kind
        r["kind_label"] = RESEARCH_KINDS.get(kind, "Uncategorised")
        r["kind_source"] = how
        if kind is None:
            notes.append(f"{r['file']}: no kind and no depth tag — shows as Uncategorised")

        # one lowercase blob the front end can substring-match without
        # re-deriving the rules that built it
        r["search"] = " ".join(str(x) for x in (
            r.get("ticker"), company_of(r), r.get("headline"), r.get("sector"),
            r.get("industry"), r.get("kind_label"), r.get("depth"), r.get("date")) if x).lower()
        reports.append(r)

    reports.sort(key=lambda x: (x.get("date") or "", x.get("ticker") or ""), reverse=True)
    incomplete = [r["file"] for r in reports if r.get("meta_source") != "px-report-meta"]
    if incomplete:
        notes.append(f"{len(incomplete)} report(s) carry no px-report-meta block — "
                     f"fields recovered from structure, some left null")

    return {
        "schema": "phoenix-research-index/1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "research_dir": RESEARCH_DIR,
        "taxonomy": uni_src,
        "counts": {"reports": len(reports),
                   "gex_frozen_this_run": frozen_new,
                   "gex_kept_frozen": frozen_kept,
                   "gex_not_covered": sum(1 for r in reports if not r["phoenix_gex"]),
                   "missing_meta_block": len(incomplete),
                   "uncategorised": sum(1 for r in reports if not r.get("kind")),
                   "gex_held": sum(1 for r in reports
                                   if (r.get("gex_drift") or {}).get("state") == "held"),
                   "gex_moved": sum(1 for r in reports
                                    if (r.get("gex_drift") or {}).get("state") == "moved"),
                   "gex_inverted": sum(1 for r in reports
                                       if (r.get("gex_drift") or {}).get("state") == "inverted")},
        "kinds": {k: {"label": v,
                      "n": sum(1 for r in reports if r.get("kind") == k)}
                  for k, v in RESEARCH_KINDS.items()},
        "notes": notes,
        "reports": reports,
    }


def run_research_library():
    """Pipeline step: index research/*.html -> outputs/research_index.json."""
    import os
    if not os.path.isdir(RESEARCH_DIR):
        print(f"[research] no {RESEARCH_DIR}/ directory — nothing to index")
        return None
    p = compute_research_index()
    c = p["counts"]
    print(f"[research] {c['reports']} reports · taxonomy {p['taxonomy']}")
    print(f"[research] GEX: {c['gex_frozen_this_run']} newly frozen, "
          f"{c['gex_kept_frozen']} kept, {c['gex_not_covered']} not covered")
    for n in p["notes"]:
        print(f"[research] NOTE {n}")
    write_json("research_index", p)
    return p


# ============================================================
# PROMOTION ENGINE — TRADE -> INVESTMENT_CORE eligibility (Part 3.5)
# Evaluates open trades in outputs/trades.json against P1–P5 daily and
# writes outputs/promotions.json. NEVER auto-promotes — it emits tickets.
# The P3 streak persists in outputs/promo_state.json (one ISO-week = one tick).
# The prospective record starts the day this ships; it cannot be built
# retroactively.
# ============================================================
def _promo_state_load():
    import os, json
    p = os.path.join(OUTPUTS_DIR, "promo_state.json")
    if os.path.exists(p):
        try:
            return json.load(open(p))
        except Exception:
            pass
    return {"streaks": {}}


def _promo_state_save(state):
    import os, json
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    with open(os.path.join(OUTPUTS_DIR, "promo_state.json"), "w") as f:
        json.dump(state, f, separators=(",", ":"))


def evaluate_promotions(v2, stock_data, universe, quarterly):
    """
    Check every OPEN trade in outputs/trades.json against the promotion
    spec. Reads/updates the P3 streak state, writes outputs/promotions.json.
    Missing fields on a trade row mark the criterion False with a note —
    unknown never promotes.
    """
    import os, json
    from datetime import date

    pcfg = STOCK_V2["promotion"]
    trades = _load_trades()
    if not trades:
        print("[promo] no trade book (trades.json) — nothing to evaluate")
        return None

    open_trades = _open_trades(trades)

    invest_map = {c["ticker"]: c for c in v2.get("invest_ranked", [])}
    passing = set(v2.get("meta", {}).get("industries_passing_v2", []))
    state = _promo_state_load()
    streaks = state.setdefault("streaks", {})
    iso_week = date.today().strftime("%G-W%V")

    # advance P3 streaks for every invest-scored ticker (once per ISO week)
    for tk, c in invest_map.items():
        s = streaks.get(tk, {"n": 0, "week": ""})
        if s.get("week") == iso_week:
            continue
        if c.get("invest_score", 0) >= pcfg["invest_score_floor"]:
            s = {"n": s.get("n", 0) + 1, "week": iso_week}
        else:
            s = {"n": 0, "week": iso_week}
        streaks[tk] = s
    # reset streaks for tickers that dropped out of the invest book entirely
    for tk in list(streaks.keys()):
        if tk not in invest_map and streaks[tk].get("week") != iso_week:
            streaks[tk] = {"n": 0, "week": iso_week}
    _promo_state_save(state)

    results = []
    for t in open_trades:
        tk = t["ticker"]
        checks, notes = {}, []

        bars = stock_data.get(tk) or []
        last = bars[-1][1] if bars else None
        entry = t.get("entry")
        stop = t.get("stop")
        try:
            entry = float(entry) if entry is not None else None
            stop = float(stop) if stop is not None else None
        except (TypeError, ValueError):
            entry = stop = None

        # P1 — position >= +1R
        if entry and stop and last and entry > stop:
            r = (last - entry) / (entry - stop)
            checks["P1_plus_1R"] = r >= pcfg["min_r_multiple"]
            notes.append(f"R={r:+.2f}")
        else:
            checks["P1_plus_1R"] = False
            notes.append("P1 unknown: entry/stop/price missing")

        # P2 — new quarter since entry with rev_yoy above pre-entry rate,
        #      or margin expansion. Data that did not exist at entry.
        entry_date = str(t.get("entry_date") or t.get("date") or "")[:10]
        qs = (quarterly or {}).get(tk) or []
        p2 = False
        if entry_date and qs:
            pre = [q for q in qs if (q.get("q") or "") <= entry_date]
            post = [q for q in qs if (q.get("q") or "") > entry_date]
            if post:
                pre_yy = pre[-1].get("rev_yoy") if pre else None
                pre_nm = pre[-1].get("net_margin") if pre else None
                for q in post:
                    yy, nm = q.get("rev_yoy"), q.get("net_margin")
                    accel = (yy is not None and pre_yy is not None and yy > pre_yy)
                    margin_up = (nm is not None and pre_nm is not None and nm > pre_nm)
                    if accel or margin_up:
                        p2 = True
                        notes.append(f"new Q {q.get('q')}: "
                                     f"{'rev accel' if accel else 'margin up'}")
                        break
                if not p2:
                    notes.append("new quarter(s) reported, no acceleration")
            else:
                notes.append("no new quarter since entry yet")
        else:
            notes.append("P2 unknown: entry_date or fundamentals missing")
        checks["P2_fundamental_confirm"] = p2

        # P3 — invest_score >= 70 sustained for 4+ weekly runs
        n = streaks.get(tk, {}).get("n", 0)
        checks["P3_score_streak"] = n >= pcfg["streak_weeks"]
        notes.append(f"invest-score streak {n}/{pcfg['streak_weeks']}wk")

        # P4 — industry gate (T3 v2, incl. breadth) still passing
        ind = (universe.get(tk) or {}).get("industry", "")
        checks["P4_industry"] = ind in passing

        # P5 — stage 2 age > 26 weeks
        closes = [x[1] for x in bars]
        wk_in = _weeks_in_stage2(closes) if closes else 0
        checks["P5_stage2_age"] = wk_in > pcfg["stage2_min_weeks"]
        notes.append(f"stage2 {wk_in}wk")

        results.append({
            "ticker": tk, "trade_id": t.get("id"),
            "entry": entry, "stop": stop, "last": last,
            "checks": checks,
            "eligible": all(checks.values()),
            "invest_score": invest_map.get(tk, {}).get("invest_score"),
            "notes": "; ".join(notes),
        })

    eligible = [r["ticker"] for r in results if r["eligible"]]
    payload = {"asof": _now(), "open_trades": len(open_trades),
               "eligible": eligible, "evaluations": results}
    write_json("promotions", payload)
    print(f"[promo] evaluated {len(results)} open trades; "
          f"{len(eligible)} promotion-eligible" +
          (f": {', '.join(eligible)}" if eligible else ""))
    return payload


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))

def compute_regime_inputs(macro_weekly):
    """
    Compute the R.* regime input variables from weekly macro history.
    macro_weekly: list of dicts sorted oldest->newest, each with keys:
      date, spx, vix, wti, cpi_yoy, us02 (2Y yield), real10 (real 10Y), hy (HY spread bp),
      dxy, gold
    Lookbacks: w4=4wk, w13=13wk(~3m), w52=52wk(~12m), w104=104wk(~2yr).
    Returns a dict of the derived variables used by detect_regime.
    """
    m = macro_weekly
    n = len(m)
    def val(key, i):
        try: return float(m[i].get(key)) if m[i].get(key) is not None else None
        except: return None
    def ago(key, weeks):
        idx = n - 1 - weeks
        return val(key, idx) if idx >= 0 else None
    def cur(key):
        return val(key, n - 1)
    def pct(now, then):
        if now is None or then is None or then == 0: return None
        return (now / then - 1) * 100
    def avg(key, weeks):
        vals = [val(key, i) for i in range(max(0, n - weeks), n)]
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    spx = cur("spx"); vix = cur("vix"); wti = cur("wti"); hy = cur("hy")
    cpi = cur("cpi_yoy")

    # WTI momentum
    wti_12m = pct(wti, ago("wti", 52))
    wti_3m = pct(wti, ago("wti", 13))
    wti_2yr_avg = avg("wti", 104)
    wti_vs_2yr = pct(wti, wti_2yr_avg) if wti_2yr_avg else None

    # CPI
    cpi_yoy = cpi
    cpi_3ago = ago("cpi_yoy", 13)
    cpi_chg_3m = (cpi - cpi_3ago) if (cpi is not None and cpi_3ago is not None) else None

    # SPX momentum + drawdowns
    spx_3m = pct(spx, ago("spx", 13))
    spx_1m = pct(spx, ago("spx", 4))
    # dd = SPX vs 13-week high
    win13 = [val("spx", i) for i in range(max(0, n - 13), n)]; win13 = [v for v in win13 if v is not None]
    hi13 = max(win13) if win13 else None
    dd = pct(spx, hi13) if hi13 else None
    # trail_dd = SPX vs 26-week high
    win26 = [val("spx", i) for i in range(max(0, n - 26), n)]; win26 = [v for v in win26 if v is not None]
    hi26 = max(win26) if win26 else None
    trail_dd = pct(spx, hi26) if hi26 else None
    # spx_off_low = SPX vs 4-week low
    win4 = [val("spx", i) for i in range(max(0, n - 4), n)]; win4 = [v for v in win4 if v is not None]
    lo4 = min(win4) if win4 else None
    spx_off_low = pct(spx, lo4) if lo4 else None
    # fresh_high = TRUE if 4-week high ~= 26-week high (dip-from-highs guard)
    hi4 = max(win4) if win4 else None
    fresh_high = (hi4 is not None and hi26 is not None and hi4 >= hi26 * 0.995)

    # Rates (basis points over 13wk)
    us02_now = cur("us02"); us02_3ago = ago("us02", 13)
    us02_3m = (us02_now - us02_3ago) * 100 if (us02_now is not None and us02_3ago is not None) else None
    real_now = cur("real10"); real_3ago = ago("real10", 13)
    real_3m = (real_now - real_3ago) * 100 if (real_now is not None and real_3ago is not None) else None

    # VIX
    vix_13ago = ago("vix", 13)
    vix_3m_chg = pct(vix, vix_13ago)  # % change

    return {
        "wti_12m": wti_12m, "wti_3m": wti_3m, "wti_vs_2yr": wti_vs_2yr,
        "cpi_yoy": cpi_yoy, "cpi_chg_3m": cpi_chg_3m,
        "spx_3m": spx_3m, "spx_1m": spx_1m,
        "dd": dd, "trail_dd": trail_dd, "spx_off_low": spx_off_low, "fresh_high": fresh_high,
        "us02_3m": us02_3m, "real_3m": real_3m,
        "vix": vix, "vix_3m_chg": vix_3m_chg, "hy": hy,
    }

def detect_regime(R):
    """
    Exact port of detectRegime from layer1_v9.jsx. Scores each regime; highest wins.
    R: the dict from compute_regime_inputs. Returns {regime, confidence, scores, secondary_tag}.
    Missing inputs are treated as failing the gate (conservative).
    """
    def g(k, default=None):
        v = R.get(k)
        return v if v is not None else default

    scores = {}
    tag = None

    # ENERGY_GRIND: wti_12m>25 AND wti_vs_2yr>0 AND cpi_chg_3m>0.3
    if g("wti_12m", -1) > 25 and g("wti_vs_2yr", -1) > 0 and g("cpi_chg_3m", -1) > 0.3:
        scores["ENERGY_GRIND"] = 30 + 40*_clamp((R["wti_12m"]-25)/50) + 30*_clamp(R["cpi_chg_3m"]/2)

    # ENERGY_SPIKE: wti_3m>25 AND vix_3m_chg>15 AND cpi_yoy>3 AND wti_vs_2yr>0
    if g("wti_3m", -1) > 25 and g("vix_3m_chg", -1) > 15 and g("cpi_yoy", -1) > 3 and g("wti_vs_2yr", -1) > 0:
        scores["ENERGY_SPIKE"] = 40 + 30*_clamp((R["wti_3m"]-25)/40) + 30*_clamp(R["vix_3m_chg"]/60)

    # POLICY_TIGHTENING: dd>-12 AND (us02_3m>40 OR (real_3m>25 AND cpi_yoy>2.5))
    if g("dd", -99) > -12 and (g("us02_3m", -1) > 40 or (g("real_3m", -1) > 25 and g("cpi_yoy", -1) > 2.5)):
        scores["POLICY_TIGHTENING"] = 30 + 50*_clamp((g("us02_3m",0)-40)/80) + 20*_clamp((g("cpi_yoy",2)-2)/4)
        tag = "INFLATIONARY" if g("cpi_yoy", 0) > 3 else "NON-INFLATIONARY"

    # CRISIS_PEAK: dd<-15 AND vix>35
    if g("dd", 0) < -15 and g("vix", 0) > 35:
        scores["CRISIS_PEAK"] = 40 + 30*_clamp((-R["dd"]-15)/40) + 30*_clamp((R["vix"]-35)/45)

    # RECOVERY_EARLY: spx_off_low>5 AND dd<-12 AND vix>22 AND vix_3m_chg<0
    if g("spx_off_low", -1) > 5 and g("dd", 0) < -12 and g("vix", 0) > 22 and g("vix_3m_chg", 1) < 0:
        scores["RECOVERY_EARLY"] = 40 + 30*_clamp((R["spx_off_low"]-5)/20) + 30*_clamp((-R["dd"]-12)/20)

    # RECOVERY_LATE: spx_3m>5 AND trail_dd>-12 AND trail_dd<-2 AND vix<22 AND hy<450 AND NOT fresh_high
    if (g("spx_3m", -1) > 5 and g("trail_dd", -99) > -12 and g("trail_dd", 0) < -2
            and g("vix", 99) < 22 and g("hy", 999) < 450 and not R.get("fresh_high", False)):
        scores["RECOVERY_LATE"] = 30 + 40*_clamp((R["spx_3m"]-5)/15) + 30*_clamp((22-R["vix"])/10)

    # GOLDILOCKS: vix<16 AND dd>-5 AND spx_3m>2 AND spx_1m>-2 AND cpi_yoy<3 AND |cpi_chg_3m|<0.5 AND wti_3m<20 AND hy<400
    if (g("vix", 99) < 16 and g("dd", -99) > -5 and g("spx_3m", -99) > 2 and g("spx_1m", -99) > -2
            and g("cpi_yoy", 99) < 3 and abs(g("cpi_chg_3m", 99)) < 0.5 and g("wti_3m", 99) < 20 and g("hy", 999) < 400):
        scores["GOLDILOCKS"] = 40 + 30*_clamp((16-R["vix"])/8) + 30*_clamp(R["spx_3m"]/10)

    if scores:
        regime = max(scores, key=scores.get)
        confidence = round(scores[regime], 1)
    else:
        regime = "NO_CLEAR"
        confidence = 0.0

    return {
        "regime": regime,
        "confidence": confidence,
        "scores": {k: round(v, 1) for k, v in scores.items()},
        "secondary_tag": tag if regime == "POLICY_TIGHTENING" else None,
    }

# Every gate in detect_regime(), as data. Keeping this next to the rules means
# the explanation can never drift from the logic that produced the call.
REGIME_GATES = {
    "ENERGY_GRIND": [("wti_12m", ">", 25, "WTI 12m"),
                     ("wti_vs_2yr", ">", 0, "WTI vs 2yr"),
                     ("cpi_chg_3m", ">", 0.3, "CPI 3m change")],
    "ENERGY_SPIKE": [("wti_3m", ">", 25, "WTI 3m"),
                     ("vix_3m_chg", ">", 15, "VIX 3m change"),
                     ("cpi_yoy", ">", 3, "CPI y/y"),
                     ("wti_vs_2yr", ">", 0, "WTI vs 2yr")],
    "POLICY_TIGHTENING": [("dd", ">", -12, "Drawdown"),
                          ("us02_3m", ">", 40, "2Y yield 3m change (bp)"),
                          ("real_3m", ">", 25, "Real 10Y 3m change (bp)"),
                          ("cpi_yoy", ">", 2.5, "CPI y/y")],
    "CRISIS_PEAK": [("dd", "<", -15, "Drawdown"), ("vix", ">", 35, "VIX")],
    "RECOVERY_EARLY": [("spx_off_low", ">", 5, "SPX off the low"),
                       ("dd", "<", -12, "Drawdown"),
                       ("vix", ">", 22, "VIX"),
                       ("vix_3m_chg", "<", 0, "VIX 3m change")],
    "RECOVERY_LATE": [("spx_3m", ">", 5, "SPX 3m"),
                      ("trail_dd", ">", -12, "Trailing drawdown"),
                      ("trail_dd", "<", -2, "Trailing drawdown"),
                      ("vix", "<", 22, "VIX"),
                      ("hy", "<", 450, "HY spread (bp)")],
    "GOLDILOCKS": [("vix", "<", 16, "VIX"), ("dd", ">", -5, "Drawdown"),
                   ("spx_3m", ">", 2, "SPX 3m"), ("spx_1m", ">", -2, "SPX 1m"),
                   ("cpi_yoy", "<", 3, "CPI y/y"),
                   ("wti_3m", "<", 20, "WTI 3m"), ("hy", "<", 400, "HY spread (bp)")],
}


def explain_regime(macro_weekly, det, R):
    """
    Why this regime, how long it has held, and what would break it.

    Everything here is derived from REGIME_GATES and a replay of
    detect_regime() over the weekly history - no hand-written narrative, so it
    cannot disagree with the call it is explaining.
    """
    regime = det.get("regime")

    def val(k):
        v = R.get(k)
        return None if v is None else float(v)

    def passes(k, op, thr):
        v = val(k)
        if v is None:
            return None
        return (v > thr) if op == ">" else (v < thr)

    # ---- why: the gates the winning regime had to clear ---------------------
    drivers = []
    for k, op, thr, label in REGIME_GATES.get(regime, []):
        v = val(k)
        if v is None:
            continue
        margin = (v - thr) if op == ">" else (thr - v)
        drivers.append({"key": k, "label": label, "value": round(v, 2),
                        "op": op, "threshold": thr,
                        "clear_by": round(margin, 2), "ok": margin > 0})
    drivers.sort(key=lambda d: abs(d["clear_by"]))

    # ---- how long: replay the engine week by week ---------------------------
    weeks = 0
    since = None
    try:
        n = len(macro_weekly)
        for i in range(n, 13, -1):
            past = detect_regime(compute_regime_inputs(macro_weekly[:i]))
            if past.get("regime") != regime:
                break
            weeks += 1
            since = macro_weekly[i - 1].get("date")
    except Exception as e:
        print(f"[regime] history replay failed: {e}")

    # ---- watch-out: the gate closest to breaking, and where we would land ---
    watch = []
    for d in drivers:
        if not d["ok"]:
            continue
        watch.append({
            "if": f"{d['label']} {'falls below' if d['op']=='>' else 'rises above'} "
                  f"{d['threshold']}",
            "now": d["value"], "threshold": d["threshold"],
            "distance": abs(d["clear_by"]),
            "then": f"{regime} no longer qualifies",
        })
    watch = watch[:3]

    # which regime is nearest to qualifying instead
    scores = det.get("scores") or {}
    others = {k: v for k, v in scores.items() if k != regime}
    runner_up = None
    if others:
        rk = max(others, key=others.get)
        runner_up = {"regime": rk, "score": others[rk],
                     "behind_by": round(scores.get(regime, 0) - others[rk], 1)}
    else:
        # nothing else scored: report the non-qualifying regime with the fewest
        # broken gates, since that is what we would flip to first
        best, best_missing = None, 99
        for rk, gates in REGIME_GATES.items():
            if rk == regime:
                continue
            missing = [g for g in gates if passes(g[0], g[1], g[2]) is False]
            if 0 < len(missing) < best_missing:
                best, best_missing = rk, len(missing)
                near = [{"label": g[3], "need": f"{g[1]} {g[2]}",
                         "now": val(g[0])} for g in missing]
        if best:
            runner_up = {"regime": best, "score": None,
                         "gates_missing": best_missing, "needs": near}

    return {
        "regime": regime,
        "held_weeks": weeks,
        "since": since,
        "drivers": drivers,
        "watch": watch,
        "runner_up": runner_up,
    }


def macro_engine(macro_weekly):
    """
    PURE FUNCTION. The Layer-1 regime engine. Input weekly macro history -> regime call.
    Exact port of the layer1_v9 detectRegime logic.
    Returns {asof, regime, confidence, scores, inputs, secondary_tag}.
    """
    if not macro_weekly or len(macro_weekly) < 14:
        return {"asof": _now(), "regime": "UNKNOWN", "confidence": 0,
                "error": "insufficient macro history (need 14+ weeks)"}
    R = compute_regime_inputs(macro_weekly)
    det = detect_regime(R)
    return {
        "asof": _now(),
        "regime": det["regime"],
        "confidence": det["confidence"],
        # A4: this is the winning regime's raw score on its OWN scale — regimes
        # are NOT calibrated against each other, so it is not a probability.
        "confidence_note": "regime score, not a calibrated probability (A4)",
        "scores": det["scores"],
        "secondary_tag": det["secondary_tag"],
        "inputs": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in R.items()},
        "explain": explain_regime(macro_weekly, det, R),
    }



# ============================================================
# MACRO AUTO-COLLECT — pulls FRED + indices fresh each run (light, reliable).
# FRED never throttles; only ~5 Yahoo index tickers. This makes macro fully
# automatic in the Action — no manual Colab needed. Falls back to committed
# macro_weekly.csv if the live pull has a problem.
# ============================================================
def fetch_macro_weekly_live(start="2024-01-01"):
    """Build weekly macro history live from FRED + Yahoo. Returns (rows, degraded, note)."""
    import requests
    try:
        import yfinance as yf
    except Exception as e:
        return [], True, f"yfinance unavailable: {e}"

    def fred(series_id, freq="w"):
        fp = f"&frequency={freq}" if freq else ""
        u = (f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}"
             f"&api_key={FRED_API_KEY}&file_type=json&observation_start={start}{fp}&sort_order=asc")
        try:
            obs = requests.get(u, timeout=30).json().get("observations", [])
            return {o["date"]: (float(o["value"]) if o["value"] not in (".", "") else None) for o in obs}
        except Exception:
            return {}

    if not FRED_API_KEY:
        return [], True, "FRED_API_KEY not set"

    us02 = fred("DGS2"); real10 = fred("DFII10"); hy_raw = fred("BAMLH0A0HYM2")
    cpi_level = fred("CPIAUCSL", freq="")  # monthly

    def _dstr(d):
        try: return d.strftime("%Y-%m-%d")
        except AttributeError: return str(d)[:10]

    def yf_weekly(sym):
        try:
            df = yf.download(sym, start=start, interval="1wk", auto_adjust=True, progress=False)
            if df is None or len(df) == 0: return {}
            close = df["Close"]
            if hasattr(close, "columns"): close = close.iloc[:, 0]
            out = {}
            for d, v in close.dropna().items():
                try: out[_dstr(d)] = float(v)
                except (ValueError, TypeError): continue
            return out
        except Exception:
            return {}

    spx = yf_weekly("^GSPC"); vix = yf_weekly("^VIX"); wti = yf_weekly("CL=F")
    gold = yf_weekly("GC=F"); dxy = yf_weekly("DX-Y.NYB")
    # extra assets for the Markets asset band (weekly, same cadence as the rest)
    ndx = yf_weekly("^IXIC")     # Nasdaq Composite
    dow = yf_weekly("^DJI")      # Dow Jones Industrial Average
    rut = yf_weekly("^RUT")      # Russell 2000
    tnx = yf_weekly("^TNX")      # US 10Y yield (index, x10 = pct)
    btc = yf_weekly("BTC-USD")   # Bitcoin

    if not spx:
        return [], True, "SPX weekly pull empty (Yahoo issue)"

    # CPI YoY from monthly index
    cpi_dates = sorted(cpi_level)
    cpi_yoy = {}
    for i, d in enumerate(cpi_dates):
        j = max(0, i - 12)
        old = cpi_level.get(cpi_dates[j]) if cpi_dates else None
        if cpi_level.get(d) and old:
            cpi_yoy[d] = round((cpi_level[d] / old - 1) * 100, 2)

    def nearest(dct, target):
        keys = [k for k in dct if k <= target]
        return dct[max(keys)] if keys else None

    rows = []
    for d in sorted(spx):
        hy_v = nearest(hy_raw, d)
        rows.append({
            "date": d, "spx": spx.get(d), "vix": nearest(vix, d), "wti": nearest(wti, d),
            "cpi_yoy": nearest(cpi_yoy, d), "us02": nearest(us02, d), "real10": nearest(real10, d),
            "hy": round(hy_v * 100, 1) if hy_v is not None else None,
            "dxy": nearest(dxy, d), "gold": nearest(gold, d),
            "ndx": nearest(ndx, d), "dow": nearest(dow, d), "rut": nearest(rut, d),
            "tnx": nearest(tnx, d), "btc": nearest(btc, d),
        })
    return rows, False, ""


# ============================================================
# MACRO DATA + RUN — feeds the regime engine (FRED + indices)
# Reliable: FRED doesn't throttle like Yahoo's options endpoint.
# ============================================================
def load_macro_weekly_from_csv(path="macro_weekly.csv"):
    """Load weekly macro history: date,spx,vix,wti,cpi_yoy,us02,real10,hy,dxy,gold"""
    import csv, os
    if not os.path.exists(path):
        return []
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            try:
                rows.append({
                    "date": r["date"],
                    "spx": float(r["spx"]) if r.get("spx") else None,
                    "vix": float(r["vix"]) if r.get("vix") else None,
                    "wti": float(r["wti"]) if r.get("wti") else None,
                    "cpi_yoy": float(r["cpi_yoy"]) if r.get("cpi_yoy") else None,
                    "us02": float(r["us02"]) if r.get("us02") else None,
                    "real10": float(r["real10"]) if r.get("real10") else None,
                    "hy": float(r["hy"]) if r.get("hy") else None,
                    "dxy": float(r["dxy"]) if r.get("dxy") else None,
                    "gold": float(r["gold"]) if r.get("gold") else None,
                })
            except Exception:
                continue
    rows.sort(key=lambda x: x["date"])
    return rows

def run_macro(auto_pull=True):
    """
    Run the regime engine, write macro.json.
    auto_pull=True: pull FRED + indices fresh (light + reliable). This keeps VIX/rates/
    credit current daily for briefs and analysis, even though the regime moves slowly.
    Falls back to committed macro_weekly.csv if the live pull fails.
    """
    macro_weekly, note = [], ""
    if auto_pull:
        print("[macro] pulling fresh FRED + indices (light, reliable)...")
        macro_weekly, degraded, note = fetch_macro_weekly_live()
        if degraded or not macro_weekly:
            print(f"[macro] live pull issue ({note or 'empty'}); falling back to committed CSV")
            macro_weekly = []
        else:
            print(f"[macro] live pull OK: {len(macro_weekly)} weeks")
            # also write the CSV so we have a committed snapshot / fallback
            try:
                import csv as _csv
                with open("macro_weekly.csv", "w", newline="") as f:
                    w = _csv.DictWriter(f, fieldnames=["date","spx","vix","wti","cpi_yoy","us02","real10","hy","dxy","gold"])
                    w.writeheader()
                    for r in macro_weekly: w.writerow(r)
            except Exception:
                pass
    if not macro_weekly:
        macro_weekly = load_macro_weekly_from_csv()
    if not macro_weekly:
        print("[macro] SKIPPED — no live data and no macro_weekly.csv")
        return None
    print(f"[macro] {len(macro_weekly)} weeks of history, latest {macro_weekly[-1]['date']}")
    result = macro_engine(macro_weekly)
    write_json_guarded("macro", result, _validate_macro)

    # Also emit the weekly time-series the charts need. The engine already has
    # this in memory (macro_weekly); we were discarding it after computing the
    # scalar inputs. Trim to ~2yr (104 weeks) to keep the file light for the
    # dashboard fetch, and only keep fields the charts actually plot.
    try:
        _series_keep = ("date", "spx", "vix", "wti", "gold", "dxy",
                        "ndx", "dow", "rut", "tnx", "btc",
                        "cpi_yoy", "us02", "real10", "hy")
        _trimmed = [{k: r.get(k) for k in _series_keep} for r in macro_weekly[-104:]]
        # macro_series.json is now the DAILY file the brief reads; keep the
        # weekly history under its own name so nothing overwrites the other
        write_json("macro_series_weekly", {
            "asof": result.get("asof"),
            "weeks": len(_trimmed),
            "series": _trimmed,
        })
        print(f"[macro] wrote outputs/macro_series_weekly.json ({len(_trimmed)} weeks)")
    except Exception as _e:
        print(f"[macro] macro_series.json skipped: {_e}")
    if result.get("error"):
        print(f"[macro] {result['error']}")
    else:
        print(f"[macro] REGIME: {result['regime']} (confidence {result['confidence']})")
        if result.get("secondary_tag"):
            print(f"[macro]   tag: {result['secondary_tag']}")
        if result.get("scores"):
            print(f"[macro]   scores: {result['scores']}")
    print("[macro] wrote outputs/macro.json")
    return result


# ============================================================
# SPX DAILY OHLCV — for the Markets candlestick tile.
# Single ticker (^GSPC), ~1yr of daily bars. One symbol = negligible
# throttle risk. Writes outputs/spx_daily.json. Non-fatal if it fails —
# the tile just shows an empty state until the next good run.
# ============================================================
# ============================================================
# RESEARCH DATA — rich per-ticker pull for the Research product pages.
# Only runs for watchlist tickers (research.json + trades.json), so the
# heavy per-ticker yfinance calls stay bounded. Writes research_data.json.
# Everything is best-effort: any field that fails is null, never fabricated.
# ============================================================
# Per-ticker fundamentals (info/financials/ratings) require per-ticker Yahoo calls,
# which throttle hard. Bound them to the best names. Charts are NOT bounded —
# they come from the bulk endpoint, so every candidate gets one.
RESEARCH_FUND_TOP_N = 150

# How much daily history the single pull fetches. This is ALSO the chart depth.
# "1y" costs the same HTTP calls as "2d" — yfinance returns a date range per
# batch — so there is no reason to ask for less.
CHART_PERIOD = "1y"

# --- earnings auto-update ---
# Per-ticker Yahoo endpoints throttle at roughly 150 sequential calls. Stay under
# it: check this many per run, rotating through the due queue so the universe is
# covered over several days. During earnings season the whole queue cycles in
# under a fortnight, and anything you actually hold is checked EVERY run.
EARNINGS_CHECK_PER_RUN = 260
# Start checking a ticker this many days after its next quarter-end.
# 10, not 25: big banks report ~2 weeks after quarter end (JPM/GS mid-July for
# Q2). A 25-day grace would miss them entirely. The cap+rotation absorbs the
# larger queue this creates.
EARNINGS_GRACE_DAYS = 10
FUND_CSV = "macroflow_fundamentals_quarterly.csv"


def _mme_map_tickers():
    """Every stock on the MME map (the forward test universe). Their daily bars feed the MME test's morning review and
    S5 v1.0's ATR(14) stop, so their chart files must be rewritten every run, candidate or not."""
    import json, os
    try:
        m = json.load(open(os.path.join(OUTPUTS_DIR, "mme_map.json")))
        tks = {r["ticker"] for g in (m.get("groups") or {}).values() for r in g if r.get("ticker") and not r.get("index")}
        return tks | {t.replace(".", "-") for t in tks}     # BRK.B on the map is BRK-B in the price pull

    except Exception:
        return set()


def _gex_universe_tickers():
    """Tickers in the GEX universe (eligible or not) — they get charted so their
    detail pages always show a price chart, not just the GEX histogram."""
    import json, os
    p = os.path.join(OUTPUTS_DIR, "gex_universe.json")
    out = set()
    if os.path.exists(p):
        try:
            for r in json.load(open(p)).get("universe", []):
                if r.get("ticker"):
                    out.add(r["ticker"])
        except Exception:
            pass
    return out


def _pinned_tickers():
    """Tickers you've explicitly committed (watchlist / trades log). Always included."""
    import json, os
    pinned = set()
    for name in ("research", "trades"):
        path = os.path.join(OUTPUTS_DIR, f"{name}.json")
        if os.path.exists(path):
            try:
                d = json.load(open(path))
                for row in d.get("tickers", []):
                    if row.get("ticker"):
                        pinned.add(row["ticker"])
            except Exception:
                continue
    # Every ticker in the book — including CLOSED trades. Keeping their charts
    # alive is what lets the post-exit tracker follow a name after the exit
    # instead of silently dropping the trade.
    for row in _load_trades():
        if row.get("ticker"):
            pinned.add(row["ticker"])
    return pinned


def _ranked_candidates():
    """
    Every screener candidate, PROPERLY ranked: breakouts first, then by
    opportunity score descending.

    (The previous version used raw file order and called it 'byrank', then
    truncated a set at 120 — so the chosen names were effectively alphabetical.
    This returns a real, ordered list.)
    """
    import json, os
    path = os.path.join(OUTPUTS_DIR, "stocks.json")
    if not os.path.exists(path):
        return []
    try:
        d = json.load(open(path))
    except Exception:
        return []
    stocks = [s for s in d.get("stocks", []) if s.get("ticker")]

    def score(s):
        return s.get("opp_score") or max(s.get("trade_score") or 0,
                                         s.get("invest_score") or 0)

    breakouts = sorted([s for s in stocks if s.get("breakout")], key=score, reverse=True)
    rest = sorted([s for s in stocks if not s.get("breakout")], key=score, reverse=True)
    ordered, seen = [], set()
    for s in breakouts + rest:
        t = s["ticker"]
        if t not in seen:
            seen.add(t)
            ordered.append(t)
    return ordered


def _watchlist_tickers():
    """Full chart universe: every candidate + anything pinned."""
    pinned = _pinned_tickers()
    ranked = _ranked_candidates()
    out = list(ranked)
    for t in sorted(pinned):
        if t not in out:
            out.append(t)
    return out


def _resample(daily_ohlcv, rule):
    """
    Build weekly/monthly candles from daily bars. NO NETWORK — pure aggregation.
    rule: "W" (week starting Monday) or "M" (calendar month).
    daily_ohlcv: [(date, o, h, l, c, v), ...] ascending.
    Returns [{date,o,h,l,c,v}, ...] where each candle is a true OHLC roll-up:
      open = first open of the period, high = max high, low = min low,
      close = last close, volume = sum.
    """
    from datetime import datetime, timedelta
    from collections import OrderedDict
    buckets = OrderedDict()
    for (ds, o, h, l, c, v) in daily_ohlcv:
        try:
            dt = datetime.strptime(ds, "%Y-%m-%d")
        except Exception:
            continue
        if rule == "W":
            key = (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")
        else:
            key = dt.strftime("%Y-%m-01")
        b = buckets.get(key)
        if b is None:
            buckets[key] = {"date": key, "o": o, "h": h, "l": l, "c": c, "v": v or 0}
        else:
            b["h"] = max(b["h"], h)
            b["l"] = min(b["l"], l)
            b["c"] = c
            b["v"] = (b["v"] or 0) + (v or 0)
    out = []
    for k in sorted(buckets):
        b = buckets[k]
        out.append({"date": b["date"], "o": round(b["o"], 2), "h": round(b["h"], 2),
                    "l": round(b["l"], 2), "c": round(b["c"], 2),
                    "v": int(b["v"]) if b["v"] else None})
    return out


def _weekly_csv_to_bars(rows):
    """
    Turn committed stock_weekly.csv rows into candles for deep history.
    That file has close+volume ONLY — no open/high/low. We do NOT invent them:
    o=h=l=c makes a flat bar, which renders as a tick. Honest, not fabricated.
    rows: [(date, close, vol), ...]
    """
    out = []
    for (ds, c, v) in rows:
        out.append({"date": ds, "o": round(c, 2), "h": round(c, 2),
                    "l": round(c, 2), "c": round(c, 2),
                    "v": int(v) if v else None})
    return out


def _compact(bars):
    """
    Parallel-array encoding for OHLCV. ~40% smaller than a list of dicts.
    {"d":[dates], "o":[opens], "h":[highs], "l":[lows], "c":[closes], "v":[vols]}
    The frontend rehydrates this back into bar objects.
    """
    if not bars:
        return {"d": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    return {
        "d": [b["date"] for b in bars],
        "o": [b["o"] for b in bars],
        "h": [b["h"] for b in bars],
        "l": [b["l"] for b in bars],
        "c": [b["c"] for b in bars],
        "v": [b["v"] for b in bars],
    }


def _earnings_due_queue(quarterly, grace_days=None):
    """
    Tickers whose NEXT quarter should plausibly have reported by now.

    A company with a quarter ending 2026-03-31 has its next quarter end around
    2026-06-30, and reports it roughly 25-75 days later. So if 2026-06-30 + grace
    is in the past, there may be a new quarter waiting for us.

    Returns [(ticker, days_overdue)] sorted most-overdue first — the ones most
    likely to have something new.
    """
    from datetime import date, timedelta
    grace = EARNINGS_GRACE_DAYS if grace_days is None else grace_days
    today = date.today()
    out = []
    for tk, qs in (quarterly or {}).items():
        if not qs:
            continue
        last_q = qs[-1].get("q")
        if not last_q:
            continue
        try:
            q = date.fromisoformat(last_q[:10])
        except Exception:
            continue
        next_end = q + timedelta(days=92)
        expected = next_end + timedelta(days=grace)
        if today >= expected:
            out.append((tk, (today - expected).days))
    out.sort(key=lambda x: -x[1])
    return out


def _load_earnings_state():
    """Cursor + known next-earnings dates, so runs continue where the last stopped."""
    import os, json
    p = os.path.join(OUTPUTS_DIR, "earnings_state.json")
    if os.path.exists(p):
        try:
            return json.load(open(p))
        except Exception:
            pass
    return {"cursor": 0, "next_dates": {}, "last_checked": {}}


def _save_earnings_state(state):
    import os, json
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    with open(os.path.join(OUTPUTS_DIR, "earnings_state.json"), "w") as f:
        json.dump(state, f, separators=(",", ":"))


def _append_quarters_to_csv(new_rows, path=None):
    """
    Append genuinely-new quarters to the source CSV, keeping it the single source
    of truth. Rewrites the whole file sorted, so re-exporting by hand still works.
    """
    import csv, os
    path = path or FUND_CSV
    if not new_rows or not os.path.exists(path):
        return 0
    with open(path) as f:
        rd = csv.DictReader(f)
        cols = rd.fieldnames
        existing = list(rd)
    have = {(r["ticker"], r["quarter_end"]) for r in existing}
    added = [r for r in new_rows if (r["ticker"], r["quarter_end"]) not in have]
    if not added:
        return 0
    allrows = existing + added
    allrows.sort(key=lambda r: (r["ticker"], r["quarter_end"]))
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in allrows:
            w.writerow({c: r.get(c, "") for c in cols})
    os.replace(tmp, path)
    return len(added)


def check_earnings_updates(quarterly, priority=None, limit=None):
    """
    Pull NEW quarterly results for tickers that are due, capped and rotating.

    Returns (new_rows, next_dates, checked_tickers, changed_tickers).

    This is the ONLY part of the system that needs per-ticker Yahoo calls. It's
    capped under the throttle ceiling and rotates via a saved cursor, so the whole
    universe gets covered across several runs while anything you hold is checked
    every time.
    """
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[earnings] yfinance unavailable: {e}")
        return [], {}, [], set()

    import time
    from datetime import date

    limit = EARNINGS_CHECK_PER_RUN if limit is None else limit
    state = _load_earnings_state()
    due = _earnings_due_queue(quarterly)
    # priority tickers with NO quarterly history at all are always "due" —
    # they have everything to learn (new universe additions).
    extra = [t for t in (priority or []) if t not in (quarterly or {})]
    due = [(t, 9999) for t in extra] + [d for d in due if d[0] not in set(extra)]
    if not due:
        print("[earnings] nothing due — every ticker's next quarter is still ahead")
        return [], {}, [], set()

    due_tks = [t for t, _d in due]
    due_set = set(due_tks)
    priority = [t for t in (priority or []) if t in due_set]

    # JUST-REPORTED FAST LANE: if we already learned a ticker's earnings date and
    # it has passed (or is today), check it NOW rather than waiting up to 15 days
    # for its rotation slot. This is what makes "reported yesterday -> visible
    # today" actually work.
    known = state.get("next_dates", {}) or {}
    last_chk = state.get("last_checked", {}) or {}
    today_d = date.today()
    just_reported = []
    for tk, ds in known.items():
        if tk not in due_set or tk in priority:
            continue
        try:
            d = date.fromisoformat(str(ds)[:10])
        except Exception:
            continue
        # window: reported in the last 10 days, and we haven't checked since
        if 0 <= (today_d - d).days <= 10:
            lc = last_chk.get(tk)
            if not lc or lc < ds:
                just_reported.append(tk)
    if just_reported:
        print(f"[earnings] fast lane: {len(just_reported)} tickers reported in the last 10d")

    head = priority + [t for t in just_reported if t not in set(priority)]
    rest = [t for t in due_tks if t not in set(head)]
    cursor = int(state.get("cursor", 0)) % max(1, len(rest))
    rotated = rest[cursor:] + rest[:cursor]
    batch = head + rotated[:max(0, limit - len(head))]

    print(f"[earnings] {len(due)} due; checking {len(batch)} this run "
          f"({len(priority)} pinned + {len(just_reported)} just-reported + "
          f"{max(0,len(batch)-len(head))} rotating from #{cursor})")

    new_rows, next_dates, changed = [], {}, set()
    _diag = [0, 0]   # capped diagnostics: (empty-statement, exception)
    have = {tk: {q.get("q") for q in qs} for tk, qs in (quarterly or {}).items()}
    today_s = date.today().isoformat()
    fail = 0

    for idx, tk in enumerate(batch, 1):
        try:
            t = yf.Ticker(tk)

            # next earnings date — the thing you asked for
            try:
                cal = t.calendar
                ed = None
                if isinstance(cal, dict):
                    ed = cal.get("Earnings Date")
                    if isinstance(ed, list) and ed:
                        ed = ed[0]
                if ed is not None:
                    next_dates[tk] = ed.strftime("%Y-%m-%d") if hasattr(ed, "strftime") else str(ed)[:10]
            except Exception:
                pass

            # new quarterly results?
            try:
                # yfinance moved the canonical accessor to quarterly_income_stmt;
                # quarterly_financials still exists but can come back empty. Try
                # both, newest name first, and say so when neither yields rows.
                qf = None
                for _acc in ("quarterly_income_stmt", "quarterly_financials",
                             "quarterly_incomestmt"):
                    try:
                        _df = getattr(t, _acc, None)
                        if _df is not None and getattr(_df, "shape", (0, 0))[1] > 0:
                            qf = _df
                            break
                    except Exception:
                        continue
                bs = None
                cf = None
                try:
                    bs = t.quarterly_balance_sheet
                except Exception:
                    pass
                try:
                    cf = t.quarterly_cashflow
                except Exception:
                    pass
                if qf is None:
                    if _diag[0] < 3:
                        _diag[0] += 1
                        print(f"[earnings]   {tk}: no quarterly income statement "
                              f"from yfinance (all accessors empty)")
                if qf is not None and qf.shape[1] > 0:
                    for col in list(qf.columns):
                        qend = col.strftime("%Y-%m-%d") if hasattr(col, "strftime") else str(col)[:10]
                        if qend in have.get(tk, set()):
                            continue   # already have this quarter

                        def g(df, *keys):
                            if df is None:
                                return ""
                            for key in keys:
                                try:
                                    v = df.loc[key, col]
                                except Exception:
                                    continue
                                if v is None or _isnan(v):
                                    continue
                                try:
                                    return float(v)
                                except Exception:
                                    continue
                            return ""

                        rev = g(qf, "Total Revenue", "TotalRevenue",
                                "Total Revenues", "Operating Revenue",
                                "OperatingRevenue")
                        if rev == "":
                            if _diag[0] < 3:
                                _diag[0] += 1
                                try:
                                    _lbl = list(qf.index)[:12]
                                except Exception:
                                    _lbl = "?"
                                print(f"[earnings]   {tk} {qend}: no revenue row. "
                                      f"labels seen: {_lbl}")
                            continue   # no revenue -> not a real quarter row
                        row = {
                            "ticker": tk, "quarter_end": qend,
                            "revenue": rev,
                            "gross_profit": g(qf, "Gross Profit", "GrossProfit"),
                            "operating_income": g(qf, "Operating Income", "OperatingIncome", "EBIT"),
                            "net_income": g(qf, "Net Income", "NetIncome", "Net Income Common Stockholders", "Net Income From Continuing Operation Net Minority Interest"),
                            "ebitda": g(qf, "EBITDA", "Normalized EBITDA"),
                            "cost_of_revenue": g(qf, "Cost Of Revenue", "CostOfRevenue", "Reconciled Cost Of Revenue"),
                            "operating_cash_flow": g(cf, "Operating Cash Flow", "OperatingCashFlow", "Cash Flow From Continuing Operating Activities"),
                            "free_cash_flow": g(cf, "Free Cash Flow", "FreeCashFlow"),
                            "capex": g(cf, "Capital Expenditure", "CapitalExpenditure"),
                            "total_debt": g(bs, "Total Debt", "TotalDebt"),
                            "total_equity": g(bs, "Stockholders Equity", "StockholdersEquity", "Total Equity Gross Minority Interest"),
                            "total_assets": g(bs, "Total Assets", "TotalAssets"),
                            "cash": g(bs, "Cash And Cash Equivalents", "CashAndCashEquivalents", "Cash Cash Equivalents And Short Term Investments"),
                            "current_assets": g(bs, "Current Assets", "CurrentAssets", "Total Current Assets"),
                            "current_liabilities": g(bs, "Current Liabilities", "CurrentLiabilities", "Total Current Liabilities"),
                        }
                        new_rows.append(row)
                        changed.add(tk)
                        print(f"[earnings]   NEW: {tk} {qend} rev ${rev/1e9:.2f}B")
            except Exception as _e:
                fail += 1
                if _diag[1] < 5:
                    _diag[1] += 1
                    print(f"[earnings]   {tk}: statement fetch failed: {_e}")

            state.setdefault("last_checked", {})[tk] = today_s
            if idx % 25 == 0:
                print(f"[earnings]   {idx}/{len(batch)} checked, {len(changed)} with new data")
            time.sleep(0.6)
        except Exception as _e:
            fail += 1
            if _diag[1] < 5:
                _diag[1] += 1
                print(f"[earnings]   {tk}: ticker failed: {_e}")
            continue

    # advance the cursor for next run
    if rest:
        state["cursor"] = (cursor + max(0, len(batch) - len(head))) % len(rest)
    # never let a stale Yahoo answer (a date already past) overwrite an upcoming date the Finnhub
    # calendar already found: Yahoo keeps showing the last report for days after it happens
    _known = state.get("next_dates", {}) or {}
    for _tk in list(next_dates):
        _new, _old = str(next_dates[_tk])[:10], str(_known.get(_tk) or "")[:10]
        if _new < today_s and _old >= today_s:
            del next_dates[_tk]
    state.setdefault("next_dates", {}).update(next_dates)
    _save_earnings_state(state)

    print(f"[earnings] checked {len(batch)}, {len(changed)} had new quarters, "
          f"{len(next_dates)} earnings dates, {fail} failed")
    return new_rows, next_dates, batch, changed


def write_financials(quarterly, universe=None, source_csv=None, next_dates=None, force=None):
    """
    Write outputs/fin/TK.json — one small file per ticker, ~625 bytes.

    WHY SEPARATE FROM CHARTS:
      - Earnings land quarterly; prices move daily. Bundling them meant rewriting
        identical financial data into thousands of files every run.
      - Chart files are limited to screener gate-passers. Financials shouldn't be:
        you must be able to look up ASML or NVDA whether or not they pass a
        momentum gate today.

    HASH-GATED: we fingerprint the source CSV and skip the whole write if it
    hasn't changed. So a normal daily run touches zero financial files, and git
    sees zero churn. Re-export the CSV and the next run picks it up automatically.

    Covers every ticker in the CSV (~2,139), not just candidates.
    """
    import os, json, hashlib

    if not quarterly:
        print("[fin] no quarterly data — skipping")
        return 0

    source_csv = source_csv or FUND_CSV
    next_dates = next_dates or {}
    force = force or set()

    fin_dir = os.path.join(OUTPUTS_DIR, "fin")
    stamp_path = os.path.join(fin_dir, ".source_hash")

    # Fingerprint the source so unchanged data costs nothing. BUT never skip if
    # earnings just landed (force) or if we learned new earnings dates — during
    # earnings season the whole point is that this file MUST update.
    digest = None
    if os.path.exists(source_csv):
        h = hashlib.sha256()
        with open(source_csv, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        digest = h.hexdigest()
        if not force and not next_dates and os.path.exists(stamp_path):
            try:
                if open(stamp_path).read().strip() == digest:
                    have = len([f for f in os.listdir(fin_dir) if f.endswith(".json")])
                    expected = sum(1 for qs in quarterly.values() if qs)
                    # only skip if the directory is actually COMPLETE — otherwise
                    # a hash match on a run whose files were never written (or were
                    # pruned) would strand tickers like NVDA with no fin file.
                    if have >= expected:
                        print(f"[fin] source unchanged, {have}/{expected} files current, skipping")
                        return 0
                    print(f"[fin] hash matches but only {have}/{expected} files exist "
                          f"— regenerating the missing ones")
            except Exception:
                pass

    os.makedirs(fin_dir, exist_ok=True)
    written = 0
    for tk, qs in quarterly.items():
        if not qs:
            continue
        u = (universe or {}).get(tk) or {}
        mc = u.get("market_cap")
        payload = {
            "ticker": tk,
            "name": u.get("name") or "",
            "sector": u.get("sector") or "",
            "industry": u.get("industry") or "",
            "quarters": qs[-8:],
        }
        # Earnings calendar + a flag the UI uses to shout "new numbers".
        nd = next_dates.get(tk)
        if nd:
            payload["next_earnings"] = nd
        if tk in force:
            payload["fresh_earnings"] = qs[-1].get("q")   # the quarter that just landed
            payload["fresh_asof"] = _now()
        if mc:
            payload["mcap_B"] = round(mc / 1e9, 2)
            # trailing P/E: mcap / sum of last 4 quarters' net income
            nis = [q.get("net_income_B") for q in qs[-4:] if q.get("net_income_B") is not None]
            if len(nis) == 4 and sum(nis) > 0:
                payload["pe"] = round(mc / 1e9 / sum(nis), 1)
        safe = tk.replace("/", "-").replace(".", "-")
        with open(os.path.join(fin_dir, f"{safe}.json"), "w") as f:
            json.dump(_json_safe(payload), f, separators=(",", ":"), allow_nan=False)
        written += 1

    if digest:
        with open(stamp_path, "w") as f:
            f.write(digest)

    print(f"[fin] wrote {written} financial files (ALL tickers, gates ignored, no network)")

    # BUNDLE: a single file with financials for the names most likely to be
    # opened (GEX universe + pinned trades). The dashboard reads this as a
    # fallback so a detail page never shows empty financials just because one
    # per-ticker file failed to commit. Small + always regenerated.
    try:
        want = _gex_universe_tickers() | _pinned_tickers()
        bundle = {}
        for tk in want:
            qs = quarterly.get(tk)
            if qs:
                u = (universe or {}).get(tk) or {}
                mc = u.get("market_cap")
                entry = {"quarters": qs[-8:], "name": u.get("name") or "",
                         "sector": u.get("sector") or "", "industry": u.get("industry") or ""}
                if mc:
                    entry["mcap_B"] = round(mc / 1e9, 2)
                    nis = [q.get("net_income_B") for q in qs[-4:] if q.get("net_income_B") is not None]
                    if len(nis) == 4 and sum(nis) > 0:
                        entry["pe"] = round(mc / 1e9 / sum(nis), 1)
                bundle[tk] = entry
        write_json("fin_bundle", {"asof": _now(), "count": len(bundle), "tickers": bundle})
        print(f"[fin] wrote fin_bundle.json ({len(bundle)} priority tickers)")
    except Exception as e:
        print(f"[fin] bundle skipped: {e}")
    return written


def write_charts(daily_ohlcv, weekly_csv=None, tickers=None, quarterly=None, universe=None):
    """
    Write outputs/charts/TK.json from bars we ALREADY have. ZERO network calls.

    daily_ohlcv: {ticker: [(date,o,h,l,c,v), ...]} straight from the pull
                 run_stocks already does.
    weekly_csv:  {ticker: [(date,close,vol), ...]} committed 2yr history, used
                 to extend weekly/monthly beyond the 1y of dailies. Close-only,
                 so those older bars are flat (o=h=l=c) — we don't fake OHLC.

    Daily  = the pulled bars (true candles).
    Weekly = resampled from dailies (true candles), back-extended with CSV.
    Monthly= resampled from dailies + CSV.
    """
    import os, json
    charts_dir = os.path.join(OUTPUTS_DIR, "charts")
    os.makedirs(charts_dir, exist_ok=True)

    tickers = tickers or list(daily_ohlcv.keys())
    written, skipped = 0, 0
    for tk in tickers:
        d = daily_ohlcv.get(tk) or []
        wk_rows = (weekly_csv or {}).get(tk) or []
        if not d and not wk_rows:
            skipped += 1
            continue

        daily_bars = [{"date": ds, "o": round(o, 2), "h": round(h, 2), "l": round(l, 2),
                       "c": round(c, 2), "v": int(v) if v else None}
                      for (ds, o, h, l, c, v) in d]

        # weekly/monthly: true candles from dailies, back-extended with CSV closes
        wk = _resample(d, "W") if d else []
        mo = _resample(d, "M") if d else []
        if wk_rows:
            oldest_daily = daily_bars[0]["date"] if daily_bars else "9999-99-99"
            hist = [r for r in wk_rows if r[0] < oldest_daily]
            if hist:
                wk = _weekly_csv_to_bars(hist) + wk
                # monthly from the CSV history: take the last close of each month
                from collections import OrderedDict
                mb = OrderedDict()
                for (ds, c, v) in hist:
                    mb[ds[:7] + "-01"] = (ds, c, v)
                hist_mo = _weekly_csv_to_bars([v for v in mb.values()])
                for i, k in enumerate(mb):
                    hist_mo[i]["date"] = k
                mo = hist_mo + mo

        last = daily_bars[-1]["c"] if daily_bars else (wk[-1]["c"] if wk else None)
        prev = daily_bars[-2]["c"] if len(daily_bars) > 1 else None
        hi52 = max((b["h"] for b in daily_bars), default=None)
        lo52 = min((b["l"] for b in daily_bars), default=None)

        payload = {
            "ticker": tk, "asof": _now(),
            "quote": {"last": last, "prev": prev},
            "range52": {"low": lo52, "high": hi52},
            "chart": {"daily": _compact(daily_bars), "weekly": _compact(wk), "monthly": _compact(mo)},
        }
        # Financials do NOT live here — they change quarterly, charts change daily.
        # Rewriting them in every chart file every day is pure churn, and it would
        # tie them to the gate-passer list (which is why mega-caps like ASML had
        # nothing). They're written separately by write_financials().
        u = (universe or {}).get(tk) or {}
        if u:
            payload["profile"] = {
                "name": u.get("name"), "sector": u.get("sector"),
                "industry": u.get("industry"),
            }
            mc = u.get("market_cap")
            if mc:
                payload["quote"]["mcap_B"] = round(mc / 1e9, 2)
        # EMBED FINANCIALS (fix 2026-07-20): the detail page reads the chart
        # file for any ticker it can open. Putting the last 8 quarters here means
        # financials can NEVER be missing on a page that renders — no dependency
        # on a separate fin/TK.json or fin_bundle.json committing in the same run.
        if quarterly:
            qs = quarterly.get(tk)
            if qs:
                payload["quarters"] = qs[-8:]
                mc2 = (universe or {}).get(tk, {}).get("market_cap")
                if mc2:
                    nis = [q.get("net_income_B") for q in qs[-4:]
                           if q.get("net_income_B") is not None]
                    if len(nis) == 4 and sum(nis) > 0:
                        payload["pe"] = round(mc2 / 1e9 / sum(nis), 1)
        safe = tk.replace("/", "-").replace(".", "-")
        with open(os.path.join(charts_dir, f"{safe}.json"), "w") as f:
            json.dump(_json_safe(payload), f, separators=(",", ":"), allow_nan=False)
        written += 1

    print(f"[charts] wrote {written} chart files (0 extra network calls){f', {skipped} had no bars' if skipped else ''}")
    return written


def run_research(tickers=None):
    """
    OPTIONAL garnish: company summary, analyst ratings, earnings date.

    This pass no longer supplies charts OR financials — both come from committed
    data via write_charts(), with zero network. What's left here is only what
    the CSVs genuinely don't contain:
      - longBusinessSummary (company description)
      - analyst ratings breakdown + mean target
      - next earnings date

    Per-ticker Yahoo endpoints rate-limit hard, so this stays bounded and paced.
    If it throttles, is skipped, or fails outright, the dashboard is unaffected —
    charts, prices, financials, and margins all still render.
    """
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[research] yfinance unavailable: {e}")
        return None

    if tickers is None:
        pinned = _pinned_tickers()
        ranked = _ranked_candidates()
        tickers = ranked[:RESEARCH_FUND_TOP_N]
        for t in sorted(pinned):
            if t not in tickers:
                tickers.append(t)
    if not tickers:
        print("[research] nothing to enrich; skipping")
        write_json("research_data", {"asof": _now(), "tickers": {}})
        return {}

    import time
    print(f"[research] fundamentals for {len(tickers)} names (optional — charts already done)")
    out = {}
    ok = 0
    for idx, tk in enumerate(tickers, 1):
        entry = {"profile": {}, "quote": {}, "range52": {}, "pe": None,
                 "financials": [], "ratings": None, "earnings": {}}
        try:
            t = yf.Ticker(tk)
            info = {}
            try:
                info = t.info or {}
            except Exception:
                info = {}
            if info:
                ok += 1
            entry["profile"] = {
                "name": info.get("longName") or info.get("shortName") or tk,
                "exchange": info.get("exchange"),
                "sector": info.get("sector"), "industry": info.get("industry"),
                "summary": info.get("longBusinessSummary"),
                "country": info.get("country"), "employees": info.get("fullTimeEmployees"),
                "website": info.get("website"),
                "forward_pe": info.get("forwardPE"),
                "div_yield": info.get("dividendYield"),
                "recommendation": info.get("recommendationKey"),
                "target_mean": info.get("targetMeanPrice"),
            }
            entry["quote"] = {
                "last": info.get("currentPrice") or info.get("regularMarketPrice"),
                "prev": info.get("previousClose") or info.get("regularMarketPreviousClose"),
                "mcap_B": round(info.get("marketCap") / 1e9, 2) if info.get("marketCap") else None,
                "volume": info.get("volume") or info.get("regularMarketVolume"),
            }
            entry["range52"] = {"low": info.get("fiftyTwoWeekLow"), "high": info.get("fiftyTwoWeekHigh")}
            entry["pe"] = info.get("trailingPE")

            # NOTE: financials deliberately NOT pulled here. The committed
            # macroflow_fundamentals_quarterly.csv has 16 metrics per quarter vs
            # the 2 this endpoint returns, covers more tickers, and costs no
            # network. write_charts() embeds it into each chart file.

            try:
                rec = t.recommendations
                if rec is not None and len(rec) > 0:
                    r = rec.iloc[0]
                    entry["ratings"] = {
                        "strong_buy": int(r.get("strongBuy", 0) or 0),
                        "buy": int(r.get("buy", 0) or 0),
                        "hold": int(r.get("hold", 0) or 0),
                        "sell": int(r.get("sell", 0) or 0),
                        "strong_sell": int(r.get("strongSell", 0) or 0),
                    }
            except Exception:
                pass

            try:
                cal = t.calendar
                if isinstance(cal, dict):
                    ed = cal.get("Earnings Date")
                    if isinstance(ed, list) and ed:
                        ed = ed[0]
                    if ed is not None:
                        entry["earnings"]["next_date"] = ed.strftime("%Y-%m-%d") if hasattr(ed, "strftime") else str(ed)[:10]
            except Exception:
                pass

            out[tk] = entry
            if idx % 25 == 0:
                print(f"[research]   {idx}/{len(tickers)} ({ok} with info)")
            time.sleep(0.6)
        except Exception:
            out[tk] = entry
            continue

    write_json("research_data", {"asof": _now(), "tickers": out,
                                 "meta": {"pulled": len(out), "with_info": ok}})
    print(f"[research] done: {len(out)} enriched ({ok} with info)")
    return out


def run_macro_series_daily():
    """
    outputs/macro_series.json at DAILY cadence.

    The brief compares "since yesterday" and "since last Friday's close", but
    macro_series was built from macro_weekly - rows dated every Monday. Both
    comparisons therefore read the same two weekly rows, which is why the daily
    and weekly blocks printed identical numbers and why "last week's close"
    resolved to a Monday (Jul 27) instead of a Friday (Jul 31).

    The regime engine still runs weekly. Only the SERIES the brief reads is
    daily. Yield and credit series stay weekly from FRED and are forward-filled.
    """
    import os, json
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[macroday] yfinance unavailable ({e}) - keeping previous series")
        return None

    SYMS = {"spx": "^GSPC", "ndx": "^IXIC", "dow": "^DJI", "rut": "^RUT",
            "vix": "^VIX", "wti": "CL=F", "gold": "GC=F", "dxy": "DX-Y.NYB",
            "tnx": "^TNX", "btc": "BTC-USD",
            # USDJPY: the carry trade's funding leg and the cleanest read on BoJ vs Fed policy
            # divergence. A sharp yen rally has unwound leveraged positioning twice in two years,
            # so it belongs on the board rather than in the operator's head.
            "usdjpy": "JPY=X"}
    period = os.environ.get("MACRO_DAILY_PERIOD", "1y")
    cols = {}
    for key, sym in SYMS.items():
        try:
            df = yf.download(sym, period=period, interval="1d",
                             auto_adjust=True, progress=False)
            if df is None or len(df) == 0:
                continue
            close = df["Close"]
            if hasattr(close, "columns"):
                close = close.iloc[:, 0]
            cols[key] = {str(d)[:10]: float(v) for d, v in close.dropna().items()}
        except Exception as e:
            print(f"[macroday] {sym}: {e}")

    if "spx" not in cols or len(cols["spx"]) < 30:
        print("[macroday] no usable SPX history - keeping previous series")
        return None

    # ---- carry any symbol Yahoo refused, PER SYMBOL --------------------------
    # The guard above is all-or-nothing on SPX only. A run where SPX returns
    # and ^DJI / ^RUT / DX-Y.NYB / ^TNX / BTC-USD do not still reaches the
    # write below, and the write only emits keys present in `cols` - so five
    # missing fetches silently replaced a complete macro_series.json with a
    # partial one, and five asset cards went to "No data yet". Losing a fetch
    # is normal; losing yesterday's data because of it is not.
    prior = {}
    try:
        _p = json.load(open(os.path.join(OUTPUTS_DIR, "macro_series.json")))
        for _r in (_p.get("series") or []):
            _d = (_r or {}).get("date")
            if not _d:
                continue
            for _k in SYMS:
                if _r.get(_k) is not None:
                    prior.setdefault(_k, {})[_d[:10]] = float(_r[_k])
    except Exception as e:
        print(f"[macroday] no previous series to carry from ({e})")

    fetched = sorted(k for k in SYMS if cols.get(k))
    carried, lost = [], []
    for k in SYMS:
        if cols.get(k):
            continue
        if prior.get(k):
            cols[k] = prior[k]
            carried.append(f"{k}({len(prior[k])}d)")
        else:
            lost.append(k)
    print(f"[macroday] fetched {len(fetched)}/{len(SYMS)}: {', '.join(fetched)}")
    if carried:
        print(f"[macroday] CARRIED FORWARD (Yahoo returned nothing): {', '.join(carried)}")
    if lost:
        print(f"[macroday] NO DATA AT ALL, no history to carry: {', '.join(lost)}")

    # carry the weekly-only fields forward onto each trading day
    weekly = {}
    for fname in ("macro_series_weekly.json", "macro_series.json"):
        try:
            prev = json.load(open(os.path.join(OUTPUTS_DIR, fname)))
        except Exception:
            continue
        rows = prev if isinstance(prev, list) else (prev.get("series") or [])
        # skip a file that is already the daily one we are about to replace
        if (prev if isinstance(prev, dict) else {}).get("cadence") == "daily":
            continue
        for r in rows:
            if isinstance(r, dict) and r.get("date"):
                weekly[r["date"][:10]] = r
        if weekly:
            break
    carry_keys = ("us02", "real10", "hy", "cpi_yoy")

    dates = sorted(cols["spx"])
    # Daily FRED for the three series that actually move every day. The weekly file stays as the
    # fallback, and `daily_fred` records which source each row used so a brief can tell whether
    # "unchanged" means unchanged or merely uncarried.
    _fstart = dates[0] if dates else None
    FRED_D = {}
    if _fstart:
        for _k, _sid in (("us02", "DGS2"), ("real10", "DFII10"), ("hy", "BAMLH0A0HYM2")):
            got = _fred_daily(_sid, _fstart)
            if got:
                FRED_D[_k] = got
        print(f"[macro] daily FRED: {', '.join(sorted(FRED_D)) or 'none (weekly carry-forward in use)'}")
    wkeys = sorted(weekly)
    out, carry = [], {}
    for d in dates:
        row = {"date": d}
        for k in SYMS:
            v = cols.get(k, {}).get(d)
            if v is not None:
                row[k] = round(v, 4)
        if "tnx" in row:
            # ^TNX is already quoted in percent (4.76 = 4.76%). The /10 here produced 0.476 and
            # made us10 a decade wrong; nothing downstream should use it, but it was published.
            row["us10"] = round(row["tnx"], 3)
        # weekly rows are dated Mondays; a trading day rarely matches exactly,
        # so take the most recent weekly row on or before this date
        for wd in wkeys:
            if wd > d:
                break
            w = weekly[wd]
            for k in carry_keys:
                if w.get(k) is not None:
                    carry[k] = w[k]
        for k, v in carry.items():
            row.setdefault(k, v)
        # a true daily observation beats a carried weekly one
        for k, m in FRED_D.items():
            v = m.get(d)
            if v is None:                      # FRED skips holidays: take the latest on or before
                _onb = [dd for dd in m if dd <= d]   # (was named `prior`: it shadowed the carry-forward dict
                v = m[max(_onb)] if _onb else None   #  and crashed the step at `prior.keys()` every run)
            if v is not None:
                row[k] = v
        out.append(row)

    out = out[-260:]
    have = {k for k in SYMS if any(k in r for r in out)}
    if prior and len(have) < len(prior.keys() | set()):
        print(f"[macroday] WARNING: writing {len(have)} symbols where the previous "
              f"file had {len(prior)} - missing {sorted(set(prior) - have)}")
    write_json("macro_series", {"asof": _now(), "days": len(out),
                                "cadence": "daily", "series": out,
                                "symbols_fetched": fetched, "symbols_carried": carried,
                                "symbols_missing": lost})
    print(f"[macroday] {len(out)} DAILY rows, {out[0]['date']} -> {out[-1]['date']}")
    return len(out)


# ============================================================
# MACRO DAILY OHLC — one chart, six instruments
#
# spx_daily.json stays exactly as it is (the Edition and the gamma overlay
# read it). This writes the SAME shape for the other macro instruments so the
# Markets chart can switch between them without changing its renderer.
#
# Candles need OHLC. Five instruments have it from Yahoo. The credit spread
# does NOT — FRED publishes one number per day — so it is written as a LINE
# and labelled as one rather than faked into four identical values.
# ============================================================
MACRO_DAILY_INSTRUMENTS = [
    # key      yahoo/fred     label                    kind
    ("SPX",   "^GSPC",  "S&P 500",                  "candles"),
    ("NDX",   "^IXIC",  "Nasdaq Composite",         "candles"),
    ("DOW",   "^DJI",   "Dow Jones Industrial",     "candles"),
    ("RUT",   "^RUT",   "Russell 2000",             "candles"),
    ("GOLD",  "GC=F",   "Gold (front future)",      "candles"),
    ("OIL",   "CL=F",   "WTI crude (front future)", "candles"),
    ("DXY",   "DX-Y.NYB", "Dollar index",           "candles"),
    ("BTC",   "BTC-USD", "Bitcoin",                 "candles"),
    ("US10Y", "^TNX",   "US 10Y yield",             "candles"),
    ("TLT",   "TLT",    "Bonds · 20yr Treasury",    "candles"),
    ("HYOAS", "BAMLH0A0HYM2", "Credit spread · HY OAS", "line"),
]

# Yahoo's ^TNX quotes the 10-year at 10x the yield (43.2 == 4.32%).
# Scale is applied at ingest so every bar downstream is already in
# human units — including bars backfilled by _yf_fill_last.
MACRO_SCALE = {"US10Y": 0.1}


def run_macro_daily(period="1y"):
    """Publish outputs/macro_daily.json: daily bars for every macro instrument."""
    import os as _os
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[macrod] yfinance unavailable: {e} — keeping previous file")
        return None

    instruments, problems = {}, []
    for key, sym, label, kind in MACRO_DAILY_INSTRUMENTS:
        if kind == "line":
            continue
        sc = MACRO_SCALE.get(key, 1.0)
        try:
            df = yf.download(sym, period=period, interval="1d",
                             auto_adjust=False, progress=False)
            if df is None or len(df) == 0:
                problems.append(f"{key}: empty pull")
                continue

            def col(name):
                c = df[name]
                if hasattr(c, "columns"):
                    c = c.iloc[:, 0]
                return c

            o, h, l, cl, v = (col("Open"), col("High"), col("Low"),
                              col("Close"), col("Volume"))
            bars = []
            for d in df.index:
                def g(series, nd=2):
                    try:
                        return round(float(series.loc[d]) * sc, nd)
                    except Exception:
                        return None
                cv = g(cl)
                if cv is None:
                    continue
                # a rate-limited pull returns a row with NaN close; keeping it
                # produced a hole in the chart AND invalid JSON downstream
                import math as _m
                if isinstance(cv, float) and (_m.isnan(cv) or _m.isinf(cv)):
                    continue
                try:
                    ds = d.strftime("%Y-%m-%d")
                except AttributeError:
                    ds = str(d)[:10]
                try:
                    vv = int(float(v.loc[d]))
                except Exception:
                    vv = None
                bars.append({"date": ds, "o": g(o), "h": g(h), "l": g(l),
                             "c": cv, "v": vv})
            if len(bars) < 30:
                problems.append(f"{key}: only {len(bars)} bars")
                continue
            bars = _yf_fill_last(sym, bars, scale=sc)
            instruments[key] = {"label": label, "kind": "candles",
                                "symbol": sym, "bars": bars,
                                "asof": bars[-1]["date"]}
            print(f"[macrod] {key:6} {len(bars):4} bars  last {bars[-1]['date']} "
                  f"{bars[-1]['c']}")
        except Exception as e:
            problems.append(f"{key}: {e}")

    # ---- credit spread: read the HY OAS the daily macro series already carries.
    # fred() lives INSIDE run_macro(), so it cannot be called from here, and
    # re-fetching the same series twice per run would be waste. macro_series
    # forward-fills it from FRED's weekly release — which is exactly why it is
    # drawn as a LINE and never as candles.
    try:
        import json as _json
        rows = []
        try:
            ms = _json.load(open(_os.path.join(OUTPUTS_DIR, "macro_series.json")))
            for r in (ms.get("series") or []):
                v = r.get("hy")
                if v is None or not r.get("date"):
                    continue
                rows.append({"date": str(r["date"])[:10], "c": round(float(v), 2)})
        except FileNotFoundError:
            problems.append("HYOAS: macro_series.json not written yet")
        rows = rows[-400:]
        if len(rows) >= 30:
            instruments["HYOAS"] = {
                "label": "Credit spread · HY OAS", "kind": "line",
                "symbol": "BAMLH0A0HYM2", "bars": rows,
                "asof": rows[-1]["date"],
                "note": "FRED HY OAS, forward-filled from the weekly release — "
                        "drawn as a line, not candles."}
            print(f"[macrod] HYOAS  {len(rows):4} points last {rows[-1]['date']} "
                  f"{rows[-1]['c']}%")
        else:
            problems.append(f"HYOAS: only {len(rows)} points")
    except Exception as e:
        problems.append(f"HYOAS: {e}")

    if not instruments:
        print("[macrod] nothing fetched — keeping previous macro_daily.json")
        return None
    for p in problems:
        print(f"[macrod] MISSING {p}")

    def _validate_macro_daily(res):
        probs = []
        n = len((res or {}).get("instruments") or {})
        if n < 3:
            probs.append(f"only {n} instruments fetched (<3) — pull likely broken")
        return probs

    write_json_guarded("macro_daily", {
        "asof": _now(), "count": len(instruments),
        "order": [k for k, _s, _l, _t in MACRO_DAILY_INSTRUMENTS
                  if k in instruments],
        "missing": problems,
        "instruments": instruments}, _validate_macro_daily)
    return len(instruments)


def _yf_fill_last(sym, bars, tries=3, pause=4.0, scale=1.0):
    """
    Yahoo under load returns the NEWEST bar as NaN. That single bad value
    cascades: the bar is dropped, the board shows the prior session, and the
    GEX spot (which reads the spx_daily close) goes NaN so flip and walls come
    back None. Re-ask for just the last few days until a real close appears.
    Returns the possibly-extended bar list. Never raises.
    """
    import time, math
    try:
        import yfinance as yf
    except Exception:
        return bars
    have = set(b.get("date") for b in bars)
    # Gate: only re-ask when the newest bar is genuinely stale — i.e. older
    # than the last weekday. A fresh series skips the extra call entirely, so
    # a healthy run pays nothing and a throttled one gets its retries.
    try:
        import datetime as _dt
        _today = _dt.date.today()
        _last_wd = _today - _dt.timedelta(days=1)
        while _last_wd.weekday() >= 5:
            _last_wd -= _dt.timedelta(days=1)
        _newest = max(have) if have else ""
        if _newest >= _last_wd.isoformat():
            return bars                          # already current
    except Exception:
        pass
    for attempt in range(tries):
        try:
            d = yf.download(sym, period="5d", interval="1d",
                            auto_adjust=False, progress=False)
            if d is None or len(d) == 0:
                time.sleep(pause); continue

            def c(n):
                x = d[n]
                return x.iloc[:, 0] if hasattr(x, "columns") else x

            o, h, l, cl, v = c("Open"), c("High"), c("Low"), c("Close"), c("Volume")
            added = 0
            cutoff = _closed_cutoff()
            for ts in d.index:
                try:
                    ds = ts.strftime("%Y-%m-%d")
                except AttributeError:
                    ds = str(ts)[:10]
                if ds in have or ds > cutoff:
                    continue
                try:
                    cv = float(cl.loc[ts]) * scale
                except Exception:
                    continue
                if math.isnan(cv) or math.isinf(cv):
                    continue
                def g(s):
                    try:
                        x = float(s.loc[ts]) * scale
                        return None if (math.isnan(x) or math.isinf(x)) else round(x, 2)
                    except Exception:
                        return None
                try:
                    vv = int(float(v.loc[ts]))
                except Exception:
                    vv = None
                bars.append({"date": ds, "o": g(o), "h": g(h), "l": g(l),
                             "c": round(cv, 2), "v": vv})
                have.add(ds); added += 1
            if added:
                bars.sort(key=lambda b: b["date"])
                print(f"[yf] {sym}: recovered {added} bar(s) on retry "
                      f"{attempt + 1} -> now through {bars[-1]['date']}")
                return bars
        except Exception as e:
            print(f"[yf] {sym} retry {attempt + 1} failed: {e}")
        time.sleep(pause)
    if bars:
        print(f"[yf] {sym}: newest bar still {bars[-1]['date']} after {tries} "
              f"retries \u2014 Yahoo is throttling; downstream will use it as-is")
    return bars


def run_spx_daily(period="1y"):
    """Pull ~1yr of SPX daily OHLC+volume and write spx_daily.json."""
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[spx_daily] yfinance unavailable: {e}")
        return None
    try:
        df = yf.download("^GSPC", period=period, interval="1d",
                         auto_adjust=False, progress=False)
        if df is None or len(df) == 0:
            print("[spx_daily] empty pull (Yahoo issue); skipping")
            return None
        # flatten possible multiindex columns
        def col(name):
            c = df[name]
            if hasattr(c, "columns"):
                c = c.iloc[:, 0]
            return c
        o, h, l, cl, v = (col("Open"), col("High"), col("Low"),
                          col("Close"), col("Volume"))
        _spx_cutoff = _closed_cutoff()
        bars = []
        for d in df.index:
            def g(series):
                try:
                    val = float(series.loc[d])
                    import math as _m
                    if _m.isnan(val) or _m.isinf(val):
                        return None          # rate-limited / partial bar
                    return round(val, 2)
                except Exception:
                    return None
            def gd(dt):
                try: return dt.strftime("%Y-%m-%d")
                except AttributeError: return str(dt)[:10]
            ov, hv, lv, cv = g(o), g(h), g(l), g(cl)
            try: vv = int(float(v.loc[d]))
            except Exception: vv = None
            if cv is None or gd(d) > _spx_cutoff:
                continue
            bars.append({"date": gd(d), "o": ov, "h": hv, "l": lv, "c": cv, "v": vv})
        write_json_guarded("spx_daily", {"symbol": "SPX", "bars": bars,
                                         "asof": bars[-1]["date"] if bars else None},
                           _validate_spx)
        bars = _yf_fill_last("^GSPC", bars)
        print(f"[spx_daily] wrote outputs/spx_daily.json ({len(bars)} daily bars, "
              f"through {bars[-1]['date'] if bars else 'n/a'})")
        return bars
    except Exception as e:
        print(f"[spx_daily] failed: {e}")
        return None


# ============================================================
# GEX DATA FETCH — CBOE delayed SPX chain (briefing PDF takes precedence)
# Kept SEPARATE from gex_engine so we can change the source without touching the math.
# ============================================================
# SPY x10 proxy REMOVED 7 Aug 2026. fetch_gex_chain_yfinance() and run_gex()
# lived here. They were deleted rather than deprecated because a dead code path
# that still runs on failure is how the wrong number reaches the screen.
# Sources are now: committed briefing PDF, then CBOE. Nothing else.




# ============================================================
# STOCK DATA FETCH — the heavy one. Needs universe + weekly history + fundamentals.
# This is where the automated pipeline meets reality (see notes in run_stocks).
# ============================================================
_UNIVERSE_SLICE_LOGGED = set()


def load_universe_from_csv(path="universe.csv", markets=("US",), asset_types=("stock",)):
    """Load ticker -> {sector, industry, market_cap, name, ...} from a committed CSV.
    PROVENANCE (B4, closed 2026-07-20): sector/industry labels are exported
    from TradingView and confirmed correct by Gabriel. The industry gate (T3)
    is load-bearing; if the universe is ever re-exported from a different
    source, re-confirm the label taxonomy before trusting Layer 2.

    UNIVERSE v3 (2026-08-26): one file now carries US stocks, EU stocks and
    ETFs (columns asset_type / market / cap_primary / currency / isin ... after
    the original four). The defaults select US stocks only, so every existing
    caller - the ledger, the charts, the indices, the smart-money joins -
    behaves exactly as before. EU names and ETFs are opt-in per caller:
    markets=("US","EU"), asset_types=("stock","etf"). run_stocks asks for them
    and scores them as separate books (see _score_ext_books). A file without
    the new columns (the old 4-column universe) loads exactly as it always did.

    cap_primary: 1 on an issuer's primary line, 0 on a second share class
    (GOOG next to GOOGL, FOX next to FOXA, an ETF's Dist class next to its Acc
    class). market_cap stays the true issuer cap on EVERY line - the
    tradability gate and mcap_B display are unchanged - while the cap-weighted
    index builders take their weight from _cap_weight(), which is 0 on a
    secondary line. That is what stops Alphabet counting twice.
    """
    import csv, os
    if not os.path.exists(path):
        # the repo has shipped this file under a few names over time; try them
        # all before giving up, and never fail silently.
        for alt in ("universe.csv", "universe_2.csv", "macroflow_universe.csv",
                    "outputs/universe.csv"):
            if os.path.exists(alt):
                path = alt
                break
        else:
            print(f"[universe] WARNING: no universe CSV found (looked for "
                  f"universe.csv, universe_2.csv, macroflow_universe.csv). "
                  f"Ticker filters that depend on it will be DISABLED.")
            return {}
    uni, outside = {}, 0
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            try:
                market = (row.get("market") or "US").strip() or "US"
                atype = (row.get("asset_type") or "stock").strip() or "stock"
                if market not in markets or atype not in asset_types:
                    outside += 1
                    continue
                uni[row["ticker"]] = {
                    "sector": row.get("sector", "") or "",
                    "industry": row.get("industry", "") or "",
                    "market_cap": float(row.get("market_cap") or 0),
                    "name": row.get("name", "") or row.get("longName", "") or "",
                    "cap_primary": str(row.get("cap_primary", "1") or "1").strip() != "0",
                    "primary_ticker": (row.get("primary_ticker") or "").strip(),
                    "market": market, "asset_type": atype,
                    "currency": (row.get("currency") or "USD").strip() or "USD",
                    "exchange": (row.get("exchange") or "").strip(),
                    "isin": (row.get("isin") or "").strip(),
                    "country": (row.get("country") or "").strip(),
                    "expense": (row.get("expense_ratio") or "").strip() or None,
                    "focus": " \u00b7 ".join(x for x in ((row.get("etf_asset_class") or "").strip(),
                                                        (row.get("etf_focus") or "").strip()) if x),
                    "expense": float(row.get("expense_ratio") or 0) or None,
                }
            except Exception:
                continue
    if outside and (path, markets, asset_types) not in _UNIVERSE_SLICE_LOGGED:
        _UNIVERSE_SLICE_LOGGED.add((path, markets, asset_types))   # once per run, not once per caller
        print(f"[universe] {len(uni)} rows loaded from {path}; {outside} rows outside "
              f"markets={list(markets)} asset_types={list(asset_types)} left for their own engines")

    # ---- overrides ---------------------------------------------------------
    # universe.csv is rebuilt upstream in Colab, so a hand-edit there is lost
    # on the next export. This file is committed separately and merged on every
    # load, which is why the repair survives.
    #
    # WHY IT EXISTS (2026-08-24): PLTR, UBER, SNOW and MSTR were absent from a
    # 2,893-row universe despite being large, liquid US primary listings.
    # SNOW is the one that matters - it is Gabriel's two largest winners, so
    # the screener could never have surfaced the best trades in the book.
    # Overrides restore sector/industry/market_cap ONLY. They do not create
    # weekly bars, so the five gates still cannot run on a name until
    # stock_weekly.csv carries it; run_universe_gaps() reports that separately.
    import os as _os
    ov = "universe_overrides.csv"
    if _os.path.exists(ov):
        added = 0
        try:
            with open(ov) as f:
                for row in csv.DictReader(f):
                    tk = (row.get("ticker") or "").strip().upper()
                    if not tk:
                        continue
                    if tk in uni:
                        continue          # the export wins; overrides only fill gaps
                    uni[tk] = {"sector": (row.get("sector") or "").strip(),
                               "industry": (row.get("industry") or "").strip(),
                               "market_cap": float(row.get("market_cap") or 0),
                               "name": (row.get("name") or "").strip(),
                               "cap_primary": True, "primary_ticker": "", "market": "US",
                               "asset_type": "stock", "currency": "USD", "exchange": "",
                               "isin": "", "focus": ""}
                    added += 1
            if added:
                print(f"[universe] {ov}: filled {added} gap(s) the export missed")
        except Exception as e:
            print(f"[universe] {ov} unreadable: {e}")
    return uni


def run_universe_gaps():
    """
    Name every ticker Phoenix already cares about that the universe does not
    know, and say which capability each gap costs. Writes outputs/universe_gaps.json.

    Two different gaps, two different fixes:
      no_universe_row  -> sector/industry/cap missing. Fixable here, via
                          universe_overrides.csv.
      no_weekly_bars   -> the five gates (trend200/trend50/industry/near_high/
                          stage2) run on WEEKLY closes and cannot be computed.
                          Only the upstream stock_weekly.csv build can fix this.
    """
    import json, os
    from datetime import datetime, timezone

    uni = load_universe_from_csv()
    wk = load_weekly_from_csv()
    care, why = {}, {}

    def note(tk, reason):
        tk = (tk or "").strip().upper()
        if not tk:
            return
        care[tk] = True
        why.setdefault(tk, set()).add(reason)

    for t in (_research_tickers() or []):
        note(t, "research report")
    try:
        for t in (_held_and_planned_tickers() or []):
            note(t, "traded or planned")
    except Exception:
        pass
    for t in (GEX_UNIVERSE.get("seed") or []):
        note(t, "GEX seed")

    rows = []
    for tk in sorted(care):
        in_uni, n_wk = tk in uni, len(wk.get(tk) or [])
        if in_uni and n_wk:
            continue
        rows.append({"ticker": tk, "because": sorted(why[tk]),
                     "in_universe": in_uni, "weekly_bars": n_wk,
                     "gap": ("no_universe_row" if not in_uni else "no_weekly_bars"),
                     "costs": ("sector, industry, market cap, and the industry gate"
                               if not in_uni else
                               "all five gates - they are computed on weekly closes")})

    payload = {"schema": "phoenix-universe-gaps/1",
               "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "universe_rows": len(uni), "weekly_tickers": len(wk),
               "checked": len(care), "gaps": len(rows), "rows": rows}
    print(f"[unigaps] checked {len(care)} tickers Phoenix cares about - {len(rows)} gap(s)")
    for r in rows:
        print(f"[unigaps]   {r['ticker']:6s} {r['gap']:16s} ({', '.join(r['because'])})")
    write_json("universe_gaps", payload)
    return payload


def load_weekly_from_csv(path="stock_weekly.csv"):
    """Load {ticker: [(date, close, volume), ...]} from a committed CSV."""
    import csv, os
    from collections import defaultdict
    if not os.path.exists(path):
        return {}
    data = defaultdict(list)
    with open(path) as f:
        for row in csv.DictReader(f):
            try:
                data[row["ticker"]].append((row["date"], float(row["close"]), float(row["volume"])))
            except Exception:
                continue
    for tk in data:
        data[tk].sort()
    return dict(data)

def load_daily_from_csv(path="stock_daily.csv"):
    """
    Load {ticker: [(date, close), ...]} from the committed daily CSV.

    Searches the plain file, the gzipped twin, and a couple of places the file
    commonly lands by accident. When nothing is found it LISTS what is actually
    in the working directory — a silent {} here is what made the chart fall
    back to the 2-day log while the CSV sat somewhere unexpected.
    """
    import csv, os, gzip, io
    from collections import defaultdict
    # Name-agnostic discovery. iOS Files rewrites extensions on rename, so the
    # same data legitimately arrives as stock_daily.csv, stock_daily.csv.gz,
    # stock_daily.gz.csv, stock_daily.gz, or "stock_daily (1).csv". Content is
    # sniffed below, so the NAME only has to get us to the right file.
    import glob as _glob
    stem = os.path.basename(path).rsplit(".", 1)[0]        # "stock_daily"
    cands = []
    for d in ("", "data", OUTPUTS_DIR):
        for pat in (stem + ".*", stem + "*.csv", stem + "*.gz"):
            cands += _glob.glob(os.path.join(d, pat) if d else pat)
    # exact names first, then anything else; de-duplicate, keep order
    pref = [path + ".gz", path, path + ".gz.csv", stem + ".gz"]
    ordered, seen_p = [], set()
    for c in pref + sorted(cands):
        if c not in seen_p and os.path.exists(c) and os.path.isfile(c):
            seen_p.add(c)
            ordered.append(c)
    found = ordered[0] if ordered else None
    if len(ordered) > 1:
        print(f"[daily] {len(ordered)} candidate files found {ordered} — "
              f"using {found}")
    if not found:
        print(f"[daily] {path}[.gz] NOT FOUND. cwd={os.getcwd()}")
        try:
            here = sorted(os.listdir("."))
            csvs = [f for f in here if f.lower().endswith((".csv", ".csv.gz"))]
            print(f"[daily] CSV-ish files in the repo root: {csvs or 'NONE'}")
            near = [f for f in here if "daily" in f.lower() or "stock" in f.lower()]
            if near:
                print(f"[daily] files matching stock/daily: {near}")
        except Exception as e:
            print(f"[daily] could not list cwd: {e}")
        return {}
    # Sniff the MAGIC BYTES, do not trust the extension. iPad downloads and
    # GitHub uploads routinely drop the .gz, leaving gzip data in a file called
    # stock_daily.csv — which then parses as binary garbage and yields nothing.
    # 1f 8b is gzip; anything else is read as text.
    with open(found, "rb") as _probe:
        magic = _probe.read(2)
    is_gz = (magic == b"\x1f\x8b")
    if is_gz:
        fh = io.TextIOWrapper(gzip.open(found, "rb"), encoding="utf-8")
    else:
        fh = open(found, encoding="utf-8", errors="replace")
    label = "gzipped" if is_gz else "plain"
    if is_gz and not found.endswith(".gz"):
        print(f"[daily] NOTE: {found} is gzip data with a .csv name — reading it "
              f"as gzip anyway (rename it to {found}.gz when convenient)")
    print(f"[daily] reading {found} ({os.path.getsize(found)/1e6:.1f} MB, {label})")
    data = defaultdict(list)
    bad_rows = 0
    with fh as f:
        rd = csv.DictReader(f)
        cols = [c.strip().lower() for c in (rd.fieldnames or [])]
        if not {"ticker", "date", "close"} <= set(cols):
            print(f"[daily] WRONG COLUMNS: got {rd.fieldnames}, need ticker,date,close")
            return {}
        for row in rd:
            try:
                data[row["ticker"]].append((row["date"], float(row["close"])))
            except Exception:
                bad_rows += 1
                continue
    if bad_rows:
        print(f"[daily] {bad_rows} unparseable rows skipped")
    for tk in data:
        data[tk].sort()
    return dict(data)

def load_shares_outstanding(path="shares_outstanding.csv"):
    """
    {ticker: shares} from the committed file (tools/build_stock_daily.ipynb
    emits it alongside stock_daily.csv). Optional — see refresh_universe_caps
    for what happens without it.
    """
    import csv, os
    if not os.path.exists(path):
        return {}
    out = {}
    with open(path) as f:
        for row in csv.DictReader(f):
            try:
                sh = float(row["shares"])
                if sh > 0:
                    out[row["ticker"]] = sh
            except Exception:
                continue
    return out


def refresh_universe_caps(universe, closes, shares=None):
    """
    Recompute market cap from the LATEST committed close, every run. PURE.

    universe.csv ships a market cap with no date on it. Left alone it goes
    stale between exports, and every cap-weighted number downstream — sector
    and industry indices, the tradability gate — quietly drifts with it.

    With shares_outstanding.csv:  mcap = shares x latest close. Exact.
    Without it:                   shares are IMPLIED as mcap / latest close,
                                  which leaves today's cap unchanged but still
                                  gives every past session a real weight (see
                                  compute_rotation_series_daily). Labelled
                                  'implied' so nobody mistakes it for measured.

    Returns (new_universe, report).
    """
    shares = shares or {}
    out, rep = {}, {"source": "shares_outstanding.csv" if shares else "implied",
                    "measured": 0, "implied": 0, "unchanged": 0,
                    "rejected": 0, "rejected_names": [],
                    "inconsistent": 0, "inconsistent_names": [],
                    "moved_5pct": 0, "biggest": []}
    moves = []
    for tk, info in universe.items():
        rows = closes.get(tk) or []
        last = rows[-1][1] if rows else None
        old = float(info.get("market_cap") or 0)
        new_info = dict(info)
        if last and last > 0:
            sh = shares.get(tk)
            if sh:
                new = sh * last
                pct = ((new / old - 1) * 100) if old > 0 else None
                # PLAUSIBILITY TEST (primary). If the universe cap is merely
                # stale, then cap/shares must equal this ticker's price on SOME
                # day in the window. When it lands outside the whole year's
                # range, the cap and the share count are describing different
                # things — ADR ratios (ordinary shares vs ADSs), preferreds and
                # closed-end funds are the usual culprits. Measured on the real
                # 16 Aug file: 2,437 of 2,514 pass, 77 fail. Those 77 would
                # otherwise enter an industry index at a badly wrong weight.
                bad_shares = False
                if old > 0 and rows:
                    px = [c for _d, c in rows if c and c > 0]
                    if px:
                        need = old / sh
                        if not (min(px) * 0.97 <= need <= max(px) * 1.03):
                            bad_shares = True
                if bad_shares:
                    new_info["cap_source"] = "shares_inconsistent"
                    new_info["shares"] = old / last   # implied: consistent by construction
                    rep["inconsistent"] += 1
                    rep["inconsistent_names"].append(
                        {"ticker": tk, "implied_px": round(old / sh, 2),
                         "range": [round(min(px), 2), round(max(px), 2)]})
                # A cap also cannot credibly move >300% between exports.
                elif pct is not None and abs(pct) > 300:
                    new_info["cap_source"] = "rejected_outlier"
                    new_info["shares"] = old / last
                    rep["rejected"] += 1
                    rep["rejected_names"].append({"ticker": tk,
                                                  "pct": round(pct, 1)})
                else:
                    new_info["market_cap"] = new
                    new_info["shares"] = sh
                    new_info["cap_source"] = "measured"
                    rep["measured"] += 1
                    if pct is not None:
                        moves.append((tk, pct))
            elif old > 0:
                new_info["shares"] = old / last     # implied, constant forward
                new_info["cap_source"] = "implied"
                rep["implied"] += 1
            else:
                new_info["cap_source"] = "unknown"
                rep["unchanged"] += 1
        else:
            new_info["cap_source"] = "no_price"
            rep["unchanged"] += 1
        out[tk] = new_info
    moves.sort(key=lambda x: -abs(x[1]))
    rep["moved_5pct"] = sum(1 for _t, m in moves if abs(m) >= 5)
    rep["biggest"] = [{"ticker": t, "pct": round(m, 1)} for t, m in moves[:8]]
    return out, rep


def compute_rotation_series_daily(daily_data, universe, min_members=3):
    """
    Cap-weighted DAILY index per sector and per industry, rebased to 100.

    PURE. Weights DRIFT: each session is weighted by that session's market cap
    (shares x that day's close), not by today's. Static current weights would
    apply a winner's post-run size to its own pre-run returns — the index would
    show a past it never had. Shares come from universe['shares'] (measured or
    implied by refresh_universe_caps) and are held constant across the window;
    a year of buybacks is second-order next to the price move.

    A name counts on a session only if it has both a prior and a current close,
    so a listing that starts mid-window cannot fake a jump.

    Returns (dates, {"sectors": [...], "industries": [...]}).
    """
    from collections import defaultdict

    all_dates = set()
    for _tk, rows in daily_data.items():
        for d, _c in rows:
            all_dates.add(d)
    dates = sorted(all_dates)
    if len(dates) < 2:
        return [], {"sectors": [], "industries": []}

    closes = {tk: dict(rows) for tk, rows in daily_data.items()}
    groups = {"sectors": defaultdict(list), "industries": defaultdict(list)}
    for tk, info in universe.items():
        if tk not in closes or len(closes[tk]) < 2:
            continue
        if not info.get("cap_primary", True):
            continue          # a second share class must not carry the issuer's cap again
        sh = float(info.get("shares") or 0)
        if sh <= 0:
            mc = float(info.get("market_cap") or 0)
            last = closes[tk].get(dates[-1])
            sh = (mc / last) if (mc > 0 and last) else 0.0
        if sh <= 0:
            continue
        if info.get("sector"):
            groups["sectors"][info["sector"]].append((tk, sh))
        if info.get("industry"):
            groups["industries"][info["industry"]].append((tk, sh))

    out = {"sectors": [], "industries": []}
    for bucket, members in groups.items():
        rows = []
        for name, mems in members.items():
            if len(mems) < min_members:
                continue
            lvl, series = 100.0, [100.0]
            for i in range(1, len(dates)):
                d0, d1 = dates[i - 1], dates[i]
                num = wsum = 0.0
                for tk, sh in mems:
                    c0 = closes[tk].get(d0)
                    c1 = closes[tk].get(d1)
                    if not c0 or not c1 or c0 <= 0:
                        continue
                    w = sh * c0          # cap at the START of the session
                    num += (c1 / c0 - 1.0) * w
                    wsum += w
                lvl *= (1 + (num / wsum if wsum else 0.0))
                series.append(round(lvl, 3))
            last_caps = sum(sh * (closes[tk].get(dates[-1]) or 0)
                            for tk, sh in mems)
            rows.append({"name": name, "series": series, "n": len(mems),
                         "mcap_B": round(last_caps / 1e9, 1),
                         "chg": round(series[-1] - 100.0, 2)})
        rows.sort(key=lambda x: -x["chg"])
        out[bucket] = rows
    return dates, out

def load_quarterly_fundamentals(path="macroflow_fundamentals_quarterly.csv"):
    """
    Load the committed quarterly fundamentals. NO NETWORK.

    This file is richer than anything the Yahoo per-ticker endpoint gave us
    (16 metrics vs 2) and covers ~78% of screener candidates instantly, versus
    ~150 names via throttled per-ticker calls.

    Returns {ticker: [quarter_dict, ...]} sorted oldest -> newest, with margins
    and growth derived per quarter.
    """
    import csv, os
    from collections import defaultdict
    if not os.path.exists(path):
        print(f"[fundamentals] {path} not found — financial tiles will be empty")
        return {}

    raw = defaultdict(list)
    with open(path) as f:
        for row in csv.DictReader(f):
            tk = row.get("ticker")
            if tk:
                raw[tk].append(row)

    def num(row, key):
        v = row.get(key)
        if v in (None, "", "None", "nan"):
            return None
        try:
            f = float(v)
            return None if f != f else f
        except (TypeError, ValueError):
            return None

    def pct(n, d):
        if n is None or not d:
            return None
        try:
            return round(n / d * 100, 1)
        except ZeroDivisionError:
            return None

    out = {}
    for tk, rows in raw.items():
        rows.sort(key=lambda r: r.get("quarter_end") or "")
        qs = []
        for r in rows:
            rev = num(r, "revenue")
            ni = num(r, "net_income")
            gp = num(r, "gross_profit")
            oi = num(r, "operating_income")
            eb = num(r, "ebitda")
            fcf = num(r, "free_cash_flow")
            ocf = num(r, "operating_cash_flow")
            eq = num(r, "total_equity")
            debt = num(r, "total_debt")
            ca = num(r, "current_assets")
            cl = num(r, "current_liabilities")
            qs.append({
                "q": (r.get("quarter_end") or "")[:10],
                "revenue_B": round(rev / 1e9, 3) if rev is not None else None,
                "net_income_B": round(ni / 1e9, 3) if ni is not None else None,
                "ebitda_B": round(eb / 1e9, 3) if eb is not None else None,
                "fcf_B": round(fcf / 1e9, 3) if fcf is not None else None,
                "ocf_B": round(ocf / 1e9, 3) if ocf is not None else None,
                "net_margin": pct(ni, rev),
                "gross_margin": pct(gp, rev),
                "op_margin": pct(oi, rev),
                "ebitda_margin": pct(eb, rev),
                "fcf_margin": pct(fcf, rev),
                "roe": pct(ni, eq),
                "debt_equity": round(debt / eq, 2) if (debt is not None and eq) else None,
                "current_ratio": round(ca / cl, 2) if (ca is not None and cl) else None,
                "_rev": rev,
            })
        # growth: QoQ from the previous quarter, YoY from 4 quarters back
        for idx, q in enumerate(qs):
            rev = q.pop("_rev", None)
            if rev is None:
                q["rev_qoq"] = q["rev_yoy"] = None
                continue
            prev = qs[idx - 1].get("revenue_B") if idx >= 1 else None
            q["rev_qoq"] = round((rev / 1e9 / prev - 1) * 100, 1) if prev else None
            yr = qs[idx - 4].get("revenue_B") if idx >= 4 else None
            q["rev_yoy"] = round((rev / 1e9 / yr - 1) * 100, 1) if yr else None
        out[tk] = qs

    nq = sum(len(v) for v in out.values())
    print(f"[fundamentals] loaded {len(out)} tickers, {nq} quarters from {path} (no network)")
    return out


def load_fundamentals_from_csv(path="fundamentals.csv"):
    """Load {ticker: {rev_yoy, net_margin, roe, fcf_positive}} — pre-computed latest quarter."""
    import csv, os
    if not os.path.exists(path):
        return {}
    f = {}
    with open(path) as fh:
        for row in csv.DictReader(fh):
            try:
                f[row["ticker"]] = {
                    "rev_yoy": float(row["rev_yoy"]) if row.get("rev_yoy") else None,
                    "net_margin": float(row["net_margin"]) if row.get("net_margin") else None,
                    "roe": float(row["roe"]) if row.get("roe") else None,
                    "fcf_positive": row.get("fcf_positive", "").lower() in ("1", "true", "yes"),
                }
            except Exception:
                continue
    return f

def _merge_daily_into_weekly(weekly, daily_bars):
    """
    Merge the newest daily bars onto the static weekly history IN MEMORY.
    weekly:      {ticker: [(date, close, vol), ...]} the 2-yr static history
    daily_bars:  {ticker: [(date, close, vol), ...]} recent daily (last few days)
    For each ticker, the current (partial) week's bar is updated to the latest daily close;
    daily volume for the week-so-far is summed and scaled to a full-week equivalent.
    Returns a NEW merged dict (does not mutate inputs).
    """
    from datetime import datetime, timedelta
    from collections import defaultdict

    def monday(dstr):
        dt = datetime.strptime(dstr, "%Y-%m-%d")
        return (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")

    merged = {tk: list(bars) for tk, bars in weekly.items()}
    for tk, dbars in daily_bars.items():
        if not dbars:
            continue
        # group daily by ISO week
        wk = defaultdict(list)
        for d, c, v in dbars:
            wk[monday(d)].append((d, c, v))
        for mon, days in wk.items():
            days.sort()
            close = days[-1][1]
            vol = sum(x[2] for x in days)
            nd = len(days)
            vol_full = vol * (5.0 / nd) if nd < 5 else vol   # scale partial week
            if tk not in merged:
                merged[tk] = []
            # replace existing bar for this week, else append
            replaced = False
            for i, row in enumerate(merged[tk]):
                if row[0] == mon:
                    merged[tk][i] = (mon, round(close, 4), vol_full)
                    replaced = True
                    break
            if not replaced:
                merged[tk].append((mon, round(close, 4), vol_full))
        merged[tk].sort()
    return merged


def _pull_daily_batch(batch, period, out):
    """
    One yf.download call. Appends FULL OHLCV to `out`. Returns tickers that came back.

    out[ticker] = [(date, open, high, low, close, volume), ...]

    We ask for a year rather than 2 days because it costs the SAME number of
    HTTP calls, and it gives us the chart data for free. The screener only
    needs the last couple of bars and just slices them off the end.
    """
    import yfinance as yf
    ok = set()
    try:
        df = yf.download(batch, period=period, interval="1d",
                         group_by="ticker", auto_adjust=True, threads=True, progress=False)
        if df is None or len(df) == 0:
            return ok
        cutoff = _closed_cutoff()            # 23/5: no bar for a session that has not closed
        for t in batch:
            try:
                sub = df if len(batch) == 1 else df[t]
                sub = sub[["Open", "High", "Low", "Close", "Volume"]].dropna(how="all")
                if len(sub) == 0:
                    continue
                rows = []
                for dt, row in sub.iterrows():
                    if dt.strftime("%Y-%m-%d") > cutoff:
                        continue
                    try:
                        c = float(row["Close"])
                        if _isnan(c):
                            continue
                        o = float(row["Open"]);  o = c if _isnan(o) else o
                        h = float(row["High"]);  h = c if _isnan(h) else h
                        lo = float(row["Low"]);  lo = c if _isnan(lo) else lo
                        v = float(row["Volume"]); v = 0.0 if _isnan(v) else v
                        rows.append((dt.strftime("%Y-%m-%d"), round(o, 4), round(h, 4),
                                     round(lo, 4), round(c, 4), v))
                    except Exception:
                        continue
                if rows:
                    out[t] = rows
                    ok.add(t)
                    note_official_close(t, rows[-1][0], rows[-1][4])
            except Exception:
                continue
    except Exception:
        pass
    return ok


def fetch_daily_bars_yfinance(tickers, period="1y"):
    """
    ONE pull that serves BOTH the screener and the charts.

    Returns {ticker: [(date, o, h, l, c, v), ...]} for `period` of daily bars.

    Asking for 1y instead of 2d costs the same number of HTTP calls — Yahoo
    returns a date range per batch either way. The screener slices the last 2
    bars off the end; the chart writer keeps the whole series. This is why
    there's no separate chart-fetching pass any more.

    PARTIAL SUCCESS IS SUCCESS. Yahoo routinely drops a slice of a large batch.
    The original code threw away the whole pull when coverage fell under 80%,
    which silently froze the screener on a stale snapshot. We retry the missing
    names in smaller batches and keep everything we get.

    Returns (bars_dict, unusable_flag, got, failed).
      unusable_flag is True only if coverage is genuinely broken (<25%).
    """
    import time
    out = {}
    total = len(tickers)
    if not total:
        return {}, True, 0, 0

    remaining = list(tickers)
    for attempt, chunk in enumerate((200, 80, 40), start=1):
        if not remaining:
            break
        if attempt > 1:
            print(f"[stocks]   retry pass {attempt}: {len(remaining)} missing, chunk={chunk}")
            time.sleep(2)
        got_this_pass = set()
        for i in range(0, len(remaining), chunk):
            got_this_pass |= _pull_daily_batch(remaining[i:i + chunk], period, out)
        remaining = [t for t in remaining if t not in out]
        if not got_this_pass:
            break

    got = len(out)
    failed = total - got
    cov = got / total if total else 0
    unusable = cov < 0.25
    return out, unusable, got, failed


SECTOR_ETFS = {
    "XLK": "Technology", "XLF": "Financials", "XLV": "Health Care",
    "XLY": "Consumer Discretionary", "XLP": "Consumer Staples",
    "XLE": "Energy", "XLI": "Industrials", "XLB": "Materials",
    "XLU": "Utilities", "XLRE": "Real Estate", "XLC": "Communication Svcs",
}


# FOMC decision dates. Two-day meetings; the date below is the DECISION day.
FOMC_2026 = ["2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
             "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09"]
# BLS CPI release dates, 08:30 ET. Published a year ahead; correct these against
# bls.gov/schedule/news_release/cpi.htm rather than trusting an estimate.
CPI_2026 = ["2026-01-13", "2026-02-11", "2026-03-11", "2026-04-10",
            "2026-05-12", "2026-06-10", "2026-07-14", "2026-08-12",
            "2026-09-11", "2026-10-13", "2026-11-10", "2026-12-10"]


# The other dates an option seller holds through (28 Oct 2026, from the coach's screen). Central banks and
# releases publish their calendars a year ahead: check and extend these each January — a missing date
# silently drops off the options page, it does not raise an error.
NFP_2026 = ["2026-11-06", "2026-12-04"]
FOMC_MINUTES_2026 = ["2026-11-18", "2026-12-30"]
ECB_2026 = ["2026-10-29", "2026-12-17"]
BOJ_2026 = ["2026-10-30", "2026-12-18"]
OTHER_EVENTS_2026 = [("2026-11-01", "OPEC+", "OPEC+ meeting"), ("2026-11-03", "Election", "US midterm elections")]

# 2027 and the rest of 2026, checked 15 Nov 2026 against the publishers: federalreserve.gov/monetarypolicy/fomccalendars.htm,
# bls.gov/schedule/news_release/cpi.htm and empSit.htm, bea.gov/news/schedule. Minutes are three weeks after each decision
# (the Fed's own rule); they are "expected" until the Fed posts the exact day.
FOMC_2026 = FOMC_2026 + ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15",
                         "2027-10-27", "2027-11-17"]
CPI_2026 = CPI_2026 + ["2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10", "2027-07-14",
                       "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10"]
NFP_2026 = NFP_2026 + ["2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07", "2027-06-04", "2027-07-02",
                       "2027-08-06", "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03"]
FOMC_MINUTES_2026 = FOMC_MINUTES_2026 + ["2027-02-17", "2027-04-07", "2027-05-19", "2027-06-30", "2027-08-18",
                                         "2027-10-06", "2027-11-17", "2027-12-08"]
PCE_DATES = ["2026-11-25", "2026-12-23", "2027-01-28", "2027-02-25", "2027-03-31", "2027-04-29", "2027-05-27",
             "2027-06-25", "2027-07-29", "2027-08-25", "2027-09-30", "2027-10-28", "2027-11-24", "2027-12-22"]
GDP_DATES = [("2026-11-25", "GDP Q3 (second)"), ("2026-12-23", "GDP Q3 (third)"), ("2027-01-28", "GDP Q4 (advance)"),
             ("2027-02-25", "GDP Q4 (second)"), ("2027-03-31", "GDP Q4 (third)"), ("2027-04-29", "GDP Q1 (advance)"),
             ("2027-05-27", "GDP Q1 (second)"), ("2027-06-25", "GDP Q1 (third)"), ("2027-07-29", "GDP Q2 (advance)"),
             ("2027-08-25", "GDP Q2 (second)"), ("2027-09-30", "GDP Q2 (third)"), ("2027-10-28", "GDP Q3 (advance)"),
             ("2027-11-24", "GDP Q3 (second)"), ("2027-12-22", "GDP Q3 (third)")]
# NYSE: closed days and 13:00 ET early closes
MARKET_CLOSED = [("2026-11-26", "Thanksgiving"), ("2026-12-25", "Christmas"), ("2027-01-01", "New Year's Day"),
                 ("2027-01-18", "Martin Luther King Jr. Day"), ("2027-02-15", "Presidents' Day"), ("2027-03-26", "Good Friday"),
                 ("2027-05-31", "Memorial Day"), ("2027-06-18", "Juneteenth (observed)"), ("2027-07-05", "Independence Day (observed)"),
                 ("2027-09-06", "Labor Day"), ("2027-11-25", "Thanksgiving"), ("2027-12-24", "Christmas (observed)")]
MARKET_EARLY = [("2026-11-27", "Day after Thanksgiving"), ("2026-12-24", "Christmas Eve"), ("2027-11-26", "Day after Thanksgiving")]


def _third_friday(year, month):
    from datetime import date, timedelta
    d = date(year, month, 1)
    d += timedelta(days=(4 - d.weekday()) % 7)      # first Friday
    return d + timedelta(days=14)                    # third Friday


# ============================================================
# ROTATION, DAILY — the log that turns a weekly picture into a daily one
#
# Sector and industry SERIES are cap-weighted from the universe's weekly bars,
# because daily bars for ~2,900 names is not a thing this engine can fetch.
# But the 1-DAY cap-weighted move per sector and per industry IS computed every
# run (d1, from the daily-return pass).
#
# So: append d1 every run, append-only, one row per date, first run of a date
# wins. From those rows a genuine DAILY series is compounded — same doctrine as
# the signal log. Day one shows one point and says so; by month two the chart
# answers "what changed this week" honestly instead of interpolating a guess.
# ============================================================
# ============================================================
# ROTATION NAVIGATOR — the cross-linked dataset
#
# One file that lets the app answer all three directions without another
# fetch: top-down (sector -> its industries -> their names), bottom-up
# (ticker -> its industry and sector), and search (any of the three).
#
# Everything here is derived from files the engine already produced —
# rotation_daily.json for the series, universe.csv for membership,
# stock_daily.csv for per-ticker history. No new network.
#
# Sparklines are resampled ANCHORED ON THE LATEST SESSION. Plain [::step]
# sampling can end on a stale bar, and since the last point decides whether a
# line draws above or below its 50-day average, that silently mis-colours rows.
# ============================================================
NAV_SPARK_POINTS = 40


def _nav_anchored(seq, n=NAV_SPARK_POINTS):
    """Downsample to n points, always keeping the newest. PURE."""
    if not seq:
        return []
    if len(seq) <= n:
        return [round(float(x), 1) for x in seq]
    step = max(1, len(seq) // n)
    out = [seq[i] for i in range(len(seq) - 1, -1, -step)][:n]
    # 1 decimal: these drive a 25px sparkline, and the extra digit across
    # ~2,800 tickers costs about a megabyte of payload for no visible gain
    return [round(float(x), 1) for x in out[::-1]]


def _nav_ma(seq, k=50):
    """Trailing mean. PURE."""
    return [sum(seq[max(0, i - k + 1):i + 1]) / len(seq[max(0, i - k + 1):i + 1])
            for i in range(len(seq))]


def _nav_ret(seq, k):
    return round((seq[-1] / seq[-1 - k] - 1) * 100, 2) if len(seq) > k else 0.0


def run_rotation_nav():
    """Publish outputs/rotation_nav.json — search + drill-down in one payload."""
    import json as _json, os as _os
    from collections import defaultdict

    try:
        rot = _json.load(open(_os.path.join(OUTPUTS_DIR, "rotation_daily.json")))
    except Exception as e:
        print(f"[nav] rotation_daily.json unavailable ({e}) — skipped")
        return
    dates = rot.get("dates") or []
    if len(dates) < 30:
        print(f"[nav] only {len(dates)} sessions — too little to navigate, skipped")
        return

    uni = load_universe_from_csv()
    daily = load_daily_from_csv()
    if not daily:
        print("[nav] no stock_daily.csv — ticker level would be empty, skipped")
        return

    # ---- benchmark, for the RS ranks -------------------------------------
    spx = []
    try:
        sd = _json.load(open(_os.path.join(OUTPUTS_DIR, "spx_daily.json")))
        by = {str(b["date"])[:10]: float(b["c"])
              for b in (sd.get("bars") or []) if b.get("date") and b.get("c")}
        lvl = None
        for d in dates:
            lvl = by.get(d, lvl)
            spx.append(lvl)
        base = next((x for x in spx if x), None)
        spx = [(x / base * 100 if x and base else 100.0) for x in spx]
    except Exception:
        spx = [100.0] * len(dates)

    def pack_group(rows):
        out = {}
        for r in rows:
            ser = r.get("series") or []
            if len(ser) < 30:
                continue
            out[r["name"]] = {
                "n": r.get("n", 0),
                "r1": _nav_ret(ser, 1), "r5": _nav_ret(ser, 5),
                "r21": _nav_ret(ser, 21), "r63": _nav_ret(ser, 63),
                "r252": round(ser[-1] - 100.0, 2),
                "sp": _nav_anchored(ser), "mp": _nav_anchored(_nav_ma(ser)),
            }
        return out

    sectors = pack_group(rot.get("sectors") or [])
    industries = pack_group(rot.get("industries") or [])

    def rank_rs(group):
        base = _nav_ret(spx, 63)
        rel = sorted(((k, v["r63"] - base) for k, v in group.items()),
                     key=lambda x: x[1])
        n = len(rel)
        for i, (k, _v) in enumerate(rel):
            group[k]["rs"] = round((i / max(1, n - 1)) * 100 - 50)
    rank_rs(sectors)
    rank_rs(industries)

    # ---- sector -> industries, straight from the universe taxonomy -------
    s2i = defaultdict(set)
    for tk, info in uni.items():
        s, i = info.get("sector"), info.get("industry")
        if s and i:
            s2i[s].add(i)
    s2i = {k: sorted(v) for k, v in sorted(s2i.items())}

    # ---- tickers ---------------------------------------------------------
    tickers, by_ind = {}, defaultdict(list)
    for tk, info in uni.items():
        rows = daily.get(tk)
        if not rows:
            continue
        cl = dict(rows)
        ser, last = [], None
        for d in dates:
            v = cl.get(d)
            last = v if v else last
            ser.append(last)
        ser = [x for x in ser if x]
        if len(ser) < 70:
            continue
        b = ser[0]
        idx = [x / b * 100 for x in ser]
        tickers[tk] = {
            "s": info.get("sector", ""), "i": info.get("industry", ""),
            "p": round(ser[-1], 2),
            "mc": round(float(info.get("market_cap") or 0) / 1e9, 1),
            "r1": _nav_ret(idx, 1), "r5": _nav_ret(idx, 5),
            "r21": _nav_ret(idx, 21), "r63": _nav_ret(idx, 63),
            "r252": round(idx[-1] - 100.0, 2),
            "sp": _nav_anchored(idx), "mp": _nav_anchored(_nav_ma(idx)),
        }
        if info.get("industry"):
            by_ind[info["industry"]].append(tk)

    # RS per ticker is ranked WITHIN its own industry — a semiconductor is
    # judged against semiconductors, not against utilities.
    for ind, tks in by_ind.items():
        tks.sort(key=lambda t: tickers[t]["r63"])
        n = len(tks)
        for i, t in enumerate(tks):
            tickers[t]["rs"] = round((i / max(1, n - 1)) * 100 - 50)
    for t in tickers:
        tickers[t].setdefault("rs", 0)

    payload = {
        "asof": _now(), "through": dates[-1], "sessions": len(dates),
        "note": ("Search and drill-down in one payload. RS for a sector or "
                 "industry is its 3-month return ranked against the S&P across "
                 "the whole group; RS for a ticker is ranked within its own "
                 "industry."),
        "sectors": sectors, "industries": industries,
        "s2i": s2i, "tickers": tickers,
    }

    def _validate_nav(pl):
        probs = []
        if len(pl.get("tickers") or {}) < 200:
            probs.append(f"only {len(pl.get('tickers') or {})} tickers (<200)")
        if len(pl.get("industries") or {}) < 20:
            probs.append(f"only {len(pl.get('industries') or {})} industries (<20)")
        return probs

    write_json_guarded("rotation_nav", payload, _validate_nav)
    # rewrite without whitespace: this file is fetched by a phone
    try:
        _p = _os.path.join(OUTPUTS_DIR, "rotation_nav.json")
        _d = _json.load(open(_p))
        _json.dump(_json_safe(_d), open(_p, "w"), separators=(",", ":"),
                   allow_nan=False)
        print(f"[nav] compacted to {_os.path.getsize(_p)/1e6:.2f} MB")
    except Exception as e:
        print(f"[nav] compaction skipped: {e}")
    print(f"[nav] rotation_nav.json: {len(sectors)} sectors, "
          f"{len(industries)} industries, {len(tickers)} tickers, "
          f"through {dates[-1]}")


def run_rotation_daily():
    """Append today's d1 per sector/industry; rebuild the daily rotation series."""
    import json as _json, os as _os

    hist_dir = _os.path.join(OUTPUTS_DIR, "history")
    _os.makedirs(hist_dir, exist_ok=True)
    log_path = _os.path.join(hist_dir, "rotation_daily.jsonl")

    def _read(name, key, label_field):
        try:
            d = _json.load(open(_os.path.join(OUTPUTS_DIR, name)))
        except Exception as e:
            print(f"[rotd] {name} unavailable: {e}")
            return {}, None
        rows, asof = d.get(key) or [], d.get("asof")
        out = {}
        for r in rows:
            nm, d1 = r.get(label_field), r.get("d1")
            if nm and d1 is not None:
                out[nm] = round(float(d1), 3)
        return out, asof

    sec, sec_asof = _read("sector_perf.json", "sectors", "sector")
    ind, ind_asof = _read("industry.json", "industries", "industry")
    if not sec and not ind:
        # NOT fatal: d1 only feeds the fallback log. The committed daily CSV is
        # a separate source and must still be read.
        print("[rotd] no d1 values in sector_perf/industry.json — skipping the "
              "log append (the stock_daily.csv path below is unaffected)")

    today = _now()[:10]
    seen = {}
    if _os.path.exists(log_path):
        for line in open(log_path):
            line = line.strip()
            if not line:
                continue
            try:
                r = _json.loads(line)
                seen[r["date"]] = r
            except Exception:
                continue
    # The engine can run twice on one trading day, or on a weekend, and both
    # runs carry the SAME d1 (the last close has not changed). Appending both
    # compounds one day's move twice — visible on 16-17 Aug as Broadcasting
    # +4.53% logged on Sunday and again on Monday. Skip an append whose values
    # are identical to the newest logged row.
    import datetime as _dt
    def _is_session(d):
        try:
            y, m, dd = map(int, str(d)[:10].split("-"))
            return _dt.date(y, m, dd).weekday() < 5      # Mon-Fri only
        except Exception:
            return True
    _prev = seen[max(seen)] if seen else None
    _same = bool(_prev and _prev.get("sectors") == sec
                 and _prev.get("industries") == ind)
    if not (sec or ind):
        pass                                   # nothing to append today
    elif not _is_session(today):
        print(f"[rotd] {today} is not a trading day — not appending "
              f"(a weekend run carries Friday's close)")
    elif _same:
        print(f"[rotd] d1 values identical to {max(seen)} — the underlying close "
              f"has not changed, not appending (would double-count)")
    elif today in seen:
        print(f"[rotd] {today} already logged — first run of a date wins, "
              f"not overwriting")
    else:
        row = {"date": today, "sectors": sec, "industries": ind,
               "src_asof": {"sector": sec_asof, "industry": ind_asof}}
        with open(log_path, "a") as f:
            f.write(_json.dumps(row, separators=(",", ":")) + "\n")
        seen[today] = row
        print(f"[rotd] appended {today}: {len(sec)} sectors, {len(ind)} industries")

    # ---- PRIMARY: true daily series from the committed daily CSV ----------
    # The log below is the fallback that works from day one; this is the real
    # thing — one row per ticker per session, so 3M actually means 63 sessions
    # of history the first time it runs rather than 63 days from now.
    try:
        dd = load_daily_from_csv()
    except Exception as e:
        dd = {}
        print(f"[rotd] stock_daily.csv unreadable: {e}")
    print(f"[rotd] daily CSV: {len(dd)} tickers loaded"
          if dd else "[rotd] daily CSV: NOT FOUND at stock_daily.csv[.gz] "
                     "(repo root) — the chart will stay on the weekly series")
    if dd:
        # refresh the caps FIRST: universe.csv ships a market cap with no date,
        # and every weight below depends on it being current
        uni = load_universe_from_csv()
        uni, caprep = refresh_universe_caps(uni, dd, load_shares_outstanding())
        print(f"[rotd] market caps: {caprep['source']} \u00b7 "
              f"{caprep['measured']} measured, {caprep['implied']} implied, "
              f"{caprep['moved_5pct']} moved >=5% since universe.csv")
        if caprep["inconsistent"]:
            print(f"[rotd] {caprep['inconsistent']} tickers where cap and share "
                  f"count disagree (ADR ratios / preferreds / CEFs) — using "
                  f"implied shares for these: " +
                  ", ".join(r["ticker"] for r in caprep["inconsistent_names"][:8]))
        if caprep["rejected"]:
            print(f"[rotd] REJECTED {caprep['rejected']} implausible cap moves "
                  f"(>300%) — check stock_daily.csv for: " +
                  ", ".join(f"{r['ticker']} {r['pct']:+.0f}%"
                            for r in caprep["rejected_names"][:6]))
        if caprep["biggest"]:
            print("[rotd] biggest cap moves: " +
                  ", ".join(f"{b['ticker']} {b['pct']:+.1f}%"
                            for b in caprep["biggest"][:5]))
        write_json("market_caps", {
            "asof": _now(), "source": caprep["source"],
            "note": ("Market cap recomputed each run as shares x latest "
                     "committed close. 'implied' means shares were derived "
                     "from universe.csv's cap and today's price — the level is "
                     "unchanged, but past sessions still get real weights."),
            "measured": caprep["measured"], "implied": caprep["implied"],
            "rejected": caprep["rejected"],
            "rejected_names": caprep["rejected_names"][:40],
            "inconsistent": caprep["inconsistent"],
            "inconsistent_names": caprep["inconsistent_names"][:60],
            "moved_5pct": caprep["moved_5pct"], "biggest": caprep["biggest"],
            "caps": {tk: round(float(v.get("market_cap") or 0) / 1e9, 3)
                     for tk, v in uni.items() if v.get("market_cap")}})
        cdates, series = compute_rotation_series_daily(dd, uni)
        # ---- SPLICE: the CSV is a snapshot that ends when Colab last ran.
        # Every engine run already computes a cap-weighted 1-day move per
        # sector and industry (d1, from daily_recent.csv). Any logged session
        # AFTER the CSV's last date is compounded onto the end, so the series
        # stays current between weekly rebuilds instead of ageing.
        # Both legs are cap-weighted 1-day returns over the same taxonomy; the
        # CSV leg uses drifting share-based weights and the spliced leg uses
        # universe caps, so the join is labelled rather than hidden.
        spliced = 0
        if cdates:
            last_csv = cdates[-1]
            _last_vals = None
            for d in sorted(seen):
                if d <= last_csv:
                    continue
                row = seen[d]
                # the log written before the double-count guard existed can
                # hold a weekend row and a repeat of the same close — neither
                # is a session, and splicing them invents moves
                if not _is_session(d):
                    print(f"[rotd] splice: skipping {d} (not a trading day)")
                    continue
                _vals = (row.get("sectors"), row.get("industries"))
                if _vals == _last_vals:
                    print(f"[rotd] splice: skipping {d} (identical to the "
                          f"previous logged row — would double-count)")
                    continue
                _last_vals = _vals
                for bucket, key in (("sectors", "sectors"),
                                    ("industries", "industries")):
                    moves = row.get(key) or {}
                    for r in series[bucket]:
                        mv = moves.get(r["name"])
                        nxt = r["series"][-1] * (1 + (mv or 0) / 100.0)
                        r["series"].append(round(nxt, 3))
                cdates.append(d)
                spliced += 1
            if spliced:
                for bucket in ("sectors", "industries"):
                    for r in series[bucket]:
                        r["chg"] = round(r["series"][-1] - 100.0, 2)
                    series[bucket].sort(key=lambda x: -x["chg"])
                print(f"[rotd] spliced {spliced} logged session(s) after "
                      f"{last_csv} onto the CSV history -> now through {cdates[-1]}")
        if cdates and (series["sectors"] or series["industries"]):
            # S&P 500 on the SAME daily grid. Without this the readout showed
            # "-NaN%" because the weekly benchmark cannot be mixed in here.
            bench = None
            try:
                _sp = _json.load(open(_os.path.join(OUTPUTS_DIR, "spx_daily.json")))
                _by = {}
                for b in (_sp.get("bars") or []):
                    if b.get("date") and b.get("c"):
                        _by[str(b["date"])[:10]] = float(b["c"])
                _vals, _base = [], None
                for d in cdates:
                    v = _by.get(d)
                    if v and _base is None:
                        _base = v
                    _vals.append(round(v / _base * 100, 3) if (v and _base) else None)
                # carry the last known level across gaps so the line is continuous
                _last = 100.0
                for i, v in enumerate(_vals):
                    if v is None:
                        _vals[i] = _last
                    else:
                        _last = v
                if _base:
                    bench = {"name": "S&P 500", "series": _vals,
                             "chg": round(_vals[-1] - 100.0, 2)}
                    print(f"[rotd] benchmark: S&P 500 aligned to the daily grid "
                          f"({bench['chg']:+.2f}% over {len(cdates)} sessions)")
            except Exception as e:
                print(f"[rotd] no daily benchmark ({e}) — the S&P row will be hidden")
            payload = {
                "asof": _now(), "dates": cdates, "days": len(cdates),
                "benchmark": bench,
                "cadence": "daily", "source": "stock_daily.csv",
                "cap_source": caprep["source"],
                "csv_through": (cdates[-1 - spliced] if spliced else
                                (cdates[-1] if cdates else None)),
                "spliced_sessions": spliced,
                "note": ("Cap-weighted daily index per sector and industry from "
                         "the committed daily closes. Weights DRIFT: each "
                         "session is weighted by that session's market cap, so "
                         "a winner's current size is never applied to its own "
                         "past returns."),
                "sectors": series["sectors"],
                "industries": series["industries"],
                "today": {"sectors": sec, "industries": ind},
            }
            write_json("rotation_daily", payload)
            print(f"[rotd] rotation_daily.json from stock_daily.csv: "
                  f"{len(cdates)} sessions ({cdates[0]} -> {cdates[-1]}), "
                  f"{len(series['sectors'])} sectors, "
                  f"{len(series['industries'])} industries")
            return
        print("[rotd] stock_daily.csv present but produced no series — "
              "falling back to the append-only log")
    else:
        print("[rotd] no stock_daily.csv — using the append-only log "
              "(build it with tools/build_stock_daily.ipynb for full history)")

    # ---- FALLBACK: compound the logged daily moves into rebased series ----
    dates = sorted(seen)
    def _series(bucket):
        names = set()
        for d in dates:
            names.update((seen[d].get(bucket) or {}).keys())
        out = []
        for nm in sorted(names):
            lvl, ser = 100.0, []
            for d in dates:
                v = (seen[d].get(bucket) or {}).get(nm)
                lvl = lvl * (1 + (v or 0) / 100.0)
                ser.append(round(lvl, 2))
            out.append({"name": nm, "series": ser,
                        "chg": round(ser[-1] - 100.0, 2)})
        out.sort(key=lambda x: -x["chg"])
        return out

    payload = {
        "asof": _now(), "dates": dates, "days": len(dates),
        "cadence": "daily", "source": "daily-log",
        "note": ("Compounded from the cap-weighted 1-day move logged each run. "
                 "The history starts the day this step first ran — it does not "
                 "backfill, because daily bars for the whole universe do not "
                 "exist in this engine."),
        "sectors": _series("sectors"),
        "industries": _series("industries"),
    }
    write_json("rotation_daily", payload)
    print(f"[rotd] rotation_daily.json: {len(dates)} day(s), "
          f"{len(payload['sectors'])} sectors, {len(payload['industries'])} industries")


def run_perf_series():
    """
    outputs/perf_series.json - normalised performance lines for the rotation
    chart: every sector, every industry, and SPX as the benchmark, each rebased
    to 100 at the start of the window.

    Industries come from the cap-weighted index compute_industry_performance
    already builds (60 weekly bars). Sectors come from the SPDR ETFs, resampled
    weekly so the two views share a cadence and can be compared directly.
    """
    import os, json
    import yfinance as yf

    def weekly_norm(sym, weeks=60):
        try:
            df = yf.download(sym, period="18mo", interval="1wk",
                             auto_adjust=True, progress=False)
            if df is None or len(df) == 0:
                return None, None
            c = df["Close"]
            if hasattr(c, "columns"):
                c = c.iloc[:, 0]
            c = c.dropna().tail(weeks)
            if len(c) < 20:
                return None, None
            base = float(c.iloc[0]) or 1.0
            return ([str(d)[:10] for d in c.index],
                    [round(float(v) / base * 100.0, 3) for v in c])
        except Exception as e:
            print(f"[perf] {sym}: {e}")
            return None, None

    dates, spx = weekly_norm("^GSPC")
    if not spx:
        print("[perf] no SPX benchmark - keeping previous file")
        return None

    # PRIMARY: sectors built from the universe's own constituents, so a sector
    # line is genuinely the aggregate of its industries and a ticker rolls into
    # exactly one of each. The ETFs are a different taxonomy and cannot be
    # compared with the industry numbers.
    sectors = []
    try:
        sp = json.load(open(os.path.join(OUTPUTS_DIR, "sector_perf.json")))
        for r in (sp.get("sectors") or []):
            ser = r.get("series")
            if ser and len(ser) >= 20:
                sectors.append({"name": r.get("sector"), "series": ser,
                                "n": r.get("n"), "n_industries": r.get("n_industries"),
                                "mcap_B": r.get("mcap_B"),
                                "chg": round(ser[-1] - 100.0, 2)})
        sectors.sort(key=lambda x: -x["chg"])
    except Exception as e:
        print(f"[perf] universe sector series unavailable: {e}")

    # CROSS-CHECK ONLY: the SPDR ETFs, GICS taxonomy, kept under its own key so
    # nothing accidentally mixes the two classification systems in one chart
    etfs = []
    for etf, label in SECTOR_ETFS.items():
        d, v = weekly_norm(etf)
        if not v:
            continue
        etfs.append({"key": etf, "name": label, "dates": d, "series": v,
                     "chg": round(v[-1] - 100.0, 2)})
    etfs.sort(key=lambda x: -x["chg"])

    industries = []
    try:
        ind = json.load(open(os.path.join(OUTPUTS_DIR, "industry.json")))
        for r in (ind.get("industries") or []):
            ser = r.get("series")
            if ser and len(ser) >= 20:
                industries.append({"name": r.get("industry"),
                                   "sector": r.get("sector"), "series": ser,
                                   "n": r.get("n"), "mcap_B": r.get("mcap_B"),
                                   "chg": round(ser[-1] - 100.0, 2)})
        industries.sort(key=lambda x: -x["chg"])
    except Exception as e:
        print(f"[perf] industry series unavailable: {e}")

    write_json("perf_series", {
        "asof": _now(), "window_weeks": len(spx),
        "benchmark": {"name": "S&P 500", "dates": dates, "series": spx,
                      "chg": round(spx[-1] - 100.0, 2)},
        "taxonomy": "universe: 20 sectors, 125 industries, every industry in "
                    "exactly one sector",
        "sectors": sectors, "industries": industries,
        "sector_etfs": etfs,          # GICS - cross-check only, do not mix
    })
    orphan = [i for i in industries if not i.get("sector")]
    print(f"[perf] {len(sectors)} sectors, {len(industries)} industries "
          f"({len(orphan)} without a parent sector), {len(etfs)} ETFs, "
          f"{len(spx)} weeks, SPX {spx[-1]-100:+.1f}%")
    return len(sectors) + len(industries)


def run_calendar():
    """
    outputs/calendar.json - the dates that change how a week trades.

    Three kinds, and they are not equal:
      FOMC  - a decision that can reprice the whole curve in one afternoon
      CPI   - the print the current regime literally hangs on (its tightest
              gate is CPI y/y against 2.5%)
      OPEX  - monthly expiry. Dealer gamma rolls off and positioning resets,
              so the gamma levels the app draws all month lose their anchor.
              Third Friday, computed rather than listed. Quarterly expiries
              (Mar/Jun/Sep/Dec) are triple witching and matter more.
    """
    from datetime import date, datetime, timedelta
    today = date.today()
    out = []

    for d in FOMC_2026:
        out.append({"date": d, "type": "FOMC", "label": "FOMC decision",
                    "detail": "Rate decision 14:00 ET, press conference 14:30",
                    "importance": "high"})
    for d in CPI_2026:
        out.append({"date": d, "type": "CPI", "label": "CPI release",
                    "detail": "08:30 ET. The regime's tightest gate is CPI y/y.",
                    "importance": "high"})
    for lst, typ, lab, det in ((NFP_2026, "NFP", "Payrolls (NFP)", "08:30 ET. US jobs report."),
                               (FOMC_MINUTES_2026, "Minutes", "FOMC minutes", "14:00 ET. Minutes of the last Fed meeting."),
                               (ECB_2026, "ECB", "ECB decision", "Rate decision 14:15 CET."),
                               (BOJ_2026, "BoJ", "BoJ decision", "Bank of Japan rate decision.")):
        for d in lst:
            out.append({"date": d, "type": typ, "label": lab, "detail": det, "importance": "medium"})
    for d, typ, lab in OTHER_EVENTS_2026:
        out.append({"date": d, "type": typ, "label": lab, "detail": lab, "importance": "medium"})
    for d in PCE_DATES:
        out.append({"date": d, "type": "PCE", "label": "PCE inflation", "detail": "08:30 ET. The Fed's preferred inflation gauge (personal income and outlays).",
                    "importance": "high"})
    for d, lab in GDP_DATES:
        out.append({"date": d, "type": "GDP", "label": lab, "detail": "08:30 ET. BEA.", "importance": "medium"})
    for d, lab in MARKET_CLOSED:
        out.append({"date": d, "type": "Closed", "label": "Market closed · " + lab, "detail": "NYSE and Nasdaq closed.", "importance": "high"})
    for d, lab in MARKET_EARLY:
        out.append({"date": d, "type": "Early close", "label": "Early close 13:00 ET · " + lab, "detail": "Stocks close at 13:00 ET.",
                    "importance": "medium"})

    for yr in (today.year, today.year + 1):
        for mo in range(1, 13):
            f = _third_friday(yr, mo)
            if f < today - timedelta(days=40):
                continue
            triple = mo in (3, 6, 9, 12)
            out.append({
                "date": f.isoformat(), "type": "OPEX",
                "label": "Triple witching" if triple else "Monthly OPEX",
                "detail": ("Index, options and futures expire together; the "
                           "largest positioning reset of the quarter."
                           if triple else
                           "Monthly expiry. Dealer gamma rolls off and the "
                           "levels reset on Monday."),
                "importance": "high" if triple else "medium"})

    out = [e for e in out if e["date"] >= (today - timedelta(days=2)).isoformat()]
    for e in out:                                            # "ECB Oct 29": how the options page lists them
        e["short"] = e["type"] if e["type"] not in ("OPEX",) else e["label"]
    out.sort(key=lambda e: e["date"])
    write_json("calendar", {"asof": _now(), "count": len(out), "events": out})
    nxt = out[0] if out else None
    print(f"[calendar] {len(out)} upcoming events" +
          (f"; next is {nxt['label']} on {nxt['date']}" if nxt else ""))
    return len(out)


def run_sectors():
    """
    outputs/sector.json - the Markets sector panel.

    AUDIT FINDING: the dashboard fetches sector.json on the Markets tab but
    NOTHING in this engine ever wrote it. The file in the repo was produced by
    hand and has been frozen since June, so the panel has been showing stale
    momentum for weeks with no warning anywhere.
    """
    import yfinance as yf
    import pandas as pd

    out, failed = {}, []
    for etf, label in SECTOR_ETFS.items():
        try:
            h = yf.Ticker(etf).history(period="14mo", interval="1d",
                                       auto_adjust=False)
            if h is None or h.empty or len(h) < 60:
                failed.append(etf)
                continue
            c = h["Close"].dropna()
            last = float(c.iloc[-1])
            sma50 = float(c.tail(50).mean())
            sma50_prev = float(c.tail(60).head(50).mean())

            def back(days):
                return float(c.iloc[-min(len(c), days + 1)])

            out[etf] = {
                "sector": label,
                "close": round(last, 2),
                "sma50": round(sma50, 2),
                "y": round((last / back(252) - 1) * 100, 1),
                "m1": round((last / back(21) - 1) * 100, 1),
                "m3": round((last / back(63) - 1) * 100, 1),
                "above": last > sma50,
                "rising": sma50 > sma50_prev,
                "date": str(c.index[-1])[:10],
            }
        except Exception as e:
            failed.append(etf)
            print(f"[sector] {etf}: {e}")

    if len(out) < 6:
        print(f"[sector] only {len(out)}/11 ETFs resolved - keeping the "
              f"previous file rather than publishing a half panel")
        return None
    if failed:
        print(f"[sector] missing: {', '.join(failed)}")
    write_json("sector", out)
    print(f"[sector] wrote {len(out)} sectors, as of "
          f"{sorted(v['date'] for v in out.values())[-1]}")
    return len(out)


# ---------------------------------------------------------------------------
# UNIVERSE v3 EXTENSION BOOKS (2026-08-26): EU stocks and ETFs
#
# universe.csv now carries 7,068 instruments. The US-stock book is untouched:
# same loader default, same pull, same stocks.json lists, same tiles. The
# other 4,534 rows are pulled in the SAME run (two years of daily bars - they
# have no committed weekly history, so their weekly bars are built from the
# pull by _merge_daily_into_weekly) and scored as two separate books:
#   EU  - EU stocks, primary lines only, with their OWN industry indices, so a
#         European semiconductor is judged against European semiconductors and
#         never blends into the US index.
#   ETF - US- and EU-listed ETFs, primary share class only, BARE: no gates,
#         no scores (decided 26 Aug 2026 - ETF rules will be their own, built
#         on costs and holdings). Each ETF row is facts only: last price,
#         day / week / month / quarter change, distance from the 52-week
#         high, AUM, expense ratio, focus. The industry-gate bypass in the
#         engines stays in place for the day ETF rules are written.
# Results ship in outputs/stocks_ext.json (their own file, so stocks.json stays
# the size the dashboard loads on every open) and in the universe ledger,
# tagged mk/at/ccy; the app's screener scope filter (US/EU x stocks/ETFs)
# reads those tags.
# The signal log (the backtest clock) stays US-stocks-only on purpose.
# ---------------------------------------------------------------------------
EXT_PERIOD = "2y"
# Yahoo quotes LSE sterling lines in pence and every other venue in its local
# unit. Returns are currency-free; only the $-volume gate needs dollars.
FX_STATIC_FALLBACK = {"EUR": 1.10, "GBP": 1.30, "CHF": 1.20, "SEK": 0.10,
                      "DKK": 0.15, "NOK": 0.095, "PLN": 0.26}


def _fx_usd_rates():
    """{'EUR': 1.09, ...} = USD per one unit, from Yahoo's =X pairs pulled in
    this run. Falls back to a static table per currency and SAYS which."""
    out, missing = {}, []
    pairs = {c: f"{c}USD=X" for c in FX_STATIC_FALLBACK}
    bars = {}
    try:
        _pull_daily_batch(list(pairs.values()), "5d", bars)
    except Exception:
        pass
    for c, sym in pairs.items():
        rows = bars.get(sym) or []
        px = rows[-1][4] if rows else None
        if px and px > 0:
            out[c] = float(px)
        else:
            out[c] = FX_STATIC_FALLBACK[c]
            missing.append(c)
    out["USD"] = 1.0
    source = ("yahoo" if not missing else
              "static_fallback" if len(missing) == len(pairs) else
              "yahoo, static for " + ",".join(missing))
    return out, source


_ETF_LONG_HISTORY = {}   # ticker -> weekly closes (oldest first), filled by _load_etf_long_history()


def _load_etf_long_history():
    """
    etf_weekly.csv.gz (ticker,date,close) - a one-off Colab build of five years
    of weekly closes for every ETF in universe.csv, so 3Y / 5Y can sit on every
    ETF row without 3,000 extra Yahoo requests a day. Optional: absent file,
    absent numbers, never a failure. iOS renames extensions, so .csv and
    .gz.csv are accepted too.
    """
    import csv, gzip
    global _ETF_LONG_HISTORY
    cands = ["etf_weekly.csv.gz", "etf_weekly.gz.csv", "etf_weekly.csv"]
    path = next((p for p in cands if os.path.exists(p)), None)
    if not path:
        return 0
    try:
        opener = gzip.open if path.endswith(".gz") or path.endswith(".gz.csv") else open
        with opener(path, "rt", encoding="utf-8") as f:
            rows = {}
            for r in csv.DictReader(f):
                try:
                    rows.setdefault(r["ticker"], []).append((r["date"], float(r["close"])))
                except Exception:
                    continue
        _ETF_LONG_HISTORY = {tk: [c for _d, c in sorted(v)] for tk, v in rows.items()}
        print(f"[ext] etf long history: {len(_ETF_LONG_HISTORY)} tickers from {path}")
        return len(_ETF_LONG_HISTORY)
    except Exception as e:
        print(f"[ext] etf long history unreadable ({e}) - 3Y/5Y left blank")
        return 0


def _score_ext_books(universe_ext, ohlcv_ext, fx):
    """
    Score the EU-stock and ETF books from the bars pulled this run. PURE apart
    from the inputs. Mutates ohlcv_ext in place for GBX lines (pence -> pounds)
    so the chart writer draws pounds too.

    Returns {"stocks": [...v1 rows...], "trade_ranked": [...], "invest_ranked": [...],
             "ledger": {tk: row}, "meta": {...}} with every row tagged
             mk ("US"/"EU"), at ("stock"/"etf"), ccy, and focus for ETFs.
    """
    from collections import defaultdict
    daily, dollar_vol, atr14, daily_ret, ccy_of = {}, {}, {}, {}, {}
    for tk, bars in list(ohlcv_ext.items()):
        info = universe_ext.get(tk)
        if not info or not bars:
            continue
        ccy = info.get("currency") or "USD"
        if ccy == "GBX":
            bars = [(d, (o or 0) / 100.0, (h or 0) / 100.0, (lo or 0) / 100.0, (c or 0) / 100.0, v)
                    for (d, o, h, lo, c, v) in bars]
            ohlcv_ext[tk] = bars
            ccy = "GBP"
        ccy_of[tk] = ccy
        rate = fx.get(ccy, 1.0)
        daily[tk] = [(d, c, v) for (d, _o, _h, _l, c, v) in bars]
        tail = bars[-20:]
        dv = [c * v for (_d, _o, _h, _l, c, v) in tail if c and v]
        if dv:
            dollar_vol[tk] = (sum(dv) / len(dv)) * rate
        trs, prev_c = [], None
        for (_d, _o, h, l, c, _v) in bars[-15:]:
            if h is None or l is None or c is None:
                prev_c = c if c is not None else prev_c
                continue
            tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
            trs.append(tr)
            prev_c = c
        last_c = bars[-1][4] if bars and bars[-1][4] else None
        if trs and last_c:
            atr14[tk] = round(sum(trs[-14:]) / len(trs[-14:]) / last_c * 100, 2)
        cs = [c for (_d, c, _v) in daily[tk] if c]
        if len(cs) >= 2 and cs[-2]:
            daily_ret[tk] = round((cs[-1] / cs[-2] - 1) * 100, 2)

    weekly = _merge_daily_into_weekly({}, daily)
    if not _ETF_LONG_HISTORY:
        _load_etf_long_history()
    books = {
        "EU":  {tk: v for tk, v in universe_ext.items()
                if v.get("market") == "EU" and v.get("asset_type") == "stock" and v.get("cap_primary", True)},
    }
    etf_uni = {tk: v for tk, v in universe_ext.items()
               if v.get("asset_type") == "etf" and v.get("cap_primary", True)}
    out = {"stocks": [], "trade_ranked": [], "invest_ranked": [], "etfs": [], "ledger": {}, "meta": {}}

    # ---- ETFs: bare rows, facts only, no verdict ----------------------------
    def _chg(cs, n):
        return round((cs[-1] / cs[-1 - n] - 1) * 100, 2) if len(cs) > n and cs[-1 - n] else None
    for tk, info in etf_uni.items():
        bars = daily.get(tk) or []
        cs = [c for (_d, c, _v) in bars if c]
        row = {"ticker": tk, "name": info.get("name", ""), "mk": info.get("market", "US"), "at": "etf",
               "ccy": ccy_of.get(tk, info.get("currency") or "USD"), "focus": info.get("focus", ""),
               "mcap_B": round((info.get("market_cap") or 0) / 1e9, 2), "expense": info.get("expense"),
               "isin": info.get("isin", ""), "exchange": info.get("exchange", "")}
        led = {"st": "listed", "gp": None, "miss": [], "sec": "", "ind": "",
               "mc": row["mcap_B"], "mk": row["mk"], "at": "etf", "ccy": row["ccy"],
               "focus": row["focus"], "nm": row["name"]}
        if cs:
            hi = max(cs[-252:])
            row.update({"price": round(cs[-1], 4), "daily_pct": daily_ret.get(tk),
                        "r5": _chg(cs, 5), "r21": _chg(cs, 21), "r63": _chg(cs, 63),
                        "r126": _chg(cs, 126), "r252": _chg(cs, 252),
                        "pos_vs_high": round((cs[-1] / hi - 1) * 100, 1) if hi else None,
                        "dollar_vol_M": round((dollar_vol.get(tk) or 0) / 1e6, 2), "bars": len(cs)})
            lh = _ETF_LONG_HISTORY.get(tk)   # weekly closes from etf_weekly.csv.gz (Colab), if present
            if lh:
                row["r756"] = _chg(lh, 156) if len(lh) > 156 else None    # 3Y, weekly bars
                row["r1260"] = _chg(lh, 260) if len(lh) > 260 else None   # 5Y
            led.update({"last": round(cs[-1], 2), "pvh": row["pos_vs_high"]})
        else:
            led["st"] = "no_data"
        out["etfs"].append(row)
        out["ledger"][tk] = led
    out["etfs"].sort(key=lambda r: -(r.get("mcap_B") or 0))
    out["meta"]["etf"] = {"universe": len(etf_uni), "with_bars": sum(1 for r in out["etfs"] if r.get("bars")),
                          "rules": "none - bare rows (facts only) until ETF rules exist"}
    print(f"[ext:ETF] {out['meta']['etf']['with_bars']} of {len(etf_uni)} ETFs have bars \u00b7 listed bare, no rules")

    def _tag(row, uni):
        info = uni.get(row.get("ticker")) or {}
        row["mk"] = info.get("market", "US")
        row["at"] = info.get("asset_type", "stock")
        row["ccy"] = ccy_of.get(row.get("ticker"), info.get("currency") or "USD")
        if _is_etf(info):
            row["focus"] = info.get("focus", "")
            row["industry_mom_3m"] = None      # an ETF has no industry line
        return row

    for name, uni in books.items():
        wk = {tk: bars for tk, bars in weekly.items() if tk in uni}
        try:
            v1 = stock_engine(wk, uni, {}, daily_ret=daily_ret)
        except Exception as e:
            print(f"[ext:{name}] v1 FAILED (non-fatal): {e}")
            v1 = {"stocks": [], "meta": {}}
        try:
            v2 = stock_engine_v2(wk, uni, quarterly={}, daily_ret=daily_ret,
                                 dollar_vol=dollar_vol, atr14=atr14)
        except Exception as e:
            print(f"[ext:{name}] v2 FAILED (non-fatal): {e}")
            v2 = {"ledger": {}, "trade_ranked": [], "invest_ranked": [], "meta": {}}
        for r in v1.get("stocks") or []:
            out["stocks"].append(_tag(r, uni))
        for r in v2.get("trade_ranked") or []:
            out["trade_ranked"].append(_tag(r, uni))
        for r in v2.get("invest_ranked") or []:
            out["invest_ranked"].append(_tag(r, uni))
        led = dict(v2.get("ledger") or {})
        for tk, info in uni.items():
            row = led.get(tk)
            if row is None:
                row = {"st": "no_data", "gp": 0, "miss": [], "sec": info.get("sector", ""),
                       "ind": info.get("industry", ""),
                       "mc": round((info.get("market_cap") or 0) / 1e9, 2)}
            row["mk"], row["at"] = info.get("market", "US"), info.get("asset_type", "stock")
            row["ccy"] = ccy_of.get(tk, info.get("currency") or "USD")
            if _is_etf(info):
                row["focus"] = info.get("focus", "")
            row["nm"] = info.get("name", "")
            out["ledger"][tk] = row
        out["meta"][name.lower()] = {
            "scored": len(wk), "universe": len(uni),
            "gate_passers": (v1.get("meta") or {}).get("gate_passers"),
            "breakouts": (v1.get("meta") or {}).get("breakouts"),
            "industries_passing": (v1.get("meta") or {}).get("industries_passing"),
            "trade_candidates": (v2.get("meta") or {}).get("trade_candidates"),
            "trade_near_misses": (v2.get("meta") or {}).get("trade_near_misses"),
            "trade_breakouts": (v2.get("meta") or {}).get("trade_breakouts"),
            "invest_candidates": (v2.get("meta") or {}).get("invest_candidates"),
        }
        print(f"[ext:{name}] {len(wk)} scored of {len(uni)} \u00b7 v1 {out['meta'][name.lower()]['gate_passers']} passers, "
              f"{out['meta'][name.lower()]['breakouts']} breakouts \u00b7 v2 {out['meta'][name.lower()]['trade_candidates']} "
              f"trade candidates, {out['meta'][name.lower()]['trade_near_misses']} near")
    # secondary share classes: listed, never scored, pointing at their primary
    for tk, info in universe_ext.items():
        if info.get("cap_primary", True) or tk in out["ledger"]:
            continue
        out["ledger"][tk] = {"st": "secondary", "gp": 0, "miss": [], "sec": info.get("sector", ""),
                             "ind": info.get("industry", ""),
                             "mc": round((info.get("market_cap") or 0) / 1e9, 2),
                             "mk": info.get("market", "US"), "at": info.get("asset_type", "stock"),
                             "ccy": info.get("currency") or "USD", "nm": info.get("name", ""),
                             "primary": info.get("primary_ticker", "")}
    return out


def run_stocks(auto_pull=True):
    """
    Run the stock engine and write stocks.json.

    DATA MODEL (the efficient one):
      - stock_weekly.csv  : the 2-YEAR history, uploaded ONCE, appended rarely (STATIC)
      - daily_recent.csv  : the newest few days (committed or auto-pulled)
      - universe.csv      : ticker -> sector/industry/mcap (refresh ~monthly)
      - fundamentals.csv  : pre-computed (refresh ~quarterly)
    We never re-pull the 2 years. We merge the newest day onto the stored history in memory.

    auto_pull: DEFAULT TRUE, but pulls ONLY the last 2 days (never the 2yr history).
               The 2yr history lives in committed stock_weekly.csv (uploaded once).
               Each run: pull last 2 days -> merge onto history in memory -> score.
               If Yahoo throttles the 2-day pull, it falls back to committed
               daily_recent.csv, or scores on the committed history as-is. NEVER
               pulls the full history — that stays static in the repo.
    """
    import os
    universe = load_universe_from_csv()
    weekly = load_weekly_from_csv()
    weekly_raw = weekly  # keep the unmerged CSV history for deep chart bars
    if not universe or not weekly:
        print("[stocks] SKIPPED — universe.csv / stock_weekly.csv not found in repo")
        print("[stocks]   (upload these ONCE to enable the stock engine)")
        return None

    fundamentals = load_fundamentals_from_csv()
    quarterly = load_quarterly_fundamentals()   # committed, no network

    # --- ONE pull serves both the screener AND the charts ---
    # We ask for 1y of daily OHLC instead of 2 days. Same endpoint, same number
    # of HTTP calls (yfinance returns a date range per batch either way), but now
    # the chart data falls out of the pull we were already paying for. No second
    # pass, no separate research fetch, no waiting for a later run.
    ohlcv = {}          # {tk: [(date,o,h,l,c,v), ...]}  — full year, for charts
    daily = {}          # {tk: [(date,close,vol), ...]}   — what the scorer expects
    note = ""
    coverage = None
    if auto_pull:
        try:
            tickers = list(universe.keys())
            print(f"[stocks] pulling 1y daily OHLC for {len(tickers)} tickers "
                  f"(feeds the screener AND every chart, one pull)...")
            ohlcv, unusable, got, failed = fetch_daily_bars_yfinance(tickers, period=CHART_PERIOD)
            coverage = round(got / len(tickers) * 100, 1) if tickers else 0
            print(f"[stocks] pull: {got} ok, {failed} failed ({coverage}% coverage)")
            if unusable:
                note = f"daily pull unusable ({got}/{len(tickers)}, {coverage}%) — Yahoo likely blocking"
                print(f"[stocks] WARNING: {note}; trying committed daily_recent.csv")
                ohlcv = {}
            elif coverage < 90:
                # PARTIAL IS FINE. Use it, say so honestly, do NOT throw it away.
                note = f"partial daily coverage: {got}/{len(tickers)} tickers ({coverage}%) refreshed"
                print(f"[stocks] {note} — using it (the rest score on stored history)")
        except Exception as e:
            note = f"auto-pull failed: {e}"
            print(f"[stocks] {note}; trying committed daily_recent.csv")

    # --- universe v3: EU stocks + ETFs, pulled and scored as their own books ---
    # Separate pull (2y, they have no committed weekly history), separate
    # scoring, separate output key. The US book above never sees them.
    ext, ohlcv_ext, universe_ext = None, {}, {}
    try:
        universe_all = load_universe_from_csv(markets=("US", "EU"), asset_types=("stock", "etf"))
        universe_ext = {tk: v for tk, v in universe_all.items() if tk not in universe}
    except Exception as e:
        print(f"[ext] universe load failed (non-fatal): {e}")
    if auto_pull and universe_ext:
        try:
            ext_tickers = [tk for tk, v in universe_ext.items() if v.get("cap_primary", True)]
            if ext_tickers:
                print(f"[ext] pulling {EXT_PERIOD} daily OHLC for {len(ext_tickers)} EU stocks + ETFs "
                      f"({len(universe_ext) - len(ext_tickers)} secondary share classes skipped)...")
                ohlcv_ext, ext_unusable, ext_got, ext_failed = fetch_daily_bars_yfinance(ext_tickers, period=EXT_PERIOD)
                ext_cov = round(ext_got / len(ext_tickers) * 100, 1)
                print(f"[ext] pull: {ext_got} ok, {ext_failed} failed ({ext_cov}% coverage)")
                fx, fx_source = _fx_usd_rates()
                print(f"[ext] FX for the $-volume gate: {fx_source} \u00b7 " +
                      ", ".join(f"{k} {v:.3f}" for k, v in sorted(fx.items()) if k != "USD"))
                if ext_unusable:
                    print(f"[ext] pull unusable ({ext_got}/{len(ext_tickers)}) \u2014 ext books skipped this run")
                    ohlcv_ext = {}
                else:
                    ext = _score_ext_books(universe_ext, ohlcv_ext, fx)
                    missing = sorted(t for t in ext_tickers if t not in ohlcv_ext)
                    ext["meta"]["pull"] = {"period": EXT_PERIOD, "requested": len(ext_tickers),
                                           "got": ext_got, "coverage_pct": ext_cov,
                                           "missing_n": len(missing), "missing": missing[:600],
                                           "fx_source": fx_source,
                                           "fx": {k: round(v, 4) for k, v in fx.items()}}
                    if missing:
                        print(f"[ext] {len(missing)} symbols returned no bars (derived Yahoo symbols to fix "
                              f"in universe.csv): {' '.join(missing[:40])}{' ...' if len(missing) > 40 else ''}")
        except Exception as e:
            print(f"[ext] FAILED (non-fatal, US book unaffected): {e}")
            ext, ohlcv_ext = None, {}

    # collapse OHLCV -> (date, close, vol) for the scoring engine, which only
    # needs closes and volume. The full OHLC stays in `ohlcv` for the charts.
    if ohlcv:
        daily = {tk: [(d, c, v) for (d, _o, _h, _l, c, v) in bars] for tk, bars in ohlcv.items()}

    if not daily:
        daily = load_weekly_from_csv("daily_recent.csv")  # (ticker,date,close,volume)
        if daily:
            all_dates = sorted({d for bars in daily.values() for (d, c, v) in bars})
            rng = f"{all_dates[0]} -> {all_dates[-1]}" if all_dates else "?"
            print(f"[stocks] using committed daily_recent.csv ({len(daily)} tickers, {rng})")
        else:
            print("[stocks] no daily_recent.csv — scoring on stock_weekly.csv history as-is")

    # --- 1-day return per ticker, from the last two closes ---
    daily_ret = {}
    if daily:
        for tk, bars in daily.items():
            try:
                cs = [c for (_d, c, _v) in bars if c is not None]
                if len(cs) >= 2 and cs[-2]:
                    daily_ret[tk] = round((cs[-1] / cs[-2] - 1) * 100, 2)
            except Exception:
                continue

    # --- merge newest day onto static history, then score ---
    if daily:
        weekly = _merge_daily_into_weekly(weekly, daily)
        print(f"[stocks] merged newest bars onto history")
    else:
        note = (note + "; " if note else "") + "no fresh daily data — scoring on committed history as-is"
        print(f"[stocks] {note}")

    print(f"[stocks] scoring {len(weekly)} tickers ({len(fundamentals)} with fundamentals)")
    result = stock_engine(weekly, universe, fundamentals, daily_ret=daily_ret)
    if note:
        result["meta"]["data_note"] = note
    # Freshness telemetry — so the dashboard can SHOW whether it's looking at
    # fresh data or a stale snapshot, instead of silently implying it's live.
    result["meta"]["daily_coverage_pct"] = coverage
    result["meta"]["tickers_refreshed"] = len(daily) if daily else 0
    result["meta"]["latest_bar"] = max(
        (d for bars in daily.values() for (d, _c, _v) in bars), default=None
    ) if daily else None
    result["meta"]["data_is_fresh"] = bool(daily)
    # --- SCORING v2: two-book engine (parallel with v1; PHOENIX_REVIEW Part 3) ---
    # v1's "stocks" list above is untouched — the dashboard keeps working.
    # v2 adds trade_ranked / invest_ranked / v2_meta to the same file, plus
    # true 14-day ATR% (B2 fix) and avg daily dollar volume from the OHLC
    # pull we already paid for.
    try:
        dollar_vol, atr14 = {}, {}
        for tk, bars in (ohlcv or {}).items():
            tail = bars[-20:]
            dv = [c * v for (_d, _o, _h, _l, c, v) in tail if c and v]
            if dv:
                dollar_vol[tk] = sum(dv) / len(dv)
            # true ATR: max(h-l, |h-prev_c|, |l-prev_c|), 14-day mean, % of last
            trs, prev_c = [], None
            for (_d, _o, h, l, c, _v) in bars[-15:]:
                if h is None or l is None or c is None:
                    prev_c = c if c is not None else prev_c
                    continue
                tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
                trs.append(tr)
                prev_c = c
            last_c = bars[-1][4] if bars and bars[-1][4] else None
            if trs and last_c:
                atr14[tk] = round(sum(trs[-14:]) / len(trs[-14:]) / last_c * 100, 2)
        v2 = stock_engine_v2(weekly, universe, quarterly=quarterly,
                             daily_ret=daily_ret, dollar_vol=dollar_vol, atr14=atr14)
        result["trade_ranked"] = v2["trade_ranked"]
        result["invest_ranked"] = v2["invest_ranked"]
        result["v2_meta"] = v2["meta"]
        # universe v3: every row says what it is, so the screener scope filter
        # can read one field instead of guessing from the ticker
        for _lst in (result.get("stocks") or [], result["trade_ranked"], result["invest_ranked"]):
            for _r in _lst:
                _r["mk"], _r["at"], _r["ccy"] = "US", "stock", "USD"
        if ext:
            # its own file: stocks.json stays the 2 MB the dashboard loads on
            # every open; the screener fetches stocks_ext.json only when the
            # scope leaves "US stocks"
            write_json("stocks_ext", {"asof": _now(), "stocks": ext["stocks"],
                                      "trade_ranked": ext["trade_ranked"],
                                      "invest_ranked": ext["invest_ranked"],
                                      "etfs": ext.get("etfs") or [], "meta": ext["meta"]})
            result["ext_meta"] = ext["meta"]
            print(f"[ext] wrote outputs/stocks_ext.json: EU {len(ext['stocks'])} v1 rows, "
                  f"{len(ext['trade_ranked'])} trade rows, {len(ext['invest_ranked'])} invest rows \u00b7 "
                  f"{len(ext.get('etfs') or [])} bare ETF rows")
        # ---- THE UNIVERSE LEDGER (Tier 0): every name, every run ----------
        # The screener's default view stays passers + near-misses; this file
        # is the search-anything surface behind it. Names the engine could not
        # evaluate (too little history / not in universe CSV) are listed as
        # no_data rather than silently absent — the universe is COMPLETE.
        try:
            _led = dict(v2.get("ledger") or {})
            for _tk in universe:
                if _tk not in _led:
                    _led[_tk] = {"st": "no_data", "gp": 0, "miss": [],
                                 "sec": universe[_tk].get("sector", ""),
                                 "ind": universe[_tk].get("industry", ""),
                                 "mc": round((universe[_tk].get("market_cap") or 0)/1e9, 2)}
            for _tk, _row in _led.items():
                _row["mk"], _row["at"], _row["ccy"] = "US", "stock", "USD"
                _row["nm"] = (universe.get(_tk) or {}).get("name", "")
            if ext:
                for _tk, _row in (ext.get("ledger") or {}).items():
                    _led.setdefault(_tk, _row)
            # the ledger is the search-anything surface: every EU / ETF row is
            # listed even on a run where the ext pull did not happen
            for _tk, _info in universe_ext.items():
                if _tk in _led:
                    continue
                _led[_tk] = {"st": ("secondary" if not _info.get("cap_primary", True) else "no_data"),
                             "gp": 0, "miss": [], "sec": _info.get("sector", ""),
                             "ind": _info.get("industry", ""),
                             "mc": round((_info.get("market_cap") or 0) / 1e9, 2),
                             "mk": _info.get("market", "US"), "at": _info.get("asset_type", "stock"),
                             "ccy": _info.get("currency") or "USD", "nm": _info.get("name", ""),
                             "primary": _info.get("primary_ticker", "")}
            _cnt = {}
            for _r in _led.values():
                _cnt[_r["st"]] = _cnt.get(_r["st"], 0) + 1
            write_json("universe_ledger", {
                "asof": _now(), "count": len(_led), "by_status": _cnt,
                "note": "Gate verdict for every universe name. 'miss' carries "
                        "by-how-much where the gate has a distance.",
                "rows": _led})
            print(f"[ledger] universe_ledger.json: {len(_led)} names — {_cnt}")
        except Exception as e:
            print(f"[ledger] FAILED (non-fatal): {e}")
        vm = v2["meta"]
        print(f"[v2] trade book: {vm['trade_candidates']} candidates, "
              f"{vm['trade_near_misses']} near-misses, {vm['trade_breakouts']} breakouts, "
              f"{vm['ext_hard_capped']} blocked by ext cap")
        print(f"[v2] invest book: {vm['invest_candidates']} candidates, "
              f"{len(vm['industries_passing_v2'])} industries passing (with breadth)")
        # Promotion eligibility (Part 3.5) — the prospective record starts now.
        try:
            evaluate_promotions(v2, weekly, universe, quarterly)
        except Exception as e:
            print(f"[promo] FAILED (non-fatal): {e}")
        # The signal log. Non-fatal: a screener that scored fine must still
        # publish even if the log write fails.
        try:
            _mkt = _signal_market_context()
            _have = [k for k, v in _mkt.items() if v is not None]
            print(f"[signals] market context: {len(_have)}/{len(_mkt)} fields "
                  f"(regime={_mkt.get('regime')}, spx={_mkt.get('spx_close')})"
                  + ("  <-- EMPTY: macro/spx_daily/gex not on disk yet at this step" if not _have else ""))
            _p = write_signal_log(v2, regime=_mkt.get("regime"),
                                  spx=_mkt.get("spx_close"), market=_mkt)
            print(f"[signals] snapshot: {_p or 'already logged today (set PHOENIX_SIGNALS_FORCE=1 to rewrite)'}")
            run_signals_index()
        except Exception as e:
            print(f"[signals] FAILED (non-fatal): {e}")
    except Exception as e:
        result["v2_meta"] = {"error": str(e)}
        print(f"[v2] FAILED (non-fatal): {e}")

    write_json_guarded("stocks", result, _validate_stocks)
    m = result["meta"]
    print(f"[stocks] {m['gate_passers']} passers, {m['breakouts']} breakouts, "
          f"{m['industries_passing']} industries passing")

    # --- charts, from the bars already in memory. No network. ---
    # Only the candidates that made stocks.json, plus anything you've pinned via
    # a committed trades.json — so we don't write 2,893 files for names the
    # dashboard will never open.
    if ohlcv:
        try:
            keep = {c["ticker"] for c in result.get("stocks", [])}
            keep |= _pinned_tickers()
            keep |= _gex_universe_tickers()   # every Phoenix ticker gets a chart
            keep |= _mme_map_tickers()        # MME test names: S5 needs fresh daily bars for ATR(14)
            _all_ohlcv, _all_uni = dict(ohlcv), dict(universe)
            if ext and ohlcv_ext:
                # EU / ETF candidates get their chart from the ext pull
                _all_ohlcv.update(ohlcv_ext)
                try:
                    _all_uni.update({tk: v for tk, v in load_universe_from_csv(
                        markets=("US", "EU"), asset_types=("stock", "etf")).items() if tk not in _all_uni})
                except Exception:
                    pass
                keep |= {c["ticker"] for c in ext.get("stocks", []) if c.get("passer")}
                keep |= {c["ticker"] for c in ext.get("trade_ranked", []) if c.get("passer")}
                # ETFs have no passers: the 150 largest by AUM get a chart file
                keep |= {c["ticker"] for c in (ext.get("etfs") or [])[:150]}
            keep &= set(_all_ohlcv.keys())
            write_charts(_all_ohlcv, weekly_csv=weekly_raw, tickers=sorted(keep),
                         universe=_all_uni, quarterly=quarterly)
        except Exception as e:
            print(f"[charts] FAILED (non-fatal): {e}")
    else:
        print("[charts] skipped — no fresh OHLC this run (charts keep last run's files)")

    # --- EARNINGS AUTO-UPDATE ---
    # The CSV is a snapshot; during earnings season it goes stale in days. Each
    # run we check a capped, rotating slice of the tickers whose next quarter is
    # plausibly out, append anything new to the CSV, and re-derive. Your open
    # positions and plans jump the queue and are checked every single run.
    new_dates, changed = {}, set()
    if not auto_pull:
        print("[earnings] SKIPPED — run_stocks called with auto_pull=False, so "
              "no new quarters can be fetched this run")
    if auto_pull:
        try:
            pinned = _pinned_tickers()
            ranked = _ranked_candidates()
            # NEW-TICKER BACKFILL (2026-07-20): tickers added to universe.csv
            # after the fundamentals export (e.g. PLTR/MSTR/SNOW/UBER/BRK-B)
            # have NO quarterly rows, and the due-queue only iterates quarterly
            # — so they would never be checked. Seed the biggest missing names
            # into the priority head, capped so they can't flood the rotation.
            never_seen = sorted((t for t in universe if t not in quarterly),
                                key=lambda t: -universe[t]["market_cap"])[:10]
            # priority: what you hold/plan first, then the best screener names
            # NAMES THAT JUST REPORTED jump the queue. earnings_state already
            # knows each ticker's date; once that date passes, its numbers are
            # the only ones that actually changed. Without this the rotating
            # cursor can take weeks to reach a megacap that reported yesterday.
            try:
                from datetime import date as _d, timedelta as _td
                _st = (_load_earnings_state() or {}).get("next_dates") or {}
                _today = _d.today(); _lo = _today - _td(days=12)
                just_reported = []
                for _t, _v in _st.items():
                    if not (isinstance(_v, str) and len(_v) == 10):
                        continue
                    try:
                        _dt = _d.fromisoformat(_v)
                    except Exception:
                        continue
                    if _lo <= _dt <= _today:
                        just_reported.append(_t)
                print(f"[earnings] {len(just_reported)} tickers reported in the "
                      f"last 12 days — checked first")
            except Exception as _e:
                just_reported = []
                print(f"[earnings] just-reported scan skipped: {_e}")

            prio = []
            for _t in ([t for t in sorted(pinned)] + just_reported
                       + [t for t in never_seen if t not in pinned]):
                if _t not in prio:
                    prio.append(_t)
            for t in ranked[:60]:
                if t not in prio:
                    prio.append(t)
            rows, new_dates, checked, changed = check_earnings_updates(quarterly, priority=prio)
            if rows:
                added = _append_quarters_to_csv(rows)
                print(f"[earnings] appended {added} new quarters to {FUND_CSV}")
                if added:
                    quarterly = load_quarterly_fundamentals()   # re-derive margins/growth
        except Exception as e:
            print(f"[earnings] FAILED (non-fatal): {e}")

    # Financials for EVERY ticker in the CSV — no gate filter, no network.
    # Hash-gated, but never skipped when earnings just landed.
    try:
        write_financials(quarterly, universe=universe,
                         next_dates=new_dates, force=changed)
    except Exception as e:
        print(f"[fin] FAILED (non-fatal): {e}")
    print("[stocks] wrote outputs/stocks.json")

    # Industry performance (cap-weighted, 4 timeframes) for the Screener industry tile.
    try:
        ind_perf = compute_industry_performance(weekly, universe, daily_ret=daily_ret)
        sec_perf = compute_sector_performance(weekly, universe, daily_ret=daily_ret)
        write_json("sector_perf", {"asof": _now(), "count": len(sec_perf),
                                   "taxonomy": "universe (matches industry.json)",
                                   "sectors": sec_perf})
        print(f"[stocks] wrote outputs/sector_perf.json ({len(sec_perf)} sectors, "
              f"same taxonomy as the industries)")
        write_json("industry", {"asof": result.get("asof"), "count": len(ind_perf),
                                "industries": ind_perf})
        print(f"[stocks] wrote outputs/industry.json ({len(ind_perf)} industries)")
    except Exception as e:
        print(f"[stocks] industry.json skipped: {e}")

    return result

# ============================================================
# CALIBRATION — collect paired engine-vs-source readings, fit per-greek factors.
# The SPY proxy reads low by a (hopefully stable) ratio per greek. We log both,
# then set calib factors = median(source/engine_raw) once the ratios look stable.
# ============================================================
CALIB_LOG = "calibration_log.json"

def calib_log_add(date, source_net_gex, source_vanna, source_charm, source_flip=None):
    """Log today's SOURCE values next to today's engine RAW values (from outputs/gex.json)."""
    import json, os
    # read today's engine raw output
    try:
        with open(os.path.join(OUTPUTS_DIR, "gex.json")) as f:
            gex = json.load(f)
        raw = gex.get("raw", {})
    except Exception as e:
        print(f"Could not read outputs/gex.json: {e}")
        return
    entry = {
        "date": date,
        "engine_net_gex": raw.get("net_gex_B"),
        "engine_vanna": raw.get("net_vanna_B"),
        "engine_charm": raw.get("net_charm_B"),
        "source_net_gex": source_net_gex,
        "source_vanna": source_vanna,
        "source_charm": source_charm,
        # flip offset tracking (added 2026-07-20 after the coach-briefing
        # divergence: engine ~7,450 vs source 7,495.40 on 2026-07-17 — the SPY
        # proxy under-weights deep SPX institutional put OI, e.g. 1.81M
        # contracts at 7,000, pulling the computed flip toward spot).
        "engine_flip": (gex.get("overview") or {}).get("gamma_flip"),
        "engine_spot": (gex.get("overview") or {}).get("spx_spot"),
        "source_flip": source_flip,
    }
    log = []
    if os.path.exists(CALIB_LOG):
        with open(CALIB_LOG) as f:
            log = json.load(f)
    # replace same-date entry if present
    log = [e for e in log if e.get("date") != date]
    log.append(entry)
    with open(CALIB_LOG, "w") as f:
        json.dump(log, f, indent=1)
    print(f"Logged {date}. Total paired readings: {len(log)}")


def _pair_calib_entries(source_rows, engine_by_date):
    """
    PURE. Pair briefing readings with engine git-history readings by date.
    source_rows: [{date, net_gex, vanna, charm, flip, spot}]
    engine_by_date: {date: {net_gex_B, net_vanna_B, net_charm_B, flip, spot}}
    Returns (entries, missing_dates).
    """
    entries, missing = [], []
    for r in source_rows:
        d = r["date"]
        e = engine_by_date.get(d)
        if not e:
            missing.append(d)
            continue
        entries.append({
            "date": d,
            "engine_net_gex": e.get("net_gex_B"),
            "engine_vanna": e.get("net_vanna_B"),
            "engine_charm": e.get("net_charm_B"),
            "engine_flip": e.get("flip"),
            "engine_spot": e.get("spot"),
            "source_net_gex": r.get("net_gex"),
            "source_vanna": r.get("vanna"),
            "source_charm": r.get("charm"),
            "source_flip": r.get("flip"),
            "source_spot": r.get("spot"),
        })
    return entries, missing


def _flip_side_agreement(log):
    """
    PURE. THE metric that matters: does the engine put the gamma flip on the
    same SIDE of spot as the source? Side = the regime call itself.
    Returns (n_comparable, n_agree, disagreements[dates]).
    """
    n, agree, bad = 0, 0, []
    for e in log:
        ef, es = e.get("engine_flip"), e.get("engine_spot")
        sf, ss = e.get("source_flip"), e.get("source_spot")
        if None in (ef, es, sf, ss):
            continue
        n += 1
        if ((ef - es) >= 0) == ((sf - ss) >= 0):
            agree += 1
        else:
            bad.append(e.get("date"))
    return n, agree, bad


def calib_backfill(source_csv="calib_source.csv"):
    """
    Pair the ENTIRE briefing archive against the ENTIRE engine git history.

    Source side: calib_source.csv (date,net_gex,vanna,charm,flip,spot) —
    one line per archived coach briefing.
    Engine side: git history of outputs/gex.json — the Action commits it
    daily and the engine keeps raw uncalibrated values precisely for this.

    Runs inside the Action (calibrate.yml, fetch-depth:0 — a shallow
    checkout has no history and this will find zero commits).
    Merges pairs into calibration_log.json, then runs the analysis.
    """
    import csv, subprocess, os
    if not os.path.exists(source_csv):
        print(f"[calib] {source_csv} not found — add one line per briefing:")
        print("        date,net_gex,vanna,charm,flip,spot")
        return None
    source_rows = []
    with open(source_csv) as f:
        for r in csv.DictReader(f):
            try:
                source_rows.append({
                    "date": r["date"].strip(),
                    "net_gex": float(r["net_gex"]),
                    "vanna": float(r["vanna"]) if r.get("vanna") else None,
                    "charm": float(r["charm"]) if r.get("charm") else None,
                    "flip": float(r["flip"]) if r.get("flip") else None,
                    "spot": float(r["spot"]) if r.get("spot") else None,
                })
            except Exception as e:
                print(f"[calib] bad row skipped: {r} ({e})")
    print(f"[calib] {len(source_rows)} source readings from {source_csv}")

    # engine readings from git history (last commit per calendar date)
    engine_by_date = {}
    try:
        out = subprocess.run(
            ["git", "log", "--format=%H %cs", "--", "outputs/gex.json"],
            capture_output=True, text=True, timeout=120).stdout
        commits = [l.split() for l in out.strip().splitlines() if l.strip()]
        if not commits:
            print("[calib] git history empty — shallow checkout? "
                  "calibrate.yml must use fetch-depth: 0")
        seen_dates = set()
        for h, d in commits:          # newest first; keep last commit per date
            if d in seen_dates:
                continue
            seen_dates.add(d)
            try:
                blob = subprocess.run(["git", "show", f"{h}:outputs/gex.json"],
                                      capture_output=True, text=True,
                                      timeout=60).stdout
                g = json.loads(blob)
                raw, ov = g.get("raw") or {}, g.get("overview") or {}
                if raw.get("net_gex_B") is not None:
                    engine_by_date[d] = {
                        "net_gex_B": raw.get("net_gex_B"),
                        "net_vanna_B": raw.get("net_vanna_B"),
                        "net_charm_B": raw.get("net_charm_B"),
                        "flip": ov.get("gamma_flip"),
                        "spot": ov.get("spx_spot"),
                    }
            except Exception:
                continue
        print(f"[calib] engine readings recovered from git: {len(engine_by_date)} dates")
    except FileNotFoundError:
        print("[calib] git not available — cannot backfill engine side here")
        return None

    entries, missing = _pair_calib_entries(source_rows, engine_by_date)
    if missing:
        print(f"[calib] {len(missing)} briefing dates with no engine commit: "
              f"{', '.join(missing[:8])}{'...' if len(missing) > 8 else ''}")
    # merge into calibration_log.json (replace same-date)
    log = []
    if os.path.exists(CALIB_LOG):
        try:
            log = json.load(open(CALIB_LOG))
        except Exception:
            log = []
    have = {e["date"] for e in entries}
    log = [e for e in log if e.get("date") not in have] + entries
    log.sort(key=lambda e: e.get("date", ""))
    with open(CALIB_LOG, "w") as f:
        json.dump(log, f, indent=1)
    print(f"[calib] calibration_log.json now has {len(log)} paired readings")
    calib_analyze()
    return log


def calib_analyze():
    """Show per-greek source/engine ratios across all logged days + suggested factors."""
    import json, os, statistics
    if not os.path.exists(CALIB_LOG):
        print("No calibration log yet. Run: python phoenix.py --calib-add ...")
        return
    with open(CALIB_LOG) as f:
        log = json.load(f)
    if not log:
        print("Calibration log is empty.")
        return
    print(f"=== Calibration analysis ({len(log)} paired readings) ===\n")
    flips = [(e["date"], e["source_flip"] - e["engine_flip"]) for e in log
             if e.get("source_flip") is not None and e.get("engine_flip") is not None]
    if flips:
        offs = [o for _d, o in flips]
        import statistics as _st
        print("GAMMA FLIP offset (source - engine):")
        for d, o in sorted(flips):
            print(f"  {d}: {o:+.1f} pts")
        print(f"  -> median offset {_st.median(offs):+.1f} pts "
              f"({'STABLE' if len(offs) >= 3 and (max(offs)-min(offs)) < 30 else 'need more data'})")
    n, agree, bad = _flip_side_agreement(log)
    if n:
        pct = agree / n * 100
        print(f"REGIME-SIDE AGREEMENT (flip on same side of spot as source): "
              f"{agree}/{n} ({pct:.0f}%)")
        if bad:
            print(f"  disagreement dates: {', '.join(bad)}")
        print("  This is THE metric: below ~90%, the proxy's regime call is not")
        print("  trustworthy and the flip offset (above) should be applied, or the")
        print("  briefing treated as the SPX regime source of record.\n")
    else:
        print()
    for greek in ["net_gex", "vanna", "charm"]:
        ratios = []
        print(f"{greek.upper()}:")
        for e in sorted(log, key=lambda x: x["date"]):
            eng = e.get(f"engine_{greek}"); src = e.get(f"source_{greek}")
            if eng and src and eng != 0:
                r = src / eng
                ratios.append(r)
                print(f"  {e['date']}: engine {eng:+.2f}  source {src:+.2f}  ratio {r:+.2f}x")
        if ratios:
            med = statistics.median(ratios)
            spread = (max(ratios) - min(ratios))
            stable = "STABLE" if len(ratios) >= 3 and spread < abs(med) * 0.5 else \
                     ("need more data" if len(ratios) < 3 else "UNSTABLE (proxy relationship varies)")
            print(f"  -> median ratio {med:+.2f}x  [{stable}]")
            print(f"     suggested calib factor: {med:.2f}\n")
        else:
            print("  (no valid pairs)\n")
    print("Once ratios are STABLE, set them in the GEX config:")
    print('  "calib_net_gex": <median>, "calib_vanna": <median>, "calib_charm": <median>,')
    print('  "calibrated": True')



# ============================================================
# C1 — CIO THESES IN THE PIPELINE (Layer 4, done right)
# The dashboard's keyless api.anthropic.com call can never work on GitHub
# Pages (CORS/auth — it only works inside the claude.ai artifact sandbox).
# The correct architecture per the Phoenix doc: Claude joins the DAILY BATCH.
# This generates theses for the top trade-book names + breakouts using
# ANTHROPIC_API_KEY from GitHub Secrets and writes outputs/theses.json;
# the dashboard reads the file first and only falls back to a live call.
# ============================================================
THESES_TOP_N = 8

def _thesis_prompt(s, regime):
    lv = s.get("levels") or {}
    return (
        "You are a senior hedge fund PM writing a concise trade thesis for "
        + s.get("ticker", "") + (" (" + s["name"] + ")" if s.get("name") else "") + ". "
        + "Data: industry " + str(s.get("industry")) + ", mcap $" + str(s.get("mcap_B")) + "B, "
        + "trade score " + str(s.get("trade_score")) + "/100, "
        + ("BREAKOUT flagged, " if s.get("breakout") else "")
        + "volume surge " + str(s.get("surge")) + "%, "
        + str(s.get("pos_vs_high")) + "% vs 2yr high, ATR14 " + str(s.get("atr14_pct")) + "%. "
        + "Levels: last " + str(lv.get("last")) + ", resistance " + str(lv.get("resistance"))
        + ", support " + str(lv.get("support")) + ", 50d MA " + str(lv.get("ma50")) + ". "
        + "Macro regime: " + str(regime) + ". "
        + "Write 4 short sections labeled THESIS:, ENTRY:, EXITS:, SIZING: — "
        + "max 120 words total, concrete price levels, no hedging boilerplate."
    )


def run_theses(top_n=None):
    """Generate CIO theses in the batch. Skips cleanly without the API key."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        print("[theses] ANTHROPIC_API_KEY not set — skipping (add it as a GitHub secret to enable)")
        return None
    import requests, time
    top_n = top_n or THESES_TOP_N
    path = os.path.join(OUTPUTS_DIR, "stocks.json")
    if not os.path.exists(path):
        print("[theses] no stocks.json — skipping")
        return None
    try:
        d = json.load(open(path))
    except Exception as e:
        print(f"[theses] stocks.json unreadable: {e}")
        return None
    regime = None
    try:
        regime = json.load(open(os.path.join(OUTPUTS_DIR, "macro.json"))).get("regime")
    except Exception:
        pass
    ranked = d.get("trade_ranked") or d.get("stocks") or []
    picks = [s for s in ranked if s.get("breakout")] + [s for s in ranked if not s.get("breakout")]
    seen, todo = set(), []
    for s in picks:
        if s["ticker"] not in seen:
            seen.add(s["ticker"])
            todo.append(s)
        if len(todo) >= top_n:
            break
    out, ok = {}, 0
    for s in todo:
        try:
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json={"model": "claude-sonnet-4-6", "max_tokens": 400,
                      "messages": [{"role": "user", "content": _thesis_prompt(s, regime)}]},
                timeout=60)
            data = r.json()
            text = "".join(b.get("text", "") for b in data.get("content", [])
                           if b.get("type") == "text").strip()
            if text:
                out[s["ticker"]] = {"text": text, "score": s.get("trade_score"),
                                    "breakout": bool(s.get("breakout"))}
                ok += 1
            else:
                print(f"[theses] {s['ticker']}: empty response "
                      f"({(data.get('error') or {}).get('message', 'no error field')})")
            time.sleep(0.5)
        except Exception as e:
            print(f"[theses] {s['ticker']} failed: {e}")
    write_json("theses", {"asof": _now(), "regime": regime, "theses": out})
    print(f"[theses] wrote outputs/theses.json ({ok}/{len(todo)} generated)")
    return out


# ============================================================
# E2 — PUSH ALERTS via ntfy.sh (free iPhone push, zero infra)
# Set NTFY_TOPIC as a GitHub secret (any hard-to-guess string), then
# subscribe to that topic in the ntfy app. Alerts fire only on CHANGES:
# new breakouts vs the previous run, regime flips, promotion eligibility.
# State lives in outputs/alert_state.json so re-runs don't re-alert.
# ============================================================
def _notify(title, msg, priority="default", tags=None):
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic:
        return False
    import requests
    try:
        requests.post("https://ntfy.sh/" + topic, data=msg.encode("utf-8"),
                      headers={"Title": title, "Priority": priority,
                               "Tags": tags or "chart_with_upwards_trend"},
                      timeout=15)
        return True
    except Exception as e:
        print(f"[alerts] ntfy post failed: {e}")
        return False


def run_alerts():
    """Diff-based alerts: only what CHANGED since the last run (E9 doctrine)."""
    if not os.environ.get("NTFY_TOPIC", ""):
        print("[alerts] NTFY_TOPIC not set — skipping (add it as a GitHub secret to enable)")
        return None
    sp = os.path.join(OUTPUTS_DIR, "alert_state.json")
    state = {}
    if os.path.exists(sp):
        try:
            state = json.load(open(sp))
        except Exception:
            state = {}
    sent = 0

    # new breakouts (prefer the v2 trade book)
    try:
        d = json.load(open(os.path.join(OUTPUTS_DIR, "stocks.json")))
        ranked = d.get("trade_ranked") or d.get("stocks") or []
        brk = sorted(s["ticker"] for s in ranked if s.get("breakout"))
        new = [t for t in brk if t not in set(state.get("breakouts", []))]
        if new:
            if _notify("Phoenix: new breakout" + ("s" if len(new) > 1 else ""),
                       ", ".join(new), tags="rotating_light"):
                sent += 1
        state["breakouts"] = brk
    except Exception as e:
        print(f"[alerts] breakout diff failed: {e}")

    # regime change
    try:
        m = json.load(open(os.path.join(OUTPUTS_DIR, "macro.json")))
        reg = m.get("regime")
        if reg and state.get("regime") and reg != state["regime"]:
            if _notify("Phoenix: regime change",
                       f"{state['regime']} -> {reg} (score {m.get('confidence')})",
                       priority="high", tags="warning"):
                sent += 1
        if reg:
            state["regime"] = reg
    except Exception as e:
        print(f"[alerts] regime diff failed: {e}")

    # promotion eligibility (newly eligible only)
    try:
        p = json.load(open(os.path.join(OUTPUTS_DIR, "promotions.json")))
        elig = sorted(p.get("eligible", []))
        new = [t for t in elig if t not in set(state.get("promo_eligible", []))]
        if new:
            if _notify("Phoenix: promotion ticket",
                       ", ".join(new) + " passed P1-P5 — review for INVESTMENT_CORE",
                       priority="high", tags="arrow_up"):
                sent += 1
        state["promo_eligible"] = elig
    except Exception as e:
        print(f"[alerts] promotion diff failed: {e}")

    with open(sp, "w") as f:
        json.dump(state, f, separators=(",", ":"))
    print(f"[alerts] {sent} notification(s) sent")
    return sent


# ============================================================
# E3b STAGE 0 — GEX UNIVERSE ELIGIBILITY via OCC (keyless, free)
# The Coach's five rules decide which tickers are valid GEX subjects.
# OCC (Options Clearing Corporation) is the clearinghouse for every US listed
# option — its numbers are ground truth, published free with no credentials,
# which is why it (and never IBKR) feeds the GitHub Action.
#
# HONESTY NOTE: OCC's script endpoints are documented, but their exact
# query-parameter grammar could not be fully exercised before shipping (the
# dev sandbox has no network). The fetcher therefore tries several documented
# parameter patterns, logs which one worked, and on total failure logs the
# response head so the Action log itself becomes the debugging tool. All
# failures are non-fatal; the committed gex_universe.json (seeded from
# in-chat IBKR measurements on 2026-07-20) is never overwritten with an
# empty result thanks to the publish gate.
# ============================================================
GEX_UNIVERSE = {
    # THE GEX UNIVERSE IS ELLIOTT'S SCAN AND NOTHING ELSE (Gabriel, 27 Aug 2026).
    # Extracted from all 22 GEX Daily Briefings in the project (2 Jul - 13 Aug
    # 2026): the same 26 tickers appear in every single briefing. SPY rides
    # along as the SPX proxy - the briefing's regime instrument. No hand-picked
    # seed, no top-market-cap fill, no QQQ/IWM. To add a name, Elliott's
    # briefing has to carry it first; then it goes here. The OCC Rules 1-3
    # below still confirm or reject each name with data; this list nominates.
    "seed": ["AAPL", "ALAB", "AMD", "AMZN", "ARM", "AVGO", "CRWD", "GOOG",
             "HOOD", "IBIT", "IBM", "INTC", "LRCX", "META", "DELL", "MRVL",
             "MSFT", "MU", "NVDA", "ORCL", "PLTR", "QCOM", "SNDK", "SNOW",
             "SOFI", "TSLA", "SPCX",
             # QQQ sits on Elliott's map as a name (12 Nov 2026), so it is mapped too (Gabriel, 15 Nov)
             "QQQ",
             "SPY"],
    "seed_source": "GEX Daily Briefing 2026-07-02 .. 2026-08-13 (22 briefings, 26 tickers each)",
    # kept as a ceiling only; the list above is 26 and there is no fill
    "stock_cap": 50,
    "rule1_min_ratio_pct": 10.0,     # options share-equivalents / shares volume
    "rule2_min_contracts": 100_000,  # avg daily options contracts
    "rule3_min_agg_oi": 500_000,     # aggregate OI, chains within 90d
    "trailing_sessions": 20,
    "provisional_min_samples": 8,    # adaptive depth, same pattern as gate I1
    "confirmed_min_samples": 20,
    "max_state_sessions": 30,        # prune history beyond this
}


# SECTOR TOP 5 ON THE MME MAP (Gabriel, 17 Nov 2026). The top five S&P 500 names by market cap of each Select Sector
# SPDR (his "Sector Top 5 - Market Cap and Volume" sheet), minus the ones Elliott's list already carries (NVDA AAPL
# MSFT AVGO MU META AMZN TSLA, GOOGL via GOOG). They get the same chain, dealer map and GEX as the seed names, but
# start as WATCH rows: shown on the MME page, never traded by the forward test. From MME_SECTOR5_JOIN a name joins
# the test once its map row has been clean (today's chain, an options-implied EM, both walls) on the last
# MME_SECTOR5_STREAK maps in a row; it then stays in. outputs/mme_watch.json keeps the record.
MME_SECTOR5 = ["NFLX", "TMUS", "VZ",                       # XLC
               "HD", "MCD", "TJX",                         # XLY
               "BRK.B", "JPM", "V", "MA", "BAC",           # XLF
               "LLY", "JNJ", "ABBV", "UNH", "MRK",         # XLV
               "WMT", "COST", "KO", "PG", "PM",            # XLP
               "XOM", "CVX", "COP", "WMB", "SLB",          # XLE
               "CAT", "GE", "GEV", "RTX", "BA",            # XLI
               "LIN", "NEM", "FCX", "SHW", "ECL",          # XLB
               "NEE", "SO", "CEG", "DUK", "AEP",           # XLU
               "WELL", "PLD", "EQIX", "AMT", "SPG",        # XLRE
               "OKTA"]                                     # added 18 Nov 2026 (Gabriel): traded before; same watch trial
MME_SECTOR5_JOIN = "2026-11-23"
MME_SECTOR5_STREAK = 3


def _mme_sector5_trial(rows, map_date, today):
    """Mark each Sector Top 5 row WATCH (display only) or in the test, and record today's map in mme_watch.json."""
    import os, json
    fp = os.path.join(OUTPUTS_DIR, "mme_watch.json")
    try:
        st = json.load(open(fp))
    except Exception:
        st = {}
    names = st.setdefault("names", {})
    day = str(map_date or today)[:10]
    for tk in MME_SECTOR5:
        r = rows.get(tk)
        clean = bool(r and (r.get("stale_days") or 0) == 0 and r.get("em_src") in ("atm_iv", "options")
                     and r.get("support") is not None and r.get("resist") is not None)
        n = names.setdefault(tk, {"days": {}})
        n["days"][day] = clean
        n["days"] = dict(sorted(n["days"].items())[-15:])
        last = [v for _, v in sorted(n["days"].items())][-MME_SECTOR5_STREAK:]
        if not n.get("joined") and str(today) >= MME_SECTOR5_JOIN and len(last) == MME_SECTOR5_STREAK and all(last):
            n["joined"] = str(today)
        if r:
            streak = 0
            for _, v in sorted(n["days"].items(), reverse=True):
                if not v:
                    break
                streak += 1
            r["sector5"] = True
            r["watch"] = not n.get("joined")
            r["trial"] = {"joined": n.get("joined"), "clean_streak": streak, "join_from": MME_SECTOR5_JOIN,
                          "needs": MME_SECTOR5_STREAK}
    st.update({"asof": _now(), "join_from": MME_SECTOR5_JOIN, "streak_needed": MME_SECTOR5_STREAK,
               "rule": "A Sector Top 5 name joins the MME test from the join date once its map row was clean "
                       "(today's chain, options-implied EM, both walls) on the last N maps in a row."})
    write_json("mme_watch", st)
    return st


def _gex_candidates(cfg=None):
    """
    The GEX-universe candidate list (Tier 2) = Elliott's briefing scan, in
    order, plus SPY as the SPX proxy. No other source (27 Aug 2026: the
    top-market-cap fill and the hand-picked seed are gone - a name is in the
    GEX universe because the briefing scans it, or it is not in). Nomination
    only: run_gex_universe's OCC Rules 1-3 still confirm or reject every name.
    """
    cfg = cfg or GEX_UNIVERSE
    idx = [s for s in cfg["seed"] if s in ("SPY", "QQQ", "IWM")]
    out, seen = [], set()
    for s in cfg["seed"]:
        if s and s not in seen and s not in ("SPY", "QQQ", "IWM"):
            seen.add(s); out.append(s)
    cap = int(cfg.get("stock_cap", 50))
    return out[:cap] + idx


_OCC_BASE = "https://marketdata.theocc.com"


def _occ_get(url, timeout=30):
    """GET an OCC endpoint. Returns (text, ok). Keyless by design."""
    import requests
    try:
        r = requests.get(url, timeout=timeout,
                         headers={"User-Agent": "phoenix-gex-universe/1.0"})
        if r.status_code == 200 and r.content:
            return r.content.decode("utf-8", errors="replace"), True
        return f"HTTP {r.status_code}", False
    except Exception as e:
        return f"error: {e}", False


def _parse_occ_volume_csv(text, symbol):
    """
    Parse an OCC volume-query CSV for one symbol's total options volume.
    Format is defensive: find numeric columns on rows mentioning the symbol
    or on total rows; sum call+put where identifiable, else take the largest
    plausible total. Returns int volume or None.
    """
    import csv as _csv
    import io
    best = None
    try:
        rows = list(_csv.reader(io.StringIO(text)))
    except Exception:
        return None
    for row in rows:
        joined = ",".join(row).upper()
        if symbol.upper() not in joined and "TOTAL" not in joined:
            continue
        nums = []
        for cell in row:
            c = cell.strip().replace(",", "")
            if c.replace(".", "").isdigit():
                try:
                    nums.append(int(float(c)))
                except ValueError:
                    pass
        if nums:
            cand = max(nums)
            if best is None or cand > best:
                best = cand
    return best


def fetch_occ_symbol_volume(symbol, report_date):
    """
    Try the documented OCC volume-query parameter patterns for one symbol/day.
    Returns (volume_int_or_None, pattern_used_or_error_head).
    """
    patterns = [
        # documented legacy grammar migrated to marketdata host
        (f"{_OCC_BASE}/volume-query?reportDate={report_date}&format=csv"
         f"&volumeQueryType=O&symbolType=O&symbol={symbol}&reportType=D"
         f"&accountType=ALL&productKind=ALL&porc=BOTH"),
        (f"{_OCC_BASE}/volume-query?reportDate={report_date}&format=csv"
         f"&volumeQueryType=O&symbolType=O&symbol={symbol}&reportType=D"
         f"&accountType=C&productKind=OSTK&porc=C"),
        (f"{_OCC_BASE}/volume-query?reportDate={report_date}&format=csv"
         f"&symbol={symbol}"),
    ]
    for u in patterns:
        text, ok = _occ_get(u)
        if not ok:
            continue
        vol = _parse_occ_volume_csv(text, symbol)
        if vol is not None and vol > 0:
            return vol, u.split("?")[1][:60]
    return None, (text[:150] if 'text' in dir() else "no response")


def _gexu_state_load():
    import os, json
    p = os.path.join(OUTPUTS_DIR, "gex_universe_state.json")
    if os.path.exists(p):
        try:
            return json.load(open(p))
        except Exception:
            pass
    return {"samples": {}}   # {symbol: {date: opt_volume}}


def _gexu_state_save(state):
    import os, json
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    with open(os.path.join(OUTPUTS_DIR, "gex_universe_state.json"), "w") as f:
        json.dump(state, f, separators=(",", ":"))


def evaluate_gex_universe(samples, shares_avg, cfg=None, ibkr_seed=None,
                          candidates=None):
    """
    PURE FUNCTION. Apply Rules 1-2 (5 pending per-run data; 3 pending OI feed)
    with adaptive data depth: provisional at >=8 samples, confirmed at >=20.
    samples:    {symbol: {date: opt_volume}} accumulated OCC readings
    shares_avg: {symbol: avg daily SHARES volume} from the committed weekly CSV
    ibkr_seed:  {symbol: avg_opt_contracts} manual in-chat IBKR measurements —
                used as the reading while OCC history is still shallow.
    Returns ranked list of dicts.
    """
    cfg = cfg or GEX_UNIVERSE
    # candidates is INJECTED by the caller (run_gex_universe) precisely so this
    # function stays pure — _gex_candidates() reads universe.csv.
    out = []
    for sym in (candidates if candidates is not None else cfg["seed"]):
        s = samples.get(sym, {})
        vals = [v for _d, v in sorted(s.items())[-cfg["trailing_sessions"]:]
                if v is not None]
        n = len(vals)
        occ_avg = round(sum(vals) / n) if vals else None
        seed_avg = (ibkr_seed or {}).get(sym)
        # prefer OCC once it has enough depth; fall back to the IBKR seed
        if n >= cfg["provisional_min_samples"]:
            avg, src = occ_avg, f"OCC ({n} sessions)"
        elif seed_avg is not None:
            avg, src = seed_avg, "IBKR seed (in-chat 2026-07-20)"
        else:
            avg, src = occ_avg, f"OCC ({n} sessions, below provisional floor)"
        sh = shares_avg.get(sym)
        ratio = round(avg * 100 / sh * 100, 1) if (avg and sh) else None
        r1 = ratio is not None and ratio >= cfg["rule1_min_ratio_pct"]
        r2 = avg is not None and avg >= cfg["rule2_min_contracts"]
        depth = ("confirmed" if n >= cfg["confirmed_min_samples"] else
                 "provisional" if n >= cfg["provisional_min_samples"] else
                 "seed" if seed_avg is not None else "insufficient")
        out.append({
            "ticker": sym,
            "avg_opt_contracts_day": avg,
            "avg_daily_shares": round(sh) if sh else None,
            "opt_to_shares_ratio_pct": ratio,
            "rule1_ratio": bool(r1), "rule2_abs_volume": bool(r2),
            "rule3_agg_oi": "pending_oi_feed",
            "rule5_weeklies": "pending_check",
            "eligible_provisional": bool(r1 and r2),
            "occ_sessions": n, "data_depth": depth, "source": src,
        })
    out.sort(key=lambda r: -(r["opt_to_shares_ratio_pct"] or 0))
    for i, r in enumerate(out):
        r["rank"] = i + 1
    return out


def run_gex_universe():
    """
    Stage-0 daily accumulator + evaluator. Samples today's OCC volume for the
    seed list, appends to state, evaluates rules, writes gex_universe.json
    (guarded — a broken OCC day never blanks the file).
    """
    from datetime import date, timedelta
    cfg = GEX_UNIVERSE
    # report date: OCC publishes T+0 evening / T+1; ask for the last weekday
    d = date.today()
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    rd = d.strftime("%Y%m%d")

    state = _gexu_state_load()
    samples = state.setdefault("samples", {})
    got, failed, pattern_note = 0, 0, None
    import time
    _gex_cands = _gex_candidates(cfg)   # computed ONCE per run (reads universe.csv)
    print(f"[gexu] {len(_gex_cands)} candidates "
          f"(Elliott's briefing scan only - {cfg.get('seed_source', 'see GEX_UNIVERSE')})")
    for sym in _gex_cands:
        if samples.get(sym, {}).get(rd) is not None:
            continue   # already sampled today
        vol, note = fetch_occ_symbol_volume(sym, rd)
        if vol is not None:
            samples.setdefault(sym, {})[rd] = vol
            got += 1
            if pattern_note is None:
                pattern_note = note
        else:
            failed += 1
            if failed == 1:
                print(f"[gexu] OCC parse failed for {sym}; response head: {note}")
        time.sleep(0.4)
    # prune
    for sym in list(samples):
        keep = sorted(samples[sym])[-cfg["max_state_sessions"]:]
        samples[sym] = {k: samples[sym][k] for k in keep}
    _gexu_state_save(state)
    if pattern_note:
        print(f"[gexu] OCC pattern OK: ...{pattern_note}")
    print(f"[gexu] sampled {got} symbols, {failed} failed ({rd})")

    # shares volume from committed weekly history (last 4 complete weeks / 5)
    weekly = load_weekly_from_csv()
    shares_avg = {}
    for sym in _gex_cands:
        bars = weekly.get(sym) or []
        wv = [v for (_d, _c, v) in bars[-5:-1] if v]
        if wv:
            shares_avg[sym] = sum(wv) / len(wv) / 5.0

    # IBKR seed readings from the committed file (in-chat measurements)
    ibkr_seed = {}
    import os, json
    p = os.path.join(OUTPUTS_DIR, "gex_universe.json")
    if os.path.exists(p):
        try:
            for r in json.load(open(p)).get("universe", []):
                if "IBKR" in str(r.get("source", "")) and r.get("avg_opt_contracts_day"):
                    ibkr_seed[r["ticker"]] = r["avg_opt_contracts_day"]
        except Exception:
            pass

    universe = evaluate_gex_universe(samples, shares_avg, cfg, ibkr_seed,
                                     candidates=_gex_cands)
    payload = {
        "asof": _now(),
        "spec": "PHOENIX_REVIEW.md Part 4 E3b — Stage 0 (Coach's rules)",
        "notes": [
            "Rules 1-2 live (OCC accumulator with IBKR in-chat seed fallback)",
            "Rule 3 (agg 90d OI >= 500k) pending OCC OI-report integration",
            "Rule 4 (0DTE exclusion) pending — current volumes include 0DTE",
            "Rule 5 (weeklies) pending per-ticker check",
            "eligible_provisional = Rules 1+2 only",
        ],
        "universe": universe,
    }
    def _validate_gexu(pl):
        n = sum(1 for r in pl.get("universe", [])
                if r.get("avg_opt_contracts_day"))
        return [] if n >= 3 else [f"only {n} symbols with volume readings"]
    write_json_guarded("gex_universe", payload, _validate_gexu)
    elig = [r["ticker"] for r in universe if r["eligible_provisional"]]
    print(f"[gexu] {len(elig)} provisionally eligible: {', '.join(elig) or 'none'}")
    return payload



# ============================================================
# E3b STAGE 1 — PER-STOCK GEX for eligibility passers only
# Direct single-stock chains (scale=1, no proxy — the SPY x10 problem is
# SPX-specific; single-stock yfinance chains return real OI). Bounded to the
# Stage-0 eligible list so we never draw confident walls on thin chains.
# Same wall-selection rules as the index engine: tactical walls = NEAREST
# qualifying strike to spot, magnets separate, levels ordered by distance.
# Output: outputs/gex_stocks/TK.json (same schema as gex.json).
# ============================================================
GEX_STOCKS = {
    "max_expiries": 8,        # chains within ~90d; single names need fewer
    "otm_band": 0.20,         # wider than index: single stocks move more
    "min_strikes": 10,        # per-ticker degenerate floor (Rule-3 spirit)
    "min_total_oi": 20000,
    "min_put_oi": 500,
}


def fetch_stock_chain_yfinance(symbol):
    """Fetch a single stock's option chain (<=90d). Returns (chain, spot)."""
    import yfinance as yf
    from datetime import datetime, timedelta
    tk = yf.Ticker(symbol)
    spot = float(tk.history(period="1d")["Close"].iloc[-1])
    now = datetime.now()
    horizon = now + timedelta(days=90)
    exps = [e for e in tk.options
            if datetime.strptime(e, "%Y-%m-%d") <= horizon][:GEX_STOCKS["max_expiries"]]
    chain = []
    for exp in exps:
        T = max((datetime.strptime(exp, "%Y-%m-%d") - now).days, 1) / 365.0
        try:
            oc = tk.option_chain(exp)
        except Exception:
            continue
        for df, kind in [(oc.calls, "call"), (oc.puts, "put")]:
            for _, row in df.iterrows():
                chain.append({"strike": float(row["strike"]), "T_years": T,
                              "kind": kind,
                              "open_interest": row.get("openInterest"),
                              "iv": row.get("impliedVolatility")})
    return chain, spot


# ============================================================
# IMPLIED VOLATILITY + EXPECTED MOVE
# Two tiers, because a chain costs one HTTP call per expiry per name:
#   A (every run)  — the book, plans, the watchlist, the screener's leaders.
#   B (weekends)   — the S&P 500, so a name you look up on a whim is at worst
#                    six days old rather than absent.
# Expected move comes from the ATM straddle mid when the quotes are usable and
# from IV x S x sqrt(T) when they are not; the method is recorded on every row.
# A number is never printed as live when it is not: each row carries the spot it
# was computed against and the earnings date known at the time, and the app
# decides fresh / aged / invalid from those. The pos_vs_high lesson — a field
# that silently prints a wrong constant is worse than one that says nothing.
# ============================================================
IVEM = {
    "max_expiries": 3,          # nearest three, enough for near-term EM + an earnings-spanning one
    "min_dte": 3,               # under 3 days the straddle is mostly gamma, not a move estimate
    "max_dte": 75,
    "tier_a_cap": 160,
    "tier_b_cap": 520,
    "hist_days": 260,           # one year of ATM IV, for the percentile
    "req_gap": 0.35,            # Yahoo throttles the options endpoint harder than quotes
}


def _spx_constituents():
    """S&P 500 members, from the first source that answers with a plausible list:
    the datasets/s-and-p-500-companies CSV (stable, plain), Wikipedia, then the 520
    biggest names in our own universe.csv. The last one cannot fail.
    21 Sep 2026: the weekend refresh added 38 names instead of ~500 — the Wikipedia
    parse returned too few and the fallback read a BASE_DIR that does not exist."""
    import re as _re, requests, csv, io, os
    H = {"User-Agent": "phoenix-research/1.0"}
    try:
        r = requests.get("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv",
                         headers=H, timeout=45)
        syms = [row.get("Symbol", "").strip().replace(".", "-") for row in csv.DictReader(io.StringIO(r.text))]
        syms = [x for x in syms if x]
        if len(syms) >= 450:
            return sorted(set(syms))
        print(f"[ivem] constituents.csv gave {len(syms)} — trying Wikipedia")
    except Exception as e:
        print(f"[ivem] constituents.csv unavailable ({type(e).__name__}) — trying Wikipedia")
    try:
        h = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", headers=H, timeout=45).text
        tbl = h[h.index('id="constituents"'):]
        tbl = tbl[:tbl.index("</table>")]
        syms = []
        for tr in _re.findall(r"<tr>(.*?)</tr>", tbl, _re.S):
            m = _re.search(r"<td[^>]*>\s*(?:<a[^>]*>)?\s*([A-Z][A-Z.\-]{0,6})\s*(?:</a>)?\s*</td>", tr)
            if m:
                syms.append(m.group(1).replace(".", "-"))
        if len(syms) >= 450:
            return sorted(set(syms))
        print(f"[ivem] Wikipedia parse gave {len(syms)} — falling back to our biggest names")
    except Exception as e:
        print(f"[ivem] Wikipedia unavailable ({type(e).__name__}) — falling back to our biggest names")
    rows = []
    for pth in ("universe.csv", os.path.join("data", "universe.csv")):
        try:
            rows = list(csv.DictReader(open(pth, encoding="utf-8-sig")))
            break
        except Exception:
            continue
    def cap(r):
        try:
            return float(r.get("market_cap") or 0)
        except Exception:
            return 0.0
    rows = [r for r in rows if cap(r) > 0 and (r.get("market") or "US") == "US"]
    rows.sort(key=lambda r: -cap(r))
    return sorted({r["ticker"] for r in rows[:IVEM["tier_b_cap"]]})


def _ivem_tier_a():
    """Everything a decision could touch today."""
    out = []
    def add(seq):
        for t in seq or []:
            t = (t or "").upper().strip()
            if t and t not in out:
                out.append(t)
    try:
        add(t.get("ticker") for t in _load_trades() if t.get("status") in ("open", "plan"))
    except Exception:
        pass
    for fn in (_pinned_tickers, _watchlist_tickers, _ranked_candidates):
        try:
            v = fn()
            add(v if isinstance(v, (list, tuple, set)) else list(v))
        except Exception:
            pass
    return out[:IVEM["tier_a_cap"]]


def _ivem_queue():
    """Names the app asked to refresh (Supabase refresh_queue). Drained on every run."""
    try:
        rows = _sb_get("refresh_queue", {"select": "ticker,requested_at", "done": "eq.false",
                                         "order": "requested_at.asc"}, limit=200) or []
    except Exception as e:
        print(f"[ivem] refresh queue unreadable: {e}")
        return []
    return [(r.get("ticker") or "").upper() for r in rows if r.get("ticker")]


def _ivem_queue_clear(tickers):
    import os, requests
    url, key = _sb_env()
    if not (url and key and tickers):
        return
    try:
        requests.patch(f"{url}/rest/v1/refresh_queue",
                       headers={"apikey": key, "Authorization": f"Bearer {key}",
                                "Content-Type": "application/json", "Prefer": "return=minimal"},
                       params={"ticker": "in.(" + ",".join(tickers) + ")", "done": "eq.false"},
                       json={"done": True, "done_at": _now()}, timeout=30)
    except Exception as e:
        print(f"[ivem] queue clear failed: {e}")


def _atm_from_chain(calls, puts, spot):
    """(straddle_mid, atm_iv, strike, quality) for the strike nearest spot.
    quality: 'quoted' when both legs have a two-sided market, else 'iv_only'."""
    if not calls or not puts:
        return None, None, None, "no_chain"
    ks = sorted({r["strike"] for r in calls} & {r["strike"] for r in puts},
                key=lambda k: abs(k - spot))
    if not ks:
        return None, None, None, "no_pair"
    k = ks[0]
    c = next(r for r in calls if r["strike"] == k)
    p = next(r for r in puts if r["strike"] == k)
    ivs = [x for x in (c.get("iv"), p.get("iv")) if x and 0.01 < x < 5]
    atm_iv = sum(ivs) / len(ivs) if ivs else None

    def mid(r):
        b, a = r.get("bid"), r.get("ask")
        if b and a and a > 0 and b > 0 and (a - b) / ((a + b) / 2) < 0.60:
            return (b + a) / 2
        lp = r.get("last")
        return lp if lp and lp > 0 else None
    cm, pm = mid(c), mid(p)
    if cm and pm:
        return cm + pm, atm_iv, k, "quoted"
    return None, atm_iv, k, "iv_only"


def _ivem_chain(symbol):
    """Nearest expiries with bid/ask kept — fetch_stock_chain_yfinance drops them."""
    import yfinance as yf
    from datetime import datetime
    tk = yf.Ticker(symbol)
    hist = tk.history(period="3mo")
    if hist is None or len(hist) < 20:
        return None, None, None
    closes = [float(x) for x in hist["Close"].dropna()]
    highs = [float(x) for x in hist["High"].dropna()]
    lows = [float(x) for x in hist["Low"].dropna()]
    spot = closes[-1]
    now = datetime.now()
    exps = []
    for e in (tk.options or []):
        try:
            dte = (datetime.strptime(e, "%Y-%m-%d") - now).days
        except Exception:
            continue
        if IVEM["min_dte"] <= dte <= IVEM["max_dte"]:
            exps.append((e, dte))
        if len(exps) >= IVEM["max_expiries"]:
            break
    out = []
    for e, dte in exps:
        try:
            oc = tk.option_chain(e)
        except Exception:
            continue
        def rows(df):
            r = []
            for _, x in df.iterrows():
                r.append({"strike": float(x["strike"]), "bid": float(x.get("bid") or 0) or None,
                          "ask": float(x.get("ask") or 0) or None, "last": float(x.get("lastPrice") or 0) or None,
                          "iv": float(x.get("impliedVolatility") or 0) or None,
                          "oi": int(x.get("openInterest") or 0)})
            return r
        out.append({"expiry": e, "dte": dte, "calls": rows(oc.calls), "puts": rows(oc.puts)})
    return spot, out, (closes, highs, lows)


def _realised_vol(closes, n=30):
    import math
    r = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
    r = r[-n:]
    if len(r) < 10:
        return None
    m = sum(r) / len(r)
    var = sum((x - m) ** 2 for x in r) / (len(r) - 1)
    return math.sqrt(var) * math.sqrt(252) * 100


def _atr14(highs, lows, closes):
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    trs = trs[-14:]
    return (sum(trs) / len(trs)) if len(trs) == 14 else None


def run_iv_em(tier_b=None):
    """Write outputs/iv_em.json. tier_b=None decides by weekday (Sat/Sun = full S&P 500)."""
    import os, json, math, time
    from datetime import datetime, timezone
    path = os.path.join(OUTPUTS_DIR, "iv_em.json")
    hist_path = os.path.join(OUTPUTS_DIR, "iv_history.json")
    prev, hist = {}, {}
    try:
        prev = json.load(open(path)).get("tickers", {}) or {}
    except Exception:
        pass
    try:
        hist = json.load(open(hist_path)) or {}
    except Exception:
        pass

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if tier_b is None:
        tier_b = datetime.now(timezone.utc).weekday() >= 5
    a = _ivem_tier_a()
    queued = _ivem_queue()
    names = list(dict.fromkeys(queued + a))
    tier = {t: "A" for t in names}
    if tier_b:
        for t in _spx_constituents():
            if t not in tier:
                names.append(t); tier[t] = "B"
    earn = (_load_earnings_state() or {}).get("next_dates", {})

    out = dict(prev)                      # keep yesterday's rows; today's overwrite theirs
    n_ok = n_proxy = n_none = n_fail = 0
    t0 = time.time()
    C = {"ok": 0, "proxy": 0, "none": 0}
    def _ivem_store(tk, spot, chains, bars):
        if not spot or not chains:
            out[tk] = {"asof": today, "tier": tier.get(tk, "B"), "coverage": "no_chain", "spot": spot}
            C["none"] += 1
            return
        closes, highs, lows = bars
        near = chains[0]
        strad, atm_iv, k, quality = _atm_from_chain(near["calls"], near["puts"], spot)
        dte = near["dte"]
        if strad:
            em_abs, method = strad, "straddle"
        elif atm_iv:
            em_abs, method = spot * atm_iv * math.sqrt(dte / 365.0), "iv_proxy"
        else:
            out[tk] = {"asof": today, "tier": tier.get(tk, "B"), "coverage": "no_chain", "spot": round(spot, 2)}
            C["none"] += 1
            return
        C["ok"] += 1 if method == "straddle" else 0
        C["proxy"] += 1 if method == "iv_proxy" else 0

        rv30 = _realised_vol(closes, 30)
        atr = _atr14(highs, lows, closes)
        iv_pct = (atm_iv * 100) if atm_iv else None
        iv_daily_pct = (iv_pct / math.sqrt(252)) if iv_pct else None
        atr_pct = (atr / spot * 100) if atr else None
        # the IBM rule: size from the wider of what options imply and what the tape did
        basis = None
        if iv_daily_pct and atr_pct:
            basis = "realised" if atr_pct > iv_daily_pct else "implied"

        h = hist.setdefault(tk, {})
        if iv_pct:
            h[today] = round(iv_pct, 2)
            for d in sorted(h)[:-IVEM["hist_days"]]:
                h.pop(d, None)
        vals = sorted(h.values())
        pctile = (100.0 * sum(1 for v in vals if v <= (iv_pct or 0)) / len(vals)) if len(vals) >= 20 else None

        # an expiry that spans the next earnings date, when we know it
        ed = earn.get(tk)
        em_earn = None
        if ed:
            for c in chains:
                if c["expiry"] >= ed:
                    st, iv2, _, _ = _atm_from_chain(c["calls"], c["puts"], spot)
                    if st:
                        em_earn = {"expiry": c["expiry"], "dte": c["dte"], "pct": round(st / spot * 100, 2)}
                    elif iv2:
                        em_earn = {"expiry": c["expiry"], "dte": c["dte"],
                                   "pct": round(iv2 * math.sqrt(c["dte"] / 365.0) * 100, 2), "proxy": True}
                    break

        out[tk] = {
            "asof": today, "tier": tier.get(tk, "B"), "coverage": method,
            "spot": round(spot, 2), "atm_strike": k, "expiry": near["expiry"], "dte": dte,
            "em_abs": round(em_abs, 2), "em_pct": round(em_abs / spot * 100, 2),
            "em_daily_pct": round(em_abs / spot * 100 / math.sqrt(max(dte, 1)), 2),
            "iv_annual_pct": round(iv_pct, 1) if iv_pct else None,
            "iv_daily_pct": round(iv_daily_pct, 2) if iv_daily_pct else None,
            "iv_daily_abs": round(spot * iv_daily_pct / 100, 2) if iv_daily_pct else None,
            "rv30_pct": round(rv30, 1) if rv30 else None,
            "spread_pts": round((iv_pct - rv30), 1) if (iv_pct and rv30) else None,
            "iv_percentile_52w": round(pctile) if pctile is not None else None,
            "iv_hist_days": len(vals),
            "atr14": round(atr, 2) if atr else None,
            "atr14_pct": round(atr_pct, 2) if atr_pct else None,
            "rv_daily_pct": round(rv30 / math.sqrt(252), 2) if rv30 else None,
            "stop_basis": basis,
            "stop_floor_pct": round(max(x for x in (iv_daily_pct, atr_pct) if x), 2) if (iv_daily_pct or atr_pct) else None,
            "next_earnings": ed, "em_to_earnings": em_earn,
            "quality": quality,
        }

    failed_first = []
    def _fetch(tk):
        time.sleep(IVEM["req_gap"])
        return _ivem_chain(tk)
    queue = list(names)
    for i, tk in enumerate(queue + [None]):
        if tk is None:
            # retry pass: Yahoo's options endpoint throttles in bursts; a cool-down clears most of it
            if failed_first:
                print(f"[ivem] retrying {len(failed_first)} failed name(s) after a 20s cool-down")
                time.sleep(20)
                queue2 = list(failed_first); failed_first.clear()
                for tk2 in queue2:
                    try:
                        spot, chains, bars = _fetch(tk2)
                    except Exception as e:
                        n_fail += 1
                        prev_row = out.get(tk2) or {}
                        if prev_row.get("coverage") in ("straddle", "iv_proxy"):
                            prev_row["refresh_failed"] = today      # keep the last good read, say it is not today's
                        else:
                            out[tk2] = {"asof": today, "tier": tier.get(tk2, "B"), "coverage": "failed",
                                        "reason": f"{type(e).__name__}: {str(e)[:80]}"}
                        continue
                    _ivem_store(tk2, spot, chains, bars)
            continue
        try:
            spot, chains, bars = _fetch(tk)
        except Exception as e:
            failed_first.append(tk)
            if len(failed_first) <= 3:
                print(f"[ivem] {tk}: {type(e).__name__}: {e} (will retry)")
            continue
        _ivem_store(tk, spot, chains, bars)
    json.dump(hist, open(hist_path, "w"), separators=(",", ":"))
    write_json("iv_em", {
        "asof": _now(), "date": today,
        "source": "Yahoo option chains; expected move from the ATM straddle mid, "
                  "IV x S x sqrt(T) when quotes are unusable (method on every row)",
        "note": "Rows carry the spot they were computed against and the earnings date known then. "
                "A row is stale by age, and INVALID once earnings have passed or spot has moved far "
                "from the quote — the app decides which.",
        "tier_a": len([t for t in names if tier.get(t) == 'A']),
        "tier_b_refreshed": bool(tier_b),
        "ticker_count": len(out),
        "tickers": out})
    if queued:
        _ivem_queue_clear(queued)
    n_ok, n_proxy, n_none = C["ok"], C["proxy"], C["none"]
    msg = (f"{len(names)} requested ({len([t for t in names if tier.get(t)=='A'])} tier A"
           f"{', S&P 500 refreshed' if tier_b else ''}) · {n_ok} straddle · {n_proxy} iv-proxy · "
           f"{n_none} no chain · {n_fail} failures · {len(out)} on file · {int(time.time()-t0)}s")
    print(f"[ivem] {msg}")
    sb_heartbeat("iv_em", n_fail < max(5, len(names) * 0.2), msg)
    return out


def run_gex_stocks(tickers=None):
    """Compute per-stock GEX for Stage-0 eligible names. Non-fatal per ticker."""
    import os, json, time
    if tickers is None:
        p = os.path.join(OUTPUTS_DIR, "gex_universe.json")
        if not os.path.exists(p):
            # fall back to the raw seed list so per-stock GEX works even before
            # the first Stage-0 accumulation run.
            uni = [{"ticker": t} for t in GEX_UNIVERSE["seed"]]
            print(f"[gexs] no gex_universe.json yet — using raw seed list "
                  f"({len(uni)} names)")
            p = None
        if p is not None:
            try:
                uni = json.load(open(p)).get("universe", [])
            except Exception as e:
                print(f"[gexs] gex_universe.json unreadable: {e}")
                uni = []
        # UNION with the raw seed list (fix 2026-07-23): gex_universe.json only
        # holds names Stage 0 has ACCUMULATED so far (often just a handful), so
        # reading it alone silently skipped most seed names — AAPL et al. got no
        # histogram. The histogram is a planning tool: compute it for every seed
        # name plus anything Stage 0 has found, not just the Rules 1-2 passers.
        names = [r["ticker"] for r in uni if r.get("ticker")]
        names += [t for t in GEX_UNIVERSE["seed"] if t not in names]
        names += [t for t in _pinned_tickers() if t not in names]
        tickers = [t for t in names if t not in ("SPY", "QQQ", "IWM")]
    if not tickers:
        print("[gexs] no GEX-universe tickers to compute")
        return None
    out_dir = os.path.join(OUTPUTS_DIR, "gex_stocks")
    os.makedirs(out_dir, exist_ok=True)
    # temporarily tighten engine guards to single-stock scale
    ok = 0
    cfg = GEX_STOCKS
    for sym in tickers:
        try:
            chain, spot = fetch_stock_chain_yfinance(sym)
            band = cfg["otm_band"]
            old_band = GEX["otm_band"]
            GEX["otm_band"] = band
            try:
                res = gex_engine(chain, spot, scale=1.0)
            finally:
                GEX["otm_band"] = old_band
            # per-ticker degenerate floors (thinner than index, but real)
            diag = res.get("diagnostics") or {}
            n_strikes = len(res.get("profile") or [])
            total_oi = sum((p.get("coi", 0) + p.get("poi", 0))
                           for p in (res.get("profile") or []))
            if res.get("error") or n_strikes < cfg["min_strikes"] or total_oi < cfg["min_total_oi"]:
                res["stock_validity"] = "INVALID_THIN_CHAIN"
                print(f"[gexs] {sym}: thin chain ({n_strikes} strikes, {int(total_oi)} OI) — flagged")
            else:
                res["stock_validity"] = "ok"
                ok += 1
            res["ticker"] = sym
            res["source"] = f"yfinance direct chain (scale=1, {cfg['max_expiries']} exp <=90d)"
            safe = sym.replace("/", "-").replace(".", "-")
            with open(os.path.join(out_dir, f"{safe}.json"), "w") as f:
                json.dump(res, f, separators=(",", ":"))
            time.sleep(0.6)
        except Exception as e:
            print(f"[gexs] {sym} failed: {e}")
    print(f"[gexs] wrote {ok} valid per-stock GEX files to outputs/gex_stocks/")
    return ok



# ============================================================
# VIX TERM STRUCTURE — automated (replaces the manual paste workflow)
# Tier 1: Yahoo's VIX index family — ^VIX9D (9-day), ^VIX (30-day),
# ^VIX3M, ^VIX6M — the same reliable index endpoint the macro pull uses.
# Not the full VX futures ladder, but a real 4-point term structure that
# carries the signal the tile exists for: contango vs backwardation and
# the front/back spread. Writes the EXACT schema the dashboard already
# reads ({spot, futures:[{label,value}]}), guarded so a bad pull keeps
# the last good file (or a manually pasted one). A manually uploaded
# vix_term.json with MORE points (true futures curve) is still valid —
# this only overwrites when it has fresh data of its own.
# Tier 2 (future): CBOE settlement CSVs for the true VX futures curve.
# ============================================================
def run_vix_term():
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[vixterm] yfinance unavailable: {e}")
        return None
    series = [("^VIX9D", "9D"), ("^VIX", "30D"), ("^VIX3M", "3M"), ("^VIX6M", "6M")]
    vals = {}
    for sym, label in series:
        try:
            h = yf.Ticker(sym).history(period="5d")["Close"].dropna()
            if len(h):
                vals[label] = round(float(h.iloc[-1]), 2)
        except Exception:
            continue
    if "30D" not in vals or len(vals) < 3:
        print(f"[vixterm] insufficient pull ({list(vals)}) — keeping previous file")
        return None
    futures = [{"label": lb, "value": vals[lb]} for _s, lb in series if lb in vals]
    # "spot" must agree with the regime tile, which reads the completed daily
    # close series. Ticker.history's last row can be a PARTIAL pre-open bar
    # (the 14.90-vs-15.46 split Gabriel caught on 10 Aug): prefer the macro
    # series' last close, fall back to the pulled 30D value, and say which.
    spot_v, spot_src = vals["30D"], "vix_30d_pull"
    try:
        import json as _j
        _ms = _j.load(open(os.path.join(OUTPUTS_DIR, "macro_series.json")))
        _rows = _ms.get("series") or []            # a LIST of daily row dicts
        _last = next((r.get("vix") for r in reversed(_rows)
                      if r.get("vix") is not None), None)
        if _last:
            spot_v, spot_src = round(float(_last), 2), "macro_daily_close"
    except Exception:
        pass
    payload = {
        "asof": _now(),
        "source": "yahoo_vix_indices",
        "note": "4-point index term structure (9D/30D/3M/6M), auto-generated. "
                "A manually uploaded VX futures ladder can overwrite this file "
                "and survives failed pulls (guarded writes).",
        "spot": spot_v,
        "spot_source": spot_src,
        "futures": futures,
    }
    def _validate(pl):
        return [] if len(pl.get("futures") or []) >= 3 else ["fewer than 3 curve points"]
    write_json_guarded("vix_term", payload, _validate)
    front, back = futures[0]["value"], futures[-1]["value"]
    shape = "CONTANGO" if back > front else ("BACKWARDATION" if back < front else "FLAT")
    pts = ", ".join(str(f["label"]) + " " + str(f["value"]) for f in futures)
    print(f"[vixterm] wrote vix_term.json: {pts} -> {shape}")
    return payload


# ============================================================
# SCHEDULER — orchestrates the daily run
# ============================================================

def run_detail_bundle():
    """
    THE guaranteed detail-page data source (2026-07-20 rebuild).

    Writes ONE file — outputs/detail_bundle.json — containing, for every
    GEX-universe + pinned ticker, everything the ticker detail page needs:
      - financials: last 8 quarters straight from the committed CSV (NO network)
      - ratings + earnings + profile: from Yahoo, but only for this small set
        (~24 seed names), so it never hits the per-ticker throttle that limits
        the full run_research pass.

    This runs UNCONDITIONALLY in the pipeline — it does not depend on the OHLCV
    pull (which can be skipped when the market is closed, stranding chart-file
    embeds), and it is not behind the write_financials hash gate. If Yahoo
    throttles, financials still populate from the CSV. This is the file the
    dashboard reads FIRST for financials/ratings/earnings.
    """
    import os, json
    # who to cover: GEX universe seed + pinned trades (the names actually opened)
    want = set(_gex_candidates(GEX_UNIVERSE)) | _pinned_tickers()
    want.discard("SPY"); want.discard("QQQ"); want.discard("IWM")
    want = sorted(want)

    # financials from the committed CSV — always available, no network
    quarterly = load_quarterly_fundamentals(FUND_CSV) if os.path.exists(FUND_CSV) else {}
    universe = load_universe_from_csv()

    bundle = {}
    for tk in want:
        entry = {"quarters": [], "pe": None, "ratings": None,
                 "earnings": {}, "profile": {}}
        qs = quarterly.get(tk)
        if qs:
            entry["quarters"] = qs[-8:]
            u = universe.get(tk) or {}
            mc = u.get("market_cap")
            if u:
                entry["profile"] = {"name": u.get("name"), "sector": u.get("sector"),
                                    "industry": u.get("industry")}
            if mc:
                nis = [q.get("net_income_B") for q in qs[-4:]
                       if q.get("net_income_B") is not None]
                if len(nis) == 4 and sum(nis) > 0:
                    entry["pe"] = round(mc / 1e9 / sum(nis), 1)
        bundle[tk] = entry

    # ratings/earnings/profile from Yahoo — small set, paced.
    # CSV-derived data above covers every name in `want` (free, no network).
    # The Yahoo pass deliberately stays on the ORIGINAL small set: seed +
    # pinned. Widening it to the full ~50-name GEX universe would break this
    # step's stated guarantee of never hitting the per-ticker throttle.
    # Everything else keeps its coverage from the rotating run_research pass.
    yahoo_want = sorted((set(GEX_UNIVERSE["seed"]) | _pinned_tickers())
                        - {"SPY", "QQQ", "IWM"})
    print(f"[detail] bundle covers {len(want)} names; "
          f"Yahoo pass on {len(yahoo_want)} (seed + pinned)")
    try:
        import yfinance as yf
        import time
        got = 0
        for tk in yahoo_want:
            try:
                t = yf.Ticker(tk)
                info = {}
                try:
                    info = t.info or {}
                except Exception:
                    info = {}
                if info:
                    prof = bundle[tk]["profile"]
                    prof["name"] = info.get("longName") or info.get("shortName") or prof.get("name") or tk
                    prof["exchange"] = info.get("exchange")
                    prof["summary"] = info.get("longBusinessSummary")
                    prof["employees"] = info.get("fullTimeEmployees")
                    prof["div_yield"] = info.get("dividendYield")
                    prof["recommendation"] = info.get("recommendationKey")
                    prof["target_mean"] = info.get("targetMeanPrice")
                    prof["forward_pe"] = info.get("forwardPE")
                    bundle[tk]["quote"] = {
                        "last": info.get("currentPrice") or info.get("regularMarketPrice"),
                        "prev": info.get("previousClose") or info.get("regularMarketPreviousClose"),
                        "mcap_B": round(info.get("marketCap") / 1e9, 2) if info.get("marketCap") else None,
                    }
                    if info.get("trailingPE"):
                        bundle[tk]["pe"] = round(info["trailingPE"], 1)
                    got += 1
                try:
                    rec = t.recommendations
                    if rec is not None and len(rec) > 0:
                        r = rec.iloc[0]
                        bundle[tk]["ratings"] = {
                            "strong_buy": int(r.get("strongBuy", 0) or 0),
                            "buy": int(r.get("buy", 0) or 0),
                            "hold": int(r.get("hold", 0) or 0),
                            "sell": int(r.get("sell", 0) or 0),
                            "strong_sell": int(r.get("strongSell", 0) or 0),
                        }
                except Exception:
                    pass
                try:
                    cal = t.calendar
                    if isinstance(cal, dict):
                        ed = cal.get("Earnings Date")
                        if isinstance(ed, list) and ed:
                            ed = ed[0]
                        if ed is not None:
                            bundle[tk]["earnings"]["next_date"] = ed.strftime("%Y-%m-%d") if hasattr(ed, "strftime") else str(ed)[:10]
                except Exception:
                    pass
                time.sleep(0.5)
            except Exception:
                continue
        print(f"[detail] Yahoo enrich: {got}/{len(want)} with info")
    except Exception as e:
        print(f"[detail] Yahoo enrich skipped ({e}) — financials still from CSV")

    n_fin = sum(1 for v in bundle.values() if v["quarters"])
    n_rat = sum(1 for v in bundle.values() if v["ratings"])
    write_json("detail_bundle", {"asof": _now(), "count": len(bundle),
                                 "tickers": bundle})
    print(f"[detail] detail_bundle.json: {len(bundle)} tickers, "
          f"{n_fin} with financials, {n_rat} with ratings")
    return bundle



# Tickers that must be refreshed on EVERY run, no matter what the rotation
# thinks. Add anything you care about; env EARNINGS_FORCE="A,B,C" appends to it.
# ---------------------------------------------------------------------------
# ETF PROFILES (27 Aug 2026) - the ETF page's facts: holdings, sector mix,
# category, family, five-year returns, derived country exposure, twins.
# Source: Yahoo funds data (one request per ETF, refreshed weekly) plus a
# five-year weekly history (one request, daily). Set: the 100 largest by AUM
# per market, plus anything watched, held or planned, plus the GEX list ETFs.
# Output: outputs/etf/<TK>.json per fund and outputs/etf_profiles.json index.
# ---------------------------------------------------------------------------
ETF_PROFILE = {"per_market_top": 100, "refresh_days": 7, "history_period": "5y", "budget_s": 660}

_ETF_INDEX_PATTERNS = [
    ("sp500", r"s&p\s*500|s and p 500|500 (index|core)"), ("nasdaq100", r"nasdaq[\s-]*100|qqq"),
    ("msci_world", r"msci world(?! small)"), ("acwi", r"all[\s-]?country|acwi|all[\s-]world|ftse all-world"),
    ("em", r"emerging markets|msci em\b|ftse emerging"), ("europe", r"stoxx europe 600|msci europe|euro stoxx 50|eurostoxx"),
    ("ftse100", r"ftse 100"), ("dax", r"\bdax\b"), ("russell2000", r"russell 2000"), ("gold", r"physical gold|gold trust|gold shares|\bgold\b"),
    ("silver", r"physical silver|silver trust|\bsilver\b"), ("treasury_long", r"20\+ year|long treasury|20 year treasury"),
    ("treasury_short", r"1-3 year|short treasury|0-1 year|0-3 month|treasury bill"), ("ig_corp", r"investment grade corporate|corporate bond"),
    ("high_yield", r"high yield"), ("bitcoin", r"bitcoin"), ("semis", r"semiconductor"), ("sp500_ew", r"equal weight"),
]


def _etf_index_key(name):
    """A coarse 'what does it track' key from the fund name, for twins. Equal weight
    wins over plain S&P 500 so an equal-weight fund is not a twin of VOO."""
    import re as _re
    n = (name or "").lower()
    if _re.search(r"equal weight", n):
        return "sp500_ew" if _re.search(r"s&p\s*500", n) else "equal_weight"
    # a sector / factor / hedged / leveraged slice of an index is not a twin of the plain index
    variant = bool(_re.search(r"sector|information technology|health ?care|financials|energy|utilities|industrials|"
                              r"consumer|materials|real estate|communication|value|growth|dividend|momentum|quality|"
                              r"low vol|min(imum)? vol|hedged|\b[23]x\b|short|inverse|leveraged|esg|sri|islamic|screened|"
                              r"capped|top ?\d+|small ?cap|mid ?cap", n))
    for key, pat in _ETF_INDEX_PATTERNS:
        if _re.search(pat, n):
            return key + ("|variant" if variant else "")
    return None


def _etf_profile_set(etfs):
    """Which ETFs get a profile today."""
    chosen = []
    for mk in ("US", "EU"):
        rows = sorted((tk for tk, v in etfs.items() if v.get("market") == mk),
                      key=lambda t: -(etfs[t].get("market_cap") or 0))
        chosen += rows[:int(ETF_PROFILE["per_market_top"])]
    try:
        for t in (_held_and_planned_tickers() or []):
            if t in etfs and t not in chosen:
                chosen.append(t)
    except Exception:
        pass
    try:
        wl = json.load(open(os.path.join(OUTPUTS_DIR, "watchlist.json"))).get("tickers") or []
        for t in wl:
            if t in etfs and t not in chosen:
                chosen.append(t)
    except Exception:
        pass
    for t in GEX_UNIVERSE.get("seed") or []:
        if t in etfs and t not in chosen:
            chosen.append(t)
    return chosen


def _safe_fname(tk):
    return tk.replace("/", "-").replace(".", "-")


def run_etf_profiles():
    import time as _time
    t0 = _time.time()
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[etfp] yfinance unavailable ({e}) - step skipped"); return
    universe_all = load_universe_from_csv(markets=("US", "EU"), asset_types=("stock", "etf"))
    etfs = {tk: v for tk, v in universe_all.items() if v.get("asset_type") == "etf" and v.get("cap_primary", True)}
    if not etfs:
        print("[etfp] no ETFs in universe.csv"); return
    out_dir = os.path.join(OUTPUTS_DIR, "etf"); os.makedirs(out_dir, exist_ok=True)
    chosen = _etf_profile_set(etfs)
    # country of a holding: EU rows carry a registration country; a US-listed row is United States
    country_of = {}
    for tk, v in universe_all.items():
        if v.get("asset_type") == "stock":
            country_of[tk] = "United States" if v.get("market") == "US" else (v.get("country") or "Other")
    gex_set = set(GEX_UNIVERSE.get("seed") or [])
    passers = set()
    try:
        st = json.load(open(os.path.join(OUTPUTS_DIR, "stocks.json")))
        passers = {r["ticker"] for r in (st.get("stocks") or []) if r.get("passer")}
    except Exception:
        pass
    by_key = {}
    for tk, v in etfs.items():
        k = _etf_index_key(v.get("name"))
        if k:
            by_key.setdefault(k, []).append(tk)
    now = datetime.now(timezone.utc)
    # unprofiled names first, so a budget cut leaves the oldest profiles for tomorrow, not the same ones every day
    def _age(tk):
        p = os.path.join(out_dir, _safe_fname(tk) + ".json")
        try:
            return _time.time() - os.path.getmtime(p)
        except Exception:
            return 1e12
    chosen.sort(key=lambda t: -_age(t))
    index, done, skipped, failed = {}, 0, 0, 0
    for tk in chosen:
        if _time.time() - t0 > ETF_PROFILE["budget_s"]:
            skipped += 1; continue
        info = etfs[tk]
        p = os.path.join(out_dir, _safe_fname(tk) + ".json")
        old = None
        try:
            old = json.load(open(p))
        except Exception:
            pass
        prof = (old or {}).get("profile") or {}
        prof_fresh = bool(prof) and prof.get("asof") and \
            (now - datetime.fromisoformat(prof["asof"].replace("Z", "+00:00"))).days < ETF_PROFILE["refresh_days"]
        try:
            T = yf.Ticker(tk)
            if not prof_fresh:
                prof = {"asof": now.isoformat(), "top_holdings": [], "sectors": [], "category": None, "family": None,
                        "inception": None, "description": None, "expense_yahoo": None, "total_assets": None}
                try:
                    fd = T.funds_data
                    th = getattr(fd, "top_holdings", None)
                    if th is not None and len(th):
                        for sym, r in th.iterrows():
                            prof["top_holdings"].append({"ticker": str(sym), "name": str(r.get("Name") or ""),
                                                         "pct": round(float(r.get("Holding Percent") or 0) * 100, 2)})
                    sw = getattr(fd, "sector_weightings", None) or {}
                    prof["sectors"] = sorted(({"sector": k.replace("_", " ").title(), "pct": round(float(v) * 100, 1)}
                                              for k, v in sw.items()), key=lambda x: -x["pct"])
                    fo = getattr(fd, "fund_overview", None) or {}
                    prof["category"] = fo.get("categoryName"); prof["family"] = fo.get("family")
                    prof["description"] = (getattr(fd, "description", None) or "")[:600] or None
                except Exception as e:
                    prof["funds_data_error"] = str(e)[:120]
                try:
                    inf = T.info or {}
                    ts = inf.get("fundInceptionDate")
                    if ts:
                        prof["inception"] = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
                    prof["expense_yahoo"] = inf.get("annualReportExpenseRatio") or inf.get("netExpenseRatio")
                    prof["total_assets"] = inf.get("totalAssets")
                    if not prof.get("category"):
                        prof["category"] = inf.get("category")
                    if not prof.get("family"):
                        prof["family"] = inf.get("fundFamily")
                except Exception:
                    pass
            # five years of weekly closes: returns, 52-week high, the 12-month chart
            h = T.history(period=ETF_PROFILE["history_period"], interval="1wk", auto_adjust=False)
            cs = [float(x) for x in h["Close"].dropna().tolist()] if h is not None and len(h) else []
            ds = [d.strftime("%Y-%m-%d") for d in h.index] if h is not None and len(h) else []
            perf = {}
            if cs:
                def _r(n):
                    return round((cs[-1] / cs[-1 - n] - 1) * 100, 2) if len(cs) > n and cs[-1 - n] else None
                perf = {"r1m": _r(4), "r3m": _r(13), "r6m": _r(26), "r1y": _r(52), "r3y": _r(156), "r5y": _r(260),
                        "pos_vs_high": round((cs[-1] / max(cs[-52:]) - 1) * 100, 1), "last": round(cs[-1], 4),
                        "bars_weekly": len(cs)}
            chart = {"t": ds[-52:], "c": [round(c, 4) for c in cs[-52:]]}
            # derived country exposure from the top holdings (labelled as such)
            cty = {}
            for hld in prof.get("top_holdings") or []:
                c = country_of.get(hld["ticker"], "Other" if "." in hld["ticker"] else "United States")
                cty[c] = cty.get(c, 0) + hld["pct"]
            top_pct = sum(h_["pct"] for h_ in prof.get("top_holdings") or [])
            country = [{"country": k, "pct": round(v / top_pct * 100, 1)} for k, v in sorted(cty.items(), key=lambda kv: -kv[1])] if top_pct else []
            for hld in prof.get("top_holdings") or []:
                hld["tags"] = [t for t, on in (("gex", hld["ticker"] in gex_set), ("passer", hld["ticker"] in passers)) if on]
            key = _etf_index_key(info.get("name"))
            same = [t for t in by_key.get(key, []) if t != tk] if key else []
            cheaper = sorted((t for t in same if etfs[t].get("market") == info.get("market") and
                              _fnum_or_none(etfs[t].get("expense")) is not None and _fnum_or_none(info.get("expense")) is not None and
                              float(etfs[t]["expense"]) < float(info["expense"])), key=lambda t: float(etfs[t]["expense"]))[:3]
            eu = sorted((t for t in same if etfs[t].get("market") == "EU"), key=lambda t: -(etfs[t].get("market_cap") or 0))[:4]
            doc = {"ticker": tk, "asof": now.isoformat(), "name": info.get("name"), "market": info.get("market"),
                   "exchange": info.get("exchange"), "currency": info.get("currency"), "isin": info.get("isin"),
                   "focus": info.get("focus"), "expense": _fnum_or_none(info.get("expense")),
                   "aum_usd": info.get("market_cap"), "index_key": key,
                   "profile": prof, "perf": perf, "chart": chart, "country_derived": country,
                   "twins": {"cheaper": [{"ticker": t, "expense": _fnum_or_none(etfs[t].get("expense")), "aum_usd": etfs[t].get("market_cap"), "name": etfs[t].get("name")} for t in cheaper],
                             "eu": [{"ticker": t, "expense": _fnum_or_none(etfs[t].get("expense")), "aum_usd": etfs[t].get("market_cap"), "name": etfs[t].get("name")} for t in eu]},
                   "sources": {"facts": "universe.csv (TradingView export)", "profile": "Yahoo funds data, refreshed weekly",
                               "performance": "Yahoo weekly closes, 5y", "country": "derived from the top-10 holdings only"}}
            json.dump(doc, open(p, "w"), separators=(",", ":"))
            index[tk] = {"name": doc["name"], "mk": doc["market"], "expense": doc["expense"], "aum_usd": doc["aum_usd"],
                         "holdings_n": len(prof.get("top_holdings") or []), "category": prof.get("category"),
                         "family": prof.get("family"), "r1m": perf.get("r1m"), "r3m": perf.get("r3m"), "r1y": perf.get("r1y"),
                         "r3y": perf.get("r3y"), "r5y": perf.get("r5y"), "top": [h_["ticker"] for h_ in (prof.get("top_holdings") or [])[:10]],
                         "index_key": key}
            done += 1
        except Exception as e:
            failed += 1
            print(f"[etfp] {tk}: {str(e)[:100]}")
    # keep yesterday's index entries for names skipped by the budget
    try:
        prev = json.load(open(os.path.join(OUTPUTS_DIR, "etf_profiles.json"))).get("etfs") or {}
        for tk, row in prev.items():
            if tk in etfs and tk not in index and os.path.exists(os.path.join(out_dir, _safe_fname(tk) + ".json")):
                index[tk] = row
    except Exception:
        pass
    write_json("etf_profiles", {"asof": _now(), "count": len(index), "selected": len(chosen), "done_today": done,
                                "skipped_budget": skipped, "failed": failed,
                                "note": "top 100 by AUM per market + watched + held + GEX list; profile weekly, prices daily",
                                "etfs": index})
    print(f"[etfp] {done} profiled ({skipped} left for tomorrow by the {ETF_PROFILE['budget_s']}s budget, {failed} failed) "
          f"in {_time.time()-t0:.0f}s -> outputs/etf/*.json + etf_profiles.json ({len(index)} in index)")


def _fnum_or_none(x):
    try:
        v = float(x)
        return v if v == v else None
    except Exception:
        return None


def _held_and_planned_tickers():
    """Best effort: tickers the engine knows we care about (portfolio seed)."""
    import json, os
    out = []
    for p in ("outputs/trades.json", "outputs/trades_seed.json", "outputs/portfolio.json"):
        if not os.path.exists(p):
            continue
        try:
            d = json.load(open(p))
        except Exception:
            continue
        items = d if isinstance(d, list) else (d.get("trades") or d.get("positions") or [])
        for it in items:
            tk = (it or {}).get("ticker")
            if tk:
                out.append(str(tk).upper())
    return out


EARNINGS_ALWAYS = ["GOOG", "GOOGL", "TSLA", "MSFT", "META", "AMZN", "AAPL",
                   "NVDA", "SNOW", "AMD", "AVGO", "NFLX"]


def _fetch_quarters_direct(tk, have):
    """
    Pull a ticker's quarterly statements and return rows for quarters we do not
    already have. Deterministic, no queue, no cursor. Returns (rows, note).
    """
    import yfinance as yf

    def _nan(v):
        try:
            return v != v
        except Exception:
            return False

    t = yf.Ticker(tk)
    qf = None
    for acc in ("quarterly_income_stmt", "quarterly_financials",
                "quarterly_incomestmt"):
        try:
            df = getattr(t, acc, None)
            if df is not None and getattr(df, "shape", (0, 0))[1] > 0:
                qf = df
                break
        except Exception:
            continue
    if qf is None:
        return [], "no income statement from yfinance"
    try:
        bs = t.quarterly_balance_sheet
    except Exception:
        bs = None
    try:
        cf = t.quarterly_cashflow
    except Exception:
        cf = None

    rows = []
    for col in list(qf.columns):
        qend = col.strftime("%Y-%m-%d") if hasattr(col, "strftime") else str(col)[:10]
        if qend in have:
            continue

        def g(df, *keys):
            if df is None:
                return ""
            for k in keys:
                try:
                    v = df.loc[k, col]
                except Exception:
                    continue
                if v is None or _nan(v):
                    continue
                try:
                    return float(v)
                except Exception:
                    continue
            return ""

        rev = g(qf, "Total Revenue", "TotalRevenue", "Total Revenues",
                "Operating Revenue", "OperatingRevenue")
        if rev == "":
            return [], f"{qend} has no revenue row (labels: {list(qf.index)[:8]})"
        rows.append({
            "ticker": tk, "quarter_end": qend, "revenue": rev,
            "gross_profit": g(qf, "Gross Profit", "GrossProfit"),
            "operating_income": g(qf, "Operating Income", "OperatingIncome", "EBIT"),
            "net_income": g(qf, "Net Income", "NetIncome",
                            "Net Income Common Stockholders"),
            "ebitda": g(qf, "EBITDA", "Normalized EBITDA"),
            "cost_of_revenue": g(qf, "Cost Of Revenue", "CostOfRevenue"),
            "operating_cash_flow": g(cf, "Operating Cash Flow", "OperatingCashFlow"),
            "free_cash_flow": g(cf, "Free Cash Flow", "FreeCashFlow"),
            "capex": g(cf, "Capital Expenditure", "CapitalExpenditure"),
            "total_debt": g(bs, "Total Debt", "TotalDebt"),
            "total_equity": g(bs, "Stockholders Equity", "StockholdersEquity",
                              "Total Equity Gross Minority Interest"),
            "total_assets": g(bs, "Total Assets", "TotalAssets"),
            "cash": g(bs, "Cash And Cash Equivalents", "CashAndCashEquivalents",
                      "Cash Cash Equivalents And Short Term Investments"),
            "current_assets": g(bs, "Current Assets", "CurrentAssets",
                                "Total Current Assets"),
            "current_liabilities": g(bs, "Current Liabilities", "CurrentLiabilities",
                                     "Total Current Liabilities"),
        })
    return rows, ("ok" if rows else "already up to date")


def run_earnings_calendar(days_back=14, days_ahead=105):
    """
    Next earnings dates for the whole market from Finnhub's earnings calendar, one call per week of dates.

    Why: the per-ticker Yahoo check (check_earnings_updates) is rate-limited on GitHub's runners and comes back
    empty, so known dates sat in the past after the company reported (AMZN still showed 29 Oct on 15 Nov). Every
    rule that reads earnings_state.json then saw "date already past" and blocked the name, the MME forward test's
    R05 among them. The calendar answers the whole market in ~17 calls, under the free tier's 60 a minute.

    Writes earnings_state.json: next_dates[tk] = the first date on or after today, for every name Phoenix already
    tracks plus the MME/IC universe; last_reported[tk] = the latest date in the last days_back days; next_src[tk] =
    "finnhub"; calendar_asof. A name Finnhub has nothing upcoming for keeps what it had.
    """
    import os, json, time
    from datetime import date, timedelta
    key = os.environ.get("FINNHUB_API_KEY") or os.environ.get("FINNHUB_KEY") or os.environ.get("FINNHUB_TOKEN")
    if not key:
        print("[earn_cal] FINNHUB_API_KEY not set - earnings dates not refreshed")
        sb_heartbeat("earnings_calendar", False, "FINNHUB_API_KEY missing")
        return None
    import requests
    today = date.today()
    upcoming, reported, hours, calls, fails = {}, {}, {}, 0, []
    d0 = today - timedelta(days=days_back)
    while d0 <= today + timedelta(days=days_ahead):
        d1 = d0 + timedelta(days=6)
        for attempt in (1, 2):
            calls += 1
            try:
                r = requests.get("https://finnhub.io/api/v1/calendar/earnings", timeout=30,
                                 params={"from": d0.isoformat(), "to": d1.isoformat(), "token": key})
                if r.status_code == 429 and attempt == 1:
                    print("[earn_cal] rate limit - waiting 60 s"); time.sleep(61); continue
                r.raise_for_status()
                rows = (r.json() or {}).get("earningsCalendar") or []
                for e in rows:
                    tk, ds = (e.get("symbol") or "").upper().strip(), str(e.get("date") or "")[:10]
                    if not tk or len(ds) != 10:
                        continue
                    if ds >= today.isoformat():
                        if tk not in upcoming or ds < upcoming[tk]:
                            upcoming[tk], hours[tk] = ds, e.get("hour") or ""
                    elif tk not in reported or ds > reported[tk]:
                        reported[tk] = ds
            except Exception as ex:
                fails.append(f"{d0}: {ex}")
            break
        time.sleep(1.1)
        d0 = d1 + timedelta(days=1)

    state = _load_earnings_state()
    nd = state.setdefault("next_dates", {})
    want = set(nd)
    for f in ("mme_map.json", "ic_universe.json"):
        try:
            j = json.load(open(os.path.join(OUTPUTS_DIR, f)))
            if f == "mme_map.json":
                want |= {r.get("ticker") for g in (j.get("groups") or {}).values() for r in g if r.get("ticker")}
            else:
                want |= set((j.get("names") or {}).keys())
        except Exception:
            pass
    src, lastrep, hr = state.setdefault("next_src", {}), state.setdefault("last_reported", {}), state.setdefault("next_hour", {})
    fixed, set_new = [], 0
    for tk in want:
        k = tk.replace("-", ".")                              # Finnhub writes share classes with a dot (BRK.B)
        if k in reported:
            lastrep[tk] = reported[k]
        if k not in upcoming:
            continue
        old = str(nd.get(tk) or "")[:10]
        if old != upcoming[k]:
            if old and old < today.isoformat():
                fixed.append(f"{tk} {old}->{upcoming[k]}")
            set_new += 1
        nd[tk], src[tk], hr[tk] = upcoming[k], "finnhub", hours.get(k, "")
    state["calendar_asof"] = today.isoformat()
    _save_earnings_state(state)
    stale = sorted(tk for tk in want if str(nd.get(tk) or "9999")[:10] < today.isoformat())
    note = (f"{calls} calls, {len(upcoming)} upcoming in the market, {set_new} dates changed, "
            f"{len(fixed)} past dates replaced, {len(stale)} tracked names still without an upcoming date"
            + (f", {len(fails)} windows failed" if fails else ""))
    print("[earn_cal] " + note)
    if fixed:
        print("[earn_cal] replaced: " + ", ".join(sorted(fixed)[:40]) + (" ..." if len(fixed) > 40 else ""))
    if fails:
        print("[earn_cal] failed: " + "; ".join(fails[:5]))
    sb_heartbeat("earnings_calendar", not fails and bool(upcoming), note[:200])
    return {"upcoming": len(upcoming), "changed": set_new, "fixed": len(fixed), "stale": len(stale)}


def run_earnings_refresh():
    """
    Deterministic earnings refresh. Runs as its OWN pipeline step so it cannot be
    starved by the rotation inside run_stocks, and prints one line per ticker so
    a failure is never silent.

    Targets, in order: EARNINGS_ALWAYS + $EARNINGS_FORCE, everything held or
    planned, and anything whose known earnings date fell in the last 25 days.
    """
    import os
    from datetime import date, timedelta

    if not os.path.exists(FUND_CSV):
        print("[refresh] no fundamentals CSV - skipping")
        return None

    quarterly = load_quarterly_fundamentals(FUND_CSV)
    have = {tk: {q.get("q") for q in qs} for tk, qs in quarterly.items()}

    targets = list(EARNINGS_ALWAYS)
    for extra in (os.environ.get("EARNINGS_FORCE") or "").replace(" ", "").split(","):
        if extra:
            targets.append(extra.upper())
    try:
        for tk in (_held_and_planned_tickers() or []):
            targets.append(tk)
    except Exception:
        pass
    try:
        st = (_load_earnings_state() or {}).get("next_dates") or {}
        lo = date.today() - timedelta(days=25)
        for tk, ds in st.items():
            if not (isinstance(ds, str) and len(ds) == 10):
                continue
            try:
                d = date.fromisoformat(ds)
            except Exception:
                continue
            if lo <= d <= date.today():
                targets.append(tk)
    except Exception:
        pass

    seen, order = set(), []
    for tk in targets:
        if tk and tk not in seen:
            seen.add(tk)
            order.append(tk)

    cap = int(os.environ.get("EARNINGS_REFRESH_CAP", "300"))
    if len(order) > cap:
        print(f"[refresh] {len(order)} targets, capping at {cap}")
        order = order[:cap]
    print(f"[refresh] {len(order)} tickers to refresh deterministically")
    all_rows, ok, stale = [], 0, []
    for tk in order:
        try:
            rows, note = _fetch_quarters_direct(tk, have.get(tk, set()))
        except Exception as e:
            print(f"[refresh]   {tk}: FAILED {e}")
            continue
        import time as _tm
        _tm.sleep(0.5)                      # be polite to Yahoo
        if rows:
            ok += 1
            for r in rows:
                print(f"[refresh]   {tk}: NEW {r['quarter_end']} "
                      f"rev ${(r['revenue'] or 0)/1e9:.2f}B")
            all_rows.extend(rows)
        else:
            if note != "already up to date":
                stale.append(f"{tk}: {note}")
            print(f"[refresh]   {tk}: {note}")

    if all_rows:
        added = _append_quarters_to_csv(all_rows)
        print(f"[refresh] appended {added} quarters to {FUND_CSV}")
    else:
        print("[refresh] nothing new to append")
    if stale:
        print(f"[refresh] {len(stale)} tickers returned no usable statement:")
        for s_ in stale[:10]:
            print(f"[refresh]   ! {s_}")
    return len(all_rows)


def run_financials_all():
    """
    Write outputs/financials_all.json — EVERY ticker's financials + estimated
    next-earnings, straight from the committed CSV. ZERO network. This is the
    universe-wide source the detail page reads first, so financials + earnings
    work for ANY ticker, not just GEX names. Regenerated only when the CSV
    changes (quarterly), so it's cheap to run every pipeline.
    """
    import os, json
    from datetime import datetime, timedelta
    if not os.path.exists(FUND_CSV):
        print("[finall] no fundamentals CSV — skipping")
        return None
    quarterly = load_quarterly_fundamentals(FUND_CSV)
    universe = load_universe_from_csv()

    def _roll(dstr, lag):
        """date + lag, rolled forward a quarter at a time. GRACE: an estimate is
        +/- about a week, so don't roll until it's clearly past — otherwise a
        few days' error becomes a 3-month error."""
        try:
            d = datetime.strptime(dstr, "%Y-%m-%d") + timedelta(days=lag)
            while d < datetime.now() - timedelta(days=7):
                d += timedelta(days=91)
            return d.strftime("%Y-%m-%d")
        except Exception:
            return None

    # The earnings auto-updater already resolved real dates into
    # outputs/earnings_state.json. Read them once here: without this the whole
    # universe falls through to the quarter-end + 118d guess, which lands every
    # ticker sharing a quarter end on the SAME day and then goes stale.
    try:
        _state_next = (_load_earnings_state() or {}).get("next_dates") or {}
    except Exception:
        _state_next = {}
    import re as _re
    _state_next = {k: v for k, v in _state_next.items()
                   if isinstance(v, str) and _re.match(r"^\d{4}-\d{2}-\d{2}$", v)}
    print(f"[finall] earnings_state supplied {len(_state_next)} resolved dates")

    def est_ne(qs, tk):
        # Confirmed dates (verified from company IR/filings) always win. If we
        # only know when they LAST reported, next is ~one quarter later, which
        # is far more accurate than guessing from the fiscal quarter end.
        conf = EARNINGS_CONFIRMED.get(tk) or {}
        if conf.get("next_date"):
            return conf["next_date"], False, conf.get("last_reported")
        if _state_next.get(tk):
            return _state_next[tk], False, conf.get("last_reported")
        if conf.get("last_reported"):
            return _roll(conf["last_reported"], 91), True, conf["last_reported"]
        if not qs:
            return None, True, None
        return _roll(qs[-1]["q"], 118), True, None

    allfin = {}
    for tk, qs in quarterly.items():
        if not qs:
            continue
        u = universe.get(tk) or {}
        mc = u.get("market_cap")
        e = {"quarters": qs[-8:], "pe": None, "earnings": {},
             "profile": {"name": u.get("name") or tk, "sector": u.get("sector"),
                         "industry": u.get("industry")}}
        if mc:
            nis = [x.get("net_income_B") for x in qs[-4:]
                   if x.get("net_income_B") is not None]
            if len(nis) == 4 and sum(nis) > 0:
                e["pe"] = round(mc / 1e9 / sum(nis), 1)
        ne, is_est, last_rep = est_ne(qs, tk)
        if ne:
            e["earnings"] = {"next_date": ne, "estimated": is_est}
            if last_rep:
                e["earnings"]["last_reported"] = last_rep
        allfin[tk] = e
    write_json("financials_all", {"asof": _now(), "count": len(allfin),
                                  "tickers": allfin})
    print(f"[finall] financials_all.json: {len(allfin)} tickers (CSV, no network)")
    return allfin


def run_ratings_all(limit=None):
    """
    Write outputs/ratings_all.json — analyst ratings across the universe from
    Yahoo, largest market caps first (the names most likely to be viewed), so
    partial/throttled runs still cover the most-viewed tickers. Accumulates:
    keeps any ticker already fetched, adds/updates as it goes. Runs weekly.
    """
    import os, json, time
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[ratall] yfinance unavailable: {e}")
        return None
    from datetime import datetime, timedelta
    universe = load_universe_from_csv()
    # accumulate: keep prior ratings + per-ticker fetch dates
    out, fetched = {}, {}
    p = os.path.join(OUTPUTS_DIR, "ratings_all.json")
    if os.path.exists(p):
        try:
            prev = json.load(open(p))
            out = prev.get("tickers", {})
            fetched = prev.get("_fetched", {})
        except Exception:
            out, fetched = {}, {}
    # INCREMENTAL (fix 2026-07-22): mcap-ordered, but SKIP names fetched within
    # RATINGS_FRESH_DAYS. Each run advances to new/stale names instead of
    # re-hitting the same top caps, so the whole universe gets covered over a
    # few runs and daily Yahoo load stays low afterward.
    today = datetime.utcnow().strftime("%Y-%m-%d")
    fresh_cutoff = (datetime.utcnow() - timedelta(days=RATINGS_FRESH_DAYS)).strftime("%Y-%m-%d")
    ranked = sorted(universe.keys(), key=lambda t: -(universe[t].get("market_cap") or 0))
    stale = [t for t in ranked if fetched.get(t, "0000-00-00") < fresh_cutoff]
    order = stale[:limit] if limit else stale
    if not order:
        print(f"[ratall] all {len(ranked)} tickers fresh (<{RATINGS_FRESH_DAYS}d) — nothing to fetch")
        return out
    fresh_n = len(ranked) - len(stale)
    deferred = len(stale) - len(order)
    print(f"[ratall] fetching {len(order)} this run | {fresh_n} fresh (skipped) | "
          f"{deferred} deferred to next run")
    got = 0
    for idx, tk in enumerate(order, 1):
        try:
            t = yf.Ticker(tk)
            info = {}
            try:
                info = t.info or {}
            except Exception:
                info = {}
            rec = None
            try:
                rr = t.recommendations
                if rr is not None and len(rr) > 0:
                    r0 = rr.iloc[0]
                    sb = int(r0.get("strongBuy", 0) or 0)
                    bu = int(r0.get("buy", 0) or 0)
                    ho = int(r0.get("hold", 0) or 0)
                    se = int(r0.get("sell", 0) or 0)
                    ss = int(r0.get("strongSell", 0) or 0)
                    tot = sb + bu + ho + se + ss
                    if tot > 0:
                        rec = {"strong_buy": sb, "buy": bu, "hold": ho,
                               "sell": se, "strong_sell": ss}
            except Exception:
                pass
            tgt = info.get("targetMeanPrice")
            nm = info.get("longName") or info.get("shortName")
            if rec is not None:
                if tgt:
                    rec["mean_target"] = tgt
                if nm:
                    rec["name"] = nm      # universe CSV has no name column
                out[tk] = rec
            elif nm:
                # no analyst coverage, but the name is still worth keeping
                out[tk] = {"name": nm, "mean_target": tgt}
                got += 1
                got += 1
            elif info.get("numberOfAnalystOpinions"):
                # aggregate fallback
                out[tk] = {"n_analysts": info.get("numberOfAnalystOpinions"),
                           "buy_pct": None, "mean_target": tgt}
                got += 1
            fetched[tk] = today   # stamp so we don't re-fetch this name daily
            if idx % 50 == 0:
                print(f"[ratall]   {idx}/{len(order)} scanned, {got} new/updated")
                write_json("ratings_all", {"asof": _now(), "count": len(out),
                                           "tickers": out, "_fetched": fetched})
            time.sleep(0.5)
        except Exception:
            continue
    write_json("ratings_all", {"asof": _now(), "count": len(out),
                               "tickers": out, "_fetched": fetched})
    print(f"[ratall] ratings_all.json: {len(out)} tickers total, {got} this run")
    return out



def parse_gex_briefing(path):
    """
    Parse a Market Maker Edge GEX Daily Briefing (PDF or the zip-of-pages
    variant) into the real SPX GEX numbers. The briefing is built on REAL SPX
    option chains, so its flip / net-GEX sign / walls are ground truth — unlike
    the SPY x10 proxy, which structurally underweights institutional put
    hedging and pushes the computed flip below spot (wrong regime).

    Returns a dict matching the gex.json schema, or None if parsing fails.
    """
    import subprocess, zipfile, re, os
    if not os.path.exists(path):
        print(f"[gexbrief] not found: {path}")
        return None
    # extract text (pages 1-4 carry the overview + strength tables)
    txt = ""
    r = subprocess.run(["pdftotext", "-layout", "-f", "1", "-l", "4", path, "-"],
                       capture_output=True, text=True)
    if r.returncode == 0 and len(r.stdout) > 200:
        txt = r.stdout
    else:
        try:
            z = zipfile.ZipFile(path)
            for n in ["1.txt", "2.txt", "3.txt", "4.txt"]:
                if n in z.namelist():
                    txt += z.read(n).decode(errors="replace") + "\n"
        except Exception as e:
            print(f"[gexbrief] cannot read {path}: {e}")
            return None

    def num(pat, cast=float):
        m = re.search(pat, txt)
        return cast(m.group(1).replace(",", "")) if m else None

    spot = num(r"Gamma\s+\$([\d,]+\.\d+)") or num(r"SPX SPOT[\s\S]{0,120}?\$([\d,]+\.\d+)")
    m = re.search(r"Gamma\s+\$([\d,]+\.\d+)\s+\$([+-][\d.]+)B", txt)
    net_gex = (float(m.group(2)) if m else num(r"NET GEX[\s\S]{0,250}?\$([+-][\d.]+)B") or num(r"\$([+-]\d+\.\d+)B"))
    flip = num(r"GAMMA FLIP[\s\S]{0,80}?\$([\d,]+\.\d+)") or num(r"\$([\d,]+\.\d+)\s+[+-]?[\d.]+%")
    vix = num(r"VIX[\s\S]{0,90}?[+-]?[\d.]+%\s+([\d.]+)") or num(r"VIX[\s\S]{0,40}?([\d]{1,2}\.[\d])")
    gm = re.search(r"\$([\d.]+)B\s+(?:BUY|SELL)[^$]*\$([\d.]+)B\s+(?:BUY|SELL)[^$]*\$([\d.]+)B", txt)
    vanna = float(gm.group(2)) if gm else None
    charm = float(gm.group(3)) if gm else None

    if spot is None or net_gex is None or flip is None:
        print(f"[gexbrief] missing key fields (spot={spot} net={net_gex} flip={flip})")
        return None

    # strength tables: rows of  TIER  STRIKE  $±X.XXB  OI  ... 
    def parse_rows(section_txt):
        rows = []
        for mm in re.finditer(r"(?:T\d)\s+([\d,]+)\s+\$([+-][\d.]+)B[^\n]*?([\d,]{4,})", section_txt):
            K = float(mm.group(1).replace(",", ""))
            g = float(mm.group(2))
            oi = int(mm.group(3).replace(",", ""))
            rows.append((K, g, oi))
        return rows

    sup_txt = ""
    res_txt = ""
    ms = re.search(r"OI SUPPORT([\s\S]*?)OI RESISTANCE", txt)
    if ms:
        sup_txt = ms.group(1)
    mr = re.search(r"OI RESISTANCE \+ OVERHEAD([\s\S]*?)(?:Market Maker|DEALER FLOW|$)", txt)
    if mr:
        res_txt = mr.group(1)
    support = sorted(parse_rows(sup_txt), key=lambda x: -x[0])   # nearest-below first later
    resist = sorted(parse_rows(res_txt), key=lambda x: x[0])

    def lvl(K, g, oi, below):
        return {"strike": float(K), "net_gex_B": round(g, 3),
                "coi": 0 if below else int(oi), "poi": int(oi) if below else 0}

    supports = [lvl(K, g, oi, True) for K, g, oi in
                sorted(support, key=lambda x: -(x[0]))]  # highest (nearest) -> lowest
    resistances = [lvl(K, g, oi, False) for K, g, oi in
                   sorted(resist, key=lambda x: x[0])]     # lowest (nearest) -> highest
    prof = sorted(
        [lvl(K, g, oi, True) for K, g, oi in support] +
        [lvl(K, g, oi, False) for K, g, oi in resist],
        key=lambda p: p["strike"])

    put_wall = supports[0] if supports else None
    call_wall = resistances[0] if resistances else None
    put_mag = max(support, key=lambda x: x[2]) if support else None
    call_mag = max(resist, key=lambda x: x[2]) if resist else None

    return {
        "asof": _now(),
        "source": f"Market Maker Edge briefing (real SPX chains) — {os.path.basename(path)}",
        "overview": {
            "spx_spot": round(spot, 2), "net_gex_B": round(net_gex, 2),
            "regime": "Positive Gamma" if net_gex > 0 else "Negative Gamma",
            "gamma_flip": (round(flip, 2) if flip is not None else None),
            "dist_to_flip_pct": (round((flip / spot - 1) * 100, 2) if flip is not None else None),
            "net_vanna_B_per_volpt": vanna, "net_charm_B_per_day": charm, "vix": vix,
        },
        "raw": {"net_gex_B": round(net_gex, 2), "net_vanna_B": vanna,
                "net_charm_B": charm, "calibrated": True},
        "levels": {
            "pin": put_wall, "call_wall": call_wall, "put_wall": put_wall,
            "gamma_flip": (round(flip, 2) if flip is not None else None), "supports": supports, "resistances": resistances,
            "magnets": {"put": lvl(*put_mag, True) if put_mag else None,
                        "call": lvl(*call_mag, False) if call_mag else None},
            "wall_threshold": 0.30,
        },
        "profile": prof,
        "confidence": {"levels": "high", "regime_sign": "high",
            "note": "Real SPX chains via professional briefing (not the SPY proxy). "
                    "Flip, net-GEX sign, and walls are ground truth."},
    }


# CBOE delayed quotes: ONE paced fetcher for every step (15 Nov 2026). gex_stocks sends ~150 requests a few steps
# before mme_chains sends ~150 more; on 14 Nov CBOE answered 35 of them with HTTP 429 and forward-test trades went
# unmarked. Every request now waits for the previous one (CBOE_MIN_GAP seconds, all steps together), and a 429, a
# 5xx or a network error is retried after a growing pause (Retry-After when CBOE sends one).
_CBOE_STATE = {"last": 0.0, "session": None, "n": 0, "n429": 0, "stale_fixed": 0, "stale_failed": 0, "stale_names": []}
# Since 20 Nov 2026 CBOE answers 403 to a bare "Mozilla/5.0" (tested 21 Nov from Supabase: a full browser
# User-Agent alone is still 403; with Accept + Referer + Origin from www.cboe.com it is 200). Send what its own
# website sends.
_CBOE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.cboe.com/",
    "Origin": "https://www.cboe.com",
}


def _cboe_date(j):
    """The trading date a CBOE file is quoted at (YYYY-MM-DD), from its own timestamps; None if it carries none."""
    out = []
    try:
        data = (j or {}).get("data") or {}
        for v in ((j or {}).get("timestamp"), data.get("last_trade_time"), data.get("timestamp")):
            if v and len(str(v)) >= 10 and str(v)[4] == "-":
                out.append(str(v)[:10])
    except Exception:
        pass
    return max(out) if out else None


def _cboe_ref_date():
    """The date a fresh file must be quoted at: the last closed session (a file quoted intraday today is newer)."""
    try:
        return last_closed_session().isoformat()
    except Exception:
        return None


def _cboe_get(symbol, bust=False):
    """One CBOE delayed-quote file. STALE FILES (fix of 24 Nov 2026, rebuilt 6 Dec): the CDN sometimes serves a cached
    file from an earlier session (about 50 names on 24 Nov), which marked trades as if nothing had moved. A file quoted
    before the last closed session is fetched once more past the cache (a query string and no-cache headers); if it is
    still old the name counts as failed for this run, so no trade is marked or opened at old prices."""
    import os, time, requests
    gap = float(os.environ.get("CBOE_MIN_GAP", "1.0"))
    if _CBOE_STATE["session"] is None:
        _CBOE_STATE["session"] = requests.Session()
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{symbol}.json"
    hdrs = _CBOE_HEADERS
    if bust:
        url += f"?_={int(time.time() * 1000)}"
        hdrs = dict(_CBOE_HEADERS, **{"Cache-Control": "no-cache", "Pragma": "no-cache"})
    code, note = 0, ""
    for wait in (20, 60, 120, None):
        dt = time.time() - _CBOE_STATE["last"]
        if dt < gap:
            time.sleep(gap - dt)
        try:
            r = _CBOE_STATE["session"].get(url, headers=hdrs, timeout=60)
            code = r.status_code
        except Exception as e:
            r, code, note = None, 0, f"{type(e).__name__}"
        _CBOE_STATE["last"] = time.time(); _CBOE_STATE["n"] += 1
        if code == 200:
            try:
                j = r.json()
            except Exception:
                j = None
                code, note = 0, "bad JSON"
            if j is not None:
                fd, ref = _cboe_date(j), _cboe_ref_date()
                _CBOE_STATE["dates"] = _CBOE_STATE.get("dates") or {}
                _CBOE_STATE["dates"][fd or "no date"] = _CBOE_STATE["dates"].get(fd or "no date", 0) + 1
                if fd and ref and fd < ref:
                    if not bust:
                        j2, note2 = _cboe_get(symbol, bust=True)
                        if j2 is not None:
                            _CBOE_STATE["stale_fixed"] += 1
                            return j2, "ok (stale file re-fetched)"
                        _CBOE_STATE["stale_failed"] += 1
                        _CBOE_STATE["stale_names"].append(str(symbol).lstrip("_"))
                        return None, note2
                    return None, f"stale file (quoted {fd}, needs {ref})"
                return j, "ok"
        if code == 429:
            _CBOE_STATE["n429"] += 1
        if wait is None or not (code in (0, 429) or code >= 500):
            break
        try:
            ra = int((r.headers.get("Retry-After") if r is not None else 0) or 0)
        except Exception:
            ra = 0
        time.sleep(max(wait, min(ra, 300)))
    return None, (f"HTTP {code}" if code else (note or "no response"))


def _cboe_chain(symbol):
    """Fetch and normalise one CBOE delayed option chain. Returns (spot, rows)."""
    j, note = _cboe_get(symbol)
    if j is None:
        return None, [], note
    data = j.get("data") or {}
    chain = data.get("options") or []
    try:
        spot = float(data.get("current_price") or data.get("close"))      # the live market price
    except Exception:
        return None, [], "no spot"
    close, src = cboe_spot(symbol, data)                                  # the official close beside it
    _CBOE_SPOT_SRC[src] = _CBOE_SPOT_SRC.get(src, 0) + 1
    _SPOT_CLOSE[(symbol or "").upper().lstrip("_")] = (close, src, _closed_cutoff())
    if not chain:
        return spot, [], "empty chain"
    return spot, chain, "ok"


_CBOE_SPOT_SRC = {}
_SPOT_CLOSE = {}          # {TICKER: (official close, source, session date)} for this run


def cboe_spot(symbol, data, closes=None, cutoff=None):
    """
    The official regular-session close shown next to the live spot. Since 23/5 trading the
    CBOE quote's current_price is an OVERNIGHT print when the 05:25 UTC map runs (00:25 ET);
    it already used to be an after-hours one (INTC map 61.80 against a 62.54 close, 2 Dec 2026).
    The map keeps that live price as its spot and stores this close beside it. Order:
      1. the official regular-session close for the last closed session, from this run's
         daily bars (fetch_daily_bars_yfinance records them);
      2. the same close from outputs/charts/<T>.json, written by the morning run (what a
         gex-only run has);
      3. current_price, the old behaviour, as the last resort. (CBOE's own "close" field is
         not used: what it holds during the overnight session is unverified.)
    Indexes (_SPX, _VIX) are not calculated overnight, so their current_price is the close.
    """
    closes = _OFFICIAL_CLOSE if closes is None else closes
    cutoff = cutoff or _closed_cutoff()
    sym = (symbol or "").upper().lstrip("_")
    def num(x):
        try:
            v = float(x)
            return v if v > 0 else None
        except Exception:
            return None
    if not (symbol or "").startswith("_"):
        rec = closes.get(sym)
        if rec and rec[0] == cutoff:
            return rec[1], "official_close"
        try:
            import json as _json
            with open(os.path.join(OUTPUTS_DIR, "charts", f"{sym}.json")) as f:
                ch = (_json.load(f).get("chart") or {}).get("daily") or {}
            if ch.get("d") and ch["d"][-1] == cutoff and num(ch["c"][-1]):
                return float(ch["c"][-1]), "chart_close"
        except Exception:
            pass
    c = num(data.get("current_price")) or num(data.get("close"))
    return (c, "current_price") if c else (None, "none")


def run_gex_ticker(sym, out_dir=None):
    """Per-ticker GEX from CBOE, scored by gex_engine - same rules as SPX."""
    import os, json
    symbol = sym if sym.startswith("_") else sym.upper()
    try:
        spot, chain, note = _cboe_chain(symbol)
    except Exception as e:
        return None, f"fetch failed: {e}"
    if not spot or not chain:
        return None, note
    rows, _ = _cboe_rows(chain, spot,
                         band=float(os.environ.get("GEX_STOCK_BAND", "0.20")),
                         max_dte=int(os.environ.get("GEX_STOCK_DTE", "90")),
                         min_dte=int(os.environ.get("GEX_MIN_DTE", "1")))
    if len(rows) < 12:
        return None, f"thin chain ({len(rows)} contracts)"
    res = gex_engine(rows, spot, scale=1.0)
    if res.get("error"):
        return None, res["error"]
    res["ticker"] = sym
    res["spot"] = round(spot, 2)                       # live market price at the run (any session)
    _c = _SPOT_CLOSE.get(symbol.upper().lstrip("_"))
    if _c and _c[0]:
        res["close"], res["close_src"], res["close_date"] = round(_c[0], 2), _c[1], _c[2]
    res["asof"] = _now()
    res["source"] = "CBOE delayed chain (free) - real OI"
    prof = res.get("profile") or []
    total_oi = sum((p.get("coi", 0) + p.get("poi", 0)) for p in prof)
    res["stock_validity"] = ("ok" if len(prof) >= 6 and total_oi >= 500
                             else "INVALID_THIN_CHAIN")
    if out_dir:
        safe = sym.replace("/", "-").replace(".", "-")
        with open(os.path.join(out_dir, f"{safe}.json"), "w") as f:
            json.dump(res, f, separators=(",", ":"))
    return res, "ok"


# ============================================================
# THE DEALER MAP — every name in the GEX universe plus the book, one row each:
# spot, nearest support and resistance walls, the flip, distance to the flip in
# expected-move units, regime (green / amber / red) and a status flag when the
# name is on a level. Then the standouts. Same shape as the MME "map" page, built
# from Phoenix's own per-ticker reads, so a morning brief can say which names are
# pressing a wall or sitting on a flip without anyone typing levels in.
# ============================================================
def _mme_row(tk, g, em1, stale_days):
    ov = g.get("overview") or {}; lv = g.get("levels") or {}
    spot = g.get("spot") or ov.get("spx_spot")
    flip = ov.get("gamma_flip") or lv.get("gamma_flip")
    if not spot or not flip:
        return None
    def strike(x): return (x or {}).get("strike")
    sup = [strike(x) for x in (lv.get("supports") or []) if strike(x) and strike(x) < spot]
    res = [strike(x) for x in (lv.get("resistances") or []) if strike(x) and strike(x) > spot]
    pw, cw = strike(lv.get("put_wall")), strike(lv.get("call_wall"))
    if pw and pw < spot: sup.append(pw)
    if cw and cw > spot: res.append(cw)
    support = max(sup) if sup else None
    resist = min(res) if res else None
    em = em1 or (spot * 0.015)                      # a 1.5%/day stand-in when no vol read exists
    dist = (spot - flip) / em
    # MME's own buckets: below the flip is red whatever the distance; above it, amber until a
    # full expected move clears the flip, green beyond
    regime = "red" if dist < 0 else ("amber" if dist < 1 else "green")
    status, level = "", None
    for lvl in (resist, support):
        if lvl and abs(spot - lvl) / em <= 0.25: status, level = "AT WALL", lvl; break
    if not status:
        for lvl in (resist, support):
            if lvl and abs(spot - lvl) / em <= 1.0: status, level = "NEARING WALL", lvl; break
    if abs(dist) <= 0.15: status, level = "ON FLIP", flip
    elif not status and abs(dist) < 1: status, level = "NEAR FLIP", flip
    return {"ticker": tk, "spot": round(spot, 2), "support": support, "flip": round(flip, 2), "resist": resist,
            "em": round(em, 2), "em_src": "options" if em1 else "1.5% stand-in",
            "dist_flip_em": round(dist, 1), "regime": regime, "status": status, "level": level,
            "net_gex_B": ov.get("net_gex_B"), "asof": g.get("asof"), "stale_days": stale_days,
            "close": g.get("close"), "close_date": g.get("close_date"),
            "pct_to_resist": (round((resist / spot - 1) * 100, 1) if resist else None),
            "pct_to_support": (round((support / spot - 1) * 100, 1) if support else None)}


def _stock_grid(spot):
    """Round strikes a wall can sit on, the way the listed chains are spaced."""
    if spot < 25:  return 0.5
    if spot < 100: return 1.0
    if spot < 250: return 2.5
    if spot < 1000: return 5.0
    return 10.0


def _mme_compute_from_chains(ch):
    """Every name in mme_chains.json through the MME method — the same functions as SPX."""
    import math
    from datetime import datetime, timezone
    try:
        scrape = datetime.strptime(str(ch.get("close_of") or ch.get("date"))[:10], "%Y-%m-%d").date()
    except Exception:
        scrape = datetime.now(timezone.utc).date()
    out = {}
    for tk, v in (ch.get("names") or {}).items():
        spot = v.get("spot")
        if not spot:
            continue
        contracts = []
        for r in (v.get("rows") or []):
            try:
                contracts.append({"expiry": datetime.strptime(r[0], "%Y-%m-%d").date(), "cp": r[1], "K": float(r[2]),
                                  "oi": float(r[3]), "iv": float(r[4]), "gamma_vendor": float(r[5])})
            except Exception:
                continue
        if len(contracts) < 20:
            continue
        try:
            # ONE flip: the method the MME rules and the backtest were built on (strikes within +-35%, sweep 0.6-1.4x,
            # 200 points). Unchanged.
            flip, net_B, meta = mme_flip_net(contracts, spot, scrape, lo_mult=0.6, hi_mult=1.4, n_pts=200, nearest=True)
            walls = mme_walls(contracts, spot, grid=_stock_grid(spot), prox_pct=0.15)
            # 15 Nov 2026: no crossing inside the standard window. Before declaring "no flip", run the same function on
            # the whole stored chain (strikes to +-60%, all expiries, as in Elliott's spec: no DTE cap) with the sweep
            # widened to match. SNDK and DELL lost Thursday's flips on Friday only because a 10% fall pulled the +-35%
            # strike cut below the calls that made them. Names with a flip in the standard window never get here.
            flip_wide = False
            if flip is None and v.get("rows_x"):
                cx = list(contracts)
                for r in v["rows_x"]:
                    try:
                        cx.append({"expiry": datetime.strptime(r[0], "%Y-%m-%d").date(), "cp": r[1], "K": float(r[2]),
                                   "oi": float(r[3]), "iv": float(r[4]), "gamma_vendor": float(r[5])})
                    except Exception:
                        continue
                fx, _nx, _mx = mme_flip_net(cx, spot, scrape, lo_mult=0.4, hi_mult=1.6, n_pts=300, nearest=True)
                if fx is not None:
                    flip, flip_wide = fx, True
            # No crossing in the sweep: net gamma has one sign across the range. Record which (11 Nov 2026), so the
            # name is labelled by its real regime; this is not a second flip, only the side the flip lies beyond.
            flip_side = flip_bound = None
            if flip is None:
                flip_side = "above" if (net_B or 0) < 0 else "below"
                wide_x = bool(v.get("rows_x"))
                flip_bound = round(spot * (1.6 if wide_x else 1.4), 2) if flip_side == "above" else round(spot * (0.4 if wide_x else 0.6), 2)
        except Exception as e:
            print(f"[mmemap] {tk}: compute failed ({e})"); continue
        # expected move: ATM IV of the nearest expiry with >= 3 business days
        em = None
        exps = sorted({c["expiry"] for c in contracts})
        for e in exps:
            if _mme_busdays(scrape, e) >= 3:
                near = [c for c in contracts if c["expiry"] == e and c["iv"] > 0]
                if near:
                    atm = min(near, key=lambda c: abs(c["K"] - spot))
                    em = spot * atm["iv"] * math.sqrt(1 / 252.0)
                break
        # roll-off: dollar gamma dated to the next Friday and the next monthly
        def dgex(c): return c["gamma_vendor"] * c["oi"] * 100 * spot * spot * 0.01 * (1 if c["cp"] == "C" else -1)
        fri = next((e for e in exps if e.weekday() == 4), None)
        opex = next((e for e in exps if e.weekday() == 4 and 15 <= e.day <= 21), None)
        roll_f = sum(dgex(c) for c in contracts if c["expiry"] == fri) / 1e9 if fri else None
        roll_o = sum(dgex(c) for c in contracts if c["expiry"] == opex) / 1e9 if opex else None
        out[tk] = {"spot": spot, "flip": flip, "net_gex_B": net_B, "em": em, "flip_side": flip_side, "flip_bound": flip_bound,
                   "flip_wide": flip_wide,
                   "resist": walls.get("call_wall"), "support": walls.get("put_wall"),
                   "resist_tiered": [x.get("strike") if isinstance(x, dict) else x for x in (walls.get("call_tiered") or [])][:3],
                   "support_tiered": [x.get("strike") if isinstance(x, dict) else x for x in (walls.get("put_tiered") or [])][:3],
                   "rolloff_friday_B": round(roll_f, 3) if roll_f is not None else None,
                   "rolloff_opex_B": round(roll_o, 3) if roll_o is not None else None,
                   "profile": walls.get("profile"), "contracts": len(contracts),
                   "iv_skipped": (meta or {}).get("iv_skipped")}
    return out


def _mme_read(r):
    """Elliott's read, written from the levels. Rules, not judgement — the same shape he uses."""
    tk, spot, flip, em = r["ticker"], r["spot"], r.get("flip"), r.get("em") or (r["spot"] * 0.015)
    sup, res, st, dist = r.get("support"), r.get("resist"), r.get("status") or "", r.get("dist_flip_em") or 0
    f = lambda v: f"{v:,.2f}" if v is not None else "\u2014"
    g = lambda v: f"{v:,.0f}" if v is not None and abs(v - round(v)) < 1e-6 else f(v)
    if flip is None:
        side, bound = r.get("flip_side"), r.get("flip_bound")
        ext_s = ""
        if side == "above":
            return (f"{tk} closed ${f(spot)}. Dealers are short gamma at every price up to ${f(bound)}: no flip in range, "
                    f"it would sit above ${f(bound)}. Treat it as negative gamma.{ext_s} Walls: support ${g(sup)}, resistance ${g(res)}.")
        if side == "below":
            return (f"{tk} closed ${f(spot)}. Dealers are long gamma at every price down to ${f(bound)}: no flip in range, "
                    f"it would sit below ${f(bound)}. Positive gamma throughout.{ext_s} Walls: support ${g(sup)}, resistance ${g(res)}.")
        return f"{tk} closed ${f(spot)}. No flip in range \u2014 the chain is one-sided, so the hedging has a single lean across the whole range."
    if st == "ON FLIP":
        side = "above" if spot >= flip else "below"
        return (f"{tk} closed ${f(spot)}. Its flip sits at ${f(flip)}, so spot is {abs(spot/flip-1)*100:.1f}% {side} the line where net dealer gamma crosses zero. "
                f"With spot on that line the hedging has little lean, so a small move should decide which side holds. "
                f"On its flip, a fraction of a normal move decides which regime {tk} trades in.")
    if st in ("AT WALL", "NEARING WALL") and r.get("level") is not None:
        L = r["level"]; is_call = (res is not None and abs(L - res) < 1e-9)
        if dist >= 0 and is_call:
            lead = (f"{tk} closed ${f(spot)}, pressing its {g(L)} wall from just below" if st == "AT WALL" else
                    f"{tk} closed ${f(spot)}, within a normal session\u2019s move of its {g(L)} wall, about {abs(L-spot)/em:.1f} expected moves below it ({(L/spot-1)*100:.1f}% higher)")
            tail = (f", where gamma concentrates and dealers sell into strength. On a hold above {g(L)}, the same dealers buy pullbacks back toward it, so the wall should firm up as support from above. "
                    f"Its flip sits ${spot-flip:,.2f} lower at ${f(flip)}, so this is a wall test, not a flip story." if st == "AT WALL" else
                    f", where gamma concentrates and dealers sell into strength. It is not being pressed yet. Its flip sits ${spot-flip:,.2f} lower at ${f(flip)}, so the wall is the level in play.")
            return lead + tail
        if dist >= 0:
            return (f"{tk} closed ${f(spot)}, {abs(spot-L)/em:.1f} expected moves above its {g(L)} wall, where dealers buy into weakness, so it tends to support. "
                    f"Its flip sits ${f(flip)}, {dist:.1f} moves below.")
        return (f"{tk} closed ${f(spot)}, {'pressing' if st=='AT WALL' else 'near'} its {g(L)} wall from {'below' if L > spot else 'above'}. This wall sits below the flip in negative gamma, "
                f"so it is a potential high-energy level, not {'resistance' if L > spot else 'support'}: a push through can run to the next shelf, and it is also where price can reverse sharply. "
                f"Its flip sits ${abs(flip-spot):,.2f} higher at ${f(flip)}.")
    if dist >= 0:
        return (f"{tk} closed ${f(spot)}. It sits {dist:.1f} expected moves above its flip at ${f(flip)}. In positive gamma, dealers sell into strength and buy into weakness, "
                f"so a tighter, more orderly range is the base case. Support at the {g(sup)} wall, resistance at the {g(res)} wall." if sup is not None and res is not None else
                f"{tk} closed ${f(spot)}. It sits {dist:.1f} expected moves above its flip at ${f(flip)}. In positive gamma, a tighter, more orderly range is the base case.")
    return (f"{tk} closed ${f(spot)}. It sits {abs(dist):.1f} expected moves below its flip at ${f(flip)}. In negative gamma, dealers sell into weakness and buy into strength, "
            f"with less stable price action implied and moves more likely to run."
            + (f" A potential high-energy level at the {g(sup)} wall below the flip, not support" if sup is not None else "")
            + ((f"; resistance at the {g(res)} wall." if res > flip else f"; the {g(res)} wall is also below the flip, high-energy rather than resistance.")
               if res is not None else "."))


def _mme_uploaded():
    """
    One file, uploaded by hand to wire/: mme_map.json (or mme_map_YYYY-MM-DD.json). Accepts
    either shape — a flat `names` list (what Cowork writes) or Phoenix's own `groups` dict —
    and an optional `read` block with the written analysis. Returns (rows, meta) or (None, None).
    """
    import os, json, glob
    from datetime import datetime
    cands = sorted(glob.glob(os.path.join(WIRE_DIR, "mme_map*.json")), key=_wire_file_date_key)
    d = path = None
    for pth in reversed(cands):                      # newest file that actually carries levels
        try:
            x = json.load(open(pth, encoding="utf-8"))
        except Exception as e:
            print(f"[mmemap] {pth}: unreadable ({e})"); continue
        nm = x.get("names") if isinstance(x.get("names"), list) else []
        if any(isinstance(r, dict) and r.get("spot") and r.get("flip") for r in nm) or isinstance(x.get("groups"), dict):
            d, path = x, pth; break
    if d is None:
        return None, None
    raw = []
    if isinstance(d.get("names"), list):
        raw = d["names"]
    elif isinstance(d.get("groups"), dict):
        for k in ("green", "amber", "red"):
            raw += (d["groups"].get(k) or [])
    rows = []
    for r in raw:
        tk = str(r.get("ticker") or r.get("name") or "").upper().strip()
        spot, flip = r.get("spot"), r.get("flip")
        if not tk or not spot or not flip:
            continue                                     # a row with no spot or flip has nothing to place
        em = r.get("em") or (spot * 0.015)
        dist = r.get("dist_flip_em")
        if dist is None:
            dist = (spot - flip) / em
        support, resist = r.get("support"), r.get("resist")
        regime = "red" if dist < 0 else ("amber" if dist < 1 else "green")
        status, level = (r.get("status") or ""), r.get("level")
        if not status:                                   # derive it the way Phoenix does when the file left it blank
            for lvl in (resist, support):
                if lvl and abs(spot - lvl) / em <= 0.25: status, level = "AT WALL", lvl; break
            if not status:
                for lvl in (resist, support):
                    if lvl and abs(spot - lvl) / em <= 1.0: status, level = "NEARING WALL", lvl; break
            if abs(dist) <= 0.15: status, level = "ON FLIP", flip
            elif not status and abs(dist) < 1: status, level = "NEAR FLIP", flip
        rows.append({"ticker": tk, "spot": round(float(spot), 2), "support": support, "flip": round(float(flip), 2),
                     "resist": resist, "em": round(float(em), 2), "em_src": "file",
                     "dist_flip_em": round(float(dist), 1), "regime": regime, "status": status, "level": level,
                     "wall_type": r.get("wall_type"), "net_gex_B": r.get("net_gex_B"),
                     "asof": d.get("date"), "stale_days": r.get("stale_days"), "src": "upload",
                     "pct_to_resist": (round((resist / spot - 1) * 100, 1) if resist else None),
                     "pct_to_support": (round((support / spot - 1) * 100, 1) if support else None)})
    meta = {"path": os.path.basename(path), "date": d.get("date"), "prev_date": d.get("prev_date"),
            "source": d.get("source"), "read": d.get("read") if isinstance(d.get("read"), dict) else None,
            "regime_changes": d.get("regime_changes") or [], "dropped": [str(r.get("ticker") or r.get("name")) for r in raw
                                                                          if not (r.get("spot") and r.get("flip"))]}
    print(f"[mmemap] uploaded {meta['path']} dated {meta['date']}: {len(rows)} usable rows"
          + (f", dropped {','.join(meta['dropped'])} (no spot/flip)" if meta["dropped"] else ""))
    return rows, meta


def _wire_file_date_key(pth):
    """Order wire/ files by the date in their NAME (…_2026-10-13.json), then by the date inside them.
    Never by mtime: a GitHub checkout stamps every file with the same checkout time, so 'newest by
    mtime' picked an arbitrary file — on 13 Oct the MME page showed the 8 and 9 Oct commentary while
    the 13 Oct file sat in the folder."""
    import os, re, json
    m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(pth))
    if m:
        return (m.group(1), os.path.basename(pth))
    try:
        d = json.load(open(pth, encoding="utf-8")).get("date") or ""
    except Exception:
        d = ""
    return (str(d)[:10], os.path.basename(pth))


def _mme_commentary():
    """
    Cowork's morning commentary for the MME page: one paragraph per ticker plus a headline and a
    week calendar. Uploaded to wire/ as JSON (mme_map_YYYY-MM-DD.json or mme_notes*.json) with a
    `names` list of {ticker, read, earnings, events, news, chart, tag, tag_level, held, sources}.
    A file with levels in it is the levels override, not commentary, and is skipped here.
    """
    import os, json, glob
    cands = sorted(set(glob.glob(os.path.join(WIRE_DIR, "mme_map*.json")) + glob.glob(os.path.join(WIRE_DIR, "mme_notes*.json"))),
                   key=_wire_file_date_key)
    for pth in reversed(cands):
        try:
            d = json.load(open(pth, encoding="utf-8"))
        except Exception:
            continue
        nm = d.get("names") if isinstance(d.get("names"), list) else []
        if not nm or any(isinstance(r, dict) and r.get("spot") and r.get("flip") for r in nm):
            continue
        notes = {}
        for r in nm:
            tk = str(r.get("ticker") or r.get("name") or "").upper().strip()
            text = (r.get("read") or r.get("text") or r.get("note") or "").strip()
            if not tk or not text:
                continue
            e = r.get("earnings") if isinstance(r.get("earnings"), dict) else {}
            notes[tk] = {"text": text, "held": bool(r.get("held")), "tag": r.get("tag"), "tag_level": r.get("tag_level"),
                         "earnings": e.get("date"), "earnings_status": e.get("status"),
                         "events": [ev for ev in (r.get("events") or []) if isinstance(ev, dict)][:6],
                         "news": [nw for nw in (r.get("news") or []) if isinstance(nw, dict)][:6],
                         "chart": r.get("chart") if isinstance(r.get("chart"), dict) else None,
                         "sources": [x for x in (r.get("sources") or []) if isinstance(x, str)][:6]}
        meta = {"file": os.path.basename(pth), "date": d.get("date"), "brief_date": d.get("brief_date") or d.get("built"),
                "headline": d.get("headline"), "calendar": d.get("calendar"), "source": d.get("source"),
                "held": d.get("held") or [t for t, v in notes.items() if v["held"]]}
        print(f"[mmemap] commentary {meta['file']} for {meta['date']}: {len(notes)} names"
              + (f", {sum(1 for v in notes.values() if v['tag'])} tagged" if notes else ""))
        return notes, meta
    return {}, None


def _mme_events(names, days=30):
    """What is coming for the dealer map's names: the macro calendar (outputs/calendar.json, written earlier in the run)
    plus each map name's next earnings (earnings_state.json, Finnhub calendar), the next `days` days, oldest first.
    Each earnings row says whether it falls inside the MME test's 5-trading-day earnings block (R05)."""
    import json, os
    from datetime import date, timedelta
    today = date.today(); end = (today + timedelta(days=days)).isoformat()
    ev = []
    try:
        for e in (json.load(open(os.path.join(OUTPUTS_DIR, "calendar.json"))).get("events") or []):
            if today.isoformat() <= e.get("date", "") <= end:
                ev.append({"date": e["date"], "kind": "macro", "type": e.get("type"), "label": e.get("label"),
                           "detail": e.get("detail"), "importance": e.get("importance")})
    except Exception as ex:
        print(f"[mmemap] calendar unreadable: {ex}")
    st = _load_earnings_state() or {}
    nd, hr = st.get("next_dates") or {}, st.get("next_hour") or {}
    # 5 trading days, weekends only (holidays make the window a day longer at most; the engine has the exact rule)
    d, n = today, 0
    while n < 5:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    lim = d.isoformat()
    earn = {}
    for tk in names:
        ds = str(nd.get(tk) or "")[:10]
        if len(ds) != 10:
            continue
        earn[tk] = {"date": ds, "hour": hr.get(tk) or "", "past": ds < today.isoformat()}
        if today.isoformat() <= ds <= end:
            h = {"bmo": "before the open", "amc": "after the close"}.get(hr.get(tk) or "", "")
            ev.append({"date": ds, "kind": "earnings", "ticker": tk, "label": f"{tk} earnings", "detail": h,
                       "importance": "high", "r05": ds <= lim})
    ev.sort(key=lambda e: (e["date"], 0 if e["kind"] == "macro" else 1, e.get("ticker") or ""))
    return ev, earn


def run_mme_map():
    """
    The dealer map. Source of truth, in order: the file uploaded to wire/ (one file, by hand —
    what the morning MME task produces), then Phoenix's own per-ticker reads for any name the
    file does not carry. Every row says where it came from.
    """
    import os, json
    from datetime import datetime, timezone
    names = []
    try:
        names += list(GEX_UNIVERSE.get("seed") or [])
    except Exception:
        pass
    names += MME_SECTOR5                                   # Sector Top 5 (17 Nov 2026): WATCH rows until they join
    try:
        names += [str(t.get("ticker")).upper() for t in _load_trades() if t.get("status") in ("open", "plan")]
    except Exception:
        pass
    # QQQ is on Elliott's map (15 Nov 2026); SPY joins it as a tradeable name (Gabriel, 26 Nov 2026: tradeable at IBKR)
    names = [t for t in dict.fromkeys(names) if t and t not in ("IWM",)]
    up_rows, up_meta = _mme_uploaded()
    today = datetime.now(timezone.utc).date()
    up_fresh = False
    if up_meta and up_meta.get("date"):
        try:
            up_fresh = (today - datetime.strptime(str(up_meta["date"])[:10], "%Y-%m-%d").date()).days <= 3
        except Exception:
            up_fresh = False
    rows = {r["ticker"]: r for r in (up_rows or [])} if up_fresh else {}
    # PRIMARY: compute every name ourselves from the CBOE chains fetched this run (Elliott's method).
    computed, chains_date = {}, None
    try:
        ch = _ic_load_chains() or json.load(open(os.path.join(OUTPUTS_DIR, "mme_chains.json")))
        chains_date = ch.get("close_of") or ch.get("date")
        # the flip fallback rows (rows_x) live in mme_chains.json only; attach them for the same day's chain
        try:
            _mc = json.load(open(os.path.join(OUTPUTS_DIR, "mme_chains.json")))
            if str(_mc.get("close_of") or _mc.get("date")) == str(chains_date):
                for _t, _v in (_mc.get("names") or {}).items():
                    if _v.get("rows_x") and _t in (ch.get("names") or {}):
                        ch["names"][_t]["rows_x"] = _v["rows_x"]
        except Exception as _e:
            print(f"[mmemap] wide rows not attached ({_e})")
        computed = _mme_compute_from_chains(ch)
    except Exception as e:
        print(f"[mmemap] no chain file to compute from ({e})")
    use_upload = bool(rows) and up_meta and chains_date and str(up_meta.get("date")) > str(chains_date)
    etf_rows = {}
    if computed and not use_upload:
        rows = {}
        for tk, c in computed.items():
            em = c["em"] or c["spot"] * 0.015
            g = {"spot": c["spot"], "asof": chains_date,
                 "overview": {"gamma_flip": c["flip"], "net_gex_B": c["net_gex_B"]},
                 "levels": {"put_wall": {"strike": c["support"]}, "call_wall": {"strike": c["resist"]}}}
            # No flip in range: the regime follows the sign of net gamma at spot. Before 11 Nov every such name was
            # written "green, 99 EM from the flip" even when dealers were short gamma across the whole range.
            neg = (c.get("net_gex_B") or 0) < 0
            r = _mme_row(tk, g, em, 0) if c["flip"] else {
                "ticker": tk, "spot": round(c["spot"], 2), "support": c["support"], "flip": None, "resist": c["resist"],
                "flip_side": c.get("flip_side"), "flip_bound": c.get("flip_bound"),
                "em": round(em, 2), "dist_flip_em": -99.0 if neg else 99.0, "regime": "red" if neg else "green",
                "status": "NO FLIP \u00b7 " + ("NEGATIVE GAMMA ACROSS" if neg else "POSITIVE GAMMA ACROSS"), "level": None, "stale_days": 0}
            r.update({"src": "phoenix", "em_src": "atm_iv" if c["em"] else "1.5% stand-in", "net_gex_B": c["net_gex_B"],
                      "support_tiered": c["support_tiered"], "resist_tiered": c["resist_tiered"],
                      "rolloff_friday_B": c["rolloff_friday_B"], "rolloff_opex_B": c["rolloff_opex_B"],
                      "contracts": c["contracts"], "profile": c["profile"], "flip_wide": bool(c.get("flip_wide"))})
            r["read"] = _mme_read(r)
            if c.get("flip_wide"):
                r["read"] += (" The flip comes from the wider window (strikes within \u00b160%, all expiries): the standard "
                              "\u00b135% window has no crossing for this name today.")
            if tk not in names:
                # index ETFs and the options screen's extra names: priced for the screen, kept off Elliott's map.
                # Only the index ETFs keep their gamma profile — the rest would add a megabyte nobody draws.
                if tk not in IC.get("extra", []):
                    r.pop("profile", None)
                etf_rows[tk] = r
            else:
                rows[tk] = r
        up_fresh = False                        # the computation is the source; say so below
        print(f"[mmemap] computed {len(rows)} names from the {chains_date} chains")
    if up_rows and not up_fresh:
        print(f"[mmemap] uploaded file is dated {up_meta.get('date')} — older than 3 days, not used")
    for tk in (up_rows and up_fresh and [r["ticker"] for r in up_rows] or []):
        if tk not in names:
            names.append(tk)                             # the file may carry names the universe does not
    try:
        ivem = (json.load(open(os.path.join(OUTPUTS_DIR, "iv_em.json"))).get("tickers") or {})
    except Exception:
        ivem = {}
    missing = []
    for tk in names:
        if tk in rows:
            continue
        safe = tk.replace("/", "-").replace(".", "-")
        fp = os.path.join(OUTPUTS_DIR, "gex_stocks", safe + ".json")
        try:
            g = json.load(open(fp))
        except Exception:
            missing.append(tk); continue
        try:
            d = datetime.strptime(str(g.get("asof", ""))[:10], "%Y-%m-%d").date(); stale = (today - d).days
        except Exception:
            stale = None
        r = _mme_row(tk, g, (ivem.get(tk) or {}).get("iv_daily_abs"), stale)
        if r:
            r["src"] = "phoenix"; rows[tk] = r
        else:
            missing.append(tk)
    try:
        _mme_sector5_trial(rows, chains_date if (computed and not use_upload) else None, today)
    except Exception as e:
        print(f"[mmemap] sector top 5 trial not recorded: {e}")
    # SPX on the map: the same row the stocks get, from Phoenix's SPX gamma read (gex.json, CBOE chain) with the MME
    # rule's own SPX expected move (SPX x VIX/100 / 16 x 0.71). Flagged index=True: shown on the page, never traded by
    # the MME forward test (its engine skips index rows).
    try:
        _g = json.load(open(os.path.join(OUTPUTS_DIR, "gex.json")))
        _ov, _lv = _g.get("overview") or {}, _g.get("levels") or {}
        _spot = _ov.get("spx_spot")
        try:
            _vix = float((json.load(open(os.path.join(OUTPUTS_DIR, "vix_term.json"))) or {}).get("spot"))
        except Exception:
            _vix = None
        _em = (_spot * _vix / 100.0 / 16.0 * 0.71) if (_spot and _vix) else None
        try:
            _st = (today - datetime.strptime(str(_g.get("asof", ""))[:10], "%Y-%m-%d").date()).days
        except Exception:
            _st = None
        _w = lambda v: v if isinstance(v, dict) or v is None else {"strike": v}      # SPX's walls are bare numbers
        _gn = dict(_g, levels=dict(_lv, put_wall=_w(_lv.get("put_wall")), call_wall=_w(_lv.get("call_wall"))))
        _r = _mme_row("SPX", _gn, _em, _st)
        if _r:
            _ks = lambda key: sorted({x.get("strike") for x in (_lv.get(key) or []) if x.get("strike")})
            _r.update({"src": "phoenix", "index": True, "em_src": ("VIX (MME rule: SPX x VIX/16 x 0.71)" if _em else "1.5% stand-in"),
                       "support_tiered": [k for k in sorted(_ks("supports"), reverse=True) if k < _spot],
                       "resist_tiered": [k for k in _ks("resistances") if k > _spot],
                       "profile": _g.get("profile"), "vix": _vix})
            _r["read"] = _mme_read(_r)
            rows["SPX"] = _r
        else:
            print("[mmemap] SPX not added: gex.json has no spot or flip")
    except Exception as e:
        print(f"[mmemap] SPX not added: {e}")
    out = sorted(rows.values(), key=lambda r: -r["dist_flip_em"])
    try:
        _notes, _notes_meta = _mme_commentary()
    except Exception as e:
        print(f"[mmemap] commentary unreadable: {e}"); _notes, _notes_meta = {}, None
    _unmatched = sorted(set(_notes) - {r["ticker"] for r in out})
    if _unmatched:
        print(f"[mmemap] commentary for names not on the map: {','.join(_unmatched)}")
    try:
        _events, _earn = _mme_events([r["ticker"] for r in out])
    except Exception as e:
        print(f"[mmemap] events not built: {e}"); _events, _earn = [], {}
    for r in out:
        if r["ticker"] in _earn:
            r["earn"] = _earn[r["ticker"]]
    groups = {k: [r for r in out if r["regime"] == k] for k in ("green", "amber", "red")}
    stand = [r for r in out if r["status"]]
    stand.sort(key=lambda r: {"ON FLIP": 0, "AT WALL": 1, "NEAR FLIP": 2, "NEARING WALL": 3}.get(r["status"], 9))
    stale_n = sum(1 for r in out if (r.get("stale_days") or 0) > 2)
    n_up = sum(1 for r in out if r.get("src") == "upload")
    write_json("mme_map", {
        "asof": _now(), "date": (up_meta or {}).get("date") if up_fresh else (chains_date or str(today)),
        "source": ((up_meta or {}).get("source") if up_fresh else None) or (
            f"Phoenix, computed on the {chains_date} chain: CBOE delayed, all expiries to 180d, strikes within \u00b135%, "
            "business-day T/262, sticky-strike BS gamma, dealers long calls / short puts, 200-pt 0.6-1.4x flip sweep "
            "(crossing nearest spot; if none, strikes within \u00b160% and all expiries, 0.4-1.6x), "
            "walls = closest round strike at >=25% of side max (vendor gamma), EM from ATM IV of nearest expiry >=3bd"
            if computed else "Phoenix per-ticker dealer reads (CBOE chain)"),
        "source_file": (up_meta or {}).get("path") if up_fresh else None,
        "from_upload": n_up, "from_phoenix": len(out) - n_up,
        "read": (up_meta or {}).get("read") if up_fresh else None,
        "regime_changes": (up_meta or {}).get("regime_changes") if up_fresh else [],
        "universe": len(names), "covered": len(out), "missing": missing, "dropped": (up_meta or {}).get("dropped") if up_fresh else [],
        "stale": stale_n,
        "note": "Regime: green = spot a full expected move or more above the flip; amber = above but within one move; "
                "red = below the flip. Status: AT WALL within 0.25 moves of a wall, NEARING within one, ON FLIP within 0.15, "
                "NEAR FLIP within one.",
        "groups": groups, "standouts": stand,
        "notes": _notes, "notes_meta": _notes_meta, "etf_rows": etf_rows, "events": _events})
    print(f"[mmemap] {len(out)}/{len(names)} names ({n_up} from upload, {len(out)-n_up} from Phoenix) · green {len(groups['green'])} "
          f"amber {len(groups['amber'])} red {len(groups['red'])} · standouts {len(stand)} · missing {','.join(missing) or 'none'}")
    try:
        _mme_archive((up_meta or {}).get("date") if up_fresh else (chains_date or str(today)), out)
    except Exception as e:
        print(f"[mmemap] archive FAILED (non-fatal): {e}")
    sb_heartbeat("mme_map", len(out) >= max(5, len(names) // 2),
                 f"{len(out)}/{len(names)} · {n_up} from upload · {len(stand)} standouts · missing {len(missing)}")
    return out


MME_ARCHIVE_KEYS = ("ticker", "spot", "flip", "em", "em_src", "dist_flip_em", "regime", "status", "support", "resist",
                    "net_gex_B", "stale_days", "src", "flip_wide", "watch", "index", "sector5", "earn")


def _mme_archive_row(r):
    x = {k: r.get(k) for k in MME_ARCHIVE_KEYS if r.get(k) is not None}
    for k in ("support_tiered", "resist_tiered"):
        if r.get(k):
            x[k] = list(r[k])[:6]
    return x


def _mme_archive(map_date, rows, when=None):
    """The prospective record of the real MME levels (Gabriel, 26 Nov 2026): one line per map date in
    outputs/history/mme_levels_<year>.jsonl with every name's spot, flip, EM, walls (top 6 each side) and regime.
    The FIRST map of a date is kept (the morning run the forward test trades on); later reruns never overwrite it."""
    import os, json
    d = str(map_date or "")[:10]
    if len(d) != 10:
        return False
    fp = os.path.join(OUTPUTS_DIR, "history", f"mme_levels_{d[:4]}.jsonl")
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    if os.path.exists(fp):
        for line in open(fp):
            if line.startswith('{"d": "' + d + '"'):
                return False
    rec = {"d": d, "asof": when or _now(), "n": len(rows), "rows": [_mme_archive_row(r) for r in rows]}
    with open(fp, "a") as f:
        f.write(json.dumps(rec, separators=(",", ":")).replace('{"d":', '{"d": ', 1) + "\n")
    print(f"[mmemap] archived {len(rows)} names for {d} -> {os.path.relpath(fp, OUTPUTS_DIR)}")
    return True


# ============================================================
# MME CHAINS — the raw material for the MME map, fetched by Phoenix (which can reach
# CBOE) and written as ONE file for a tool that cannot. Every contract the method
# needs, nothing it does not: expiries to 180d, strikes within +/-15% of spot, OI > 0.
# Compact rows so 27 names stay a few MB. Cowork computes from this; the numbers stay
# its own, the data is the same chain Elliott reads.
# ============================================================
def run_mme_chains(max_dte=180, band=0.35):
    import os, json, time, re
    from datetime import datetime, timezone, date
    names = []
    try:
        names += list(GEX_UNIVERSE.get("seed") or [])
    except Exception:
        pass
    names += MME_SECTOR5                                   # Sector Top 5 on the MME map (17 Nov 2026)
    try:
        names += [str(t.get("ticker")).upper() for t in _load_trades() if t.get("status") in ("open", "plan")]
    except Exception:
        pass
    names = [t for t in dict.fromkeys(names) if t and t not in ("SPY", "QQQ", "IWM")]
    names += [t for t in IC.get("extra", []) if t not in names]       # index ETFs for the condor screen
    mme_set = set(names)
    uni = _ic_universe()                                               # + the options screen's ETFs and stocks
    names += [t for t in uni if t not in mme_set]
    # + dealer levels for what the portfolio may buy or already holds: the trade book's top passers, the invest
    # book's top names, open stock positions and open option trades (31 Oct 2026: MME on every candidate)
    try:
        _st = json.load(open(os.path.join(OUTPUTS_DIR, "stocks.json")))
        extra = [c["ticker"] for c in (_st.get("trade_ranked") or []) if c.get("passer")][:15] + [c["ticker"] for c in (_st.get("invest_ranked") or [])[:5]]
    except Exception:
        extra = []
    try:
        extra += [t.get("ticker") for t in _open_trades() if t.get("ticker")]
    except Exception:
        pass
    try:
        extra += [r["ticker"] for r in _sb_option_trades("open")]
    except Exception:
        pass
    # every name with an open or pending forward-test trade (coach board, earnings grenade...) must be fetched,
    # or the trade is never marked (13 Nov 2026)
    fwd = []
    try:
        fwd = [r["ticker"] for r in (_sb_get("ic_forward", {"status": "in.(open,pending)", "select": "ticker"}, limit=5000) or [])]
        extra += fwd
    except Exception:
        pass
    for t in extra:
        if t and "." not in t and t not in names:
            names.append(t); uni.setdefault(t, "stock")
    today = datetime.now(timezone.utc).date()
    out, fails = {}, []
    wide = {}            # MME names only: strikes from 35% to 60% away and expiries past 180 days (flip fallback)
    t0 = time.time()
    # the names the forward tests stand on go first: open/pending option trades, then the MME map, then the rest
    prio = set(fwd) | mme_set
    queue = [t for t in names if t in set(fwd)] + [t for t in names if t in mme_set and t not in set(fwd)] + \
            [t for t in names if t not in prio]
    retry, fail_note = [], {}
    def _fetch(tk):
        try:
            return _cboe_chain(tk)
        except Exception as e:
            return None, [], f"{type(e).__name__}: {e}"
    for _pass in (1, 2):
        todo = queue if _pass == 1 else retry
        if _pass == 2:
            if not retry:
                break
            print(f"[chains] second pass for {len(retry)} names after a 90s pause: {','.join(retry[:12])}")
            time.sleep(90)
            retry = []
        for tk in todo:
          spot, chain, note = _fetch(tk)
          if not spot or not chain:
            if _pass == 1 and (note.startswith("HTTP 429") or note.startswith("HTTP 5") or note in ("no response", "bad JSON")
                               or "Error" in note or "Timeout" in note):
                retry.append(tk)
            fail_note[tk] = note
            continue
          fail_note.pop(tk, None)
          rows, skipped, rows_x = [], 0, []
          for c in chain:
              m = _OSI.search((c.get("option") or c.get("symbol") or "").replace(" ", ""))
              if not m:
                  skipped += 1; continue
              try:
                  expiry = datetime.strptime(m.group(2), "%y%m%d").date()
                  K = int(m.group(4)) / 1000.0
                  oi = float(c.get("open_interest") or 0)
                  iv = float(c.get("iv") or 0)
                  gm = float(c.get("gamma") or 0)
                  bid = float(c.get("bid") or 0); ask = float(c.get("ask") or 0)
              except Exception:
                  skipped += 1; continue
              dte = (expiry - today).days
              if dte <= 0 or dte > max_dte or abs(K / spot - 1) > band or oi <= 0:
                  if tk in mme_set and dte > 0 and oi > 0 and abs(K / spot - 1) <= 0.60:
                      rows_x.append([str(expiry), m.group(3), K, int(oi), round(iv, 4), round(gm, 6)])
                  skipped += 1; continue
              rows.append([str(expiry), m.group(3), K, int(oi), round(iv, 4), round(gm, 6), round(bid, 2), round(ask, 2)])
          out[tk] = {"spot": round(spot, 2), "contracts": len(rows), "skipped": skipped,
                     "expiries": sorted({r[0] for r in rows}), "rows": rows}
          if rows_x:
              wide[tk] = rows_x
    fails = [f"{t}: {n}" for t, n in fail_note.items()]
    groups = {t: ("etf" if t in IC.get("extra", []) else uni.get(t, "mme")) for t in out}
    # 1. the full set for the options screen, record and dealer map — this run only, not committed
    try:
        os.makedirs("_work", exist_ok=True)
        with open(os.path.join("_work", "ic_chains_full.json"), "w") as f:
            json.dump({"asof": _now(), "date": str(today), "close_of": str(today), "groups": groups,
                       "row": ["expiry", "cp", "strike", "open_interest", "iv", "gamma_vendor", "bid", "ask"],
                       "names": out, "failed": fails}, f, separators=(",", ":"))
    except Exception as e:
        print(f"[chains] full chain file not written: {e}")
    # 2. one small file per name for the app's options lab: the screen's window only (20-100 days)
    try:
        lab_dir = os.path.join(OUTPUTS_DIR, "ic_chains"); os.makedirs(lab_dir, exist_ok=True)
        for fn in os.listdir(lab_dir):
            if fn.endswith(".json") and fn[:-5] not in {t.replace("/", "-").replace(".", "-") for t in out}:
                os.remove(os.path.join(lab_dir, fn))
        idx = {}
        for t, c in out.items():
            rows = [r for r in c["rows"] if 20 <= (datetime.strptime(r[0], "%Y-%m-%d").date() - today).days <= 100
                    and r[7] > 0 and abs(r[2] / c["spot"] - 1) <= 0.30]
            safe = t.replace("/", "-").replace(".", "-")
            with open(os.path.join(lab_dir, safe + ".json"), "w") as f:
                json.dump({"ticker": t, "spot": c["spot"], "date": str(today), "rows": rows}, f, separators=(",", ":"))
            idx[t] = {"group": groups[t], "spot": c["spot"], "file": safe}
        write_json("ic_universe", {"asof": _now(), "date": str(today), "names": idx})
    except Exception as e:
        print(f"[chains] lab chain files not written: {e}")
    out_all = out
    out = {t: (dict(v, rows_x=wide[t]) if t in wide else v) for t, v in out.items() if t in mme_set}   # mme_chains.json stays the MME set
    write_json("mme_chains", {
        "asof": _now(), "date": str(today), "close_of": str(today),
        "source": "CBOE delayed quotes (cdn.cboe.com), one request per name",
        "row": ["expiry", "cp", "strike", "open_interest", "iv", "gamma_vendor", "bid", "ask"],
        "filters": {"max_dte": max_dte, "strike_band": band, "oi_min": 1,
                    "rows_x": "flip fallback only: strikes 35-60% away and expiries past max_dte, used when rows give no flip"},
        "method_note": "Compute with the MME method: business-day T/262, sticky-strike BS gamma, dealers long calls / "
                       "short puts, 120-pt 0.8-1.2x flip sweep; walls from gamma_vendor aggregated by strike at spot, "
                       "closest strike at or above 25% of the side maximum.",
        "names": out, "failed": fails})
    n_ok = len(out_all); n_rows = sum(v["contracts"] for v in out_all.values())
    print(f"[chains] {n_ok}/{len(names)} names, {n_rows} contracts, {len(fails)} failed in {int(time.time()-t0)}s"
          + (f" — {'; '.join(fails[:4])}" if fails else ""))
    miss_fwd = sorted({t for t in fwd if t not in out_all})
    print(f"[chains] CBOE requests this run {_CBOE_STATE['n']}, HTTP 429 answers {_CBOE_STATE['n429']}, "
          f"stale files re-fetched {_CBOE_STATE['stale_fixed']}, still stale {_CBOE_STATE['stale_failed']}"
          + (f" ({','.join(_CBOE_STATE['stale_names'][:10])})" if _CBOE_STATE['stale_names'] else "")
          + f" · file dates {_CBOE_STATE.get('dates')}"
          + (f" · forward-test names still missing: {','.join(miss_fwd)}" if miss_fwd else " · every forward-test name fetched"))
    sb_heartbeat("mme_chains", n_ok >= max(5, len(names) // 2) and not miss_fwd,
                 f"{n_ok}/{len(names)} names · {n_rows} contracts · failed {len(fails)} · 429s {_CBOE_STATE['n429']}"
                 f" · stale re-fetched {_CBOE_STATE['stale_fixed']} · still stale {_CBOE_STATE['stale_failed']}"
                 + (f" · TEST NAMES MISSING {','.join(miss_fwd)}" if miss_fwd else ""))
    return out


# ============================================================
# IRON CONDORS — Phoenix's screen for defined-risk range trades on the MME names (+ index ETFs).
#
# Rules (20 Oct 2026, Gabriel):
#   expiries   monthly (third-Friday) only, 35-90 days out
#   exit       around 16-22 days to expiry (modelled at IC["exit_dte"])
#   strikes    both short strikes out of the money at entry, always
#   sleeve     $1,000 for condors, IC["risk_per_trade"] per position
#   winner     the highest expected value for the position sized to that budget
#   compare    every expiry x short-put x short-call x wing width, and for the winner the same
#              structure shifted up and down the strike grid
#
# The expected value is the honest part. Priced with the same implied vol the options carry, every
# condor is worth roughly nothing minus the spread you pay: that is what a fair price means. The edge
# a seller has is that implied vol usually runs above the vol the stock then delivers. So:
#   - the price at entry is each leg's mid, less a quarter of the four bid-ask spreads (a fill you get)
#   - the stock at the exit date is drawn from a lognormal at REALISED vol (30-day, from the vol grid)
#   - the condor is revalued at the exit date with each leg's own implied vol (sticky strike)
#   - the exit pays another quarter of the spreads
#   EV = credit - E[value at exit] - exit friction, per share; x100 per contract.
# It is a model with stated assumptions, not a promise: no early management, no vol crush or spike,
# no drift. The EV under implied vol is shown next to it so the size of the assumed edge is visible.
# ============================================================
IC = {"dte_min": 25, "dte_max": 95, "exit_dte": 18, "sleeve": 2000, "risk_per_trade": 2000,
      "tiers": [(25, 45, "1 month"), (46, 95, "2-3 months")], "exits": [25, 18, 10],
      # MINIMUM HOLD (3 Nov 2026): an exit counts only if it comes at least this many days after entry. A trade
      # opened 28 days out reached its "25 DTE" exit after three sessions, which measures the entry cost, not
      # the strategy. Applied to the screen, the record, the recap and the backtest; earlier short-hold
      # results stay on the rows but are left out of every count.
      "min_hold_days": 7,
      "short_delta": (0.25, 0.45), "long_delta": (0.05, 0.20), "board_size": 12,
      # spreads decide whether an edge survives the fill: a leg wider than this share of its own mid is
      # untradeable, and a condor whose four spreads eat more than this share of the credit is skipped
      "max_leg_spread": 0.35, "max_spread_of_credit": 0.45,
      "commission_leg": 0.65,          # IBKR, per contract per leg, each way: a condor in and out is 8 x this
      # max profit must be worth the max loss: credit at least this share of the width (0.25 = risk 3 to
      # make 1). IBM on 24 Oct was ranked at 11% — $200 to make, $1,800 to lose — and should never compete.
      "min_credit_width": 0.25,
      "slip": 0.25, "short_band_em": (0.5, 2.2), "max_short_cands": 12,
      "width_pct": (0.02, 0.035, 0.05), "min_short_bid": 0.05, "min_short_oi": 50,
      "extra": ["QQQ", "SPY", "IWM"], "gh_nodes": 48, "shift_steps": 3,
      # candidates per leg type per side: SPY/QQQ list a strike every dollar, so 25-45 delta can be 40 strikes and
      # every-combination would be millions of condors x 121 price nodes. Thinned evenly across the delta band.
      "max_leg_cands": 14,
      # one open forward-test condor per name and expiry: a winner that repeats on the same expiry is the same
      # trade, and counting it every morning inflates the sample without adding information
      "forward_one_per_expiry": True,
      # STRUCTURES (28 Oct 2026, Gabriel): iron condors with EQUAL wings only — a broken wing (1 wide on the
      # put side, 6.5 on the call side, IBIT 27 Oct) is a directional bet dressed as a condor. Directional
      # trades are their own structures and the CHART decides the side (_ic_chart_read): a bullish chart
      # gets a bull put spread, a bearish one a bear call spread, a range an iron condor. Not a moving
      # average and not the gamma flip — the flip still gates the condor, which needs a pinned tape.
      "structures": ["IC", "PCS", "CCS"],
      # the coach's starting guidelines for every structure: shorts 25-45 delta, longs 5-20 (to be tuned later)
      "short_delta_ic": (0.25, 0.45), "short_delta_vert": (0.25, 0.45), "long_delta_any": (0.05, 0.20),
      "min_credit_width_vertical": 0.25, "max_widths": 10,
      # condor shorts within this many delta points of each other, so a condor stays neutral
      "ic_max_delta_gap": 0.08,
      # THE PROPOSED LIST: implied vol above what the stock delivers (realised vol with event days stripped),
      # positive EV on the stock's own vol, ranked by EV as a share of the money at risk.
      "min_iv_hv": 1.0, "rank_measure": "historical",
      "event_types": ["FOMC", "CPI", "NFP", "ECB", "BoJ", "Minutes", "OPEC+", "Election"]}

# THE CONDOR UNIVERSE (27 Oct 2026, Gabriel): not only the MME names — ETFs and other liquid US stocks too.
# The MME names come from GEX_UNIVERSE; everything below is added for the condor tests only and is kept OFF
# Elliott's map. To change the list without touching this file, put ic_universe.txt in the repo root:
# one ticker per line, "ETF" after a ticker marks it as a fund (no earnings), "#" starts a comment.
IC_UNIVERSE_DEFAULT = {
    "etf": ["SPY", "QQQ", "IWM", "DIA", "GLD", "SLV", "TLT", "IEF", "LQD", "HYG", "EEM", "EFA", "FXI", "XLF", "XLE",
            "XLK", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "SMH", "SOXX", "XBI", "KRE", "GDX", "USO", "ARKK",
            "EWZ", "EWY", "KWEB", "IYR"],   # + Condor v1 universe (6 Dec 2026)
    "stock": ["JPM", "BAC", "WFC", "C", "GS", "MS", "V", "MA", "AXP", "PYPL", "COIN",
              "XOM", "CVX", "OXY", "UNH", "LLY", "JNJ", "PFE", "MRK", "ABBV",
              "KO", "PEP", "WMT", "COST", "TGT", "HD", "LOW", "MCD", "SBUX", "NKE", "DIS", "NFLX",
              "CRM", "ADBE", "NOW", "CSCO", "BA", "CAT", "DE", "GE", "UBER", "ABNB", "SHOP", "VLO", "MPC", "TER", "TXN"],
}


def _ic_bs(S, K, T, sig, cp):
    import math
    if T <= 0 or sig <= 0:
        return max(0.0, S - K) if cp == "C" else max(0.0, K - S)
    st = sig * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * st * st) / st
    d2 = d1 - st
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    return S * N(d1) - K * N(d2) if cp == "C" else K * N(-d2) - S * N(-d1)


def _ic_gh(n=None):
    """Nodes/weights for E[f(Z)], Z ~ N(0,1): an even grid z = -6..6 step 0.1 with normal-pdf weights.
    Gauss-Hermite is exact for smooth payoffs but lands only a few dozen points across the win/loss
    boundary, so the win RATE it gave was coarse (78% where the dense grid says 73%). The app uses the
    identical grid, so the screen and the lab agree to the dollar."""
    import math
    xs = [i / 10.0 for i in range(-60, 61)]
    ws = [math.exp(-z * z / 2) for z in xs]
    t = sum(ws)
    return xs, [w / t for w in ws]


def _ic_monthly(d):
    return d.weekday() == 4 and 15 <= d.day <= 21


def _ic_eval(S, legs, T_exit_left, h_years, sig_phys, nodes, slip):
    """legs: [(K, cp, sign, iv, bid, ask)], sign +1 long, -1 short. Returns dict of per-share figures."""
    import math
    mid = lambda l: (l[4] + l[5]) / 2.0
    credit_mid = -sum(l[2] * mid(l) for l in legs)
    spreads = sum(max(0.0, l[5] - l[4]) for l in legs)
    credit = credit_mid - slip * spreads
    xs, ws = nodes
    exit_fric = slip * spreads
    def outcome(sig):
        """P&L per share at the exit date across the price distribution, split into wins and losses:
        EV = P(win) x average win - P(loss) x average loss."""
        pw = pl = sw = sl = 0.0
        for z, w in zip(xs, ws):
            St = S * math.exp(-0.5 * sig * sig * h_years + sig * math.sqrt(h_years) * z)
            pnl = credit - sum(-l[2] * _ic_bs(St, l[0], T_exit_left, l[3], l[1]) for l in legs) - exit_fric
            if pnl > 0: pw += w; sw += w * pnl
            else:       pl += w; sl += w * pnl
        avg_w = sw / pw if pw else 0.0
        avg_l = -sl / pl if pl else 0.0
        return {"pop": pw, "avg_win": avg_w, "avg_loss": avg_l, "ev": pw * avg_w - pl * avg_l}
    phys = outcome(sig_phys)
    atm_iv = sum(l[3] for l in legs if l[2] < 0) / 2.0
    at_iv = outcome(atm_iv)
    return {"credit": credit, "credit_mid": credit_mid, "ev": phys["ev"], "ev_iv": at_iv["ev"], "spreads": spreads,
            "pop": phys["pop"], "avg_win": phys["avg_win"], "avg_loss": phys["avg_loss"]}


def _ic_universe():
    """{ticker: group} for the options screen. 'mme' = the MME names (seed + open/planned trades),
    'etf' / 'stock' = the condor-only additions: IC_UNIVERSE_DEFAULT, or ic_universe.txt in the repo
    root when it exists (one ticker per line, 'ETF' after a ticker for a fund, '#' starts a comment)."""
    import os
    mme = []
    try:
        mme += list(GEX_UNIVERSE.get("seed") or [])
    except Exception:
        pass
    try:
        mme += [str(t.get("ticker")).upper() for t in _load_trades() if t.get("status") in ("open", "plan")]
    except Exception:
        pass
    out = {t: "mme" for t in dict.fromkeys(mme) if t and t not in ("SPY", "QQQ", "IWM")}
    extra = {}
    if os.path.exists("ic_universe.txt"):
        for line in open("ic_universe.txt"):
            line = line.split("#")[0].strip()
            if not line:
                continue
            parts = line.replace(",", " ").split()
            extra[parts[0].upper()] = "etf" if any(x.upper() == "ETF" for x in parts[1:]) else "stock"
    else:
        for g, tks in IC_UNIVERSE_DEFAULT.items():
            for t in tks:
                extra[t] = g
    for t in IC.get("extra", []):
        extra.setdefault(t, "etf")
    for t, g in extra.items():
        out.setdefault(t, g)
    return out


def _ic_strip_vol(rets):
    """Annualised vol of daily log returns with event days removed: a return further than 4 robust sigmas
    (1.4826 x median absolute deviation) from the median is an earnings gap or a one-off shock, not the
    vol the stock delivers day to day. At most two are removed per window."""
    import statistics, math
    r = [x for x in rets if x is not None]
    if len(r) < 10:
        return None
    med = statistics.median(r)
    mad = statistics.median([abs(x - med) for x in r]) * 1.4826 or 1e-9
    out = sorted(r, key=lambda x: -abs(x - med))
    drop = [x for x in out[:2] if abs(x - med) > 4 * mad]
    keep = list(r)
    for x in drop:
        keep.remove(x)
    m = sum(keep) / len(keep)
    return math.sqrt(sum((x - m) ** 2 for x in keep) / (len(keep) - 1)) * math.sqrt(252)


def _ic_chart_read(H, L, C, D=None, k=4, lookback=130):
    """THE CHART READ for directional trades (28 Oct 2026, Gabriel: "from the chart", not a moving average
    or the gamma flip). Price structure on daily bars, in rules a person can check by eye:
      swings      a swing high is a bar whose high is the highest of the k bars either side; a swing low
                  likewise. Only the last `lookback` bars count.
      support     the highest swing low below the last close; resistance the lowest swing high above it.
      bias, first rule that fits:
        breakout    the close is above the highest swing high of the window       -> bullish
        breakdown   the close is below the lowest swing low of the window         -> bearish
        uptrend     the last two swing highs AND the last two swing lows rise, and the close holds
                    above the last swing low                                      -> bullish
        downtrend   both fall, and the close is below the last swing high          -> bearish
        otherwise   range between support and resistance                           -> neutral
    Returns {bias, why, support, resistance, swings_high, swings_low}. Neutral picks the iron condor;
    bullish a bull put spread, bearish a bear call spread — whichever the chart says, on either side."""
    n = len(C)
    if n < 2 * k + 10:
        return {"bias": None, "why": "not enough history"}
    s0 = max(k, n - lookback)
    sh, sl = [], []
    for i in range(s0, n - k):
        if H[i] > max(H[i - k:i]) and H[i] >= max(H[i + 1:i + k + 1]):      # ties go to the first bar
            sh.append((i, H[i]))
        if L[i] < min(L[i - k:i]) and L[i] <= min(L[i + 1:i + k + 1]):
            sl.append((i, L[i]))
    last = C[-1]
    dt = (lambda i: str(D[i])[:10]) if D is not None else (lambda i: i)
    sup = max([v for _, v in sl if v < last], default=None)
    res = min([v for _, v in sh if v > last], default=None)
    out = {"support": round(sup, 2) if sup else None, "resistance": round(res, 2) if res else None,
           "swings_high": [(dt(i), round(v, 2)) for i, v in sh[-6:]], "swings_low": [(dt(i), round(v, 2)) for i, v in sl[-6:]]}
    if sh and last > max(v for _, v in sh):
        return dict(out, bias="bullish", why=f"breakout: closed {last:.2f} above the highest swing high of the window ({max(v for _, v in sh):.2f})")
    if sl and last < min(v for _, v in sl):
        return dict(out, bias="bearish", why=f"breakdown: closed {last:.2f} below the lowest swing low of the window ({min(v for _, v in sl):.2f})")
    if len(sh) >= 2 and len(sl) >= 2:
        hh, hl = sh[-1][1] > sh[-2][1], sl[-1][1] > sl[-2][1]
        lh, ll = sh[-1][1] < sh[-2][1], sl[-1][1] < sl[-2][1]
        if hh and hl and last > sl[-1][1]:
            return dict(out, bias="bullish", why=f"uptrend: higher highs ({sh[-2][1]:.2f} \u2192 {sh[-1][1]:.2f}) and higher lows ({sl[-2][1]:.2f} \u2192 {sl[-1][1]:.2f})")
        if lh and ll and last < sh[-1][1]:
            return dict(out, bias="bearish", why=f"downtrend: lower highs ({sh[-2][1]:.2f} \u2192 {sh[-1][1]:.2f}) and lower lows ({sl[-2][1]:.2f} \u2192 {sl[-1][1]:.2f})")
    rng = f" between {sup:.2f} and {res:.2f}" if sup and res else ""
    return dict(out, bias="neutral", why="range: no clean trend in the swings" + rng)


# ============================================================
# PATTERN READS (31 Oct 2026) — Bulkowski's tested candlestick and chart-pattern statistics, from Gabriel's
# "Bulkowski Pattern Notes" doc (claude.ai artifact Gg1srSuMoxEQz97cqzVmeL, tab "Recap & spotting guide").
# Percentages are Bulkowski's bull-market test results. The rules that matter more than any candle, from the
# same notes: trade with the primary trend, decide only on the breakout (a CLOSE beyond the pattern), and a
# candle's TESTED direction wins over the textbook one. Nothing here trades; it is evidence in the dossier.
# ============================================================
BULKOWSKI = {
    # candles: (tested direction, rate, kind, note)
    "three_line_strike_bear": ("bullish", 0.84, "reversal", "bearish three-line strike: tests say it REVERSES UP 84%; performance rank 1 of 103"),
    "three_white_soldiers":   ("bullish", 0.82, "reversal", "82% reversal, rank 32 — the last close already sits near the pattern edge, so watch for a counter-move"),
    "bearish_engulfing":      ("bearish", 0.79, "reversal", "79% reversal but rank 91: the move is short-lived"),
    "three_black_crows":      ("bearish", 0.78, "reversal", "78% reversal, rank 3"),
    "morning_star":           ("bullish", 0.78, "reversal", "78% reversal, rank 12"),
    "morning_doji_star":      ("bullish", 0.76, "reversal", "76% reversal, rank 25"),
    "three_outside_up":       ("bullish", 0.75, "reversal", "75% reversal, rank 34"),
    "evening_star":           ("bearish", 0.72, "reversal", "72% reversal, rank 4"),
    "evening_doji_star":      ("bearish", 0.71, "reversal", "71% reversal, rank 30"),
    "bullish_belt_hold":      ("bullish", 0.71, "reversal", "71% reversal, rank 62"),
    "three_outside_down":     ("bearish", 0.69, "reversal", "69% reversal, rank 39"),
    "bearish_belt_hold":      ("bearish", 0.68, "reversal", "68% reversal, weak follow-through"),
    "takuri":                 ("bullish", 0.66, "reversal", "66% reversal, rank 47 (a hammer with a lower shadow over 3x the body)"),
    "three_inside_up":        ("bullish", 0.65, "reversal", "65% reversal, rank 20"),
    "rising_window":          ("bullish", 0.75, "continuation", "gap up: continues 75%"),
    "falling_window":         ("bearish", 0.67, "continuation", "gap down: continues 67%, rank 7"),
    "three_line_strike_bull": ("bearish", 0.65, "reversal", "bullish three-line strike: tests say it REVERSES DOWN 65%"),
    "inverted_hammer":        ("bearish", 0.65, "continuation", "textbook bullish, tests: the downtrend CONTINUES 65%"),
    "hanging_man":            ("bullish", 0.59, "continuation", "textbook bearish, tests: the uptrend CONTINUES 59% — not a sell signal"),
    "advance_block":          ("bullish", 0.64, "continuation", "continues up 64% but warns the rise is tiring"),
}
# chart patterns: direction -> (rank, of, fails, avg move, target met) for the breakout direction, and the odds of each breakout
BULK_CHART = {
    "double_bottom":   {"odds_up": None, "up": {"note": "Eve & Eve rank 5/39: fails 12%, avg rise 50%, target met 65%", "target_met": 0.65},
                        "unconfirmed": "48% of unconfirmed twin bottoms keep falling"},
    "double_top":      {"down": {"note": "Adam & Eve rank 10/36: fails 21%, avg decline 16%, target met 54%", "target_met": 0.54},
                        "unconfirmed": "unconfirmed double tops fail 60% of the time"},
    "hs_top":          {"down": {"note": "rank 9/36: fails 19%, avg decline 16%, target met ~51%", "target_met": 0.51}},
    "hs_bottom":       {"up": {"note": "rank 13/39: fails 11%, avg rise 45% (target-met rate not in the notes)", "target_met": None}},
    "ascending_triangle": {"odds_up": 0.63, "down": {"note": "down breakouts fail 38% (rank 30); a busted down breakout is the best trade, avg +36%"},
                           "up": {"note": "up breakouts 63% of the time"}},
    "descending_triangle": {"odds_up": 0.53, "down": {"note": "down breakout rank 15/36: fails 23%, avg decline 15%, target met 50%", "target_met": 0.50},
                            "up": {"note": "up breakouts rank 33 of 39 — poor"}},
    "rectangle_top":   {"odds_up": 0.63, "up": {"note": "up breakout rank 4/39: fails 15%, avg rise 51%, target met 78%", "target_met": 0.78},
                        "down": {"note": "down breakouts rank 32 of 36 — poor"}},
    "rectangle_bottom": {"odds_up": 0.59, "up": {"note": "up breakout rank 8/39: fails 15%, avg rise 48%, target met 79%", "target_met": 0.79},
                         "down": {"note": "down breakout rank 14/36: fails 24%, avg decline 16%, target met 55%", "target_met": 0.55}},
}


def _pat_trend(C, end, n=10, thr=0.02):
    """Trend into a candle (the notes: look at the closes of the preceding one to two weeks)."""
    if end - n < 0:
        return None
    a, b = C[end - n], C[end]
    if b > a * (1 + thr):
        return "up"
    if b < a * (1 - thr):
        return "down"
    return "flat"


def _pat_candles(O, H, L, C, D, look=3):
    """Candlestick patterns completing in the last `look` sessions, named by the notes' rules (bodies unless the
    rule says shadows; "tall" = body at least 1.3x the average body of the prior 15 sessions; trend from the
    10 closes before the pattern). Each gets its TESTED direction and rate, and whether a close has since broken
    the pattern's high or low (the only entry the notes allow)."""
    n = len(C); out = []
    if n < 30:
        return out
    body = [abs(C[i] - O[i]) for i in range(n)]
    white = [C[i] > O[i] for i in range(n)]; black = [C[i] < O[i] for i in range(n)]
    for e in range(n - look, n):                      # e = the pattern's last candle
        avgb = sum(body[e - 17:e - 2]) / 15 or 1e-9
        tall = lambda i: body[i] >= 1.3 * avgb
        small = lambda i: body[i] <= 0.6 * avgb
        doji = lambda i: body[i] <= max(0.1 * (H[i] - L[i]), 0.02 * avgb)
        hits = []
        t1 = _pat_trend(C, e - 1); t2 = _pat_trend(C, e - 2); t3 = _pat_trend(C, e - 3); t4 = _pat_trend(C, e - 4)
        # two-candle
        if t2 == "up" and white[e - 1] and black[e] and O[e] >= C[e - 1] and C[e] <= O[e - 1] and body[e] > body[e - 1]:
            hits.append(("bearish_engulfing", 2))
        if t1 == "up" and L[e] > H[e - 1]:
            hits.append(("rising_window", 1))
        if t1 == "down" and H[e] < L[e - 1]:
            hits.append(("falling_window", 1))
        # one-candle
        lo_sh = min(O[e], C[e]) - L[e]; up_sh = H[e] - max(O[e], C[e]); rng = H[e] - L[e] or 1e-9
        if t1 == "down" and white[e] and abs(O[e] - L[e]) <= 0.02 * rng and tall(e):
            hits.append(("bullish_belt_hold", 1))
        if t1 == "up" and black[e] and abs(H[e] - O[e]) <= 0.02 * rng and tall(e):
            hits.append(("bearish_belt_hold", 1))
        if t1 == "down" and body[e] > 0 and lo_sh >= 3 * body[e] and up_sh <= 0.25 * body[e] + 0.05 * rng:
            hits.append(("takuri", 1))
        elif t1 == "up" and body[e] > 0 and 2 * body[e] <= lo_sh and up_sh <= 0.25 * body[e] + 0.05 * rng:
            hits.append(("hanging_man", 1))
        if t2 == "down" and black[e - 1] and small(e) and up_sh >= 2 * body[e] and lo_sh <= 0.25 * body[e] + 0.05 * rng and max(O[e], C[e]) <= C[e - 1]:
            hits.append(("inverted_hammer", 2))
        # three-candle
        a, b, c = e - 2, e - 1, e
        if t3 == "down" and black[a] and tall(a) and max(O[b], C[b]) < C[a] and (small(b) or doji(b)) and white[c] and C[c] > (O[a] + C[a]) / 2 and min(O[c], C[c]) > max(O[b], C[b]):
            hits.append(("morning_doji_star" if doji(b) else "morning_star", 3))
        if t3 == "up" and white[a] and tall(a) and min(O[b], C[b]) > C[a] and (small(b) or doji(b)) and black[c] and C[c] < (O[a] + C[a]) / 2 and max(O[c], C[c]) < min(O[b], C[b]):
            hits.append(("evening_doji_star" if doji(b) else "evening_star", 3))
        if t3 == "down" and black[a] and white[b] and O[b] <= C[a] and C[b] >= O[a] and body[b] > body[a] and C[c] > C[b]:
            hits.append(("three_outside_up", 3))
        if t3 == "up" and white[a] and black[b] and O[b] >= C[a] and C[b] <= O[a] and body[b] > body[a] and C[c] < C[b]:
            hits.append(("three_outside_down", 3))
        if t3 == "down" and black[a] and tall(a) and white[b] and O[b] >= C[a] and C[b] <= O[a] and C[c] > C[b] and C[c] > O[a]:
            hits.append(("three_inside_up", 3))
        if all(white[i] for i in (a, b, c)) and O[b] > O[a] and O[b] < C[a] and O[c] > O[b] and O[c] < C[b] and C[c] > C[b] > C[a]:
            ups = [H[i] - C[i] for i in (a, b, c)]
            if ups[2] > ups[1] > ups[0] and body[c] < body[b]:
                hits.append(("advance_block", 3))
            elif all(H[i] - C[i] <= 0.25 * (H[i] - L[i] or 1e-9) for i in (a, b, c)):
                hits.append(("three_white_soldiers", 3))
        if all(black[i] for i in (a, b, c)) and O[b] < O[a] and O[b] > C[a] and O[c] < O[b] and O[c] > C[b] and C[c] < C[b] < C[a] \
                and all(C[i] - L[i] <= 0.25 * (H[i] - L[i] or 1e-9) for i in (a, b, c)):
            hits.append(("three_black_crows", 3))
        # four-candle
        f = e - 3
        if f >= 0 and t4 == "down" and all(black[i] for i in (f, a, b)) and C[a] < C[f] and C[b] < C[a] and white[c] and O[c] <= C[b] and C[c] >= O[f]:
            hits.append(("three_line_strike_bear", 4))
        if f >= 0 and t4 == "up" and all(white[i] for i in (f, a, b)) and C[a] > C[f] and C[b] > C[a] and black[c] and O[c] >= C[b] and C[c] <= O[f]:
            hits.append(("three_line_strike_bull", 4))
        for name, k in hits:
            d_, rate, kind, note = BULKOWSKI[name]
            s0 = e - k + 1
            hi, lo = max(H[s0:e + 1]), min(L[s0:e + 1])
            after = C[e + 1:]
            brk = "up" if any(x > hi for x in after) else ("down" if any(x < lo for x in after) else None)
            out.append({"kind": "candle", "name": name, "label": name.replace("_", " "), "date": D[e], "bars": k,
                        "tested_direction": d_, "rate": rate, "type": kind, "note": note, "trend_in": _pat_trend(C, s0 - 1),
                        "pattern_high": round(hi, 2), "pattern_low": round(lo, 2), "breakout": brk,
                        "confirmed": brk == d_, "rule": f"enter only on a close {'above' if d_ == 'bullish' else 'below'} {hi if d_ == 'bullish' else lo:.2f}"})
    return out


def _pat_swings(H, L, k=4, start=0):
    sh, sl = [], []
    for i in range(max(k, start), len(H) - k):
        if H[i] > max(H[i - k:i]) and H[i] >= max(H[i + 1:i + k + 1]):
            sh.append(i)
        if L[i] < min(L[i - k:i]) and L[i] <= min(L[i + 1:i + k + 1]):
            sl.append(i)
    return sh, sl


def _pat_charts(H, L, C, D, look=120):
    """Chart patterns in the last `look` sessions, from swing highs and lows (4 bars either side), by the notes'
    spotting rules (a pattern whose last swing is more than 40 sessions old is history, not a setup): doubles within 5% and 10-35 sessions apart with a 10% move between; head-and-shoulders with
    the head 3% beyond both shoulders and the shoulders within 6% of each other; triangles and rectangles need
    at least five touches with flat lines within 1.5%. Each reports the confirmation line, whether a close has
    crossed it, the measure-rule target, the stop, and where price sits in its yearly range."""
    n = len(C); out = []
    if n < 80:
        return out
    s0 = max(0, n - look)
    sh, sl = _pat_swings(H, L, 4, s0)
    last = C[-1]
    y_lo, y_hi = min(L[-252:]), max(H[-252:])
    yr_pos = (last - y_lo) / (y_hi - y_lo) if y_hi > y_lo else None
    def ctx(direction):
        notes = []
        if yr_pos is not None:
            if direction == "up" and yr_pos <= 1 / 3:
                notes.append("in the lowest third of its yearly range \u2014 where breakouts do best")
            if direction == "up" and yr_pos >= 0.9:
                notes.append("near its yearly high \u2014 breakouts there usually do not outperform")
        return notes
    def add(name, direction_bias, line, confirmed, height, start_i, end_i, extra):
        st = BULK_CHART.get(name, {}); dd = st.get("up" if direction_bias == "up" else "down") or {}
        tm = dd.get("target_met")
        target = (line + height * (tm if tm else 1.0)) if direction_bias == "up" else (line - height * (tm if tm else 1.0))
        out.append(dict({"kind": "chart", "name": name, "label": name.replace("_", " "), "start": D[start_i], "end": D[end_i],
                         "direction": direction_bias, "confirm_line": round(line, 2), "confirmed": confirmed,
                         "height": round(height, 2), "target": round(target, 2), "target_rule": f"height x {int(tm*100)}% (target-met rate)" if tm else "full height (no target-met rate in the notes)",
                         "note": dd.get("note"), "unconfirmed_note": st.get("unconfirmed"), "odds_up": st.get("odds_up"),
                         "yearly_position": round(yr_pos, 2) if yr_pos is not None else None, "context": ctx(direction_bias)}, **extra))
    # doubles: the last two swing lows / highs
    if len(sl) >= 2:
        i, j = sl[-2], sl[-1]
        a, b = L[i], L[j]
        mid = max(H[i:j + 1]) if j > i else None
        if mid and j >= n - 40 and 10 <= j - i <= 35 and abs(a - b) / min(a, b) <= 0.05 and (mid - min(a, b)) / min(a, b) >= 0.10 \
                and i >= 20 and C[i - 20] > a * 1.08:
            conf = any(x > mid for x in C[j:])
            stop = min(a, b) * 0.995
            add("double_bottom", "up", mid, conf, mid - min(a, b), i, j,
                {"stop": round(stop, 2), "stop_pct": round((mid - stop) / mid * 100, 1),
                 "stop_rule": "pass if the stop is more than ~10% below the entry" if (mid - stop) / mid > 0.10 else "stop a few cents under the lower bottom"})
    if len(sh) >= 2:
        i, j = sh[-2], sh[-1]
        a, b = H[i], H[j]
        mid = min(L[i:j + 1]) if j > i else None
        if mid and j >= n - 40 and 10 <= j - i <= 35 and abs(a - b) / max(a, b) <= 0.05 and (max(a, b) - mid) / max(a, b) >= 0.10 \
                and i >= 20 and C[i - 20] < a * 0.92:
            conf = any(x < mid for x in C[j:])
            add("double_top", "down", mid, conf, max(a, b) - mid, i, j, {"stop": round(max(a, b) * 1.005, 2)})
    # head and shoulders: the last three swing highs (top) / lows (bottom)
    if len(sh) >= 3:
        l_, h_, r_ = sh[-3], sh[-2], sh[-1]
        if r_ >= n - 40 and H[h_] >= 1.03 * max(H[l_], H[r_]) and abs(H[l_] - H[r_]) / max(H[l_], H[r_]) <= 0.06:
            v1, v2 = min(L[l_:h_ + 1]), min(L[h_:r_ + 1])
            neck = min(v1, v2)                       # the lower valley: a close below it confirms
            conf = any(x < neck for x in C[r_:])
            add("hs_top", "down", neck, conf, H[h_] - neck, l_, r_, {"stop": round(H[r_] * 1.005, 2)})
    if len(sl) >= 3:
        l_, h_, r_ = sl[-3], sl[-2], sl[-1]
        if r_ >= n - 40 and L[h_] <= 0.97 * min(L[l_], L[r_]) and abs(L[l_] - L[r_]) / min(L[l_], L[r_]) <= 0.06:
            p1, p2 = max(H[l_:h_ + 1]), max(H[h_:r_ + 1])
            neck = max(p1, p2)
            conf = any(x > neck for x in C[r_:])
            add("hs_bottom", "up", neck, conf, neck - L[h_], l_, r_, {"stop": round(L[r_] * 0.995, 2)})
    # triangles and rectangles from the last ~60 sessions of swings
    rh = [i for i in sh if i >= n - 60]; rl = [i for i in sl if i >= n - 60]
    if len(rh) >= 2 and len(rl) >= 2 and len(rh) + len(rl) >= 5:
        hs = [H[i] for i in rh]; ls = [L[i] for i in rl]
        flat_top = (max(hs) - min(hs)) / max(hs) <= 0.015
        flat_bot = (max(ls) - min(ls)) / max(ls) <= 0.015
        rising_lows = all(ls[x + 1] > ls[x] for x in range(len(ls) - 1))
        falling_highs = all(hs[x + 1] < hs[x] for x in range(len(hs) - 1))
        top, bot = max(hs), min(ls); st_i = min(rh[0], rl[0]); en_i = max(rh[-1], rl[-1])
        after = C[en_i:]
        up_b = any(x > top for x in after); dn_b = any(x < bot for x in after) if not rising_lows else any(x < ls[-1] for x in after)
        if flat_top and rising_lows:
            d_ = "up" if up_b else ("down" if dn_b else None)
            add("ascending_triangle", d_ or "up", top if d_ != "down" else ls[-1], bool(d_), top - ls[0], st_i, en_i,
                {"breakout": d_, "touches": len(rh) + len(rl), "busted_watch": "if it breaks down then closes back above %.2f, the busted breakout is the best trade in the pattern" % top})
        elif flat_bot and falling_highs:
            d_ = "down" if any(x < bot for x in after) else ("up" if any(x > hs[-1] for x in after) else None)
            add("descending_triangle", d_ or "down", bot if d_ != "up" else hs[-1], bool(d_), hs[0] - bot, st_i, en_i,
                {"breakout": d_, "touches": len(rh) + len(rl)})
        elif flat_top and flat_bot and (top - bot) / bot >= 0.03:
            entered_from_below = C[max(0, st_i - 15)] < bot
            nm = "rectangle_top" if entered_from_below else "rectangle_bottom"
            d_ = "up" if up_b else ("down" if any(x < bot for x in after) else None)
            add(nm, d_ or "up", top if d_ != "down" else bot, bool(d_), top - bot, st_i, en_i,
                {"breakout": d_, "touches": len(rh) + len(rl)})
    return out


def _pat_summary(chart, pats):
    """One line: do the patterns agree with the chart read?"""
    bias = (chart or {}).get("bias")
    agree, conflict = [], []
    for p in pats:
        d_ = p.get("tested_direction") or ({"up": "bullish", "down": "bearish"}.get(p.get("direction")))
        if not d_ or bias not in ("bullish", "bearish"):
            continue
        (agree if d_ == bias else conflict).append(p["label"] + (" (confirmed)" if p.get("confirmed") else ""))
    return {"agree": agree, "conflict": conflict}



def _ic_hist(tickers, today):
    """{ticker: {hv30s, hv60s, hv_cons, hv30, close, chart, patterns, bars}} from Yahoo daily OHLC bars, one batch request.
      hv30s    30-day realised vol with event days stripped: what the screen compares implied vol against
      hv_cons  the conservative figure, the higher of the 30- and 60-day stripped vols (a calm month can flatter a stock)
      chart    the price-structure read that picks the direction (_ic_chart_read)
      patterns Bulkowski candle and chart patterns (_pat_candles, _pat_charts) with their tested odds
      bars     130 sessions of high/low/close for the app's price chart
    Cached for the day: the summary in outputs/ic_hist.json (committed, no bars), the full bars in _work/ (this run only).
    A cache without bars is refetched, so the app's chart never goes missing on a re-run."""
    import os, json, math
    fp = os.path.join(OUTPUTS_DIR, "ic_hist.json"); wp = os.path.join("_work", "ic_bars.json")
    try:
        cache = json.load(open(fp)); bars = json.load(open(wp))
        if cache.get("date") == str(today) and set(tickers) <= set(cache.get("names") or {}) and bars.get("date") == str(today):
            out = cache["names"]
            for t, v in out.items():
                v["bars"] = (bars.get("names") or {}).get(t)
            return out
    except Exception:
        pass
    out, full = {}, {}
    try:
        import yfinance as yf
        df = yf.download(list(tickers), period="1y", interval="1d", auto_adjust=True, progress=False, group_by="column", threads=True)
        for tk in tickers:
            try:
                col = lambda f: (df[f][tk] if hasattr(df[f], "columns") else df[f])
                frame = col("Close").to_frame("C").join(col("High").rename("H")).join(col("Low").rename("L")).join(col("Open").rename("O"))
                try:
                    frame = frame.join(col("Volume").rename("V"))
                except Exception:
                    frame["V"] = 0
                frame = frame.dropna(subset=["C", "H", "L", "O"])
                _cut = _closed_cutoff()
                frame = frame[[str(x)[:10] <= _cut for x in frame.index]]
                C = [float(v) for v in frame["C"].values]; H = [float(v) for v in frame["H"].values]
                L = [float(v) for v in frame["L"].values]; O = [float(v) for v in frame["O"].values]
                V = [float(v or 0) for v in frame["V"].fillna(0).values]; D = [str(x)[:10] for x in frame.index]
            except Exception:
                continue
            if len(C) < 60:
                continue
            rets = [math.log(C[i] / C[i - 1]) for i in range(1, len(C)) if C[i - 1] > 0]
            raw30 = _realised_vol(C, 30)
            h30, h60 = _ic_strip_vol(rets[-30:]), _ic_strip_vol(rets[-60:])
            chart = _ic_chart_read(H, L, C, D)
            try:
                pats = _pat_candles(O, H, L, C, D) + _pat_charts(H, L, C, D)
            except Exception as e:
                pats = []; print(f"[ic] {tk}: pattern scan failed ({e})")
            out[tk] = {"hv30s": round(h30, 4) if h30 else None, "hv60s": round(h60, 4) if h60 else None,
                       "hv_cons": round(max(x for x in (h30, h60) if x), 4) if (h30 or h60) else None,
                       "hv30": round(raw30 / 100, 4) if raw30 else None, "close": round(C[-1], 2), "last_bar": D[-1],
                       "chart": chart, "patterns": pats, "pattern_view": _pat_summary(chart, pats)}
            full[tk] = {"t": D[-130:], "o": [round(x, 2) for x in O[-130:]], "h": [round(x, 2) for x in H[-130:]],
                        "l": [round(x, 2) for x in L[-130:]], "c": [round(x, 2) for x in C[-130:]]}
    except Exception as e:
        print(f"[ic] Yahoo bars unavailable ({e}) \u2014 no chart read, so no directional trades today")
    write_json("ic_hist", {"asof": _now(), "date": str(today), "names": out})
    try:
        os.makedirs("_work", exist_ok=True)
        json.dump({"date": str(today), "names": full}, open(wp, "w"), separators=(",", ":"))
    except Exception as e:
        print(f"[ic] bar cache not written: {e}")
    for t, v in out.items():
        v["bars"] = full.get(t)
    return out


def _ic_earnings(stocks, today, ivem):
    """{ticker: {"date": YYYY-MM-DD, "src": ...}} for single stocks. Known dates from the earnings state and
    iv_em first; any stock still without a future date is asked of Yahoo (capped, cached a week). A date
    in the past means the next one is unknown: it is estimated a quarter (91 days) later and marked so."""
    import os, json
    from datetime import datetime, timedelta
    known = dict((_load_earnings_state() or {}).get("next_dates") or {})
    fp = os.path.join(OUTPUTS_DIR, "ic_earnings.json")
    try:
        cache = json.load(open(fp)).get("names") or {}
    except Exception:
        cache = {}
    out = {}
    def fut(ds):
        return ds and str(ds)[:10] >= str(today)
    ask = []
    for tk in stocks:
        cands = [(known.get(tk), "earnings state"), ((ivem.get(tk) or {}).get("next_earnings"), "iv_em"), ((cache.get(tk) or {}).get("date"), "yahoo")]
        best = next(((d, s) for d, s in cands if fut(d)), None)
        if best:
            out[tk] = {"date": str(best[0])[:10], "src": best[1]}; continue
        chk = (cache.get(tk) or {}).get("checked")
        if not chk or (today - datetime.strptime(chk, "%Y-%m-%d").date()).days >= 7:
            ask.append(tk)
        past = next((d for d, s in cands if d), None)
        if past:
            est = datetime.strptime(str(past)[:10], "%Y-%m-%d").date()
            while est < today:
                est += timedelta(days=91)
            out[tk] = {"date": str(est), "src": "estimated (last + 91d)"}
    if ask:
        try:
            import yfinance as yf
            for tk in ask[:60]:
                ed = None
                try:
                    cal = yf.Ticker(tk).calendar
                    if isinstance(cal, dict):
                        ed = cal.get("Earnings Date")
                        if isinstance(ed, list) and ed:
                            ed = ed[0]
                except Exception:
                    pass
                ds = (ed.strftime("%Y-%m-%d") if hasattr(ed, "strftime") else str(ed)[:10]) if ed is not None else None
                cache[tk] = {"date": ds, "checked": str(today)}
                if fut(ds):
                    out[tk] = {"date": ds, "src": "yahoo"}
        except Exception as e:
            print(f"[ic] Yahoo earnings lookup failed: {e}")
    write_json("ic_earnings", {"asof": _now(), "names": cache})
    return out


def _ic_load_chains():
    """The full chain set for the options screen: _work/ic_chains_full.json (every name the screen
    covers, written by run_mme_chains this run, not committed), else mme_chains.json."""
    import os, json
    for fp in (os.path.join("_work", "ic_chains_full.json"), os.path.join(OUTPUTS_DIR, "mme_chains.json")):
        try:
            return json.load(open(fp))
        except Exception:
            continue
    return None


def _ic_iv30(rows, S, today):
    """30-day at-the-money implied vol: the ATM IV of the expiries either side of 30 days, interpolated
    in total variance. One expiry only -> its ATM IV."""
    from datetime import datetime
    import math
    atm = {}
    for r in rows or []:
        if not r[4]:
            continue
        if r[0] not in atm or abs(float(r[2]) - S) < abs(atm[r[0]][0] - S):
            atm[r[0]] = (float(r[2]), float(r[4]))
    pts = []
    for e, (_, v) in atm.items():
        try:
            d = (datetime.strptime(e, "%Y-%m-%d").date() - today).days
        except Exception:
            continue
        if d >= 5:
            pts.append((d, v))
    if not pts:
        return None
    pts.sort()
    lo = [p for p in pts if p[0] <= 30]; hi = [p for p in pts if p[0] >= 30]
    if lo and hi:
        (d1, v1), (d2, v2) = lo[-1], hi[0]
        if d1 == d2:
            return round(v1, 4)
        w = (30 - d1) / (d2 - d1)
        var = v1 * v1 * d1 + w * (v2 * v2 * d2 - v1 * v1 * d1)
        return round(math.sqrt(max(var, 0) / 30), 4)
    return round((lo[-1] if lo else hi[0])[1], 4)


def _ic_label(row):
    """The trade in one line, the way it is read off the screen.
    IC Dec18 90/93 ±2 · 32%   (shorts, wing width, credit as a share of the width)
    Dec18 −340P +280P · 9.65   (sell the 340 put, buy the 280, for 9.65 a share)"""
    from datetime import datetime
    e = datetime.strptime(row["expiry"], "%Y-%m-%d").strftime("%b%d").replace(" ", "")
    L = row["legs"]
    f = lambda v: ("%g" % float(v))
    if row["structure"] == "IC":
        return f"IC {e} {f(L['short_put'])}/{f(L['short_call'])} \u00b1{f(row['width'])} \u00b7 {round(row['credit_to_width'] * 100)}%"
    if row["structure"] == "PCS":
        return f"{e} \u2212{f(L['short_put'])}P +{f(L['long_put'])}P \u00b7 {row['credit']:.2f}"
    return f"{e} \u2212{f(L['short_call'])}C +{f(L['long_call'])}C \u00b7 {row['credit']:.2f}"


def _ic_size_caps():
    """Max loss per trade in USD for each account size (5% of €5k / €10k / €15k at the static EURUSD)."""
    fx = (FX_STATIC_FALLBACK.get("EUR") if "FX_STATIC_FALLBACK" in globals() else None) or 1.10
    return [a * ALLOC["options"]["per_trade_max_loss"] * fx for a in ALLOC["accounts_eur"]]


# RULE SET B (3 Nov 2026), run SIDE BY SIDE with the live rules (A) through November, so the forward test can say
# which is better on the same days. Only these keys differ; everything else is the IC block.
#   leaning condors   the two shorts chosen independently (8-45 delta each), no balance rule: a condor can lean
#                     (the coach's DIA trade: short put ~10 delta, short call ~34)
#   softer flip gate  a condor is blocked only when price is more than half an expected move below its gamma
#                     flip, not any amount below it (DIA was 0.5% under its flip on 1 Nov)
IC_RULESETS = {
    "B": {"short_delta_ic": (0.08, 0.45), "ic_max_delta_gap": 1.0, "flip_gate_em": 0.5,
          "label": "Rules B: leaning condors + softer flip gate"},
}


def run_ic_screen(variant=None):
    """
    OPTIONS TOURNAMENT (coach call 26 Oct 2026; structures and universe 28 Oct 2026).

    Universe: the MME names plus liquid ETFs and US stocks (_ic_universe). Chains: CBOE delayed quotes,
    fetched by run_mme_chains this run — bid, ask, open interest and implied vol per contract.

    The chart picks the structure (_ic_chart_read, price structure on daily bars):
      range    -> IC   iron condor with EQUAL wings, both shorts at similar deltas (and spot above its flip)
      bullish  -> PCS  bull put spread (sell a put, buy a lower one)
      bearish  -> CCS  bear call spread (sell a call, buy a higher one)
    Strikes by delta (Black-Scholes, each contract's own IV), the coach's starting guidelines: shorts
    25-45 delta, longs 5-20 delta beyond their short. Every short x wing width inside those bands competes.

    EV per structure at three exits (25, 18, 10 days to expiry): the stock at the exit date is drawn from a
    lognormal, the position is revalued there with each leg's own IV (sticky strike), and
    EV = P(win) x average win - P(loss) x average loss, after slippage (a quarter of each leg's spread, in
    and out) and fees ($0.65 per contract per leg, in and out). Two measures:
      market      the at-the-money IV of that expiry — what the options themselves imply
      historical  the stock's own 30-day realised vol with event days stripped — what it actually delivers
    A seller's edge is implied above delivered, so the ranking uses the historical measure (EV as a share of
    max loss); the market figure sits beside it as the cost of the trade at a fair price.

    The proposed list: each name's winner where implied vol is above the stripped realised vol, EV is
    positive, and no earnings date falls before the exit. Single stocks with no known earnings date are
    left out rather than assumed safe.
    """
    import os, json, math
    import numpy as np
    from datetime import datetime, timedelta
    # the rules in force: the live IC block, or the live block with a test rule set's differences on top
    IC = dict(globals()["IC"], **(IC_RULESETS.get(variant) or {}))
    out_name = "ic_screen" + ("_" + variant.lower() if variant else "")
    ch = _ic_load_chains()
    if not ch:
        print("[ic] no chain file — skipped"); return None
    try:
        mm = json.load(open(os.path.join(OUTPUTS_DIR, "mme_map.json")))
        mmrows = {r["ticker"]: r for g in (mm.get("groups") or {}).values() for r in g}
        mmrows.update(mm.get("etf_rows") or {})
    except Exception:
        mmrows = {}
    try:
        ivem = json.load(open(os.path.join(OUTPUTS_DIR, "iv_em.json"))).get("tickers") or {}
    except Exception:
        ivem = {}
    try:
        cal = json.load(open(os.path.join(OUTPUTS_DIR, "calendar.json"))).get("events") or []
    except Exception:
        cal = []
    today = datetime.strptime(str(ch.get("close_of") or ch.get("date"))[:10], "%Y-%m-%d").date()
    names = ch.get("names") or {}
    groups = dict(ch.get("groups") or {})
    uni = _ic_universe()
    for t in names:
        groups.setdefault(t, uni.get(t, "mme"))
    hist = _ic_hist(sorted(names), today)
    earn_all = _ic_earnings([t for t in names if groups.get(t) != "etf"], today, ivem)
    # implied-vol history: a week ago, and the 1-year rank once enough of it has been recorded
    ivh = {}
    try:
        for r in _sb_get("ic_vol_history", {"select": "d,ticker,iv30", "iv30": "not.is.null",
                                            "d": f"gte.{today - timedelta(days=370)}"}, limit=60000) or []:
            ivh.setdefault(r["ticker"], []).append((str(r["d"])[:10], float(r["iv30"])))
    except Exception as e:
        print(f"[ic] vol history unavailable: {e}")
    # price nodes every 0.025 sigma: at 0.1 the win odds moved in 4-point steps and many names showed the same 70.9%
    Z = np.arange(-240, 241) / 40.0
    W = np.exp(-Z * Z / 2); W = W / W.sum()
    from math import erf, sqrt, log
    def ncdf(x): return 0.5 * (1 + erf(x / sqrt(2)))
    def delta(S, K, T, iv, cp):
        if T <= 0 or iv <= 0: return 0.0
        d1 = (log(S / K) + 0.5 * iv * iv * T) / (iv * sqrt(T))
        return ncdf(d1) if cp == "C" else ncdf(d1) - 1
    def bs_vec(Sv, K, T, iv, cp):                       # vectorised Black-Scholes over price nodes
        if T <= 0 or iv <= 0:
            return np.maximum(Sv - K, 0) if cp == "C" else np.maximum(K - Sv, 0)
        st = iv * math.sqrt(T)
        d1 = (np.log(Sv / K) + 0.5 * st * st) / st; d2 = d1 - st
        def ndtr(x):                                  # normal CDF, Abramowitz-Stegun 7.1.26 (the app uses the same)
            z = np.abs(x) / math.sqrt(2); t = 1 / (1 + 0.3275911 * z)
            y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * np.exp(-z * z)
            return 0.5 * (1 + np.where(x >= 0, y, -y))
        return Sv * ndtr(d1) - K * ndtr(d2) if cp == "C" else K * ndtr(-d2) - Sv * ndtr(-d1)
    def thin(xs, n):
        """at most n items, spread evenly through the list"""
        xs = list(xs)
        if len(xs) <= n:
            return xs
        return [xs[round(i * (len(xs) - 1) / (n - 1))] for i in range(n)]
    fee_v = 4 * IC["commission_leg"]                       # per contract: two legs in, two out
    slip = IC["slip"]
    picks, skipped, vol = [], {}, {}
    n_struct = {"IC": 0, "PCS": 0, "CCS": 0}
    for tk, c in names.items():
        S = c.get("spot")
        if not S:
            continue
        grp = groups.get(tk, "mme")
        mr = mmrows.get(tk) or {}
        h = hist.get(tk) or {}
        iv_row = ivem.get(tk) or {}
        hv = h.get("hv30s") or ((iv_row.get("rv30_pct") or 0) / 100.0) or None
        hv_cons = h.get("hv_cons") or hv                    # the higher of the 30- and 60-day stripped vols, shown beside, not ranked on
        chart = h.get("chart") or {}
        bias = chart.get("bias")
        iv30 = _ic_iv30(c.get("rows"), S, today)
        hx = sorted(ivh.get(tk) or [])
        wk = [v for d_, v in hx if d_ <= str(today - timedelta(days=7))]
        iv30_wk = wk[-1] if wk else None
        allv = [v for _, v in hx] + ([iv30] if iv30 else [])
        ivr = ivr_wk = None
        if len(allv) >= 60 and max(allv) > min(allv):        # a rank needs a range: three months of recorded history first
            lo_, hi_ = min(allv), max(allv)
            ivr = round((iv30 - lo_) / (hi_ - lo_) * 100) if iv30 else None
            ivr_wk = round((iv30_wk - lo_) / (hi_ - lo_) * 100) if iv30_wk else None
        e_info = earn_all.get(tk) if grp != "etf" else None
        earn = (e_info or {}).get("date")
        vol[tk] = {"group": grp, "spot": S, "iv30": iv30, "iv30_wk": iv30_wk, "ivr": ivr, "ivr_wk": ivr_wk, "ivr_days": len(allv),
                   "hv30s": hv, "hv60s": h.get("hv60s"), "hv_cons": hv_cons, "hv30": h.get("hv30"), "bias": bias, "chart_why": chart.get("why"),
                   "patterns": [{k: p_.get(k) for k in ("kind", "name", "label", "date", "end", "tested_direction", "direction", "rate", "confirmed", "confirm_line", "target", "note")}
                                for p_ in (h.get("patterns") or [])][:6],
                   "pattern_view": h.get("pattern_view"),
                   "support": chart.get("support"), "resistance": chart.get("resistance"),
                   "regime": mr.get("regime"), "flip": mr.get("flip"), "earnings": earn, "earnings_src": (e_info or {}).get("src")}
        if IC.get("flip_gate_em"):
            # softer gate: blocked only beyond flip_gate_em expected moves below the flip
            red = bool(mr) and (mr.get("dist_flip_em") is not None and mr["dist_flip_em"] < -IC["flip_gate_em"])
        else:
            red = bool(mr) and (mr.get("regime") == "red" or (mr.get("dist_flip_em") or 0) < 0)
        # the chart picks the structure: a range -> iron condor, a bullish chart -> bull put spread, a bearish
        # one -> bear call spread. The gamma flip gates only the condor (it needs a tape dealers pin).
        want = {"neutral": "IC", "bullish": "PCS", "bearish": "CCS"}.get(bias)
        allowed = {want} & set(IC["structures"]) if want else set()
        if "IC" in allowed and red:
            allowed = set()
        if not allowed:
            skipped[tk] = ("below its flip (negative gamma) with a range-bound chart" if (red and bias == "neutral")
                           else "no chart read (price history unavailable)"); continue
        if grp != "etf" and not earn:
            skipped[tk] = "earnings date unknown"; continue
        by = {}
        for r in c.get("rows") or []:
            try:
                e = datetime.strptime(r[0], "%Y-%m-%d").date()
            except Exception:
                continue
            dte = (e - today).days
            if not (IC["tiers"][0][0] <= dte <= IC["tiers"][-1][1]):
                continue
            if dte > IC["tiers"][0][1] and not _ic_monthly(e):
                continue
            if dte <= IC["tiers"][0][1] and e.weekday() != 4:
                continue
            K, iv, bid, ask, oi = float(r[2]), float(r[4] or 0), float(r[6] or 0), float(r[7] or 0), r[3]
            if iv <= 0 or ask <= 0 or bid < 0:
                continue
            if (ask - bid) > IC["max_leg_spread"] * max((ask + bid) / 2, 0.01):
                continue
            by.setdefault(e, {}).setdefault(r[1], {})[K] = (iv, bid, ask, oi)
        board, why = [], {"no_quotes": 0, "earnings": 0, "thin": 0, "spread": 0, "budget": 0}
        for e, sides in sorted(by.items()):
            dte = (e - today).days
            tier = next((lab for lo, hi, lab in IC["tiers"] if lo <= dte <= hi), None)
            P, Cc = sides.get("P") or {}, sides.get("C") or {}
            exits = _ic_valid_exits(dte)
            if not tier or not exits:
                why["no_quotes"] += 1; continue
            if earn and str(today) <= str(earn) <= str(e - timedelta(days=min(exits))):
                why["earnings"] += 1; continue
            T = dte / 365.0
            mid = lambda q: (q[1] + q[2]) / 2
            spr = lambda q: q[2] - q[1]
            allq = list(P.items()) + list(Cc.items())
            if not allq:
                why["no_quotes"] += 1; continue
            atm = min(allq, key=lambda kv: abs(kv[0] - S))[1][0]
            dP = {K: delta(S, K, T, v[0], "P") for K, v in P.items()}
            dC = {K: delta(S, K, T, v[0], "C") for K, v in Cc.items()}
            ld_lo, ld_hi = IC["long_delta_any"]
            def side_pairs(Q, D, cp, band):
                lo, hi = band
                if cp == "P":
                    shorts = sorted([K for K in Q if K < S and lo <= -D[K] <= hi and Q[K][1] >= IC["min_short_bid"]], key=lambda K: -D[K])
                    longs = [K for K in Q if K < S and ld_lo <= -D[K] <= ld_hi]
                    pairs = [(sp, lp) for sp in shorts for lp in longs if lp < sp]
                    width = lambda pr: round(pr[0] - pr[1], 4)
                else:
                    shorts = sorted([K for K in Q if K > S and lo <= D[K] <= hi and Q[K][1] >= IC["min_short_bid"]], key=lambda K: D[K])
                    longs = [K for K in Q if K > S and ld_lo <= D[K] <= ld_hi]
                    pairs = [(sc, lc) for sc in shorts for lc in longs if lc > sc]
                    width = lambda pr: round(pr[1] - pr[0], 4)
                keep_s = set(thin(shorts, IC["max_leg_cands"]))
                return [pr for pr in pairs if pr[0] in keep_s], width
            cands = []                                         # (structure, put pair or None, call pair or None)
            if "IC" in allowed:
                pp, wP = side_pairs(P, dP, "P", IC["short_delta_ic"]); cc, wC = side_pairs(Cc, dC, "C", IC["short_delta_ic"])
                common = sorted(set(map(wP, pp)) & set(map(wC, cc)))
                common = thin(common, IC["max_widths"])
                for w in common:
                    for a in [x for x in pp if wP(x) == w]:
                        for b in [x for x in cc if wC(x) == w]:
                            # a condor is the neutral trade: its two shorts at similar deltas. A lean is a spread's job.
                            if abs(-dP[a[0]] - dC[b[0]]) <= IC["ic_max_delta_gap"]:
                                cands.append(("IC", a, b))
            if "PCS" in allowed:
                pp, wP = side_pairs(P, dP, "P", IC["short_delta_vert"])
                ws = set(thin(sorted(set(map(wP, pp))), IC["max_widths"]))
                cands += [("PCS", a, None) for a in pp if wP(a) in ws]
            if "CCS" in allowed:
                cc, wC = side_pairs(Cc, dC, "C", IC["short_delta_vert"])
                ws = set(thin(sorted(set(map(wC, cc))), IC["max_widths"]))
                cands += [("CCS", None, b) for b in cc if wC(b) in ws]
            if not cands:
                why["no_quotes"] += 1; continue
            n = len(cands)
            cm = np.zeros(n); sp_ = np.zeros(n); wd = np.zeros(n); nl = np.zeros(n)
            for i, (stc, a, b) in enumerate(cands):
                if a:
                    cm[i] += mid(P[a[0]]) - mid(P[a[1]]); sp_[i] += spr(P[a[0]]) + spr(P[a[1]]); wd[i] = max(wd[i], a[0] - a[1]); nl[i] += 2
                if b:
                    cm[i] += mid(Cc[b[0]]) - mid(Cc[b[1]]); sp_[i] += spr(Cc[b[0]]) + spr(Cc[b[1]]); wd[i] = max(wd[i], b[1] - b[0]); nl[i] += 2
            fee = nl * 2 * IC["commission_leg"]
            credit = cm - slip * sp_
            max_loss = (wd - credit) * 100 + fee
            min_cw = np.array([IC["min_credit_width"] if c_[0] == "IC" else IC["min_credit_width_vertical"] for c_ in cands])
            ok_thin = credit >= min_cw * wd
            ok_spread = sp_ <= IC["max_spread_of_credit"] * np.maximum(cm, 0.01)
            ok_budget = max_loss <= IC["risk_per_trade"]
            ok = (credit > 0) & ok_thin & ok_spread & ok_budget
            why["thin"] += int((~ok_thin).sum()); why["spread"] += int((~ok_spread).sum()); why["budget"] += int((~ok_budget).sum())
            if not ok.any():
                continue
            idx = np.where(ok)[0]
            cands = [cands[i] for i in idx]; credit, cm, sp_, wd, fee, max_loss = credit[idx], cm[idx], sp_[idx], wd[idx], fee[idx], max_loss[idx]
            upP = sorted({a for _, a, _ in cands if a}); upC = sorted({b for _, _, b in cands if b})
            pos_p = {a: i + 1 for i, a in enumerate(upP)}; pos_c = {b: i + 1 for i, b in enumerate(upC)}
            ip = np.array([pos_p.get(a, 0) if a else 0 for _, a, _ in cands]); icx = np.array([pos_c.get(b, 0) if b else 0 for _, _, b in cands])
            res = {}
            for meas, sig in (("market", atm), ("historical", hv), ("conservative", hv_cons)):
                if not sig:
                    continue
                for x in exits:
                    hh = (dte - x) / 365.0; Tl = x / 365.0
                    Sv = S * np.exp(-0.5 * sig * sig * hh + sig * math.sqrt(hh) * Z)
                    val = {}
                    def v(cp, K):
                        if (cp, K) not in val:
                            val[(cp, K)] = bs_vec(Sv, K, Tl, (P if cp == "P" else Cc)[K][0], cp)
                        return val[(cp, K)]
                    # each vertical is valued once; a condor is its put spread plus its call spread (row 0 = none)
                    vp = np.vstack([np.zeros(len(Z))] + [v("P", a[0]) - v("P", a[1]) for a in upP])
                    vc = np.vstack([np.zeros(len(Z))] + [v("C", b[0]) - v("C", b[1]) for b in upC])
                    buy = vp[ip] + vc[icx]
                    pnl = (credit[:, None] - buy - slip * sp_[:, None]) * 100 - fee[:, None]
                    win = pnl > 0
                    pw = (win * W).sum(-1); pl = 1 - pw
                    aw = np.where(pw > 0, (np.where(win, pnl, 0) * W).sum(-1) / np.maximum(pw, 1e-12), 0)
                    al = np.where(pl > 0, -(np.where(~win, pnl, 0) * W).sum(-1) / np.maximum(pl, 1e-12), 0)
                    res[(meas, x)] = (pw * aw - pl * al, pw, aw, al)
            rank_meas = "historical" if (IC["rank_measure"] == "historical" and hv) else "market"
            best = np.full(len(cands), -np.inf); bx = np.zeros(len(cands), dtype=int)
            for x in exits:
                sc = res[(rank_meas, x)][0] / np.maximum(max_loss, 1)
                better = sc > best
                best = np.where(better, sc, best); bx = np.where(better, x, bx)
            order, per_s = [], {}
            for i in np.argsort(-best):                        # the best of EACH structure, not just the overall top
                k_ = cands[i][0]
                if per_s.get(k_, 0) < IC["board_size"] // 2 and np.isfinite(best[i]):
                    order.append(i); per_s[k_] = per_s.get(k_, 0) + 1
            # account-sized versions: the best trade whose max loss fits 5% of a €5k / €10k / €15k account, so the
            # proposed portfolios can size a name down instead of dropping it (narrower wings, usually)
            for cap in _ic_size_caps():
                fit = [i for i in np.argsort(-best) if max_loss[i] <= cap and np.isfinite(best[i])]
                if fit and fit[0] not in order:
                    order.append(fit[0])
            for i in order:
                stc, a, b = cands[i]; xb = int(bx[i])
                legs, dl = {}, {}
                if a:
                    legs.update({"long_put": a[1], "short_put": a[0]}); dl.update({"long_put": round(dP[a[1]], 3), "short_put": round(dP[a[0]], 3)})
                if b:
                    legs.update({"short_call": b[0], "long_call": b[1]}); dl.update({"short_call": round(dC[b[0]], 3), "long_call": round(dC[b[1]], 3)})
                nd = round(((-dP[a[0]] + dP[a[1]]) if a else 0) * 100 + ((-dC[b[0]] + dC[b[1]]) if b else 0) * 100, 1)
                row = {"ticker": tk, "group": grp, "structure": stc, "expiry": str(e), "dte": dte, "tier": tier,
                       "expiry_type": "monthly" if _ic_monthly(e) else "weekly",
                       "legs": legs, "deltas": dl,
                       "credit": round(float(credit[i]), 2), "credit_mid": round(float(cm[i]), 2), "width": round(float(wd[i]), 2),
                       "put_width": round(a[0] - a[1], 2) if a else None, "call_width": round(b[1] - b[0], 2) if b else None,
                       "credit_to_width": round(float(credit[i] / wd[i]), 3),
                       "max_loss_1": round(float(max_loss[i]), 0), "max_profit_1": round(float(credit[i] * 100 - fee[i]), 0),
                       "spread_cost_1": round(float(sp_[i] * 100), 2), "spread_pct_credit": round(float(sp_[i] / max(cm[i], 0.01)), 3),
                       "fees_1": round(float(fee[i]), 2), "net_delta": nd,
                       "lean": "neutral" if abs(nd) < 5 else ("bullish" if nd > 0 else "bearish"),
                       "best_exit_dte": xb, "exit_date": str(e - timedelta(days=xb)), "rank_measure": rank_meas,
                       "ev": {}, "iv_atm": round(atm * 100, 1), "hv": round(hv * 100, 1) if hv else None}
                for (meas, x), (ev, pw, aw, al) in res.items():
                    row["ev"].setdefault(meas, {})[str(x)] = {"ev_1": round(float(ev[i]), 2), "pop": round(float(pw[i]), 3),
                                                              "avg_win_1": round(float(aw[i]), 2), "avg_loss_1": round(float(al[i]), 2)}
                m_ = row["ev"]["market"][str(xb)]; h_ = (row["ev"].get("historical") or {}).get(str(xb)) or {}
                c_ = (row["ev"].get("conservative") or {}).get(str(xb)) or {}
                row.update({"ev_1": m_["ev_1"], "pop_exit": m_["pop"], "avg_win_1": m_["avg_win_1"], "avg_loss_1": m_["avg_loss_1"],
                            "ev_hv_1": h_.get("ev_1"), "pop_hv": h_.get("pop"),
                            "ev_cons_1": c_.get("ev_1"), "pop_cons": c_.get("pop"),
                            "ev_cons_pct": round(c_["ev_1"] / max(row["max_loss_1"], 1), 4) if c_.get("ev_1") is not None else None,
                            "ev_pct": round((h_.get("ev_1") if h_ else m_["ev_1"]) / max(row["max_loss_1"], 1), 4),
                            "ev_per_risk": round(float(best[i]), 4)})
                row["label"] = _ic_label(row)
                board.append(row)
        if not board:
            parts = [f"{v} {k.replace('_', ' ')}" for k, v in why.items() if v]
            skipped[tk] = "no structure qualified" + (" — " + ", ".join(parts) if parts else ""); continue
        board.sort(key=lambda r: -r["ev_per_risk"])
        # the board keeps the best of each structure in view, not twenty versions of one
        per = {}
        for r in board:
            per.setdefault(r["structure"], [])
            if len(per[r["structure"]]) < max(4, IC["board_size"] // 2):
                per[r["structure"]].append(r)
        top = sorted([r for v in per.values() for r in v], key=lambda r: -r["ev_per_risk"])[:IC["board_size"]]
        win_ = dict(board[0])
        win_["sized"] = {}
        for acct, cap in zip(ALLOC["accounts_eur"], _ic_size_caps()):
            fit = next((r for r in board if r["max_loss_1"] <= cap and r["structure"] == board[0]["structure"]), None)
            if fit and fit is not board[0]:
                win_["sized"][str(acct)] = {k: fit.get(k) for k in ("label", "structure", "expiry", "expiry_type", "exit_date", "max_loss_1", "credit",
                                                                     "ev_hv_1", "ev_pct", "ev_cons_1", "ev_cons_pct", "ev_1", "pop_hv", "net_delta", "legs")}
        n = max(1, int(IC["risk_per_trade"] // max(win_["max_loss_1"], 1)))
        L = win_["legs"]
        win_.update({"contracts": n, "ev_total": round((win_["ev_hv_1"] if win_["ev_hv_1"] is not None else win_["ev_1"]) * n, 2),
                     "spot": S, "regime": mr.get("regime"), "flip": mr.get("flip"), "put_wall": mr.get("support"),
                     "call_wall": mr.get("resist"), "next_earnings": earn, "bias": bias, "chart_why": chart.get("why"),
                     "support": chart.get("support"), "resistance": chart.get("resistance"),
                     "iv30": iv30, "iv30_wk": iv30_wk, "ivr": ivr, "ivr_wk": ivr_wk, "hv30s": hv,
                     "be_low": round(L["short_put"] - win_["credit"], 2) if "short_put" in L else None,
                     "be_high": round(L["short_call"] + win_["credit"], 2) if "short_call" in L else None,
                     "board": top, "by_structure": {s_: next((r for r in board if r["structure"] == s_), None) for s_ in IC["structures"]}})
        # WHY THIS TRADE, in the order Phoenix decided it
        nm = {"IC": "an iron condor", "PCS": "a bull put spread", "CCS": "a bear call spread"}[win_["structure"]]
        exps_tried = sorted({r["expiry"] for r in board})
        runner = next((r for r in board[1:] if r["expiry"] != win_["expiry"]), None)
        alt = next((r for r in board[1:] if r["expiry"] == win_["expiry"]), None)
        D = win_["deltas"]; hs = (win_.get("ev") or {}).get("historical") or {}
        _m = lambda v: ("\u2212$" if v < 0 else "+$") + f"{abs(v):,.0f}"
        why = [f"Chart {bias or '-'}: {chart.get('why') or 'no read'} → {nm}.",
               f"Expiry {win_['expiry']} — a {win_['expiry_type']} expiry, {win_['dte']} days out ({win_['tier']} tier); the best of "
               f"{len(exps_tried)} expiries that had a qualifying trade" + (f"; next best expiry {runner['label']} at EV {runner['ev_pct']*100:.1f}%" if runner else "") + ".",
               f"Strikes: short{'s' if win_['structure']=='IC' else ''} at " + " and ".join(f"{abs(D[k])*100:.0f} delta" for k in ("short_put", "short_call") if k in D) +
               f", wing{'s' if win_['structure']=='IC' else ''} ${win_['width']:g} wide, credit ${win_['credit']:.2f} = {win_['credit_to_width']*100:.0f}% of the width" +
               (f"; the next best strikes on the same expiry ({alt['label']}) made EV {alt['ev_pct']*100:.1f}%" if alt else "") + ".",
               (f"Vol: options priced at {win_['iv_atm']:.0f}% against {hv*100:.0f}% delivered (30-day, event days stripped) — "
                + (f"a {win_['iv_atm']-hv*100:.1f}-point premium to sell." if win_['iv_atm'] > hv * 100 else "no premium, so it is not on the proposed list.")) if hv else "Vol: no realised-vol figure, ranked on market odds only.",
               f"EV {_m(win_['ev_hv_1'] if win_['ev_hv_1'] is not None else win_['ev_1'])} per contract on the stock's own vol = {win_['ev_pct']*100:.1f}% of the ${win_['max_loss_1']:,.0f} at risk; "
               f"{_m(win_['ev_1'])} at the market's own odds; win odds {((win_.get('pop_hv') or win_['pop_exit'])*100):.0f}% at the {win_['best_exit_dte']}-day exit "
               f"({win_['exit_date']}), the exit with the best EV" + (" of " + "/".join(str(x) for x in sorted(hs, key=int, reverse=True)) if hs else "") + ".",
               ("Earnings: a fund, none." if grp == "etf" else f"Earnings {earn} ({(e_info or {}).get('src', '')}) — after the exit.")]
        pv = h.get("pattern_view") or {}
        pts = h.get("patterns") or []
        if pts:
            why.insert(1, "Patterns (Bulkowski, tested odds): " + "; ".join(
                f"{p_['label']}" + (f" {p_.get('tested_direction')} {int(p_['rate']*100)}%" if p_.get("rate") else (f" {p_.get('direction')}" if p_.get("direction") else ""))
                + (" — confirmed" if p_.get("confirmed") else " — not confirmed") for p_ in pts[:4])
                + (f". Agrees with the chart read: {', '.join(pv.get('agree'))}" if pv.get("agree") else "")
                + (f". Conflicts with it: {', '.join(pv.get('conflict'))} — treat the read with care" if pv.get("conflict") else "") + ".")
        if win_.get("ev_cons_1") is not None and hv_cons and hv and hv_cons > hv + 1e-6:
            why.append(f"Conservative check: at the higher 60-day vol ({hv_cons*100:.0f}%) the EV is {_m(win_['ev_cons_1'])} ({win_['ev_cons_pct']*100:.1f}% of risk).")
        win_.update({"why": why, "runner_up": ({"label": runner["label"], "ev_pct": runner["ev_pct"], "expiry": runner["expiry"],
                                                "expiry_type": runner["expiry_type"]} if runner else None)})
        n_struct[win_["structure"]] += 1
        picks.append(win_)
    picks.sort(key=lambda p: -p["ev_per_risk"])
    proposed = [p for p in picks if p.get("ev_hv_1") is not None and p["ev_hv_1"] > 0
                and p.get("hv30s") and p["iv_atm"] / 100 >= IC["min_iv_hv"] * p["hv30s"]]
    proposed.sort(key=lambda p: -p["ev_pct"])
    # macro events before each proposed expiry
    evx = {}
    for e in sorted({p["expiry"] for p in proposed}):
        evx[e] = [{"date": v["date"], "label": v.get("short") or v.get("type"), "type": v.get("type")} for v in cal
                  if v.get("type") in IC["event_types"] and str(today) <= v["date"] <= e]
    write_json(out_name, {"variant": variant, "variant_label": (IC_RULESETS.get(variant) or {}).get("label"),
        "asof": _now(), "date": str(today), "rules": IC, "sleeve": IC["sleeve"], "risk_per_trade": IC["risk_per_trade"],
        "sources": {"chain": "CBOE delayed quotes (cdn.cboe.com), morning run: bid, ask, OI, IV per contract",
                    "implied_vol": "each contract's own IV from the CBOE feed; market measure uses the at-the-money IV of the expiry; IV 30 interpolated between the expiries either side of 30 days",
                    "historical_vol": "30-day realised vol from Yahoo daily closes with event days stripped (returns beyond 4 robust sigmas, at most two)",
                    "earnings": "earnings state, iv_em, then Yahoo's calendar; stocks with no known date are skipped",
                    "events": "calendar.json"},
        "method": "Tournament: the chart picks the structure (range -> iron condor with equal wings, bullish -> bull put spread, bearish -> bear call spread); shorts 25-45 delta, longs 5-20. "
                  "EV = P(win) x average win - P(loss) x average loss at exits of 25, 18 and 10 DTE, after a quarter-spread slippage per "
                  "leg in and out and $0.65 per contract per leg in and out. Ranked by EV on the stock's own (event-stripped) vol as a share "
                  "of max loss; the market-probability EV is shown beside it. Proposed = implied vol above realised and positive EV.",
        "universe": {t: groups.get(t) for t in names}, "counts": {"screened": len(names), "with_winner": len(picks),
                                                                  "proposed": len(proposed), "skipped": len(skipped), "winners_by_structure": n_struct},
        "picks": picks, "proposed": proposed, "events": evx, "vol": vol,
        "bars": {t: (hist.get(t) or {}).get("bars") for t in names if (hist.get(t) or {}).get("bars")},
        "positive": sum(1 for p in picks if (p.get("ev_hv_1") or -1) > 0), "skipped": skipped})
    print(f"[ic] tournament: {len(names)} names · {len(picks)} with a qualifying structure ({n_struct}) · {len(proposed)} proposed · "
          f"{len(skipped)} skipped" + (f" · best {proposed[0]['ticker']} {proposed[0]['label']} EV {proposed[0]['ev_pct']*100:.1f}%" if proposed else ""))
    sb_heartbeat(out_name, bool(picks), f"{len(names)} names · {len(picks)} winners · {len(proposed)} proposed · {len(skipped)} skipped")
    return picks


# ============================================================
# IRON CONDOR RECORD — the archive, the forward test and (after a month) the backtest.
#
# Every morning, after the tournament:
#   1. ARCHIVE   the full option chains (bid, ask, IV, OI for every contract) and the day's screen
#                (every name's top-20 board) go to Supabase Storage, bucket phoenix-archive,
#                chains/<date>.json.gz and screens/<date>.json.gz. Nothing in git: a month of chains
#                is far too big for the repo.
#   2. VOL       implied (ATM per expiry) and historical (30-day) vol per name -> table ic_vol_history.
#   3. FORWARD   each name's tournament winner is opened as a paper condor in table ic_forward with
#                the exact entry quotes. Every following morning each open condor is marked from that
#                day's chain — buy back at mid plus a quarter of each spread, less fees — and its
#                realised P&L is locked in when it reaches 25, 18 and 10 days to expiry. That is the
#                model's EV put to the test: predicted vs what actually happened.
#   4. BACKTEST  run_ic_backtest() replays the archive: every structure on every archived board is
#                marked forward the same way, so after a month we can see whether the winner really
#                beat rank 2..20, which exit was best, and how far the model's EV was from reality.
# Costs: fees are IBKR's published US options rate, $0.65 per contract per leg, in and out (IC config,
# not fetched). Slippage is an assumption — a quarter of each leg's quoted spread each way — applied
# to spreads from the CBOE quotes. The forward test is how we find out if that assumption is right.
# ============================================================
def _sb_write(method, path, body=None, params=None, extra_headers=None):
    import requests, json
    url, key = _sb_env()
    if not (url and key):
        return None
    H = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Prefer": "return=minimal"}
    H.update(extra_headers or {})
    r = requests.request(method, f"{url}/rest/v1/{path}", headers=H, params=params, data=json.dumps(body) if body is not None else None, timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(f"{path} {method} HTTP {r.status_code}: {r.text[:200]}")
    return r


def _sb_storage_put(path, data, ctype="application/gzip"):
    import requests
    url, key = _sb_env()
    if not (url and key):
        return False
    r = requests.post(f"{url}/storage/v1/object/phoenix-archive/{path}",
                      headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": ctype, "x-upsert": "true"},
                      data=data, timeout=120)
    if r.status_code >= 300:
        raise RuntimeError(f"storage {path} HTTP {r.status_code}: {r.text[:200]}")
    return True


def _sb_storage_get(path):
    import requests, gzip, json
    url, key = _sb_env()
    if not (url and key):
        return None
    r = requests.get(f"{url}/storage/v1/object/phoenix-archive/{path}",
                     headers={"apikey": key, "Authorization": f"Bearer {key}"}, timeout=120)
    if r.status_code != 200:
        return None
    return json.loads(gzip.decompress(r.content))


def _ic_quotes(chain_rows, expiry):
    """{('P'|'C', strike): (bid, ask, iv)} for one expiry of one name."""
    out = {}
    for r in chain_rows or []:
        if r[0] == expiry:
            out[(r[1], float(r[2]))] = (float(r[6] or 0), float(r[7] or 0), float(r[4] or 0))
    return out


def _ic_legs(legs):
    """[(cp, K, signed quantity)] for a row's legs: the four named legs of a condor or spread, or a free list
    {"list": [{"cp": "C", "K": 190, "q": -2}, ...]} for butterflies and other multi-leg trades (credit < 0 = debit)."""
    if (legs or {}).get("list"):
        return [(str(x["cp"]).upper()[0], float(x["K"]), float(x["q"])) for x in legs["list"]]
    return [(cp, float(legs[k]), sg) for k, cp, sg in (("long_put", "P", +1), ("short_put", "P", -1), ("short_call", "C", -1), ("long_call", "C", +1))
            if (legs or {}).get(k) is not None]


def _ic_mark(legs, credit, fees_1, quotes, spot, dte):
    """P&L per contract if closed now: buy back at mid plus a quarter of each spread, less fees.
    At or after expiry the legs settle at intrinsic value."""
    L = _ic_legs(legs)                                         # a condor has four legs, a spread two, a butterfly a list
    if dte <= 0:
        intr = lambda cp, K: max(0.0, K - spot) if cp == "P" else max(0.0, spot - K)
        cost = sum(-sg * intr(cp, K) for cp, K, sg in L)
        return round((credit - cost) * 100 - fees_1, 2)
    cost = 0.0
    for cp, K, sg in L:
        q = quotes.get((cp, float(K)))
        if not q or q[1] <= 0:
            return None                                        # a leg stopped quoting
        mid, spr = (q[0] + q[1]) / 2, q[1] - q[0]
        cost += -sg * mid + IC["slip"] * spr * abs(sg)         # shorts are bought back, longs sold
    return round((credit - cost) * 100 - fees_1, 2)


# ============================================================
# ONE MIND, PHASE 1 (31 Oct 2026): the context every decision is stamped with, the decision log, the ticker
# dossier every engine reads and writes, and the health checks that say what broke and where.
# ============================================================
def _context_now():
    """Today's market context from this run's own outputs — the same keys backfill_signal_context stamps on stock
    signals, plus the day score, so a stock signal and an options decision can be compared on one footing."""
    import os, json
    def rd(n):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, n + ".json")))
        except Exception:
            return {}
    macro, gex, spx, ds = rd("macro"), rd("gex"), rd("spx_daily"), rd("dayscore")
    bars = spx.get("bars") or []
    closes = [float(b.get("c", b.get("close"))) for b in bars if b.get("c", b.get("close")) is not None]
    c = closes[-1] if closes else None
    ma50 = sum(closes[-50:]) / 50 if len(closes) >= 50 else None
    ma200 = sum(closes[-200:]) / 200 if len(closes) >= 200 else None
    ov = gex.get("overview") or {}
    ex = macro.get("explain") if isinstance(macro.get("explain"), dict) else {}
    inp = macro.get("inputs") if isinstance(macro.get("inputs"), dict) else {}
    return {"regime": macro.get("regime"), "regime_held_weeks": ex.get("held_weeks"),
            "gex_regime": ov.get("regime"), "gex_net_B": ov.get("net_gex_B"), "gex_flip": ov.get("gamma_flip"),
            "gex_dist_to_flip_pct": ov.get("dist_to_flip_pct"), "spx_close": c,
            "spx_vs_50d_pct": round((c / ma50 - 1) * 100, 2) if c and ma50 else None,
            "spx_vs_200d_pct": round((c / ma200 - 1) * 100, 2) if c and ma200 else None,
            "vix": inp.get("vix"), "dayscore": ds.get("score"), "dayscore_verdict": ds.get("verdict")}


def _log_decisions(engine, d, rows):
    """Upsert one row per (day, engine, ticker, action) into the decisions table. rows: dicts with ticker, action,
    detail, context, ref. The table is the learning loop's memory: every engine's yes AND no, with the context."""
    if not rows:
        return 0
    for r in rows:
        r.update({"d": d, "engine": engine})
    for i in range(0, len(rows), 200):
        _sb_write("POST", "decisions", rows[i:i + 200], extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    return len(rows)


def run_dossier():
    """
    THE TICKER DOSSIER: one record per name with every engine's view of it, so the pieces read the same facts.
    Written to outputs/dossier.json for the app and archived per day in Supabase (ticker_dossier) for the review.
    Each section carries its source and how old it is; a missing section is named, never silently blank.
      price     last close and bar date                          (Yahoo, via the options history step)
      chart     swing-structure bias, support, resistance         (_ic_chart_read)
      patterns  Bulkowski candles and chart patterns, tested odds  (_pat_candles, _pat_charts)
      vol       implied 30-day, realised stripped 30/60-day, conservative, raw  (CBOE chains + Yahoo)
      dealer    flip, walls, regime                               (mme_map)
      earnings  next date and where it came from                  (earnings state / iv_em / Yahoo)
      events    macro events in the next 45 days                  (calendar)
      options   today's pick, EVs, proposed or skipped and why    (ic_screen)
      stock     the stock screener's fields, when the name is in it (stocks.json)
    """
    import os, json
    from datetime import datetime, timedelta, date as _date
    def rd(n, default=None):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, n + ".json")))
        except Exception:
            return default if default is not None else {}
    scr, hist, mm, cal, stocks = rd("ic_screen"), rd("ic_hist"), rd("mme_map"), rd("calendar"), rd("stocks")
    NEWS_N = (rd("news") or {}).get("names") or {}
    d = str(scr.get("date") or datetime.utcnow().date())
    today = datetime.strptime(d[:10], "%Y-%m-%d").date()
    mmrows = {r["ticker"]: r for g in (mm.get("groups") or {}).values() for r in g}
    mmrows.update(mm.get("etf_rows") or {})
    picks = {p["ticker"]: p for p in scr.get("picks") or []}
    prop = {p["ticker"] for p in scr.get("proposed") or []}
    vol = scr.get("vol") or {}
    H = hist.get("names") or {}
    st_rows = {}
    for key in ("stocks", "rows", "names", "data"):
        v = stocks.get(key) if isinstance(stocks, dict) else None
        if isinstance(v, list):
            for r in v:
                if isinstance(r, dict) and (r.get("ticker") or r.get("t")):
                    st_rows[str(r.get("ticker") or r.get("t")).upper()] = r
            break
        if isinstance(v, dict):
            st_rows.update({k.upper(): x for k, x in v.items() if isinstance(x, dict)})
            break
    ev45 = [e for e in (cal.get("events") or []) if str(today) <= e.get("date", "") <= str(today + timedelta(days=45))]
    names = sorted(set(scr.get("universe") or {}) | set(H) | set(vol))
    ctx = _context_now()
    out, missing = {}, {}
    for tk in names:
        h, v, p, mr = H.get(tk) or {}, vol.get(tk) or {}, picks.get(tk), mmrows.get(tk)
        rec = {"group": v.get("group") or (scr.get("universe") or {}).get(tk),
               "price": {"close": h.get("close") or v.get("spot"), "bar": h.get("last_bar"), "src": "yahoo daily"},
               "chart": dict((h.get("chart") or {}), src="_ic_chart_read") if h.get("chart") else None,
               "patterns": h.get("patterns") or [], "pattern_view": h.get("pattern_view"),
               "vol": {"iv30": v.get("iv30"), "iv30_wk": v.get("iv30_wk"), "ivr": v.get("ivr"), "hv30s": h.get("hv30s") or v.get("hv30s"),
                       "hv60s": h.get("hv60s"), "hv_cons": h.get("hv_cons"), "hv30_raw": h.get("hv30"), "src": "CBOE chain / Yahoo bars"},
               "dealer": ({"regime": mr.get("regime"), "flip": mr.get("flip"), "put_wall": mr.get("support"), "call_wall": mr.get("resist"),
                           "dist_flip_em": mr.get("dist_flip_em"), "src": "mme_map " + str(mm.get("date") or "")} if mr else None),
               "earnings": ({"date": v.get("earnings"), "src": v.get("earnings_src")} if v.get("earnings") else ({"date": None, "src": "fund"} if v.get("group") == "etf" else None)),
               "events": [{"date": e["date"], "label": e.get("short") or e.get("type")} for e in ev45],
               "options": ({"label": p.get("label"), "structure": p.get("structure"), "expiry": p.get("expiry"), "expiry_type": p.get("expiry_type"),
                            "ev_pct": p.get("ev_pct"), "ev_cons_pct": p.get("ev_cons_pct"), "ev_mkt": p.get("ev_1"), "win": p.get("pop_hv"),
                            "proposed": tk in prop, "why": p.get("why")} if p else
                           ({"skipped": (scr.get("skipped") or {}).get(tk)} if tk in (scr.get("skipped") or {}) else None)),
               "news": [{"h": a["h"], "src": a.get("src"), "t": a.get("t"), "tags": a.get("tags"), "url": a.get("url")} for a in (NEWS_N.get(tk) or [])[:3]],
               "stock": ({k: st_rows[tk].get(k) for k in ("score", "rating", "stage", "stage2", "setup", "rs", "signal", "gates") if k in st_rows[tk]} or None) if tk in st_rows else None}
        for sec in ("chart", "vol", "dealer", "earnings", "options"):
            if rec.get(sec) is None or (sec == "vol" and rec["vol"].get("iv30") is None):
                missing.setdefault(sec, []).append(tk)
        out[tk] = rec
    doc = {"asof": _now(), "date": d, "context": ctx, "count": len(out), "missing": {k: len(v_) for k, v_ in missing.items()},
           "missing_names": {k: v_[:20] for k, v_ in missing.items()}, "names": out,
           "note": "One record per name with every engine's view. A section that is null is named in 'missing' with the names."}
    write_json("dossier", doc)
    n_ok = 0
    try:
        rows = [{"d": d, "ticker": tk, "data": r} for tk, r in out.items()]
        for i in range(0, len(rows), 100):
            _sb_write("POST", "ticker_dossier", rows[i:i + 100], extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
        n_ok = len(rows)
    except Exception as e:
        print(f"[dossier] archive failed: {e}")
    print(f"[dossier] {len(out)} names · missing " + (", ".join(f"{k} {len(v_)}" for k, v_ in missing.items()) or "nothing") + f" · archived {n_ok}")
    sb_heartbeat("dossier", bool(out), f"{len(out)} names · archived {n_ok} · missing " + (", ".join(f"{k} {len(v_)}" for k, v_ in missing.items()) or "nothing"))
    return doc


def run_health():
    """
    HEALTH CHECKS — the last step of the run. Each check says what it tested, what it found and WHERE to look
    (the step and the file). pass / warn / fail. outputs/health.json feeds the app's health strip; the run log
    and the heartbeat carry the summary. A check that cannot run is itself a warn, never silently skipped.
    """
    import os, json, math
    from datetime import datetime, timedelta
    checks = []
    def add(cid, area, status, detail, where):
        checks.append({"id": cid, "area": area, "status": status, "detail": detail, "where": where})
    def rd(n):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, n + ".json")))
        except Exception:
            return None
    today = datetime.utcnow().date()
    # 1. freshness of the files the options and dossier work reads
    for n, step, crit in (("ic_screen", "ic_screen", True), ("ic_universe", "mme_chains", True), ("ic_hist", "ic_screen (_ic_hist)", True),
                          ("dossier", "dossier", True), ("calendar", "calendar", True), ("mme_map", "mme_map", True), ("ic_screen_b", "ic_screen_b", False),
                          ("iv_em", "iv_em", False), ("macro", "macro", False), ("gex", "gex", False), ("dayscore", "dayscore", False)):
        j = rd(n)
        if j is None:
            add(f"file.{n}", "files", "fail" if crit else "warn", f"outputs/{n}.json missing or unreadable", f"step {step}")
            continue
        a = str(j.get("asof") or j.get("date") or "")[:10]
        age = (today - datetime.strptime(a, "%Y-%m-%d").date()).days if a[:4].isdigit() else None
        st = "pass" if age is not None and age <= 1 else ("warn" if age is not None and age <= 3 else "fail")
        add(f"file.{n}", "files", st if (crit or st == "pass") else "warn", f"outputs/{n}.json as of {a or 'unknown'}" + (f" ({age} days old)" if age else ""), f"step {step}")
    # the dealer map is rebuilt in every wire upload from the chain file on disk, so its "asof" can be fresh while its
    # chains are days old (3 Nov 2026): check the chain date it was computed on, not when it was written
    mmj = rd("mme_map") or {}
    try:
        cd_ = str(mmj.get("date") or "")[:10]
        age_ = (today - datetime.strptime(cd_, "%Y-%m-%d").date()).days
        add("mme_map.chains", "data", "pass" if age_ <= 1 else ("warn" if age_ <= 3 else "fail"),
            f"dealer map computed on the {cd_} option chains ({age_} day{'s' if age_ != 1 else ''} old)", "steps mme_chains \u2192 mme_map (a run that never committed leaves the map on old chains)")
    except Exception:
        add("mme_map.chains", "data", "warn", "dealer map has no chain date", "step mme_map")
    scr, uni, hist, dos = rd("ic_screen") or {}, rd("ic_universe") or {}, rd("ic_hist") or {}, rd("dossier") or {}
    U = set((uni.get("names") or {}))
    # 2. coverage
    n_u = len(U); n_h = len(hist.get("names") or {})
    want = len(_ic_universe())
    add("chains.coverage", "data", "pass" if n_u >= 0.9 * want else ("warn" if n_u >= 0.6 * want else "fail"),
        f"{n_u} of {want} names have an option chain on file", "step mme_chains (CBOE)")
    add("bars.coverage", "data", "pass" if n_h >= 0.9 * max(n_u, 1) else ("warn" if n_h >= 0.6 * max(n_u, 1) else "fail"),
        f"{n_h} of {n_u} names have Yahoo bars (chart read, patterns, realised vol)", "step ic_screen (_ic_hist, Yahoo)")
    no_read = [t for t, v in (hist.get("names") or {}).items() if not (v.get("chart") or {}).get("bias")]
    add("chart.read", "data", "pass" if len(no_read) <= 3 else "warn", f"{len(no_read)} names without a chart read" + (f": {', '.join(no_read[:8])}" if no_read else ""), "_ic_chart_read in ic_screen")
    # 3. the screen's own rules, re-checked on its output
    picks = scr.get("picks") or []; prop = scr.get("proposed") or []
    R = scr.get("rules") or IC
    bad = []
    for p in picks:
        L, D = p.get("legs") or {}, p.get("deltas") or {}
        s_ = p.get("structure", "IC")
        if s_ == "IC" and abs((p.get("put_width") or 0) - (p.get("call_width") or 0)) > 1e-6:
            bad.append(f"{p['ticker']} uneven wings")
        band = R.get("short_delta_ic" if s_ == "IC" else "short_delta_vert") or (0.25, 0.45)
        for k in ("short_put", "short_call"):
            if k in D and not (band[0] - 0.005 <= abs(D[k]) <= band[1] + 0.005):
                bad.append(f"{p['ticker']} {k} delta {abs(D[k]):.2f} outside {band}")
        if not (0 < p.get("credit", 0) < p.get("width", 0)):
            bad.append(f"{p['ticker']} credit {p.get('credit')} vs width {p.get('width')}")
        for f in ("ev_1", "ev_pct", "max_loss_1"):
            x = p.get(f)
            if x is None or (isinstance(x, float) and math.isnan(x)):
                bad.append(f"{p['ticker']} {f} missing")
        want_s = {"neutral": "IC", "bullish": "PCS", "bearish": "CCS"}.get(p.get("bias"))
        if want_s and want_s != s_:
            bad.append(f"{p['ticker']} chart {p.get('bias')} but structure {s_}")
        e = p.get("next_earnings")
        if p.get("group") != "etf" and e and str(scr.get("date")) <= e <= str(p.get("exit_date")):
            bad.append(f"{p['ticker']} earnings {e} before the exit")
    add("screen.rules", "options", "pass" if not bad and picks else ("warn" if not picks else "fail"),
        (f"{len(picks)} picks re-checked: equal wings, delta bands, credit < width, chart \u2194 structure, earnings gate" if not bad else "; ".join(bad[:10])),
        "run_ic_screen (outputs/ic_screen.json)")
    add("screen.proposed", "options", "pass" if len(prop) <= len(picks) else "fail", f"{len(prop)} proposed of {len(picks)} winners", "run_ic_screen")
    # 4. the dossier agrees with the screen
    dn = dos.get("names") or {}
    vol = scr.get("vol") or {}
    dis = [t for t, r in dn.items() if (r.get("chart") or {}).get("bias") != (vol.get(t) or {}).get("bias") and t in vol]
    add("dossier.consistency", "dossier", "pass" if not dis else "fail", "chart reads in the dossier match the screen" if not dis else f"chart read differs for {', '.join(dis[:8])}", "run_dossier vs run_ic_screen")
    miss = dos.get("missing") or {}
    add("dossier.sections", "dossier", "pass" if not any(v for k, v in miss.items() if k in ("chart", "vol")) else "warn",
        "missing: " + (", ".join(f"{k} {v}" for k, v in miss.items()) or "nothing"), "run_dossier (names in outputs/dossier.json 'missing_names')")
    # 5. the forward test and the decision log, from the database
    try:
        rows = _sb_get("ic_forward", {"select": "id,opened,status,role,structure,legs,marks", "status": "eq.open"}, limit=5000) or []
        d_ = str(scr.get("date") or today)
        older = [r for r in rows if str(r.get("opened") or "")[:10] != d_]          # trades opened today get their first mark tomorrow
        unmarked = [r.get("id") for r in older if not any((m or {}).get("date") == d_ for m in (r.get("marks") or []))]
        sched = os.environ.get("GITHUB_EVENT_NAME") in (None, "schedule") or bool(os.environ.get("PHOENIX_FORWARD"))
        add("forward.marked", "forward test", "pass" if not unmarked else ("warn" if not sched else "fail"),
            f"{len(older) - len(unmarked)} of {len(older)} open trades marked for {d_} ({len(rows) - len(older)} opened today)", "run_ic_record step 3a")
        broken = [r.get("id") for r in rows if r.get("role") in ("proposed", "calibration") and (r.get("structure") or "IC") == "IC"
                  and all(k in (r.get("legs") or {}) for k in ("long_put", "short_put", "short_call", "long_call")) and abs((r["legs"]["short_put"] - r["legs"]["long_put"]) - (r["legs"]["long_call"] - r["legs"]["short_call"])) > 1e-6]
        add("forward.wings", "forward test", "pass" if not broken else "fail", f"{len(broken)} current-rule condors with uneven wings", "run_ic_record step 3b")
        tot = _sb_get("ic_forward", {"select": "id", "order": "id.desc"}, limit=1) or []
        top = (tot[0].get("id") or 0) if tot else 0
        add("forward.size", "forward test", "pass" if top < 15000 else "warn", f"highest trade id {top} (the app pages 1,000 at a time up to 20,000)", "app optRowsAll")
        dec = _sb_get("decisions", {"select": "id", "d": f"eq.{d_}", "engine": "eq.options"}, limit=5000) or []
        add("decisions.logged", "learning", "pass" if dec or not sched else "warn", f"{len(dec)} options decisions logged for {d_}", "run_ic_record (decisions table)")
    except Exception as e:
        add("forward.db", "forward test", "warn", f"could not read the database: {e}", "Supabase")
    rc = rd("ic_recap") or {}
    add("forward.recap", "forward test", "pass" if rc.get("date") == str(today) else "warn",
        f"recap of {rc.get('trades', 0)} trades, {rc.get('closed_planned', 0)} closed at their planned exit" if rc else "outputs/ic_recap.json missing", "run_ic_recap")
    nw = rd("news") or {}
    add("news", "data", "pass" if nw.get("date") == str(today) and nw.get("names_with_news") else ("warn" if nw else "warn"),
        (f"{nw.get('calls')} Finnhub calls, {nw.get('names_with_news')}/{nw.get('names_asked')} names with news, {len(nw.get('failed') or [])} failed" if nw else "outputs/news.json missing (FINNHUB_API_KEY passed to the run?)"),
        "run_news (Finnhub)")
    ab = rd("auto_brief") or {}
    add("auto_brief", "brief", "pass" if ab.get("date") == str(today) else "warn", f"auto brief for {ab.get('date') or 'no date'}", "run_auto_brief")
    # 5b. the proposed portfolios' inputs
    pf = rd("phoenix_portfolios") or {}
    if pf:
        cnt = pf.get("counts") or {}
        add("portfolios.inputs", "portfolios", "pass" if cnt.get("core") and (cnt.get("tactical") or cnt.get("options")) else "warn",
            f"core {cnt.get('core', 0)} ({(pf.get('lt') or {}).get('core_src')}), satellite {cnt.get('satellite', 0)}, tactical {cnt.get('tactical', 0)}, options {cnt.get('options', 0)}",
            "run_portfolios (stocks.json trade/invest books, ic_screen proposed, Supabase portfolios)")
        sp = pf.get("split_auto") or {}
        add("portfolios.split", "portfolios", "pass" if abs(sum(sp.values()) - 1) < 1e-6 else "fail", f"Phoenix split {sp} sums to {sum(sp.values()):.3f}", "ALLOC split_by_verdict")
        add("portfolios.fx", "portfolios", "pass" if "static" not in str((pf.get("conditions") or {}).get("fx_src")) else "warn",
            f"EURUSD {(pf.get('conditions') or {}).get('eurusd')} from {(pf.get('conditions') or {}).get('fx_src')}", "_fx_usd_rates (Yahoo)")
        bad_sw = [s_["t"] for s_ in pf.get("tactical") or [] if not (0 < s_["stop"] < s_["entry"])]
        add("portfolios.tactical_stops", "portfolios", "pass" if not bad_sw else "fail", "every tactical stop sits below its entry" if not bad_sw else f"bad stops: {', '.join(bad_sw)}", "run_portfolios tactical")
    else:
        add("portfolios.inputs", "portfolios", "warn", "outputs/phoenix_portfolios.json missing", "step portfolios")
    bk = rd("pf_book") or {}
    if bk.get("active"):
        add("book.priced", "portfolios", "pass" if not bk.get("unpriced") else "warn",
            f"{len(bk.get('priced') or [])} positions priced" + (f"; no price for {', '.join(bk['unpriced'])}" if bk.get("unpriced") else ""), "run_pf_track (_pf_prices, Yahoo; symbols in outputs/pf_symbols.json)")
        add("book.exceptions", "portfolios", "pass" if not bk.get("exceptions") else "warn",
            f"{len(bk.get('exceptions') or [])} exceptions: " + "; ".join(e["text"] for e in (bk.get("exceptions") or [])[:3]) if bk.get("exceptions") else "no stop, profit or risk exception on the locked book", "run_pf_track")
    else:
        add("book.active", "portfolios", "warn", "no locked book yet — lock one on the Portfolios tab", "pf_books table")
    led = (bk.get("ledger") or {})
    if led:
        add("ledger.heat", "ledger", "pass" if (led.get("heat_R") or 0) <= (led.get("heat_cap_R") or 3) else "fail",
            f"stock heat {led.get('heat_R')}R of {led.get('heat_cap_R')}R over {len(led.get('stocks') or [])} open positions", "_ledger (trades.json)")
        unm = [o_["t"] for o_ in led.get("options") or [] if o_.get("mark_1") is None]
        add("ledger.options_marked", "ledger", "pass" if not unm else "warn",
            f"{len(led.get('options') or [])} open option trades" + (f"; no mark for {', '.join(unm)} (no chain on file?)" if unm else ", all marked"), "_pf_ledger_marked (option_trades + chains)")
        if (led.get("cooloff") or {}).get("active"):
            add("ledger.cooloff", "ledger", "warn", led["cooloff"]["why"], "_ledger cool-off rule")
    dl = (pf.get("dial") if pf else None) or {}
    add("dial", "market", "pass" if dl.get("parts") and sum(1 for p_ in dl["parts"] if p_.get("value") is None) <= 1 else "warn",
        f"market dial {dl.get('score')}/100 {dl.get('state')}" + (f"; inputs missing: {', '.join(p_['k'] for p_ in dl.get('parts') or [] if p_.get('value') is None)}" if dl.get("parts") else " — not computed"),
        "_market_dial (macro, gex, vix_term, spx_daily)")
    # 6. calendar runway
    cal = rd("calendar") or {}
    lastev = max([e.get("date", "") for e in cal.get("events") or [] if e.get("type") != "OPEX"] or [""])
    add("calendar.runway", "data", "pass" if lastev and lastev >= str(today + timedelta(days=60)) else "warn",
        f"macro events on file until {lastev or 'none'}" + ("" if lastev >= str(today + timedelta(days=60)) else " \u2014 add next year's FOMC/CPI/NFP/ECB/BoJ dates"), "phoenix.py: FOMC_2026, CPI_2026, NFP_2026, ...")
    # 7. today's heartbeats
    try:
        hb = _sb_get("heartbeats", {"select": "lane,ok,note,ts", "ts": f"gte.{today}T00:00:00", "order": "ts.desc"}, limit=500) or []
        seen = {}
        for h in hb:
            seen.setdefault(h["lane"], h)
        failed = [f"{k}: {v.get('note') or ''}"[:120] for k, v in seen.items() if not v.get("ok")]
        add("heartbeats", "pipeline", "pass" if not failed else "warn", f"{len(seen)} steps reported today" + (f"; not ok: " + " | ".join(failed[:6]) if failed else ", all ok"), "heartbeats table")
    except Exception as e:
        add("heartbeats", "pipeline", "warn", f"could not read heartbeats: {e}", "Supabase")
    n = {s_: sum(1 for c in checks if c["status"] == s_) for s_ in ("pass", "warn", "fail")}
    write_json("health", {"asof": _now(), "date": str(today), "summary": n, "checks": checks})
    print(f"[health] {n['pass']} pass · {n['warn']} warn · {n['fail']} fail" + "".join(f"\n  {c['status'].upper()} {c['id']}: {c['detail']} ({c['where']})" for c in checks if c["status"] != "pass"))
    sb_heartbeat("health", n["fail"] == 0, f"{n['pass']} pass · {n['warn']} warn · {n['fail']} fail")
    return checks


# ============================================================
# PROPOSED PHOENIX PORTFOLIOS (Phase 2, 31 Oct 2026). The engine gathers every book's candidates and the day's
# conditions; the app does the allocation for the account size and split you choose (€5k / €10k / €15k, Phoenix's
# split or your own), so the numbers move as you change them. One rulebook, written here and shown in the app.
# ============================================================
ALLOC = {
    "accounts_eur": [5000, 10000, 15000], "default_eur": 10000,
    # A HELD BOOK, NOT A DAILY ONE (31 Oct 2026, Gabriel): the portfolio is locked and reviewed on a calendar —
    # the tactical sleeve every ~3 months (better alternatives, profit taking), the core every ~6 months. Between
    # reviews only exceptions act: a stop hit, a risk cap breached. So the split follows the macro REGIME (which
    # moves over weeks), not the day score (which moves daily).
    "review_days": {"tactical": 91, "core": 182},
    "split_default": {"core": 0.60, "tactical": 0.20, "risky": 0.10, "cash": 0.10},
    "split_stress":  {"core": 0.60, "tactical": 0.10, "risky": 0.05, "cash": 0.25},
    "stress_regimes": ["CRISIS_PEAK", "ENERGY_SPIKE", "POLICY_TIGHTENING"],
    "core_satellite": 0.20,                                  # share of the core in the stock invest book's top names
    # tactical: the trade book's passers, held for the quarter. A stop 3 ATR under the entry (2 ATR is a swing
    # stop; a three-month hold needs room), 1% of the account at risk per name, the existing heat and size caps.
    "tactical": {"risk_per_trade": RISK["risk_conservative"], "max_heat": RISK["max_heat_R"], "max_position": RISK["max_position_pct"],
                 "atr_stop_mult": 3.0, "max_positions": 5, "profit_flag_R": 4.0, "profit_review_R": 2.0},
    # risky: the small, known-risky part — the options budget (in max loss; trades roll as they expire inside the
    # quarter) plus any crypto line in the core. Sized like bitcoin: small, and capped as a whole.
    "risky_cap": 0.15, "crypto": ["BTCE", "IBIT", "BTC", "ETHE"],
    "options": {"max_trades": 6, "per_trade_max_loss": 0.05, "per_cluster": 2, "require_conservative_ev": True},
    "drift_band": 0.05,                                      # the builder's band: a line 5 points off target is flagged at review
}
# names that move together, so the options sleeve does not stack one bet six ways
OPT_CLUSTER = {
    "financials": ["JPM", "BAC", "WFC", "C", "GS", "MS", "AXP", "V", "MA", "PYPL", "COIN", "XLF", "KRE", "SOFI"],
    "us index": ["SPY", "QQQ", "IWM", "DIA"],
    "semis & tech": ["SMH", "SOXX", "XLK", "NVDA", "AMD", "MU", "MRVL", "TER", "TXN", "AVGO", "TSM", "CSCO", "AAPL", "MSFT", "GOOGL", "GOOG", "META", "AMZN", "CRM", "ADBE", "NOW", "PLTR", "SNOW", "IBM", "DELL", "ARKK"],
    "energy": ["XLE", "USO", "XOM", "CVX", "OXY", "VLO", "MPC"],
    "rates & credit": ["TLT", "IEF", "LQD", "HYG"],
    "metals": ["GLD", "SLV", "GDX"],
    "health": ["XLV", "XBI", "UNH", "LLY", "JNJ", "PFE", "MRK", "ABBV"],
    "consumer": ["XLY", "XLP", "WMT", "COST", "TGT", "HD", "LOW", "MCD", "SBUX", "NKE", "DIS", "NFLX", "KO", "PEP", "TSLA", "UBER", "ABNB", "SHOP"],
    "industrials": ["XLI", "BA", "CAT", "DE", "GE", "XLB"],
    "international": ["EEM", "EFA", "FXI"],
}


# ============================================================
# LINKING THE BOOKS (31 Oct 2026): one market dial, one position ledger (stocks + options), one sector layer,
# dealer levels on every candidate and holding. The allocator, the tracker and the health checks read these;
# nothing recomputes its own version.
# ============================================================
DIAL = {
    # points off 100; >= 70 risk-on, 45-69 caution, < 45 stress
    "regime_stress": 35, "gex_negative": 20, "vix": [(30, 30), (25, 20), (20, 10)], "vix_backwardation": 15,
    "spx_below_200": 20, "spx_below_50": 5, "risk_on": 70, "caution": 45,
}
ALLOC_SPLIT_CAUTION = {"core": 0.60, "tactical": 0.15, "risky": 0.075, "cash": 0.175}
SECTOR = {"max_names_per_sector": 2, "max_sector_pct": 0.15,       # hard caps across tactical + held stocks + satellite
          "lead_bonus": 5, "sector_bonus": 3, "lag_penalty": 5}
DEALER = {"below_flip_size": 0.5, "wall_em": 1.0, "wall_penalty": 10, "putwall_stop_buffer": 0.01}


def _market_dial():
    """ONE MARKET DIAL for every engine: macro regime, SPX dealer gamma, VIX level and curve, SPX trend.
    Returns {score, state, parts:[{k, value, pts, why}]}; a missing input is named with 0 points, never guessed."""
    import os, json
    def rd(n):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, n + ".json")))
        except Exception:
            return {}
    ctx = _context_now()
    vt = rd("vix_term"); gex = rd("gex")
    parts, score = [], 100
    def part(k, value, pts, why):
        nonlocal score
        score -= pts; parts.append({"k": k, "value": value, "pts": -pts, "why": why})
    reg = ctx.get("regime")
    part("macro regime", reg, DIAL["regime_stress"] if reg in ALLOC["stress_regimes"] else 0,
         "a stress regime" if reg in ALLOC["stress_regimes"] else ("no regime on file" if not reg else "not a stress regime"))
    conf = ((gex.get("confidence") or {}).get("regime_sign") or "")
    gr = str(ctx.get("gex_regime") or "")
    neg = "neg" in gr.lower()
    part("SPX dealer gamma", gr or None, DIAL["gex_negative"] if (neg and conf != "INVALID") else 0,
         ("negative: dealers amplify moves" if neg else ("positive: dealers dampen moves" if gr else "no reading")) + (" (reading marked invalid, ignored)" if conf == "INVALID" else ""))
    vix = vt.get("spot") or ctx.get("vix")
    vp = next((p for lvl, p in DIAL["vix"] if vix and vix > lvl), 0)
    part("VIX", vix, vp, (f"{vix} \u2014 elevated" if vp else f"{vix} \u2014 calm") if vix else "no VIX on file")
    fut = vt.get("futures") or []
    back = len(fut) >= 2 and fut[0].get("value") and fut[-1].get("value") and fut[0]["value"] > fut[-1]["value"]
    part("VIX curve", "backwardation" if back else ("contango" if len(fut) >= 2 else None), DIAL["vix_backwardation"] if back else 0,
         "near-term fear above long-term: stress" if back else ("normal upward curve" if len(fut) >= 2 else "no curve on file"))
    s200, s50 = ctx.get("spx_vs_200d_pct"), ctx.get("spx_vs_50d_pct")
    part("SPX vs 200-day", s200, DIAL["spx_below_200"] if (s200 is not None and s200 < 0) else 0, "below its 200-day: a downtrend" if (s200 is not None and s200 < 0) else ("above its 200-day" if s200 is not None else "no SPX history"))
    part("SPX vs 50-day", s50, DIAL["spx_below_50"] if (s50 is not None and s50 < 0) else 0, "below its 50-day" if (s50 is not None and s50 < 0) else ("above its 50-day" if s50 is not None else "no SPX history"))
    score = max(0, min(100, score))
    state = "risk-on" if score >= DIAL["risk_on"] else ("caution" if score >= DIAL["caution"] else "stress")
    return {"score": score, "state": state, "parts": parts, "context": ctx}


def _sb_option_trades(status="open"):
    try:
        return _sb_get("option_trades", {"select": "*", "status": f"eq.{status}"}, limit=500) or []
    except Exception as e:
        print(f"[ledger] option_trades unreadable ({e})")
        return []


def _ledger():
    """ONE POSITION LEDGER: what you actually hold. Stocks from the trade book (trades.json, mirrored from Supabase
    trade_book), options from option_trades. Heat is Phoenix's one definition (risk to the stops over 1% of the
    account, cap 3R) for stocks; options count as max loss against the risky budget, kept apart because a max loss
    is a worst case, not a stop. Cool-off: the last RISK['cooloff_losses'] closed trades all losers and the last one
    under RISK['cooloff_days'] days ago."""
    from datetime import datetime, timedelta
    rows = _load_trades()
    try:
        uni = load_universe_from_csv() or {}
    except Exception:
        uni = {}
    # the account the heat is measured against: the trade's own account_size, else the book's balance (as _pk_portfolio)
    bal = None
    try:
        import os, json
        tj = json.load(open(os.path.join(OUTPUTS_DIR, "trades.json")))
        if isinstance(tj, dict):
            bal = tj.get("balance") or tj.get("account_size")
            if not bal:
                accts = tj.get("accounts")
                if isinstance(accts, dict):
                    bal = next((float(a.get("startingBalance") or a.get("starting_balance") or 0) for a in accts.values() if isinstance(a, dict) and (a.get("startingBalance") or a.get("starting_balance"))), None)
    except Exception:
        pass
    try:
        import os, json
        _gs = json.load(open(os.path.join(OUTPUTS_DIR, "group_strength.json"))).get("industries") or {}
    except Exception:
        _gs = {}
    stocks, heat, acct_seen = [], 0.0, None
    for t in _open_trades(rows):
        if str(t.get("type") or "").lower() == "option":
            continue
        try:
            entry = float(t.get("entry") or 0); stop = float(t.get("stop") or t.get("current_stop") or t.get("initial_stop") or 0); qty = float(t.get("qty") or 0)
        except Exception:
            continue
        acct = float(t.get("account_size") or 0) or (float(bal) if bal else None)
        acct_seen = acct_seen or acct
        risk = abs(entry - stop) * qty if (entry and stop and qty) else None
        # mandate ("managed") positions carry no trading stop: the app keeps them out of heat, and so does the ledger
        if risk and acct and not t.get("managed"):
            heat += risk / (acct * 0.01)
        u = uni.get(t.get("ticker")) or {}
        stocks.append({"t": t.get("ticker"), "qty": qty, "entry": entry or None, "stop": stop or None, "managed": bool(t.get("managed")),
                       "risk_usd": round(risk, 2) if (risk and not t.get("managed")) else None,
                       "value_usd": round(entry * qty, 2) if entry and qty else None, "sector": t.get("sector") or u.get("sector"),
                       "industry": t.get("industry") or u.get("industry"), "account": t.get("account"), "id": t.get("id"),
                       "industry_ok": (_gs.get(t.get("industry") or u.get("industry") or "") or {}).get("ok")})
    closed = [t for t in rows if str(t.get("status", "")).lower() in ("closed", "exited", "stopped") or t.get("exit_date")]
    closed.sort(key=lambda t: str(t.get("exit_date") or ""))
    def pnl(t):
        if t.get("pnl") is not None:
            return float(t["pnl"])
        try:
            return (float(t.get("exit_price") or t.get("exit")) - float(t.get("entry"))) * float(t.get("qty") or 1)
        except Exception:
            return None
    trail = 0
    for t in reversed(closed):
        p = pnl(t)
        if p is None:
            break
        if p < 0:
            trail += 1
        else:
            break
    last_exit = closed[-1].get("exit_date") if closed else None
    cool = None
    if trail >= RISK["cooloff_losses"] and last_exit:
        until = datetime.strptime(str(last_exit)[:10], "%Y-%m-%d").date() + timedelta(days=RISK["cooloff_days"])
        if datetime.utcnow().date() < until:
            cool = {"active": True, "until": str(until), "why": f"{trail} losing trades in a row; no new tactical names until {until}"}
    opts = []
    for r in _sb_option_trades("open"):
        b = r.get("body") or {}
        n = float(b.get("contracts") or 1)
        opts.append({"id": r["id"], "t": r["ticker"], "label": b.get("label"), "structure": b.get("structure"), "legs": b.get("legs"),
                     "expiry": b.get("expiry"), "credit": b.get("credit"), "contracts": n, "max_loss_usd": round(float(b.get("max_loss_usd") or 0) * n, 2),
                     "opened": b.get("opened"), "planned_exit_dte": b.get("planned_exit_dte"), "fees_1": b.get("fees_1")})
    return {"stocks": stocks, "heat_R": round(heat, 2), "heat_cap_R": RISK["max_heat_R"], "account_size_usd": acct_seen,
            "cooloff": cool or {"active": False, "trailing_losses": trail}, "options": opts,
            "options_max_loss_usd": round(sum(o["max_loss_usd"] for o in opts), 2)}


def _tactical_flags(c, dial, gs, mmrows, uni):
    """Per-candidate gates and adjustments for the tactical sleeve (Gabriel, 31 Oct: clear-cut cases are HARD
    gates, the rest ADJUST size and rank). Portfolio-level gates (heat, sectors, cool-off) are applied by the
    allocator as it fills the sleeve, because they depend on what has been picked so far."""
    u = uni.get(c["t"]) or {}
    sec = u.get("sector") or c.get("sector"); ind = c.get("industry") or u.get("industry")
    gi = ((gs.get("industries") or {}).get(ind or "") or {}); gsec = ((gs.get("sectors") or {}).get(sec or "") or {})
    mr = mmrows.get(c["t"]) or {}
    gates, notes, rank, size = [], [], float(c.get("score") or 0), 1.0
    stop = c["stop"]
    # sector and industry leadership: adjustments
    if gi.get("ok"):
        rank += SECTOR["lead_bonus"]; notes.append(f"industry leading (rank {gi.get('rank_m3')}/{gi.get('of')}, {gi.get('vs_spx_m1'):+.1f}% vs SPX over a month)" if gi.get("vs_spx_m1") is not None else "industry leading")
    elif gi:
        rank -= SECTOR["lag_penalty"]; notes.append(f"industry not leading (rank {gi.get('rank_m3')}/{gi.get('of')})")
    if gsec.get("ok"):
        rank += SECTOR["sector_bonus"]; notes.append(f"sector {sec} leading")
    # dealer levels
    if mr:
        flip, em, spot = mr.get("flip"), mr.get("em"), mr.get("spot") or c["entry"]
        below = flip is not None and spot is not None and spot < flip
        if below and dial["state"] == "stress":
            gates.append(f"below its gamma flip ({flip}) while the market dial is in stress")
        elif below:
            size *= DEALER["below_flip_size"]; notes.append(f"below its gamma flip ({flip}): half size \u2014 dealers amplify moves there")
        cw = mr.get("resist")
        if cw and em and spot and 0 <= (cw - spot) <= DEALER["wall_em"] * em:
            rank -= DEALER["wall_penalty"]; notes.append(f"call wall {cw} within one expected move above: capped upside")
        pw = mr.get("support")
        if pw and spot and stop < pw < spot:
            new_stop = round(pw * (1 - DEALER["putwall_stop_buffer"]), 2)
            if new_stop > stop:
                notes.append(f"stop raised to {new_stop}, just under the put wall {pw} (was {stop})"); stop = new_stop
    else:
        notes.append("no dealer levels (no option chain on file)")
    return {"sector": sec, "industry": ind, "industry_ok": gi.get("ok"), "sector_ok": gsec.get("ok"), "gates": gates, "notes": notes,
            "rank_score": round(rank, 1), "size_mult": size, "stop": stop,
            "dealer": ({"flip": mr.get("flip"), "call_wall": mr.get("resist"), "put_wall": mr.get("support"), "em": mr.get("em"), "regime": mr.get("regime")} if mr else None)}


def run_portfolios():
    """
    Gather the candidates for the proposed portfolios from every book, with the day's conditions:
      long-term   your confirmed Portfolio Builder portfolio (Supabase portfolios, owner G) as the core, else the
                  builder's Long Term template; plus the stock invest book's top names as a satellite
      swing       the stock trade book's passers (all six gates), with an entry at the last close and a stop
                  2 ATR below, sized later to 1% of the account at risk
      options     today's proposed list, with each trade's max loss, both EVs, cluster and the events it sits through
      split       Phoenix's split for today from the day score and the regime, with the reasons
    Writes outputs/phoenix_portfolios.json. The app allocates for €5k / €10k / €15k and your split.
    """
    import os, json
    from datetime import datetime
    def rd(n):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, n + ".json")))
        except Exception:
            return {}
    ds, macro, stocks, scr, dos, cal = rd("dayscore"), rd("macro"), rd("stocks"), rd("ic_screen"), rd("dossier"), rd("calendar")
    verdict = ds.get("verdict")
    regime = macro.get("regime")
    held = ((macro.get("explain") or {}).get("held_weeks") if isinstance(macro.get("explain"), dict) else None)
    dial = _market_dial()
    stress = dial["state"] == "stress"
    split = dict(ALLOC["split_stress"] if stress else (ALLOC_SPLIT_CAUTION if dial["state"] == "caution" else ALLOC["split_default"]))
    off = [p_ for p_ in dial["parts"] if p_["pts"]]
    reasons = [f"Market dial {dial['score']}/100 — {dial['state']}" + (": " + "; ".join(f"{p_['k']} {p_['why']} ({p_['pts']})" for p_ in off) if off else ": nothing on the dial is flashing") + ".",
               {"risk-on": "Full split: core 60%, tactical 20%, risky 10%, cash 10%.", "caution": "Caution split: tactical 15%, risky 7.5%, cash raised to 17.5%.",
                "stress": "Stress split: tactical 10%, risky 5%, cash 25%; names below their gamma flip are excluded."}[dial["state"]],
               "The split is set when the book is locked or reviewed; between reviews a move into stress is an exception that asks you to cut the trading parts."]
    # FX: USD per EUR
    try:
        fx, fx_src = _fx_usd_rates(); eurusd = float(fx.get("EUR") or 1.08)
    except Exception as e:
        eurusd, fx_src = FX_STATIC_FALLBACK.get("EUR", 1.08) if "FX_STATIC_FALLBACK" in globals() else 1.08, f"static ({e})"
    # long-term core: the confirmed builder portfolio
    core, core_src = [], None
    try:
        rows = _sb_get("portfolios", {"select": "name,confirmed,lines,updated_at", "owner": "eq.G", "order": "updated_at.desc"}, limit=20) or []
        pick = next((r for r in rows if r.get("confirmed") and r.get("lines")), None) or next((r for r in rows if r.get("lines")), None)
        if pick:
            core = [{"t": l.get("t") or l.get("ticker"), "w": float(l.get("w") if l.get("w") is not None else l.get("weight") or 0)} for l in pick["lines"]]
            core_src = f"Portfolio Builder: {pick.get('name')}" + (" (confirmed)" if pick.get("confirmed") else " (latest, not confirmed)")
    except Exception as e:
        print(f"[portfolios] builder portfolios unreadable ({e})")
    if not core:
        core = [{"t": "VWCE", "w": 0.60}, {"t": "SGLD", "w": 0.08}, {"t": "BTCE", "w": 0.07}]
        core_src = "the builder's Long Term template (no saved portfolio found)"
    core = [l for l in core if l["t"] and l["w"] > 0]
    tw = sum(l["w"] for l in core) or 1
    if tw > 1.0001:                                          # over-allocated: scale down
        core = [{"t": l["t"], "w": round(l["w"] / tw, 4)} for l in core]
    elif tw < 0.9999:                                        # the unallocated part of the saved portfolio stays as cash (XEON)
        core = [{"t": l["t"], "w": round(l["w"], 4)} for l in core] + [{"t": "XEON", "w": round(1 - tw, 4), "note": "unallocated in the saved portfolio, held as cash"}]
    try:
        _u = load_universe_from_csv() or {}
    except Exception:
        _u = {}
    sat = [{"t": c["ticker"], "name": c.get("name"), "score": c.get("invest_score"), "industry": c.get("industry"),
            "sector": (_u.get(c["ticker"]) or {}).get("sector"), "price": (c.get("levels") or {}).get("last")} for c in (stocks.get("invest_ranked") or [])[:5]]
    # tactical: trade-book passers, with the sector layer and dealer levels (gates + adjustments) and what you already hold
    D = dos.get("names") or {}
    gs = rd("group_strength"); mm = rd("mme_map")
    mmrows = {r["ticker"]: r for g in (mm.get("groups") or {}).values() for r in g}
    mmrows.update(mm.get("etf_rows") or {})
    try:
        uni = load_universe_from_csv() or {}
    except Exception:
        uni = {}
    ledger = _ledger()
    swing = []
    for c in (stocks.get("trade_ranked") or []):
        if not c.get("passer"):
            continue
        lv = c.get("levels") or {}; last = lv.get("last"); atr = c.get("atr14_pct") or lv.get("atr_pct")
        if not last or not atr:
            continue
        stop = round(last * (1 - ALLOC["tactical"]["atr_stop_mult"] * atr / 100), 2)
        dd = D.get(c["ticker"]) or {}
        row = {"t": c["ticker"], "name": c.get("name"), "industry": c.get("industry"), "score": c.get("trade_score"),
               "breakout": c.get("breakout"), "entry": last, "stop": stop, "stop_atr": stop, "atr_pct": atr, "resistance": lv.get("resistance"),
               "chart": (dd.get("chart") or {}).get("bias"), "patterns": [p.get("label") for p in dd.get("patterns") or []][:3]}
        row.update(_tactical_flags(row, dial, gs, mmrows, uni))
        swing.append(row)
        if len(swing) >= 15:
            break
    swing.sort(key=lambda r: -r["rank_score"])
    # options: the proposed list
    cl = {t: k for k, v in OPT_CLUSTER.items() for t in v}
    evs = [e for e in (cal.get("events") or []) if e.get("type") in ("FOMC", "CPI", "NFP")]
    opts = []
    for p in scr.get("proposed") or []:
        through = [f"{e['type']} {e['date'][5:]}" for e in evs if str(scr.get("date")) <= e["date"] <= str(p.get("exit_date"))]
        opts.append({"t": p["ticker"], "label": p.get("label"), "structure": p.get("structure"), "expiry": p.get("expiry"),
                     "expiry_type": p.get("expiry_type"), "exit_date": p.get("exit_date"), "max_loss_usd": p.get("max_loss_1"),
                     "credit": p.get("credit"), "ev_usd": p.get("ev_hv_1"), "ev_pct": p.get("ev_pct"), "ev_cons_usd": p.get("ev_cons_1"),
                     "ev_cons_pct": p.get("ev_cons_pct"), "ev_mkt_usd": p.get("ev_1"), "win": p.get("pop_hv"), "net_delta": p.get("net_delta"),
                     "spot": p.get("spot"), "bias": p.get("bias"), "cluster": cl.get(p["ticker"], "other: " + p["ticker"]), "events": through,
                     # smaller versions of the same view from the name's board (narrower wings, a different expiry), for
                     # accounts where the winner's max loss is too big: the allocator tries these before giving up on the name
                     "sized": {a: {"label": v.get("label"), "structure": v.get("structure"), "expiry": v.get("expiry"), "expiry_type": v.get("expiry_type"),
                                   "exit_date": v.get("exit_date"), "max_loss_usd": v.get("max_loss_1"), "credit": v.get("credit"), "ev_usd": v.get("ev_hv_1"),
                                   "ev_pct": v.get("ev_pct"), "ev_cons_usd": v.get("ev_cons_1"), "ev_cons_pct": v.get("ev_cons_pct"), "ev_mkt_usd": v.get("ev_1"),
                                   "win": v.get("pop_hv"), "net_delta": v.get("net_delta")} for a, v in (p.get("sized") or {}).items()},
                     "alts": [{"label": b.get("label"), "structure": b.get("structure"), "expiry": b.get("expiry"), "expiry_type": b.get("expiry_type"),
                               "exit_date": b.get("exit_date"), "max_loss_usd": b.get("max_loss_1"), "credit": b.get("credit"),
                               "ev_usd": b.get("ev_hv_1"), "ev_pct": b.get("ev_pct"), "ev_cons_usd": b.get("ev_cons_1"), "ev_cons_pct": b.get("ev_cons_pct"),
                               "ev_mkt_usd": b.get("ev_1"), "win": b.get("pop_hv"), "net_delta": b.get("net_delta")}
                              for b in sorted([b for b in (p.get("board") or []) if (b.get("max_loss_1") or 9e9) < (p.get("max_loss_1") or 0)
                                               and (b.get("ev_cons_pct") or -1) > 0 and b.get("label") != p.get("label")],
                                              key=lambda b: -(b.get("ev_cons_pct") or 0))[:4]]})
    out = {"asof": _now(), "date": scr.get("date") or str(datetime.utcnow().date()), "rules": ALLOC,
           "dial": dial, "ledger": ledger, "sector_rules": SECTOR, "dealer_rules": DEALER, "clusters": cl,
           "conditions": {"dayscore": ds.get("score"), "verdict": verdict, "regime": regime, "regime_held_weeks": held, "stress": stress, "dial_state": dial["state"], "dial_score": dial["score"],
                          "eurusd": round(eurusd, 4), "fx_src": fx_src},
           "split_auto": split, "split_reasons": reasons,
           "lt": {"core": core, "core_src": core_src, "satellite": sat}, "tactical": swing, "options": opts,
           "counts": {"core": len(core), "satellite": len(sat), "tactical": len(swing), "options": len(opts)}}
    write_json("phoenix_portfolios", out)
    print(f"[portfolios] regime {regime} · split {split} · core {len(core)} ({core_src}) · satellite {len(sat)} · tactical {len(swing)} · options {len(opts)} · EURUSD {eurusd:.4f} ({fx_src})")
    sb_heartbeat("portfolios", bool(core), f"regime {regime} · tactical {len(swing)} · options {len(opts)} · core {len(core)}")
    return out


def _pf_prices(tickers):
    """{ticker: (last close, yahoo symbol)} for US stocks and the builder's European ETFs. The builder's tickers carry
    no exchange, so each is tried as listed, then on Xetra (.DE), Milan (.MI), Amsterdam (.AS) and London (.L); the
    symbol that answers is remembered in outputs/pf_symbols.json so tomorrow asks once."""
    import os, json
    fp = os.path.join(OUTPUTS_DIR, "pf_symbols.json")
    try:
        known = json.load(open(fp))
    except Exception:
        known = {}
    out, todo = {}, []
    try:
        import yfinance as yf
    except Exception as e:
        print(f"[pf] yfinance unavailable ({e})"); return out
    def batch(syms):
        if not syms:
            return {}
        res = {}
        try:
            df = yf.download(list(syms), period="10d", interval="1d", auto_adjust=False, progress=False, group_by="column", threads=True)
            cl = df["Close"]
            for sy in syms:
                try:
                    col = cl[sy] if hasattr(cl, "columns") else cl
                    v = col.dropna()
                    if len(v):
                        res[sy] = float(v.values[-1])
                except Exception:
                    pass
        except Exception as e:
            print(f"[pf] price batch failed ({e})")
        return res
    first = {t: known.get(t, t) for t in tickers}
    got = batch(sorted(set(first.values())))
    for t, sy in first.items():
        if sy in got:
            out[t] = (got[sy], sy)
        else:
            todo.append(t)
    for suf in (".DE", ".MI", ".AS", ".L"):
        if not todo:
            break
        got = batch([t + suf for t in todo])
        rest = []
        for t in todo:
            if t + suf in got:
                out[t] = (got[t + suf], t + suf); known[t] = t + suf
            else:
                rest.append(t)
        todo = rest
    for t, (_, sy) in out.items():
        known[t] = sy
    try:
        json.dump(known, open(fp, "w"), indent=1, sort_keys=True)
    except Exception:
        pass
    return out


def _pf_ledger_marked(today):
    """The ledger with every open option trade marked on this morning's chains, and the option exceptions:
    the planned exit reached (close it), expiry passed, and the stop study's levels breached (noted, not acted on)."""
    led = _ledger(); led["exceptions"] = []
    ch = _ic_load_chains() or {}
    for o in led["options"]:
        try:
            from datetime import datetime as _d
            dte = (_d.strptime(str(o["expiry"])[:10], "%Y-%m-%d").date() - today).days
        except Exception:
            dte = None
        o["dte"] = dte
        c = (ch.get("names") or {}).get(o["t"]) or {}
        q = _ic_quotes(c.get("rows"), str(o.get("expiry"))[:10]) if c else {}
        try:
            L = {k: float(v) for k, v in (o.get("legs") or {}).items() if v is not None}
            m = _ic_mark(L, float(o.get("credit") or 0), float(o.get("fees_1") or 0), q, c.get("spot"), dte) if (q and dte is not None) else None
        except Exception:
            m = None
        o["mark_1"] = m; o["pnl_usd"] = round(m * o["contracts"], 2) if m is not None else None
        if dte is not None and dte <= 0:
            led["exceptions"].append({"kind": "option", "t": o["t"], "text": f"{o['t']} {o.get('label') or ''}: expiry reached — record the close"})
        elif dte is not None and o.get("planned_exit_dte") and dte <= int(o["planned_exit_dte"]):
            led["exceptions"].append({"kind": "option", "t": o["t"], "text": f"{o['t']} {o.get('label') or ''}: the planned exit ({o['planned_exit_dte']} days to expiry) is reached — close it, win or lose"
                                      + (f" (P&L about ${o['pnl_usd']:,.0f})" if o["pnl_usd"] is not None else "")})
        elif m is not None and o.get("credit") and m >= OPT_TAKE_PROFIT["act"] * (100.0 * float(o["credit"]) - float(o.get("fees_1") or 0)):
            mp = 100.0 * float(o["credit"]) - float(o.get("fees_1") or 0)
            led["exceptions"].append({"kind": "profit", "t": o["t"], "text": f"{o['t']} {o.get('label') or ''}: {m / mp * 100:.0f}% of its max profit is in (about ${m * o['contracts']:,.0f}) \u2014 take it: what is left is small and the risk is not"})
        elif m is not None and o.get("credit") and m >= OPT_TAKE_PROFIT["note"] * (100.0 * float(o["credit"]) - float(o.get("fees_1") or 0)):
            mp = 100.0 * float(o["credit"]) - float(o.get("fees_1") or 0)
            led["exceptions"].append({"kind": "option", "t": o["t"], "text": f"{o['t']}: {m / mp * 100:.0f}% of its max profit is in \u2014 consider closing; 70% is the take-profit level"})
        elif m is not None and o.get("max_loss_usd") and m * o["contracts"] <= -0.5 * o["max_loss_usd"]:
            led["exceptions"].append({"kind": "option", "t": o["t"], "text": f"{o['t']}: down half its max loss (the stop study's level) — your call; the test holds to the exit"})
    return led


def run_pf_track():
    """
    THE LOCKED BOOK, tracked every morning (31 Oct 2026). The book is what you locked on the Portfolios tab; it is
    reviewed on a calendar — tactical every ~3 months, core every ~6 — and between reviews only EXCEPTIONS act:
      stop      a tactical name closed below its stop: exit, do not wait for the review
      profit    a tactical name is up 4R or more: take some now; 2R or more is noted for the review
      risky     options budget plus crypto lines above the cap
      drift     a core line more than the band off its target (acted on at the core review, flagged before)
    On a review date it drafts the review: which tactical names to keep, which to replace and with what (the trade
    book's best names not held), where to take profit, and the core's rebalance back to target.
    Writes outputs/pf_book.json. No active book -> says so and does nothing else.
    """
    import os, json
    from datetime import datetime, date
    def rd(n):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, n + ".json")))
        except Exception:
            return {}
    try:
        rows = _sb_get("pf_books", {"select": "*", "status": "eq.active", "order": "id.desc"}, limit=1) or []
    except Exception as e:
        print(f"[pf] cannot read pf_books ({e})"); sb_heartbeat("pf_track", False, f"pf_books unreadable: {e}"); return None
    pfp = rd("phoenix_portfolios"); stocks = rd("stocks")
    today = datetime.utcnow().date()
    led = _pf_ledger_marked(today)
    if not rows:
        write_json("pf_book", {"asof": _now(), "date": str(today), "active": False, "ledger": led,
                               "exceptions": led["exceptions"],
                               "note": "No locked book. Lock a proposal on the Portfolios tab to start tracking it."})
        print(f"[pf] no active book · ledger: {len(led['stocks'])} stocks, {len(led['options'])} option trades, heat {led['heat_R']}R")
        sb_heartbeat("pf_track", True, f"no active book · {len(led['options'])} option trades"); return None
    B = rows[0]; P = B.get("positions") or {}
    fx = ((pfp.get("conditions") or {}).get("eurusd")) or 1.08
    core, tac, risky = P.get("core") or [], P.get("tactical") or [], P.get("risky") or {}
    px = _pf_prices([l["t"] for l in core if l.get("t") and l["t"] != "XEON"] + [x["t"] for x in tac])
    acct = float(B["account_eur"])
    exceptions, notes = [], []
    # the first morning after a lock fixes each core line's quantity at that close (the app knows amounts, not prices)
    filled = False
    for l in core:
        if l.get("t") and l["t"] != "XEON" and not l.get("qty") and l["t"] in px and l.get("eur"):
            last, sy = px[l["t"]]
            eu = sy.endswith((".DE", ".MI", ".AS", ".L"))
            l["qty"] = round(l["eur"] * (1.0 if eu else fx) / last, 4); l["entry"] = round(last, 4); l["entry_date"] = str(today); l["symbol"] = sy
            filled = True
    if filled:
        try:
            P["core"] = core
            _sb_write("PATCH", "pf_books", {"positions": P}, params={"id": f"eq.{B['id']}"})
            notes.append("core quantities fixed at this morning's closes (first run after the lock)")
        except Exception as e:
            notes.append(f"could not save core quantities: {e}")
    # tactical: P&L in R, stops, profit flags
    T = ALLOC["tactical"]
    tac_out = []
    for x in tac:
        last = (px.get(x["t"]) or (None, None))[0]
        r_usd = (x["entry"] - x["stop"]) * x["qty"]
        pnl_usd = (last - x["entry"]) * x["qty"] if last else None
        R = pnl_usd / r_usd if (pnl_usd is not None and r_usd > 0) else None
        st = "open"
        if last is not None and last < x["stop"]:
            st = "stop hit"; exceptions.append({"kind": "stop", "t": x["t"], "text": f"{x['t']} closed {last:.2f}, below its stop {x['stop']:.2f}: exit now, do not wait for the review"})
        elif R is not None and R >= T["profit_flag_R"]:
            exceptions.append({"kind": "profit", "t": x["t"], "text": f"{x['t']} is up {R:.1f}R: take part of it now and raise the stop"})
        elif R is not None and R >= T["profit_review_R"]:
            notes.append(f"{x['t']} is up {R:.1f}R \u2014 a profit-taking candidate at the review")
        tac_out.append(dict(x, last=last, pnl_eur=round(pnl_usd / fx, 2) if pnl_usd is not None else None, R=round(R, 2) if R is not None else None, state=st,
                            value_eur=round(last * x["qty"] / fx, 2) if last else None))
    # core: value and drift against target weights (EUR-listed ETFs priced in EUR; US satellite names in USD)
    core_out, core_val = [], 0.0
    for l in core:
        q = l.get("qty"); last = (px.get(l["t"]) or (None, None))[0]
        if l["t"] == "XEON" and not last:
            val = l.get("eur")
        elif q and last:
            ccy_usd = not (px.get(l["t"]) or (None, ""))[1].endswith((".DE", ".MI", ".AS", ".L"))
            val = q * last / (fx if ccy_usd else 1.0)
        else:
            val = l.get("eur")
        core_val += val or 0
        core_out.append(dict(l, last=last, value_eur=round(val, 2) if val is not None else None))
    tgt_core = sum(l.get("w_book", 0) for l in core) or 1
    for l in core_out:
        w_now = (l["value_eur"] or 0) / core_val if core_val else None
        w_tgt = (l.get("w_book") or 0) / tgt_core
        l["w_now"], l["w_target"] = (round(w_now, 4) if w_now is not None else None), round(w_tgt, 4)
        if w_now is not None and abs(w_now - w_tgt) > ALLOC["drift_band"]:
            notes.append(f"{l['t']} is {w_now*100:.0f}% of the core against {w_tgt*100:.0f}% \u2014 rebalance at the core review")
    # risky: options budget plus crypto
    crypto_eur = sum((l.get("value_eur") or 0) for l in core_out if l["t"] in ALLOC["crypto"])
    risky_eur = (risky.get("options_budget_eur") or 0) + crypto_eur
    if risky_eur > acct * ALLOC["risky_cap"]:
        exceptions.append({"kind": "risky", "t": "", "text": f"risky exposure {risky_eur:,.0f} \u20ac (options budget + crypto) is over {ALLOC['risky_cap']*100:.0f}% of the account"})
    # the market dial moved into stress since the lock: the one market exception
    dial_then = ((B.get("source") or {}).get("conditions") or {}).get("dial_state")
    dial_now = (pfp.get("dial") or {}).get("state")
    if dial_now == "stress" and dial_then and dial_then != "stress":
        exceptions.append({"kind": "market", "t": "", "text": f"the market dial moved into stress ({(pfp.get('dial') or {}).get('score')}/100) since the book was locked in {dial_then}: cut the tactical and risky parts to the stress split now"})
    # sector leadership and dealer levels on what you hold
    gs = rd("group_strength"); mm = rd("mme_map")
    mmrows = {r["ticker"]: r for g in (mm.get("groups") or {}).values() for r in g}; mmrows.update(mm.get("etf_rows") or {})
    try:
        uni = load_universe_from_csv() or {}
    except Exception:
        uni = {}
    for x in tac_out:
        u = uni.get(x["t"]) or {}; ind = u.get("industry"); gi = ((gs.get("industries") or {}).get(ind or "") or {})
        x["industry"], x["sector"], x["industry_ok"] = ind, u.get("sector"), gi.get("ok")
        mr = mmrows.get(x["t"]) or {}
        if mr:
            x["dealer"] = {"flip": mr.get("flip"), "call_wall": mr.get("resist"), "put_wall": mr.get("support"), "em": mr.get("em")}
        if gi and not gi.get("ok"):
            notes.append(f"{x['t']}: its industry ({ind}) is no longer leading — a replacement candidate at the review")
    exceptions += led["exceptions"]
    # reviews
    ntr = datetime.strptime(str(B["next_tactical_review"])[:10], "%Y-%m-%d").date()
    ncr = datetime.strptime(str(B["next_core_review"])[:10], "%Y-%m-%d").date()
    review = None
    if today >= ntr or today >= ncr:
        held = {x["t"] for x in tac}
        cands = [c for c in (pfp.get("tactical") or []) if c["t"] not in held]
        tr = {c["ticker"]: c for c in (stocks.get("trade_ranked") or [])}
        keep, drop = [], []
        for x in tac_out:
            c = tr.get(x["t"])
            if x["state"] == "stop hit":
                drop.append({"t": x["t"], "why": "stopped out"})
            elif x.get("industry_ok") is False:
                drop.append({"t": x["t"], "why": f"its industry ({x.get('industry')}) stopped leading"})
            elif not c or not c.get("passer"):
                drop.append({"t": x["t"], "why": "no longer passes the trade book's gates" + (f" (missing {c.get('missing_gate')})" if c else "")})
            else:
                keep.append({"t": x["t"], "why": f"still a passer (score {c.get('trade_score')})" + (f"; up {x['R']}R \u2014 consider taking half" if (x.get("R") or 0) >= T["profit_review_R"] else "")})
        review = {"tactical_due": today >= ntr, "core_due": today >= ncr, "keep": keep, "drop": drop,
                  "replace_with": [{"t": c["t"], "score": c.get("score"), "entry": c.get("entry"), "stop": c.get("stop")} for c in cands[:max(0, len(drop) + (T["max_positions"] - len(tac)))]],
                  "core_rebalance": [{"t": l["t"], "now": l["w_now"], "target": l["w_target"]} for l in core_out if l["w_now"] is not None and abs(l["w_now"] - l["w_target"]) > 0.005] if today >= ncr else [],
                  "how": "Lock a new book from today's proposal to act on this review; the core and its review date carry over unless the core review is due."}
    out = {"asof": _now(), "date": str(today), "active": True, "id": B["id"], "locked_on": B["locked_on"], "account_eur": acct, "split": B["split"],
           "next_tactical_review": str(ntr), "next_core_review": str(ncr), "days_to_tactical": (ntr - today).days, "days_to_core": (ncr - today).days,
           "core": core_out, "core_value_eur": round(core_val, 2), "tactical": tac_out,
           "risky": dict(risky, crypto_eur=round(crypto_eur, 2), total_eur=round(risky_eur, 2)),
           "exceptions": exceptions, "notes": notes, "review": review, "ledger": led, "dial": pfp.get("dial"),
           "priced": sorted(px), "unpriced": sorted(({l["t"] for l in core if l["t"] != "XEON"} | {x["t"] for x in tac}) - set(px))}
    write_json("pf_book", out)
    print(f"[pf] book #{B['id']} \u00b7 {len(exceptions)} exceptions \u00b7 tactical review in {(ntr - today).days}d \u00b7 core in {(ncr - today).days}d"
          + (f" \u00b7 unpriced {', '.join(out['unpriced'])}" if out["unpriced"] else ""))
    sb_heartbeat("pf_track", True, f"book {B['id']} \u00b7 exceptions {len(exceptions)} \u00b7 review in {(ntr - today).days}d")
    return out


def _ic_bs_greeks(S, K, T, iv, cp):
    """Black-Scholes value and greeks per share (zero rate): delta, gamma, theta per calendar day, vega per vol point."""
    from math import log, sqrt, exp, pi, erf
    if not (S and K and iv) or T <= 0:
        intr = max(S - K, 0) if cp == "C" else max(K - S, 0)
        return intr, ((1.0 if S > K else 0.0) if cp == "C" else (-1.0 if S < K else 0.0)), 0.0, 0.0, 0.0
    st = iv * sqrt(T); d1 = (log(S / K) + 0.5 * st * st) / st; d2 = d1 - st
    N = lambda x: 0.5 * (1 + erf(x / sqrt(2))); n = lambda x: exp(-0.5 * x * x) / sqrt(2 * pi)
    val = S * N(d1) - K * N(d2) if cp == "C" else K * N(-d2) - S * N(-d1)
    delta = N(d1) if cp == "C" else N(d1) - 1
    gamma = n(d1) / (S * st)
    theta = -S * n(d1) * iv / (2 * sqrt(T)) / 365.0
    vega = S * n(d1) * sqrt(T) / 100.0
    return val, delta, gamma, theta, vega


def _ic_position_read(legs, credit, fees_1, quotes, spot, dte):
    """Everything a daily mark records beyond the P&L, per contract (100 shares), from each leg's own IV:
      greeks   delta (shares), gamma (shares per $1), theta ($ per day the position earns), vega ($ per vol point)
      be       today's breakevens: where closing now would make zero, on a price grid +-40% with the IVs held
      iv       the average IV of the short legs
    A leg with no quote this morning -> None (the mark itself is then missing too)."""
    L = _ic_legs(legs)
    T = max(dte, 0) / 365.0
    q = {}
    for cp, K, sg in L:
        x = quotes.get((cp, K))
        if not x or not x[2]:
            return None
        q[(cp, K)] = x
    g = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    for cp, K, sg in L:
        _, dl, gm, th, vg = _ic_bs_greeks(spot, K, T, q[(cp, K)][2], cp)
        # the position holds +1 long, -1 short; greeks of the held position, per contract
        g["delta"] += sg * dl * 100; g["gamma"] += sg * gm * 100; g["theta"] += sg * th * 100; g["vega"] += sg * vg * 100
    def pnl_at(S):
        close = sum(-sg * _ic_bs_greeks(S, K, T, q[(cp, K)][2], cp)[0] for cp, K, sg in L)   # cost to buy back the shorts, sell the longs
        return (credit - close) * 100 - fees_1
    lo_, hi_ = spot * 0.6, spot * 1.4
    xs = [lo_ + (hi_ - lo_) * i / 400 for i in range(401)]
    ys = [pnl_at(x) for x in xs]
    cross = [xs[i] + (xs[i + 1] - xs[i]) * (0 - ys[i]) / (ys[i + 1] - ys[i]) for i in range(400) if (ys[i] < 0) != (ys[i + 1] < 0)]
    has_p = any(cp == "P" for cp, _, _ in L); has_c = any(cp == "C" for cp, _, _ in L)
    near = min(cross, key=lambda c: abs(c - spot)) if cross else None
    if (legs or {}).get("list"):       # butterflies and other multi-leg trades: breakevens either side of the price
        below = [c for c in cross if c <= spot]; above = [c for c in cross if c > spot]
        lo_b = max(below) if below else None; hi_b = min(above) if above else None
    elif has_p and not has_c:          # bull put: one breakeven, the line it must stay above (today it can sit above spot)
        lo_b, hi_b = near, None
    elif has_c and not has_p:          # bear call: the line it must stay below
        lo_b, hi_b = None, near
    else:
        below = [c for c in cross if c <= spot]; above = [c for c in cross if c > spot]
        lo_b = max(below) if below else None; hi_b = min(above) if above else None
    shorts = [q[(cp, K)][2] for cp, K, sg in L if sg < 0]
    return {"greeks": {k: round(v, 3) for k, v in g.items()},
            "be_lo": round(lo_b, 2) if lo_b else None, "be_hi": round(hi_b, 2) if hi_b else None,
            "iv_short": round(sum(shorts) / len(shorts), 4) if shorts else None}


# ---- 10 Nov 2026: measurement fixes (no rule changes) ----
# Real IBKR (Ireland) pricing for US options, one-lot combos: $0.65/contract with a $1.00 minimum applied to EACH
# leg of a combo, plus OCC clearing $0.025, CAT $0.0003 and the options regulatory fee (~$0.02) per contract.
# Charged on entry and on exit. Used for the forward test's accounting only; the tournament's EV keeps its
# November cost model so the rules being tested do not change mid-test.
IC_FEE_REAL = {"per_leg_side": 1.00 + 0.025 + 0.0003 + 0.02}


def _ic_fees_real(legs):
    n = sum(1 for k in ("long_put", "short_put", "short_call", "long_call") if (legs or {}).get(k) is not None)
    return round(n * 2 * IC_FEE_REAL["per_leg_side"], 2)


def _ic_mark_est(legs, credit, fees_1, quotes, spot, dte):
    """Like _ic_mark, but a leg with no quote is priced instead of failing: its IV is taken from the nearest quoted
    strikes of the same type (interpolated), its value from Black-Scholes, and its spread from the neighbours'
    relative spread (min $0.05). Returns (pnl, n_estimated_legs) or (None, 0) when nothing on that expiry quotes.
    Replaces the old 'broken' rule, which dropped trades from the test after three missing marks (10 Nov 2026)."""
    L = _ic_legs(legs)
    if not spot:
        return None, 0
    if dte <= 0:
        return _ic_mark(legs, credit, fees_1, quotes, spot, dte), 0
    T = dte / 365.0
    cost, est = 0.0, 0
    for cp, K, sg in L:
        q = quotes.get((cp, K))
        if q and q[1] > 0:
            mid, spr = (q[0] + q[1]) / 2, q[1] - q[0]
        else:
            same = sorted([(k2, v) for (c2, k2), v in quotes.items() if c2 == cp and v[2] and v[1] > 0], key=lambda x: abs(x[0] - K))
            if not same:
                same = sorted([(k2, v) for (c2, k2), v in quotes.items() if v[2] and v[1] > 0], key=lambda x: abs(x[0] - K))
            if not same:
                return None, 0
            near = same[:2]
            if len(near) == 2 and near[0][0] != near[1][0] and min(near[0][0], near[1][0]) <= K <= max(near[0][0], near[1][0]):
                (k1, v1), (k2, v2) = near
                iv = v1[2] + (v2[2] - v1[2]) * (K - k1) / (k2 - k1)
            else:
                iv = near[0][1][2]
            mid = _ic_bs_greeks(spot, K, T, iv, cp)[0]
            rel = [(v[1] - v[0]) / ((v[0] + v[1]) / 2) for _, v in near if (v[0] + v[1]) > 0]
            spr = max(0.05, mid * (sum(rel) / len(rel) if rel else 0.1))
            est += 1
        cost += -sg * mid + IC["slip"] * spr * abs(sg)
    return round((credit - cost) * 100 - fees_1, 2), est


def _ic_regime_today():
    """One row a day: what the market did and in which regime, stored beside the P&L so results can be read by
    regime (calm vs stress) instead of guessed. SPY's move, VIX, SPX realised vol (10 and 20 days) against VIX,
    the market dial, SPX dealer gamma, the macro regime."""
    import os, json, math
    ctx = _context_now()
    try:
        spx = json.load(open(os.path.join(OUTPUTS_DIR, "spx_daily.json")))
        closes = [float(b.get("c", b.get("close"))) for b in spx.get("bars") or [] if b.get("c", b.get("close")) is not None]
    except Exception:
        closes = []
    def rv(n):
        if len(closes) < n + 1:
            return None
        r = [math.log(closes[-i] / closes[-i - 1]) for i in range(1, n + 1)]
        m = sum(r) / n
        return round(math.sqrt(sum((x - m) ** 2 for x in r) / (n - 1)) * math.sqrt(252) * 100, 1)
    try:
        dial = _market_dial()
    except Exception:
        dial = {}
    vix = ctx.get("vix")
    rv10 = rv(10)
    curve = next((p.get("why") for p in dial.get("parts") or [] if "curve" in str(p.get("k", "")).lower()), None)
    return {"spx_close": ctx.get("spx_close"), "spx_move_pct": round((closes[-1] / closes[-2] - 1) * 100, 2) if len(closes) >= 2 else None,
            "vix": vix, "rv10": rv10, "rv20": rv(20), "rv_minus_vix": round(rv10 - float(vix), 1) if (rv10 is not None and vix) else None,
            "vix_curve": curve, "dial": dial.get("score"), "dial_state": dial.get("state"), "gex_regime": ctx.get("gex_regime"),
            "macro_regime": ctx.get("regime"), "spx_vs_50d_pct": ctx.get("spx_vs_50d_pct"),
            "label": ("stress" if (dial.get("state") == "stress" or (rv10 and vix and rv10 > float(vix))) else
                      ("calm" if (vix and float(vix) < 18 and dial.get("state") == "risk-on") else "normal"))}


def run_ic_recap():
    """
    THE FORWARD TEST, ADDED UP (31 Oct 2026). Every morning, from every trade's daily marks:
      daily     the book's mark-to-market each day and its change (what the open trades made or lost that day)
      periods   this week, last week, this month, last month: P&L change, exits realised, wins, best and worst
      edge      realised results grouped by what was known at entry (structure, chart read, IV/HV, dial, deltas,
                days to expiry, weekly/monthly, exit) with n, win rate, average, return on risk and the model's
                prediction beside it: where the edge is positive, where it is not, and how sure (n)
    Old-rule trades (role "winner") are left out. Writes outputs/ic_recap.json and one row per finished week and
    month to ic_recaps, which the weekly brief will read.
    """
    import os, json
    from datetime import datetime, timedelta, date
    try:
        rows = _sb_get("ic_forward", {"select": "id,opened,ticker,expiry,credit,max_loss_1,fees_1,entry_quotes,model,result,marks,status,role,structure,grp,iv_atm,hv"}, limit=20000) or []
    except Exception as e:
        print(f"[icrecap] cannot read ic_forward ({e})"); sb_heartbeat("ic_recap", False, str(e)); return None
    all_rows = [r for r in rows if r.get("role") in ("proposed", "calibration", "rules_b", "coach", "mine", "grenade", "coach_board")]
    rows = [r for r in all_rows if r.get("role") in ("proposed", "calibration")]
    # the daily regime row, stored beside the P&L (10 Nov 2026)
    regime_rows = []
    try:
        rg = _ic_regime_today()
        _sb_write("POST", "ic_regime", [{"d": str(datetime.utcnow().date()), "data": rg}], extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
        regime_rows = [{"d": x["d"], **(x.get("data") or {})} for x in (_sb_get("ic_regime", {"select": "d,data", "order": "d.desc"}, limit=60) or [])]
    except Exception as e:
        print(f"[icrecap] regime log not stored ({e})")
    today = datetime.utcnow().date()
    # 1. daily book: sum of each trade's latest mark per day, and the day-on-day change from the trades marked on both days
    by_day = {}
    for r in rows:
        prev = None
        for m in r.get("marks") or []:
            if m.get("pnl_1") is None or m.get("post_exit"):
                continue
            dd = by_day.setdefault(m["date"], {"mtm": 0.0, "chg": 0.0, "n": 0, "risk": 0.0})
            dd["mtm"] += m["pnl_1"]; dd["n"] += 1; dd["risk"] += float(r.get("max_loss_1") or 0)
            dd["chg"] += m["pnl_1"] - (prev if prev is not None else 0.0)    # day one: the whole mark (the entry cost)
            prev = m["pnl_1"]
    daily = [{"date": k, **{kk: round(vv, 2) for kk, vv in v.items()}} for k, v in sorted(by_day.items())]
    cum = 0.0
    for x in daily:
        cum += x["chg"]; x["cum"] = round(cum, 2)
    # 2. realised exits by the date they were reached
    real = []
    for r in rows:
        res = r.get("result") or {}; marks = r.get("marks") or []
        pe = _ic_planned_exit(r); best = str(pe) if pe is not None else None
        for x in _ic_row_exits(r):
            v = res.get(str(x))
            if v is None:
                continue
            m = next((m for m in marks if m.get("pnl_1") is not None and m.get("dte") is not None and m["dte"] <= x), None)
            real.append({"id": r["id"], "t": r["ticker"], "exit": x, "planned": str(x) == best, "pnl": float(v), "date": (m or {}).get("date"),
                         "risk": float(r.get("max_loss_1") or 0), "role": r.get("role"), "structure": r.get("structure") or "IC",
                         "pred": ((((r.get("model") or {}).get("ev") or {}).get((r.get("model") or {}).get("rank_measure") or "market") or {}).get(str(x)) or {}).get("ev_1")})
    def period(a, b, label):
        ds = [x for x in daily if a <= x["date"] <= b]
        rr = [x for x in real if x["planned"] and x["date"] and a <= x["date"] <= b]
        w = [x for x in rr if x["pnl"] > 0]
        out = {"label": label, "from": a, "to": b, "mtm_change": round(sum(x["chg"] for x in ds), 2), "days": len(ds),
               "exits": len(rr), "wins": len(w), "realised": round(sum(x["pnl"] for x in rr), 2),
               "risk_closed": round(sum(x["risk"] for x in rr), 2),
               "best": max(rr, key=lambda x: x["pnl"]) if rr else None, "worst": min(rr, key=lambda x: x["pnl"]) if rr else None,
               "by_role": {k: round(sum(x["pnl"] for x in rr if x["role"] == k), 2) for k in ("proposed", "calibration")},
               "by_structure": {k: round(sum(x["pnl"] for x in rr if x["structure"] == k), 2) for k in ("IC", "PCS", "CCS")},
               "open_at_end": next((x["n"] for x in reversed(daily) if x["date"] <= b), 0),
               "mtm_at_end": next((x["mtm"] for x in reversed(daily) if x["date"] <= b), 0)}
        for k in ("best", "worst"):
            if out[k]:
                out[k] = {"t": out[k]["t"], "pnl": out[k]["pnl"], "exit": out[k]["exit"]}
        return out
    mon = today - timedelta(days=today.weekday())
    m1 = today.replace(day=1); pm_end = m1 - timedelta(days=1); pm1 = pm_end.replace(day=1)
    periods = {"this_week": period(str(mon), str(today), "this week"),
               "last_week": period(str(mon - timedelta(days=7)), str(mon - timedelta(days=1)), "last week"),
               "this_month": period(str(m1), str(today), today.strftime("%B")),
               "last_month": period(str(pm1), str(pm_end), pm_end.strftime("%B"))}
    # 3. the edge, by what was known at entry (planned exit only; each trade once)
    def feat(r):
        M = r.get("model") or {}; D = M.get("deltas") or {}
        sd = [abs(D[k]) for k in ("short_put", "short_call") if D.get(k) is not None]
        ivhv = (float(r["iv_atm"]) / 100 / float(M["hv30s"])) if (r.get("iv_atm") and M.get("hv30s")) else None
        dte = M.get("dte_entry")
        ctx = M.get("context") or {}
        return {"structure": r.get("structure") or "IC", "role": r.get("role"), "chart read": M.get("bias") or "\u2014",
                "expiry": M.get("expiry_type") or "\u2014",
                "IV / HV": ("< 1.0" if ivhv < 1 else ("1.0\u20131.2" if ivhv < 1.2 else ("1.2\u20131.5" if ivhv < 1.5 else "\u2265 1.5"))) if ivhv else "\u2014",
                "short delta": ("25\u201330" if max(sd) < 0.30 else ("30\u201338" if max(sd) < 0.38 else "38\u201345")) if sd else "\u2014",
                "days at entry": ("\u2264 35" if dte <= 35 else ("36\u201360" if dte <= 60 else "> 60")) if dte else "\u2014",
                "market dial": ctx.get("dial_state") or "\u2014", "SPX dealer gamma": ctx.get("gex_regime") or "\u2014",
                "IV week-on-week": ("falling" if (M.get("iv30_wk") and M.get("iv30") and M["iv30"] < M["iv30_wk"]) else
                                    ("rising" if (M.get("iv30_wk") and M.get("iv30")) else "\u2014"))}
    planned = {}
    for x in real:
        if x["planned"]:
            planned[x["id"]] = x
    byid = {r["id"]: r for r in rows}
    edge = {}
    for tid, x in planned.items():
        for k, v in feat(byid[tid]).items():
            g = edge.setdefault(k, {}).setdefault(v, {"n": 0, "wins": 0, "pnl": 0.0, "risk": 0.0, "pred": 0.0, "np": 0})
            g["n"] += 1; g["wins"] += x["pnl"] > 0; g["pnl"] += x["pnl"]; g["risk"] += x["risk"]
            if x["pred"] is not None:
                g["pred"] += x["pred"]; g["np"] += 1
    for k, groups in edge.items():
        for v, g in groups.items():
            g.update({"win_rate": round(g["wins"] / g["n"], 3), "avg": round(g["pnl"] / g["n"], 2), "ror": round(g["pnl"] / g["risk"], 4) if g["risk"] else None,
                      "avg_pred": round(g["pred"] / g["np"], 2) if g["np"] else None,
                      "confidence": "too few" if g["n"] < 15 else ("some" if g["n"] < 40 else "solid")})
            g["pnl"] = round(g["pnl"], 2); g["risk"] = round(g["risk"], 2)
    # exits compared on the same trades: which exit pays
    exits_cmp = {}
    for x in real:
        e = exits_cmp.setdefault(str(x["exit"]), {"n": 0, "pnl": 0.0, "wins": 0})
        e["n"] += 1; e["pnl"] += x["pnl"]; e["wins"] += x["pnl"] > 0
    for e in exits_cmp.values():
        e["avg"] = round(e["pnl"] / e["n"], 2); e["win_rate"] = round(e["wins"] / e["n"], 3); e["pnl"] = round(e["pnl"], 2)
    closed_n = len(planned)
    # rule sets and the coach side by side: each trade once, at its planned exit, open marks shown too
    compare = {}
    for r in all_rows:
        g = compare.setdefault(r.get("role"), {"trades": 0, "open": 0, "closed": 0, "wins": 0, "pnl": 0.0, "risk": 0.0, "mtm": 0.0, "risk_open": 0.0})
        g["trades"] += 1
        pe = _ic_planned_exit(r); v = (r.get("result") or {}).get(str(pe)) if pe is not None else None
        if v is not None:
            g["closed"] += 1; g["wins"] += float(v) > 0; g["pnl"] += float(v); g["risk"] += float(r.get("max_loss_1") or 0)
        elif r.get("status") == "open":
            last = ((r.get("result") or {}).get("last") or {}).get("pnl_1")
            g["open"] += 1; g["mtm"] += float(last or 0); g["risk_open"] += float(r.get("max_loss_1") or 0)
    # each book three ways (10 Nov 2026): after all costs, without slippage, at the mid with no costs; and on its
    # unique bets (the first trade per name and structure), averaged as % of risk per trade so big trades do not dominate
    def _slip(r):
        try:
            return sum(0.25 * (float(v.get("ask") or 0) - float(v.get("bid") or 0)) * 100 for v in (r.get("entry_quotes") or {}).values())
        except Exception:
            return 0.0
    firsts = {}
    for r in sorted(all_rows, key=lambda r: (str(r.get("opened")), r.get("id") or 0)):
        firsts.setdefault((r.get("role"), r.get("ticker"), r.get("structure") or "IC"), r["id"])
    for role_, g in compare.items():
        sel = [r for r in all_rows if r.get("role") == role_ and r.get("status") == "open" and ((r.get("result") or {}).get("last") or {}).get("pnl_1") is not None]
        def agg(rs):
            if not rs:
                return None
            net = [float(r["result"]["last"]["pnl_1"]) for r in rs]; sl = [2 * _slip(r) for r in rs]; fe = [float(r.get("fees_1") or 0) for r in rs]
            ml = [float(r.get("max_loss_1") or 1) for r in rs]
            return {"n": len(rs), "net": round(sum(net), 2), "no_slip": round(sum(n_ + s_ for n_, s_ in zip(net, sl)), 2),
                    "mid": round(sum(n_ + s_ + f_ for n_, s_, f_ in zip(net, sl, fe)), 2),
                    "avg_net": round(sum(n_ / m_ for n_, m_ in zip(net, ml)) / len(rs), 4),
                    "avg_mid": round(sum((n_ + s_ + f_) / m_ for n_, s_, f_, m_ in zip(net, sl, fe, ml)) / len(rs), 4),
                    "up_net": sum(1 for x in net if x > 0), "up_mid": sum(1 for n_, s_, f_ in zip(net, sl, fe) if n_ + s_ + f_ > 0)}
        g["all3"] = agg(sel)
        g["unique3"] = agg([r for r in sel if firsts.get((r.get("role"), r.get("ticker"), r.get("structure") or "IC")) == r["id"]])
    for g in compare.values():
        g.update({"win_rate": round(g["wins"] / g["closed"], 3) if g["closed"] else None, "ror": round(g["pnl"] / g["risk"], 4) if g["risk"] else None,
                  "mtm_pct": round(g["mtm"] / g["risk_open"], 4) if g["risk_open"] else None, "pnl": round(g["pnl"], 2), "mtm": round(g["mtm"], 2)})
    out = {"asof": _now(), "date": str(today), "trades": len(rows), "open": sum(1 for r in rows if r.get("status") == "open"),
           "closed_planned": closed_n, "daily": daily[-120:], "periods": periods, "edge": edge, "exits": exits_cmp, "compare": compare,
           "regime": regime_rows[:30],
           "note": ("Edge groups need about 15 closed trades each before they mean anything, 40 to lean on."
                    if closed_n < 40 else "Groups marked 'solid' have 40+ closed trades.")}
    write_json("ic_recap", out)
    # one row per finished period for the brief: last week and last month are final once they are over
    try:
        rec = [{"period": "week", "start": periods["last_week"]["from"], "data": periods["last_week"]},
               {"period": "month", "start": periods["last_month"]["from"], "data": periods["last_month"]},
               {"period": "week_to_date", "start": periods["this_week"]["from"], "data": periods["this_week"]},
               {"period": "month_to_date", "start": periods["this_month"]["from"], "data": periods["this_month"]}]
        _sb_write("POST", "ic_recaps", rec, extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    except Exception as e:
        print(f"[icrecap] recap rows not stored ({e})")
    tw = periods["this_week"]
    print(f"[icrecap] {len(rows)} trades \u00b7 {out['open']} open \u00b7 {closed_n} closed at the planned exit \u00b7 week MTM {tw['mtm_change']:+.0f}$ \u00b7 realised {tw['realised']:+.0f}$")
    sb_heartbeat("ic_recap", True, f"{len(rows)} trades · week {tw['mtm_change']:+.0f}$ · month {periods['this_month']['mtm_change']:+.0f}$")
    return out


# ============================================================
# NEWS (1 Nov 2026): Finnhub company news for every single stock Phoenix follows, plus general market news.
# Headlines, source, link and time only — never article text. Tags are plain keyword rules you can read below.
# ============================================================
NEWS_TAGS = [
    ("earnings", ["earnings", "results", "eps", "quarterly", "q1 ", "q2 ", "q3 ", "q4 ", "beats", "misses", "revenue"]),
    ("guidance", ["guidance", "outlook", "forecast", "raises", "lowers", "cuts outlook", "reaffirm"]),
    ("upgrade", ["upgrade", "upgraded", "raised to buy", "outperform", "overweight", "price target raised", "raises price target"]),
    ("downgrade", ["downgrade", "downgraded", "cut to sell", "underperform", "underweight", "price target cut", "lowers price target"]),
    ("M&A", ["acquire", "acquisition", "merger", "takeover", "buyout", "to buy ", "deal to"]),
    ("legal", ["lawsuit", "sues", "probe", "investigation", "sec ", "doj", "antitrust", "fine", "settlement", "recall", "fda"]),
    ("insider", ["insider", "ceo sells", "ceo buys", "director buys", "stake"]),
    ("capital", ["buyback", "repurchase", "dividend", "offering", "secondary", "convertible"]),
]
NEWS_WEIGHT = {"downgrade": 3, "upgrade": 2, "guidance": 3, "earnings": 2, "M&A": 3, "legal": 3, "insider": 1, "capital": 1}


def _news_tags(h):
    hl = " " + (h or "").lower() + " "
    return [t for t, kws in NEWS_TAGS if any(k in hl for k in kws)]


# ---- turning articles into facts (1 Nov 2026): no headlines or links in the brief, only what happened ----
import re as _re_news
_FIRM = _re_news.compile(r"\b(?:at|by|from)\s+([A-Z][A-Za-z&]+(?: [A-Z][A-Za-z&]+){0,2})|([A-Z][A-Za-z&]+(?: [A-Z][A-Za-z&]+){0,2})\s+(?:upgrades|downgrades|raises|cuts|lowers|initiates|reiterates|boosts)\b")
_PT = _re_news.compile(r"(?:price target|PT|target)[^$\d]{0,30}\$?\s?(\d{1,5}(?:\.\d{1,2})?)", _re_news.I)
_BN = _re_news.compile(r"\$\s?(\d+(?:\.\d+)?)\s?(billion|bn|million|mn)", _re_news.I)
_FIRM_STOP = {"The", "A", "An", "Shares", "Stock", "Q1", "Q2", "Q3", "Q4", "Inc", "Corp", "Wall", "Street"}
MARKET_THEMES = [
    ("Fed & rates", ["fed ", "fomc", "powell", "rate hike", "rate cut", "interest rate", "treasury yield", "yields", "bond market"]),
    ("Inflation", ["inflation", "cpi", "pce", "prices rose", "price index"]),
    ("Jobs & growth", ["jobs", "payroll", "unemployment", "gdp", "recession", "jobless", "economy"]),
    ("Earnings season", ["earnings", "quarterly results", "guidance", "beats", "misses"]),
    ("Oil & energy", ["oil", "crude", "opec", "brent", "natural gas", "energy"]),
    ("War & geopolitics", ["war", "attack", "missile", "sanction", "tanker", "ceasefire", "military", "iran", "russia", "ukraine", "israel"]),
    ("China & trade", ["china", "tariff", "trade war", "beijing", "export control"]),
    ("Tech & AI", ["ai ", "artificial intelligence", "chip", "semiconductor", "nvidia", "data center"]),
    ("Crypto", ["bitcoin", "crypto", "ether", "stablecoin"]),
]


def _news_facts(text):
    """Facts from one article's headline + summary: analyst firm and direction, price targets, beat/miss,
    guidance raised/cut, deal size. Regex rules; anything it cannot read is simply not a fact."""
    t = text or ""; tl = t.lower()
    f = {}
    if any(k in tl for k in ("downgrade", "cut to sell", "to underperform", "to underweight")):
        f["analyst"] = "down"
    elif any(k in tl for k in ("upgrade", "to outperform", "to overweight", "to buy from")):
        f["analyst"] = "up"
    elif "initiat" in tl:
        f["analyst"] = "init"
    if f.get("analyst"):
        for m in _FIRM.finditer(t):
            name = (m.group(1) or m.group(2) or "").strip(" .")
            if name and name.split()[0] not in _FIRM_STOP and len(name) > 2:
                f["firm"] = name; break
    pts = [float(x) for x in _PT.findall(t) if 0 < float(x) < 100000]
    if pts:
        f["pt"] = pts[0]
        if any(k in tl for k in ("raises price target", "price target raised", "boosts price target", "lifts price target")):
            f["pt_dir"] = "up"
        elif any(k in tl for k in ("cuts price target", "lowers price target", "price target cut", "price target lowered")):
            f["pt_dir"] = "down"
    if any(k in tl for k in ("beats", "beat estimates", "tops estimates", "above estimates", "better-than-expected")):
        f["earnings"] = "beat"
    elif any(k in tl for k in ("misses", "missed estimates", "below estimates", "worse-than-expected", "falls short")):
        f["earnings"] = "miss"
    if any(k in tl for k in ("raises guidance", "raises outlook", "raises forecast", "lifts outlook", "boosts guidance", "raised its forecast")):
        f["guidance"] = "raised"
    elif any(k in tl for k in ("cuts guidance", "lowers guidance", "cuts outlook", "lowers outlook", "cuts forecast", "weak guidance", "disappointing guidance", "soft guidance")):
        f["guidance"] = "cut"
    if any(k in tl for k in ("acquire", "acquisition", "merger", "takeover", "buyout")):
        m = _BN.search(t)
        f["deal"] = (f"${m.group(1)} {m.group(2).lower().replace('bn', 'billion').replace('mn', 'million')}" if m else "a deal")
    if any(k in tl for k in ("lawsuit", "sues", "probe", "investigation", "antitrust", "recall", "fda rejects", "subpoena")):
        f["legal"] = True
    return f


def _news_condense(facts):
    """All of a name's article facts -> one short sentence of what happened, no headlines."""
    if not facts:
        return None
    parts = []
    g = [f["guidance"] for f in facts if f.get("guidance")]
    if g:
        parts.append("guidance " + ("raised" if g.count("raised") >= g.count("cut") else "cut"))
    e = [f["earnings"] for f in facts if f.get("earnings")]
    if e:
        parts.append("results " + ("beat estimates" if e.count("beat") >= e.count("miss") else "missed estimates"))
    for d_, word in (("down", "downgrade"), ("up", "upgrade"), ("init", "initiation")):
        a = [f for f in facts if f.get("analyst") == d_]
        if a:
            firms = list(dict.fromkeys(f["firm"] for f in a if f.get("firm")))[:3]
            parts.append(f"{len(a)} {word}{'s' if len(a) > 1 else ''}" + (f" ({', '.join(firms)})" if firms else ""))
    pts = [f for f in facts if f.get("pt") and f.get("pt_dir")]
    if pts:
        dirs = [f["pt_dir"] for f in pts]; vals = sorted(f["pt"] for f in pts)
        rng = f"${vals[0]:g}" if len(vals) == 1 or vals[0] == vals[-1] else f"${vals[0]:g}\u2013{vals[-1]:g}"
        parts.append(f"price targets {'raised' if dirs.count('up') >= dirs.count('down') else 'cut'} to {rng}")
    deals = [f["deal"] for f in facts if f.get("deal")]
    if deals:
        parts.append("M&A: " + next((d_ for d_ in deals if d_ != "a deal"), "a deal") + " reported")
    if any(f.get("legal") for f in facts):
        parts.append("a legal or regulatory matter in the news")
    return "; ".join(parts) if parts else None


def run_news():
    """
    One Finnhub call per single stock (company news, last 3 days) and one for general market news.
    Names: the options universe's stocks (ETFs have no company news), open stock trades, recorded option
    trades and the trade book's top passers. Free tier: 60 calls a minute, so calls are spaced ~1.1 s and a
    429 waits a minute once. Writes outputs/news.json; the dossier and the auto brief read it.
    """
    import os, json, time
    from datetime import datetime, timedelta
    key = os.environ.get("FINNHUB_API_KEY") or os.environ.get("FINNHUB_KEY") or os.environ.get("FINNHUB_TOKEN")
    if not key:
        print("[news] FINNHUB_API_KEY not set \u2014 no news today"); sb_heartbeat("news", False, "FINNHUB_API_KEY missing"); return None
    import requests
    today = datetime.utcnow().date(); frm = today - timedelta(days=3)
    names = set()
    try:
        u = json.load(open(os.path.join(OUTPUTS_DIR, "ic_universe.json"))).get("names") or {}
        names |= {t for t, v in u.items() if (v or {}).get("group") != "etf"}
    except Exception:
        pass
    try:
        names |= {t.get("ticker") for t in _open_trades() if t.get("ticker")}
    except Exception:
        pass
    try:
        names |= {r["ticker"] for r in _sb_option_trades("open")}
    except Exception:
        pass
    try:
        st = json.load(open(os.path.join(OUTPUTS_DIR, "stocks.json")))
        names |= {c["ticker"] for c in (st.get("trade_ranked") or []) if c.get("passer")}
    except Exception:
        pass
    names = sorted(t for t in names if t and "." not in t and t not in IC_UNIVERSE_DEFAULT.get("etf", []))
    calls, fails, out = 0, [], {}
    def get(path, params):
        nonlocal calls
        for attempt in (1, 2):
            calls += 1
            r = requests.get("https://finnhub.io/api/v1/" + path, params=dict(params, token=key), timeout=20)
            if r.status_code == 429 and attempt == 1:
                print("[news] rate limit hit \u2014 waiting 60 s"); time.sleep(61); continue
            r.raise_for_status()
            return r.json()
        return []
    def clean(items, n):
        seen, rows = set(), []
        for a in sorted(items or [], key=lambda a: -(a.get("datetime") or 0)):
            h = (a.get("headline") or "").strip()
            if not h or h.lower() in seen:
                continue
            seen.add(h.lower())
            tags = _news_tags(h)
            rows.append({"h": h[:220], "src": a.get("source"), "url": a.get("url"), "facts": _news_facts(h + ". " + (a.get("summary") or "")[:600]),
                         "t": datetime.utcfromtimestamp(a["datetime"]).strftime("%Y-%m-%d %H:%M") if a.get("datetime") else None,
                         "tags": tags, "w": sum(NEWS_WEIGHT.get(t, 0) for t in tags)})
            if len(rows) >= n:
                break
        return rows
    def themes(items):
        cnt = {}
        for a in items or []:
            tl = " " + ((a.get("headline") or "") + " " + (a.get("summary") or "")[:300]).lower() + " "
            for th, kws in MARKET_THEMES:
                if any(k in tl for k in kws):
                    cnt[th] = cnt.get(th, 0) + 1
        return sorted(cnt.items(), key=lambda x: -x[1])
    for tk in names:
        try:
            out[tk] = clean(get("company-news", {"symbol": tk, "from": str(frm), "to": str(today)}), 6)
        except Exception as e:
            fails.append(f"{tk}: {str(e)[:60]}")
        time.sleep(1.1)
    try:
        raw_m = get("news", {"category": "general"})
        market = clean(raw_m, 25); market_themes = themes(raw_m)
    except Exception as e:
        market = []; market_themes = []; fails.append(f"market: {str(e)[:60]}")
    condensed = {tk: _news_condense([a.get("facts") or {} for a in v]) for tk, v in out.items()}
    with_news = sum(1 for v in out.values() if v)
    doc = {"asof": _now(), "date": str(today), "source": "Finnhub (free tier)", "window_days": 3, "calls": calls,
           "names_asked": len(names), "names_with_news": with_news, "failed": fails[:30], "market": market, "names": out,
           "condensed": {k: v for k, v in condensed.items() if v}, "market_themes": market_themes,
           "tag_rules": {t: k for t, k in NEWS_TAGS}}
    write_json("news", doc)
    print(f"[news] {calls} calls \u00b7 {len(names)} names \u00b7 {with_news} with news in 3 days \u00b7 {len(market)} market headlines \u00b7 {len(fails)} failed")
    sb_heartbeat("news", not (len(fails) > len(names) / 2), f"{calls} calls \u00b7 {with_news}/{len(names)} names with news \u00b7 {len(fails)} failed")
    return doc


def run_auto_brief():
    """
    THE AUTO BRIEF (1 Nov 2026) — Phoenix's own daily brief, in the SAME shape as the 4am Claude brief
    (wire.json's parsed daily: recap "In five minutes", headline, standfirst, stance, market, macro, screener,
    positions, world, what changed, what would change this, on deck), so the two render identically and can be
    compared. No language model: moves come from Phoenix's prices, news is condensed to facts by rules
    (_news_facts / _news_condense) — what happened, never headlines or links.
    """
    import os, json
    from datetime import datetime, timedelta
    def rd(n):
        try:
            return json.load(open(os.path.join(OUTPUTS_DIR, n + ".json")))
        except Exception:
            return {}
    prev = rd("auto_brief")
    pf, book, dos, news, cal, scr, rc, hl, ds = (rd("phoenix_portfolios"), rd("pf_book"), rd("dossier"), rd("news"), rd("calendar"),
                                               rd("ic_screen"), rd("ic_recap"), rd("health"), rd("dayscore"))
    try:
        bars = (json.load(open(os.path.join("_work", "ic_bars.json"))).get("names")) or {}
    except Exception:
        bars = {}
    today = datetime.utcnow().date()
    D = dos.get("names") or {}; C = news.get("condensed") or {}
    dial = pf.get("dial") or {}; ctx = dial.get("context") or {}
    usd = lambda v: ("\u2212$" if (v or 0) < 0 else "+$") + f"{abs(v or 0):,.0f}"
    def chg(t):
        c = (bars.get(t) or {}).get("c") or []
        return (c[-1] / c[-2] - 1) * 100 if len(c) >= 2 and c[-2] else None
    def pc(v):
        return "\u2014" if v is None else f"{v:+.2f}%"
    def b(x):
        return f"<b>{x}</b>"
    # ---- the tape
    idx = [("S&P 500", "SPY"), ("Nasdaq 100", "QQQ"), ("Russell 2000", "IWM"), ("Dow", "DIA")]
    idx_m = [(n_, t, chg(t)) for n_, t in idx if chg(t) is not None]
    sectors = {"XLK": "technology", "XLF": "financials", "XLE": "energy", "XLV": "health care", "XLI": "industrials", "XLY": "consumer discretionary",
               "XLP": "staples", "XLU": "utilities", "XLB": "materials", "SMH": "semiconductors", "KRE": "regional banks", "XBI": "biotech"}
    sec_m = sorted([(sectors[t], t, chg(t)) for t in sectors if chg(t) is not None], key=lambda x: x[2])
    cross = [("Long Treasuries (TLT)", "TLT"), ("Gold (GLD)", "GLD"), ("Oil (USO)", "USO"), ("Bitcoin fund (IBIT)", "IBIT")]
    cross_m = [(n_, t, chg(t)) for n_, t in cross if chg(t) is not None]
    movers = sorted([(t, chg(t)) for t in bars if chg(t) is not None and t not in dict(idx).values() and t not in sectors],
                    key=lambda x: -abs(x[1]))[:6]
    vix = ctx.get("vix")
    # ---- recap: in five minutes
    items = []
    if idx_m:
        lead = max(idx_m, key=lambda x: abs(x[2]))
        txt = b(f"{lead[0]} {pc(lead[2])}.") + " " + ", ".join(f"{n_} {b(pc(v))}" for n_, t, v in idx_m if n_ != lead[0]) + "."
        if sec_m:
            txt += f" Strongest group {sec_m[-1][0]} {b(pc(sec_m[-1][2]))}, weakest {sec_m[0][0]} {b(pc(sec_m[0][2]))}."
        if vix:
            txt += f" VIX {b(vix)}."
        items.append({"tag": "1", "html": txt, "tone": "", "when": ""})
    if movers:
        lines = []
        for t, v in movers[:4]:
            why = C.get(t)
            lines.append(f"{b(t)} {pc(v)}" + (f" \u2014 {why}" if why else ""))
        items.append({"tag": str(len(items) + 1), "html": b("Biggest moves Phoenix follows:") + " " + "; ".join(lines) + ".", "tone": "", "when": ""})
    if cross_m:
        items.append({"tag": str(len(items) + 1), "html": b("Across assets:") + " " + ", ".join(f"{n_} {b(pc(v))}" for n_, t, v in cross_m) + ".", "tone": "", "when": ""})
    th = news.get("market_themes") or []
    if th:
        items.append({"tag": str(len(items) + 1), "html": b("What the market news was about:") + " " + ", ".join(f"{k} ({n_} stor{'ies' if n_ > 1 else 'y'})" for k, n_ in th[:4]) + ".", "tone": "", "when": ""})
    led = pf.get("ledger") or {}; exc = book.get("exceptions") or []
    _ns, _no = len(led.get("stocks") or []), len(led.get("options") or [])
    note = (f"{b(str(_ns) + ' stock position' + ('s' if _ns != 1 else ''))} and {b(str(_no) + ' option trade' + ('s' if _no != 1 else ''))} open; stock heat {b(str(led.get('heat_R', 0)) + 'R')} of {led.get('heat_cap_R', 3)}R. "
            + (f"{b(str(len(exc)) + ' thing' + ('s' if len(exc) != 1 else '') + ' to act on')}." if exc else "Nothing to act on."))
    # ---- headline and standfirst
    if idx_m:
        lead = max(idx_m, key=lambda x: abs(x[2]))
        headline = f"{lead[0]} {pc(lead[2])}" + (f": {sec_m[0][0]} weakest at {pc(sec_m[0][2])}" if sec_m and lead[2] < 0 else (f": {sec_m[-1][0]} strongest at {pc(sec_m[-1][2])}" if sec_m else ""))
    else:
        headline = f"Market dial {dial.get('score', 'n/a')}/100, {dial.get('state', 'unknown')}"
    standfirst = (f"The market dial reads {dial.get('score', 'n/a')}/100 ({dial.get('state', 'unknown')})"
                  + (": " + "; ".join(f"{p['k']} {p['why']}" for p in (dial.get("parts") or []) if p.get("pts")) if any(p.get("pts") for p in dial.get("parts") or []) else "")
                  + ". " + (("Act first: " + exc[0]["text"] + ".") if exc else "No position needs action today."))
    # ---- sections in the brief's order
    sp = pf.get("split_auto") or {}
    stance = {"kicker": "The stance", "title": {"risk-on": "Full risk budget", "caution": "Caution: smaller trading parts", "stress": "Stress: cut the trading parts"}.get(dial.get("state"), "Stance"),
              "note": f"New money splits core {sp.get('core', 0)*100:.0f}%, tactical {sp.get('tactical', 0)*100:.0f}%, risky {sp.get('risky', 0)*100:.0f}%, cash {sp.get('cash', 0)*100:.0f}%."
                      + (f" Day score {ds.get('score')} \u2014 {ds.get('verdict')}." if ds.get("score") is not None else "")}
    markets = {"kicker": "The market", "items": [{"tag": t, "html": f"{n_} {b(pc(v))}", "tone": "up" if v > 0 else "dn", "when": ""} for n_, t, v in idx_m] +
               [{"tag": t, "html": f"{n_} {b(pc(v))}", "tone": "up" if v > 0 else "dn", "when": ""} for n_, t, v in list(dict.fromkeys(sec_m[-2:][::-1] + sec_m[:2]))]}
    macro = {"kicker": "The macro", "note": "; ".join(x for x in [f"Regime {ctx.get('regime')}" if ctx.get("regime") else None,
                                                                 f"SPX {ctx.get('spx_vs_50d_pct'):+.1f}% vs its 50-day and {ctx.get('spx_vs_200d_pct'):+.1f}% vs its 200-day" if ctx.get("spx_vs_50d_pct") is not None and ctx.get("spx_vs_200d_pct") is not None else None,
                                                                 f"SPX dealer gamma {ctx.get('gex_regime')}" if ctx.get("gex_regime") else None,
                                                                 f"VIX {vix}" if vix else None] if x) + "."}
    held = [s_["t"] for s_ in led.get("stocks") or []] + [o["t"] for o in led.get("options") or []]
    pos_items = []
    for t in dict.fromkeys(held):
        d = D.get(t) or {}; dl = d.get("dealer") or {}; px = (d.get("price") or {}).get("close")
        bits = [f"{pc(chg(t))} on the day" if chg(t) is not None else None,
                f"chart {d['chart']['bias']}" if (d.get("chart") or {}).get("bias") else None,
                f"below its gamma flip {dl['flip']}" if dl.get("flip") and px and px < dl["flip"] else None,
                C.get(t)]
        pos_items.append({"tag": t, "ticker": t, "html": "; ".join(x for x in bits if x) or "no change of note", "tone": "", "when": ""})
    positions = {"kicker": "Your positions", "note": note + (" " + " ".join(e["text"] + "." for e in exc) if exc else ""), "items": pos_items}
    prop = (scr.get("proposed") or [])[:3]; tac = [c for c in pf.get("tactical") or [] if not c.get("gates")][:3]
    screener = {"kicker": "The screener", "items":
                [{"tag": "OPT", "ticker": p["ticker"], "html": f"{b(p['ticker'])} {p.get('label')} \u2014 EV {p.get('ev_pct', 0)*100:.1f}%" + (f", {p['ev_cons_pct']*100:.1f}% at the conservative vol" if p.get("ev_cons_pct") is not None else "") + (f"; news: {C[p['ticker']]}" if C.get(p["ticker"]) else ""), "tone": "", "when": ""} for p in prop] +
                [{"tag": "TAC", "ticker": c["t"], "html": f"{b(c['t'])} rank {c.get('rank_score')}" + (f" \u2014 {'; '.join((c.get('notes') or [])[:2])}" if c.get("notes") else "") + (f"; news: {C[c['t']]}" if C.get(c["t"]) else ""), "tone": "", "when": ""} for c in tac]}
    world = {"kicker": "The world", "note": ("Most-covered themes in today's market news: " + ", ".join(f"{k} ({n_})" for k, n_ in th[:6]) + ".") if th else "No market news on file."}
    # what changed since the last auto brief
    ch_items = []
    pd = (prev.get("_state") or {})
    if pd.get("dial") is not None and dial.get("score") is not None and pd["dial"] != dial["score"]:
        ch_items.append({"tag": "DIAL", "html": f"Market dial {pd['dial']} \u2192 {b(dial['score'])} ({dial.get('state')})", "tone": "", "when": ""})
    newp = sorted({p["ticker"] for p in scr.get("proposed") or []} - set(pd.get("proposed") or []))
    if newp:
        ch_items.append({"tag": "NEW", "html": "New on the options list: " + ", ".join(newp[:8]), "tone": "", "when": ""})
    gone = sorted(set(pd.get("proposed") or []) - {p["ticker"] for p in scr.get("proposed") or []})
    if gone:
        ch_items.append({"tag": "OFF", "html": "Off the options list: " + ", ".join(gone[:8]), "tone": "", "when": ""})
    P = rc.get("periods") or {}
    if rc:
        ch_items.append({"tag": "TEST", "html": f"Options forward test: this week {b(usd(P.get('this_week', {}).get('mtm_change')))}, this month {b(usd(P.get('this_month', {}).get('mtm_change')))}; {rc.get('closed_planned', 0)} closed at plan.", "tone": "", "when": ""})
    changed = {"kicker": "What changed", "items": ch_items} if ch_items else None
    nxt = "caution" if dial.get("state") == "risk-on" else ("stress" if dial.get("state") == "caution" else "caution")
    invalidation = {"kicker": "What would change this", "note": f"The dial moving into {nxt} (risk-on \u2265 70, caution 45\u201369, stress < 45). Inputs: macro regime, SPX dealer gamma, VIX level and curve, SPX against its 50- and 200-day."}
    ev = [e for e in cal.get("events") or [] if str(today) <= e.get("date", "") <= str(today + timedelta(days=7)) and e.get("type") != "OPEX"]
    watch = set(held) | {p["ticker"] for p in scr.get("proposed") or []}
    earn = sorted([(((D.get(t) or {}).get("earnings") or {}).get("date"), t) for t in watch if ((D.get(t) or {}).get("earnings") or {}).get("date")
                   and str(today) <= ((D.get(t) or {}).get("earnings") or {}).get("date") <= str(today + timedelta(days=14))])
    ondeck = "; ".join([f"{datetime.strptime(e['date'], '%Y-%m-%d').strftime('%a %d %b')} {e.get('label')}" for e in ev] +
                       [f"{t} earnings {datetime.strptime(d_, '%Y-%m-%d').strftime('%d %b')}" for d_, t in earn]) or "No macro events or earnings on your names in the next week."
    doc = {"asof": _now(), "date": str(today), "parser": "phoenix-auto", "headline": headline, "standfirst": standfirst,
           "recap": {"note": note, "items": items, "right": "auto"},
           "stance": stance, "markets": markets, "macro": macro, "screener": screener, "positions": positions,
           "world": world, "changed": changed, "invalidation": invalidation, "ondeck": ondeck,
           "sources": {"prices": "Yahoo daily bars (Phoenix)", "news": f"{news.get('source', 'Finnhub')}, {news.get('names_with_news', 0)} names with news, condensed by rules",
                       "data": "dossier, market dial, ledger, locked book, options screen, forward-test recap"},
           "_state": {"dial": dial.get("score"), "proposed": sorted({p["ticker"] for p in scr.get("proposed") or []})}}
    write_json("auto_brief", doc)
    print(f"[autobrief] {headline}")
    sb_heartbeat("auto_brief", True, headline[:120])
    return doc


IC_STOPS = {"sl50": ("half the max loss", lambda r: -0.5 * float(r["max_loss_1"])),
            "slcr": ("a loss equal to the credit", lambda r: -100.0 * float(r["credit"])),
            # 6 Dec 2026 (Gabriel): tighter and wider stops tracked beside them, for the Condor v1 stop decision
            "sl30": ("30% of the max loss", lambda r: -0.30 * float(r["max_loss_1"])),
            "sl40": ("40% of the max loss", lambda r: -0.40 * float(r["max_loss_1"])),
            "sl67": ("two thirds of the max loss", lambda r: -(2.0 / 3.0) * float(r["max_loss_1"]))}
# take-profit variants (3 Nov 2026): close at the first mark at or above the level
# 5 Nov 2026: +70% added (Gabriel): the closer a credit trade is to max profit, the less is left to earn against the
# full max loss still at risk, so many traders close early; the study says which level pays on our trades
IC_TAKES = {"tp50": ("half the max profit", lambda r: 0.5 * (100.0 * float(r["credit"]) - float(r.get("fees_1") or 0))),
            "tp70": ("70% of the max profit", lambda r: 0.7 * (100.0 * float(r["credit"]) - float(r.get("fees_1") or 0)))}
# 5 Nov 2026: the share of max profit at which a REAL option trade (the option book) raises a take-profit exception
OPT_TAKE_PROFIT = {"note": 0.5, "act": 0.7}


def _ic_valid_exits(dte_entry):
    """The exits a trade opened dte_entry days from expiry can use: at least IC['min_hold_days'] after entry."""
    if dte_entry is None:
        return list(IC["exits"])
    return [x for x in IC["exits"] if x <= dte_entry - IC.get("min_hold_days", 7)]


def _ic_dte_entry(row):
    """Days to expiry when the trade was opened: from the model, else from the opened and expiry dates."""
    from datetime import datetime
    m = (row.get("model") or {}).get("dte_entry")
    if m is not None:
        return int(m)
    try:
        return (datetime.strptime(str(row["expiry"])[:10], "%Y-%m-%d") - datetime.strptime(str(row["opened"])[:10], "%Y-%m-%d")).days
    except Exception:
        return None


def _ic_row_exits(row):
    """A row's exits: its own list when it has one (a coach trade exits on the coach's day), else the live exits
    that respect the minimum hold."""
    own = (row.get("model") or {}).get("exits")
    if own:
        return [int(x) for x in own]
    return _ic_valid_exits(_ic_dte_entry(row))


def _ic_planned_exit(row):
    """The exit a trade is judged at: the model's best exit if it respects the minimum hold, else the earliest
    valid one (the longest hold-to-date still allowed); None when no exit is valid."""
    v = _ic_row_exits(row)
    b = (row.get("model") or {}).get("best_exit_dte")
    if b is not None and int(b) in v:
        return int(b)
    return max(v) if v else None


def _ic_stop_results(row, marks, res):
    """THE STOP-LOSS VARIANTS, side by side (31 Oct 2026, Gabriel). The trade itself runs to its planned exits;
    these answer "what if we had stopped out". Read from the same daily marks: the first mark at or below the
    stop level closes the variant at that mark's P&L (a daily check, so a gap past the level is taken in full,
    as a real stop would be). At each exit the variant shows the stop P&L if it fired first, else the held result.
      sl50   stop at -50% of the max loss
      slcr   stop at a loss equal to the credit received
      tp50   take profit at +50% of the max profit (credit less fees), the first mark at or above it
      tp70   take profit at +70% of the max profit
    Only exits that respect the minimum hold count.
    Debit trades (butterflies, credit < 0) are left out: their levels are defined on a credit."""
    out = {}
    if float(row.get("credit") or 0) <= 0 or (row.get("legs") or {}).get("list"):
        return out
    exit_at = {}
    vx = _ic_row_exits(row)
    for i, m in enumerate(marks):
        if m.get("post_exit"):
            continue
        for x in vx:
            if str(x) not in exit_at and m.get("pnl_1") is not None and m.get("dte") is not None and m["dte"] <= x:
                exit_at[str(x)] = i
    live = [(i, m) for i, m in enumerate(marks) if m.get("pnl_1") is not None and not m.get("post_exit")]
    for key, (_, lvl), side in [(k, v, "stop") for k, v in IC_STOPS.items()] + [(k, v, "take") for k, v in IC_TAKES.items()]:
        try:
            thr = lvl(row)
        except Exception:
            continue
        hit = next(((i, m) for i, m in live if (m["pnl_1"] <= thr if side == "stop" else m["pnl_1"] >= thr)), None)
        v = {"level": round(thr, 2), "kind": side, "stopped": ({"date": hit[1]["date"], "dte": hit[1]["dte"], "pnl_1": hit[1]["pnl_1"]} if hit else None)}
        for x in vx:
            if str(x) in res and str(x) in exit_at:
                v[str(x)] = hit[1]["pnl_1"] if (hit and hit[0] <= exit_at[str(x)]) else res[str(x)]
        out[key] = v
    return out


IC_FORWARD_LAST_OPEN = "2026-11-30"   # last morning run that opens options forward-test trades (Gabriel, 18 Nov 2026)


# ============================================================
# CONDOR STRATEGY v1 (6 Dec 2026, Gabriel): a separate forward-test arm built from the MacroDozer / Juri
# Tuesday Target method ("Phoenix Condor Strategy v1 — for approval"). Few, filtered iron condors: sell
# inflated implied vol after a shock, mostly ETFs, one short strike at the money on the side we lean towards,
# equal wings, credit about half the wing, close well before expiry. Runs beside the old arms (which stopped
# opening on 30 Nov) and is judged on its own after 20 closed trades.
# Open decisions in the doc taken at the recommended defaults until Gabriel ticks them: ETFs plus a fixed megacap
# list, short strike at the money, take profit at 25% of the credit, no delta hedge, start now.
# ============================================================
CONDOR_V1 = {
    "etf": ["SPY", "QQQ", "IWM", "DIA", "EFA", "EWZ", "EWY", "FXI", "KWEB", "GLD", "SLV", "GDX", "USO", "XLE", "XLF",
            "XLU", "XLK", "SMH", "XBI", "IYR", "TLT", "IEF", "IBIT"],
    # single stocks: the original MME tickers only (Gabriel, 6 Dec 2026) — Elliott's GEX seed, ETFs left out
    "stock": ["AAPL", "ALAB", "AMD", "AMZN", "ARM", "AVGO", "CRWD", "GOOG", "HOOD", "IBM", "INTC", "LRCX", "META",
              "DELL", "MRVL", "MSFT", "MU", "NVDA", "ORCL", "PLTR", "QCOM", "SNDK", "SNOW", "SOFI", "TSLA", "SPCX"],
    # one open condor per sector or theme
    "sector": {"SPY": "us_index", "QQQ": "us_index", "IWM": "us_index", "DIA": "us_index", "EFA": "intl_dev",
               "EWZ": "brazil", "EWY": "korea", "FXI": "china", "KWEB": "china", "GLD": "gold", "GDX": "gold",
               "SLV": "silver", "USO": "energy", "XLE": "energy", "XLF": "financials", "HOOD": "fintech", "SOFI": "fintech",
               "XLU": "utilities", "XLK": "tech", "SMH": "semis", "AAPL": "hardware", "DELL": "hardware",
               "MSFT": "software", "IBM": "software", "ORCL": "software", "CRWD": "software", "PLTR": "software", "SNOW": "software",
               "GOOG": "internet", "META": "internet", "AMZN": "internet", "TSLA": "autos", "SPCX": "space",
               "ALAB": "semis", "AMD": "semis", "ARM": "semis", "AVGO": "semis", "INTC": "semis", "LRCX": "semis",
               "MRVL": "semis", "MU": "semis", "NVDA": "semis", "QCOM": "semis", "SNDK": "semis", "XBI": "biotech", "IYR": "real_estate",
               "TLT": "rates", "IEF": "rates", "IBIT": "crypto"},
    "decide_weekday": 2,          # the Wednesday morning run = Tuesday's close (Juri's Tuesday Target rhythm)
    "start": "2026-12-10",        # first run on the first daily run after upload (moved from 7 Dec: the 6 Dec build was not uploaded until 9 Dec), then Wednesdays
    "iv_max": 0.50, "dte": (35, 60), "exit_dte": 18, "tp_frac": 0.25,
    # STOP at half the max loss (Gabriel, 6 Dec 2026; the doc had two thirds). 30%, 40% and 67% are kept as what-if
    # variants on every row (IC_STOPS sl30 / sl40 / sl67) so the test can say afterwards which level paid
    "stop_frac": 0.50,
    "credit_wing": (0.45, 0.60), "atm_em": 0.15, "far_em": (0.4, 0.8), "walls_em": 1.0,
    "wing_pct": {"etf": (0.05, 0.08), "stock": (0.08, 0.12)},
    "max_leg_spread": 0.10, "min_oi": 500,
    # the shock: IV up >= 30% from its 20-day low, or a week's move >= 1.5 expected moves, inside the last 15 sessions
    "shock_lookback": 15, "shock_iv_rise": 0.30, "shock_em_week": 1.5,
    # calming: >= 30% of the shock move retraced, a 40/50 EMA cross in the last 60 sessions, IV rank still >= 50
    "retrace": 0.30, "ema_cross_lookback": 60, "ivr_min": 50, "ivr_min_days": 20,
    "cover_min": 1.1, "pop_min": 0.45,
    "per_week": 2, "per_expiry": 4, "max_open": 6, "max_same_lean": 4, "per_sector": 1,
    "bull_stock_iv_max": 0.40,
    # UNIVERSE (10 Dec 2026, Gabriel): every name Phoenix has a fresh option chain for, not only the lists above.
    # The lists stay as the core; the rest of the day's chain set is added on top (etf/stock from the chain's group).
    "universe_all": True,
    # sectors for the names outside the core lists (one open condor per sector); anything unmapped is its own sector
    "sector_extra": {"DIA": "us_index", "EEM": "em", "EFA": "intl_dev", "HYG": "credit", "LQD": "credit",
                     "KRE": "financials", "XLV": "healthcare", "XLI": "industrials", "XLY": "consumer_disc",
                     "XLP": "staples", "XLB": "materials", "SOXX": "semis", "IGV": "software", "ARKK": "growth",
                     "JPM": "financials", "BAC": "financials", "WFC": "financials", "C": "financials", "GS": "financials",
                     "MS": "financials", "V": "payments", "MA": "payments", "AXP": "payments", "PYPL": "payments",
                     "COIN": "crypto", "XOM": "energy", "CVX": "energy", "OXY": "energy", "COP": "energy", "SLB": "energy",
                     "VLO": "energy", "MPC": "energy", "FRO": "shipping", "UNH": "healthcare", "LLY": "pharma",
                     "JNJ": "pharma", "PFE": "pharma", "MRK": "pharma", "ABBV": "pharma", "KO": "staples", "PEP": "staples",
                     "PG": "staples", "PM": "staples", "WMT": "retail", "COST": "retail", "TGT": "retail", "HD": "retail",
                     "LOW": "retail", "TJX": "retail", "MCD": "restaurants", "SBUX": "restaurants", "NKE": "consumer_disc",
                     "DIS": "media", "NFLX": "media", "CRM": "software", "ADBE": "software", "NOW": "software",
                     "CSCO": "hardware", "BA": "aerospace", "RTX": "aerospace", "CAT": "industrials", "DE": "industrials",
                     "GE": "aerospace", "GEV": "power", "CEG": "power", "UBER": "internet", "ABNB": "internet",
                     "SHOP": "internet", "TER": "semis", "TXN": "semis", "TMUS": "telecom", "VZ": "telecom",
                     "NEE": "utilities", "SO": "utilities", "DUK": "utilities", "NEM": "gold", "FCX": "materials",
                     "LIN": "materials", "SHW": "materials", "ECL": "materials"},
    "size_note": "1.5% of the account at max loss (tracked per contract)",
}


def _cv1_ema(xs, n):
    k = 2.0 / (n + 1); out = []
    e = None
    for x in xs:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def _cv1_gates_name(tk, C, ivs, iv30, today):
    """The shock and calming gates for one name. C: daily closes (oldest first), ivs: [(date, iv30)] oldest first.
    Returns (ok, detail, reason)."""
    import math
    P = CONDOR_V1
    det = {}
    if len(C) < 60:
        return False, det, "under 60 sessions of price history"
    lb = P["shock_lookback"]
    # price shock: any 5-session move >= 1.5 x the 5-day expected move at today's implied vol
    em5 = iv30 * math.sqrt(5 / 365.0)
    wk = [abs(C[j] / C[j - 5] - 1) for j in range(len(C) - lb, len(C)) if j >= 5 and C[j - 5] > 0]
    det["max_week_move_em"] = round(max(wk) / em5, 2) if wk and em5 else None
    shock_px = bool(wk) and max(wk) >= P["shock_em_week"] * em5
    # vol shock: IV >= 1.3 x its 20-day low on any of the last 15 recorded days
    v = [x for _, x in ivs]
    rise = None
    for i in range(max(0, len(v) - lb), len(v)):
        lo = min(v[max(0, i - 20):i]) if i > 0 else None
        if lo:
            r = v[i] / lo - 1
            rise = r if rise is None else max(rise, r)
    det["iv_rise"] = round(rise, 3) if rise is not None else None
    shock_iv = rise is not None and rise >= P["shock_iv_rise"]
    det["shock"] = ("price" if shock_px else "") + ("+iv" if shock_iv else "")
    if not (shock_px or shock_iv):
        return False, det, "no shock in the last 15 sessions"
    # retracement of the shock move: the more recent of the 40-session high and low is the shock's extreme
    W = C[-40:]
    ih, il = max(range(len(W)), key=lambda i: W[i]), min(range(len(W)), key=lambda i: W[i])
    if il > ih:                                            # down shock: from the high before the low
        top = max(W[:il + 1]); move = top - W[il]; ret = (C[-1] - W[il]) / move if move else 0; det["shock_dir"] = "down"
    else:                                                  # up shock
        bot = min(W[:ih + 1]); move = W[ih] - bot; ret = (W[ih] - C[-1]) / move if move else 0; det["shock_dir"] = "up"
    det["retrace"] = round(ret, 2)
    if ret < P["retrace"]:
        return False, det, f"shock not calming yet ({round(ret * 100)}% retraced)"
    e40, e50 = _cv1_ema(C, 40), _cv1_ema(C, 50)
    sgn = [1 if a > b else -1 for a, b in zip(e40, e50)]
    look = sgn[-P["ema_cross_lookback"]:]
    det["ema_cross"] = any(look[i] != look[i - 1] for i in range(1, len(look)))
    if not det["ema_cross"]:
        return False, det, "no 40/50 EMA cross in the last 60 sessions"
    allv = v + [iv30]
    det["ivr_days"] = len(allv)
    if len(allv) < P["ivr_min_days"] or max(allv) <= min(allv):
        return False, det, "IV history too short for a rank"
    ivr = (iv30 - min(allv)) / (max(allv) - min(allv)) * 100
    det["ivr"] = round(ivr)
    if ivr < P["ivr_min"]:
        return False, det, f"IV rank {round(ivr)} under {P['ivr_min']}"
    return True, det, None


def _cv1_build(tk, grp, c, today, lean, hv_f):
    """The best Condor v1 ticket for one name, or (None, reason). Monthly expiry 35-60 days out, one short at the
    money on the lean side (either side when neutral), the other 0.4-0.8 expected moves out, equal wings sized to
    the price, credit 45-60% of the wing, walls covering >= 1 expected move, liquid shorts, positive market EV."""
    import math
    from datetime import datetime
    P = CONDOR_V1
    S = c.get("spot")
    rows = c.get("rows") or []
    exps = sorted({r[0] for r in rows})
    best, why = None, "no monthly expiry 35-60 days out"
    nodes = _ic_gh()
    for e in exps:
        try:
            ed = datetime.strptime(e, "%Y-%m-%d").date()
        except Exception:
            continue
        dte = (ed - today).days
        if not (_ic_monthly(ed) and P["dte"][0] <= dte <= P["dte"][1]):
            continue
        Q = {}
        OI = {}
        for r in rows:
            if r[0] == e and r[6] is not None and r[7] and float(r[7]) > 0:
                Q[(r[1], float(r[2]))] = (float(r[6] or 0), float(r[7]), float(r[4] or 0))
                OI[(r[1], float(r[2]))] = int(r[3] or 0)
        ks = sorted({k for (_, k) in Q})
        if not ks:
            continue
        katm = min(ks, key=lambda k: abs(k - S))
        ivs_ = [Q[(cp, katm)][2] for cp in ("C", "P") if (cp, katm) in Q and Q[(cp, katm)][2]]
        if not ivs_:
            continue
        iv_e = sum(ivs_) / len(ivs_)
        if iv_e >= P["iv_max"]:
            why = f"IV {round(iv_e * 100)}% at or above {round(P['iv_max'] * 100)}%"; continue
        if not hv_f or iv_e / hv_f < P["cover_min"]:
            why = f"options price {round(iv_e / hv_f, 2) if hv_f else '?'}x the forecast move (needs {P['cover_min']}x)"; continue
        EM = S * iv_e * math.sqrt(dte / 365.0)
        wlo, whi = P["wing_pct"]["etf" if grp == "etf" else "stock"]
        widths = sorted({round(b - a, 4) for a in ks for b in ks if b > a and wlo * S <= b - a <= whi * S})
        sides = ["bear", "bull"] if lean == "neutral" else [lean]
        why = "no strikes fit the structure"
        for side in sides:
            if side == "bear":
                atm_c = [k for k in ks if abs(k - S) <= P["atm_em"] * EM]
                far_p = [k for k in ks if P["far_em"][0] * EM <= S - k <= P["far_em"][1] * EM]
                pairs = [(kp, kc) for kc in atm_c for kp in far_p]
            else:
                atm_p = [k for k in ks if abs(k - S) <= P["atm_em"] * EM]
                far_c = [k for k in ks if P["far_em"][0] * EM <= k - S <= P["far_em"][1] * EM]
                pairs = [(kp, kc) for kp in atm_p for kc in far_c]
            for kp, kc in pairs:
                if kc <= kp:
                    continue
                for w in widths:
                    lp, lc = round(kp - w, 4), round(kc + w, 4)
                    legs_q = [("P", lp, 1), ("P", kp, -1), ("C", kc, -1), ("C", lc, 1)]
                    if any((cp, K) not in Q for cp, K, _ in legs_q):
                        continue
                    ok = True
                    for cp, K, sg in legs_q:
                        b, a, _ = Q[(cp, K)]
                        if sg < 0 and (b <= 0 or (a - b) / ((a + b) / 2) > P["max_leg_spread"] or OI.get((cp, K), 0) < P["min_oi"]):
                            ok = False; break
                    if not ok:
                        continue
                    cr_mid = sum(-sg * (Q[(cp, K)][0] + Q[(cp, K)][1]) / 2 for cp, K, sg in legs_q)
                    cw = cr_mid / w
                    if not (P["credit_wing"][0] <= cw <= P["credit_wing"][1]):
                        continue
                    if (kc + cr_mid) - (kp - cr_mid) < P["walls_em"] * EM:
                        continue
                    L5 = [(K, cp, sg, Q[(cp, K)][2] or iv_e, Q[(cp, K)][0], Q[(cp, K)][1]) for cp, K, sg in legs_q]
                    h = max(dte - P["exit_dte"], 1) / 365.0
                    mk = _ic_eval(S, L5, P["exit_dte"] / 365.0, h, iv_e, nodes, IC["slip"])
                    hs = _ic_eval(S, L5, P["exit_dte"] / 365.0, h, hv_f, nodes, IC["slip"])
                    legs = {"long_put": lp, "short_put": kp, "short_call": kc, "long_call": lc}
                    fees = _ic_fees_real(legs)
                    credit = round(mk["credit"], 2)
                    ml = round((w - credit) * 100 + fees, 2)
                    ev_m = mk["ev"] * 100 - fees
                    cand = {"ticker": tk, "group": grp, "expiry": e, "dte": dte, "legs": legs, "width": w, "credit": credit,
                            "credit_mid": round(cr_mid, 2), "credit_wing": round(cw, 3), "max_loss_1": ml, "fees_1": fees,
                            "spot": S, "iv_exp": round(iv_e, 4), "hv_forecast": round(hv_f, 4), "cover": round(iv_e / hv_f, 2),
                            "em": round(EM, 2), "lean": "neutral" if lean == "neutral" else side, "atm_side": "call" if side == "bear" else "put",
                            "short_em": [round((kp - S) / EM, 2), round((kc - S) / EM, 2)],
                            "be": [round(kp - credit, 2), round(kc + credit, 2)],
                            "ev_mkt_1": round(ev_m, 2), "pop_mkt": round(mk["pop"], 3),
                            "ev_hist_1": round(hs["ev"] * 100 - fees, 2), "pop_hist": round(hs["pop"], 3),
                            "ev_pct": round(ev_m / ml, 4) if ml else None,
                            "entry_quotes": {f"{cp}{K:g}": {"bid": Q[(cp, K)][0], "ask": Q[(cp, K)][1], "iv": Q[(cp, K)][2]} for cp, K, _ in legs_q}}
                    if ev_m <= 0 or mk["pop"] < P["pop_min"]:
                        why = f"no positive market EV (best seen {round(ev_m)}$, win {round(mk['pop'] * 100)}%)"
                        if best is None or (best.get("_fail") and ev_m > best["ev_mkt_1"]):
                            best = dict(cand, _fail=True)
                        continue
                    if best is None or best.get("_fail") or cand["ev_pct"] > best["ev_pct"]:
                        best = cand
    if best and not best.get("_fail"):
        return best, None
    return None, why


def _cv1_push(title, msg, priority="default", tags="bird"):
    """Condor v1 alerts go where the MME test's do: the Phoenix app's own web push (a push_outbox row, sent by the
    push function to every device that turned notifications on). ntfy is only an extra, if MME_NTFY_TOPIC or
    NTFY_TOPIC is set. (Fix 9 Dec 2026: the first build used _notify, which needs NTFY_TOPIC, unset in the daily run.)"""
    import requests
    ok = False
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY") or ""
    if url and key:
        try:
            r = requests.post(url + "/rest/v1/push_outbox", timeout=15,
                              headers={"apikey": key, "Authorization": "Bearer " + key, "Content-Type": "application/json",
                                       "Prefer": "return=minimal"},
                              json={"title": title, "body": msg[:1800], "url": "/?pane=options", "source": "condor_v1"})
            ok = r.status_code < 300
            if not ok:
                print(f"[condor_v1] web push queue failed: {r.status_code} {r.text[:200]}")
        except Exception as e:
            print(f"[condor_v1] web push queue failed: {e}")
    topic = os.environ.get("MME_NTFY_TOPIC") or os.environ.get("NTFY_TOPIC") or ""
    if topic:
        try:
            requests.post("https://ntfy.sh/" + topic, data=msg.encode("utf-8"),
                          headers={"Title": title, "Priority": priority, "Tags": tags}, timeout=15); ok = True
        except Exception as e:
            print(f"[condor_v1] ntfy failed: {e}")
    return ok


def _cv1_run(d, ch, ctx, notes):
    """Open this week's Condor v1 trades (role condor_v1). Decides on the Wednesday morning run (Tuesday's close);
    every name's outcome goes to the decision log (engine condor_v1) so the funnel shows which gate binds."""
    import os, json
    from datetime import datetime, timedelta
    P = CONDOR_V1
    today = datetime.strptime(d, "%Y-%m-%d").date()
    if d < P["start"]:
        return f"condor_v1: starts {P['start']}"
    if today.weekday() != P["decide_weekday"] and d != P["start"]:
        return "condor_v1: decides on Wednesday runs (Tuesday close)"
    try:
        scr = json.load(open(os.path.join(OUTPUTS_DIR, "ic_screen.json")))
    except Exception:
        scr = {}
    volm = scr.get("vol") or {}
    try:
        bars = (json.load(open(os.path.join("_work", "ic_bars.json"))).get("names") or {})
    except Exception:
        bars = {}
    ivh = {}
    try:
        for r in _sb_get("ic_vol_history", {"select": "d,ticker,iv30", "iv30": "not.is.null",
                                            "d": f"gte.{today - timedelta(days=200)}"}, limit=60000) or []:
            if str(r["d"])[:10] < d:
                ivh.setdefault(r["ticker"], []).append((str(r["d"])[:10], float(r["iv30"])))
    except Exception:
        pass
    names = ch.get("names") or {}
    uni = [(t, "etf") for t in P["etf"]] + [(t, "stock") for t in P["stock"]]
    if P.get("universe_all"):                       # + every other name in today's chain set (10 Dec 2026)
        core = {t for t, _ in uni}
        grps = ch.get("groups") or {}
        for t in sorted(names):
            if t not in core and not t.startswith("_") and "." not in t:
                uni.append((t, "etf" if grps.get(t) == "etf" else "stock"))
    P = dict(P, sector=dict(P.get("sector_extra") or {}, **P["sector"]))
    dec, cands, funnel = [], [], {}
    for tk, grp in uni:
        c = names.get(tk)
        def no(why, det=None):
            funnel[why.split(" (")[0]] = funnel.get(why.split(" (")[0], 0) + 1
            dec.append({"ticker": tk, "action": "skipped", "detail": dict(det or {}, reason=why), "context": ctx, "ref": None})
        if not c or not c.get("spot"):
            no("no chain today"); continue
        vv = volm.get(tk) or {}
        iv30 = vv.get("iv30") or _ic_iv30(c.get("rows"), c["spot"], today)
        if not iv30:
            no("no implied vol"); continue
        if iv30 >= P["iv_max"]:
            no(f"IV {round(iv30 * 100)}% at or above 50%"); continue
        C = ((bars.get(tk) or {}).get("c")) or []
        ok, det, why = _cv1_gates_name(tk, C, sorted(ivh.get(tk) or []), iv30, today)
        if not ok:
            no(why, det); continue
        if grp == "stock":
            ed = vv.get("earnings")
            if not ed:
                no("earnings date unknown", det); continue
        lean = vv.get("bias") if vv.get("bias") in ("bullish", "bearish") else "neutral"
        lean = {"bullish": "bull", "bearish": "bear"}.get(lean, "neutral")
        if lean == "bull" and grp == "stock" and (iv30 >= P["bull_stock_iv_max"] or ctx.get("dial_state") != "risk-on"):
            lean = "neutral"
        hv_f = vv.get("hv_cons") or vv.get("hv30s")
        t, why = _cv1_build(tk, grp, c, today, lean, hv_f)
        if not t:
            no(why, det); continue
        if grp == "stock":
            px = (datetime.strptime(t["expiry"], "%Y-%m-%d").date() - timedelta(days=P["exit_dte"])).isoformat()
            if str(vv.get("earnings"))[:10] <= px:
                no(f"earnings {vv.get('earnings')} before the planned exit", det); continue
        t["gates"] = det; t["chart"] = {"bias": vv.get("bias"), "why": vv.get("chart_why"), "support": vv.get("support"), "resistance": vv.get("resistance")}
        cands.append(t)
    # pace and concentration limits against what is already open
    held = _sb_get("ic_forward", {"role": "eq.condor_v1", "select": "ticker,expiry,opened,status,model"}, limit=500) or []
    op = [r for r in held if r.get("status") == "open"]
    wk0 = (today - timedelta(days=today.weekday())).isoformat()
    n_week = sum(1 for r in held if str(r.get("opened"))[:10] >= wk0)
    sec_open = {P["sector"].get(r["ticker"], r["ticker"]) for r in op}
    by_exp = {}
    for r in held:
        by_exp[str(r["expiry"])[:10]] = by_exp.get(str(r["expiry"])[:10], 0) + 1
    lean_n = {}
    for r in op:
        ln = (r.get("model") or {}).get("lean"); lean_n[ln] = lean_n.get(ln, 0) + 1
    new = []
    for t in sorted(cands, key=lambda x: -(x["ev_pct"] or 0)):
        sec = P["sector"].get(t["ticker"], t["ticker"])
        reason = None
        if n_week + len(new) >= P["per_week"]: reason = "weekly cap (2) reached"
        elif len(op) + len(new) >= P["max_open"]: reason = "6 condors already open"
        elif sec in sec_open: reason = f"a {sec} condor is already open"
        elif by_exp.get(t["expiry"], 0) >= P["per_expiry"]: reason = "4 condors already on this expiry"
        elif t["lean"] != "neutral" and lean_n.get(t["lean"], 0) >= P["max_same_lean"]: reason = f"4 {t['lean']} condors already open"
        detail = {k: t.get(k) for k in ("expiry", "dte", "legs", "credit", "credit_wing", "max_loss_1", "lean", "short_em", "be",
                                          "iv_exp", "hv_forecast", "cover", "ev_mkt_1", "pop_mkt", "ev_hist_1", "pop_hist", "gates")}
        if reason:
            dec.append({"ticker": t["ticker"], "action": "passed, not taken", "detail": dict(detail, reason=reason), "context": ctx, "ref": f"{t['ticker']}|{t['expiry']}"})
            continue
        sec_open.add(sec); by_exp[t["expiry"]] = by_exp.get(t["expiry"], 0) + 1
        if t["lean"] != "neutral":
            lean_n[t["lean"]] = lean_n.get(t["lean"], 0) + 1
        new.append(t)
        dec.append({"ticker": t["ticker"], "action": "opened", "detail": detail, "context": ctx, "ref": f"{t['ticker']}|{t['expiry']}"})
    rows = []
    for t in new:
        L = t["legs"]
        lab = (f"IC {datetime.strptime(t['expiry'], '%Y-%m-%d').strftime('%b%d')} {L['short_put']:g}/{L['short_call']:g} "
               f"±{t['width']:g} · {round(t['credit_wing'] * 100)}% ({t['lean']}, Condor v1)")
        rows.append({"opened": d, "ticker": t["ticker"], "expiry": t["expiry"], "rank_on_day": 0, "role": "condor_v1",
                     "structure": "IC", "grp": t["group"], "legs": L, "entry_quotes": t["entry_quotes"], "spot_entry": t["spot"],
                     "credit": t["credit"], "max_loss_1": t["max_loss_1"], "fees_1": t["fees_1"],
                     "iv_atm": round(t["iv_exp"] * 100, 1), "hv": round(t["hv_forecast"] * 100, 1),
                     "model": {"ruleset": "condor_v1", "label": lab, "structure": "IC", "group": t["group"], "lean": t["lean"],
                               "atm_side": t["atm_side"], "exits": [P["exit_dte"]], "best_exit_dte": P["exit_dte"], "dte_entry": t["dte"],
                               "live_exits": True, "take_profit": round(P["tp_frac"] * t["credit"] * 100, 2),
                               "stop_loss_frac": round(P["stop_frac"], 4), "size_note": P["size_note"],
                               "width": t["width"], "credit_mid": t["credit_mid"], "credit_wing": t["credit_wing"],
                               "em": t["em"], "short_em": t["short_em"], "be": t["be"], "cover": t["cover"],
                               "ev": {"market": {str(P["exit_dte"]): {"ev_1": t["ev_mkt_1"], "pop": t["pop_mkt"]}},
                                      "historical": {str(P["exit_dte"]): {"ev_1": t["ev_hist_1"], "pop": t["pop_hist"]}}},
                               "gates": t["gates"], "chart": t["chart"], "context": ctx}})
    if rows:
        _sb_write("POST", "ic_forward", rows, extra_headers={"Prefer": "resolution=ignore-duplicates,return=minimal"})
    # PUSH (6 Dec 2026, Gabriel): one ntfy alert per new trade with the ticket to place in the IBKR paper account;
    # a quiet decision day says so in one line
    try:
        for t in new:
            L = t["legs"]; e = datetime.strptime(t["expiry"], "%Y-%m-%d")
            ex = (e - timedelta(days=P["exit_dte"])).strftime("%a %d %b")
            cr = t["credit_mid"]
            tp_close = round(cr - P["tp_frac"] * t["credit"], 2)
            st_close = round(cr + P["stop_frac"] * (t["max_loss_1"] - t["fees_1"]) / 100.0, 2)
            msg = (f"{t['ticker']} iron condor, {e.strftime('%d %b %Y')} expiry ({t['dte']} days), {t['lean']} lean\n"
                   f"Buy {L['long_put']:g} put · Sell {L['short_put']:g} put · Sell {L['short_call']:g} call · Buy {L['long_call']:g} call\n"
                   f"One combo order, SELL at mid {cr:.2f} credit (no lower than {max(cr - 0.03 * cr, 0.01):.2f}), DAY\n"
                   f"Max gain ${cr * 100:,.0f} · max loss ${(t['width'] - cr) * 100:,.0f} · breakevens {t['be'][0]:g} / {t['be'][1]:g}\n"
                   f"Take profit: buy back at {tp_close:.2f} (GTC) · stop: buy back at {st_close:.2f} · else close {ex}\n"
                   f"Spot {t['spot']:g} · IV {round(t['iv_exp'] * 100)}% · win odds {round(t['pop_mkt'] * 100)}%")
            _cv1_push(f"Condor v1 \u00b7 open {t['ticker']}", msg, priority="high", tags="bird")
        if not new and today.weekday() == P["decide_weekday"] or (not new and d == P["start"]):
            _cv1_push("Condor v1 \u00b7 no trade this week",
                    f"{len(cands)} names passed the gates, none opened. Main blockers: " + (", ".join(f"{k} ({v})" for k, v in sorted(funnel.items(), key=lambda kv: -kv[1])[:3]) or "none"),
                    priority="low", tags="bird")
    except Exception as e:
        print(f"[condor_v1] push failed: {e}")
    try:
        _log_decisions("condor_v1", d, dec)
    except Exception:
        pass
    top = ", ".join(f"{k} {v}" for k, v in sorted(funnel.items(), key=lambda kv: -kv[1])[:4])
    return f"condor_v1: {len(cands)} passed the gates, opened {len(rows)}" + (f" ({', '.join(r['ticker'] for r in rows)})" if rows else "") + (f" · blocked: {top}" if top else "")




def run_ic_record():
    import os, json, gzip
    from datetime import datetime, date
    ch = _ic_load_chains()
    if not ch:
        print("[icrec] no chains"); return
    d = str(ch.get("close_of") or ch.get("date"))[:10]
    today = datetime.strptime(d, "%Y-%m-%d").date()
    try:
        scr = json.load(open(os.path.join(OUTPUTS_DIR, "ic_screen.json")))
    except Exception:
        scr = {"picks": []}
    try:
        ivem = json.load(open(os.path.join(OUTPUTS_DIR, "iv_em.json"))).get("tickers") or {}
    except Exception:
        ivem = {}
    notes = []
    # 1. archive
    try:
        # the archive keeps what a replay needs — expiries to 100 days — not the dealer map's 180-day chains:
        # a hundred names a day at full depth would fill the free storage in a few months
        slim = dict(ch); slim["names"] = {}
        for tk_, c_ in (ch.get("names") or {}).items():
            rr = [r for r in c_.get("rows") or [] if (datetime.strptime(r[0], "%Y-%m-%d").date() - today).days <= 100]
            slim["names"][tk_] = dict(c_, rows=rr, contracts=len(rr))
        _sb_storage_put(f"chains/{d}.json.gz", gzip.compress(json.dumps(slim, separators=(",", ":")).encode()))
        _sb_storage_put(f"screens/{d}.json.gz", gzip.compress(json.dumps({"screen": scr, "vol": {t: {k: v.get(k) for k in ("rv30_pct", "iv_annual_pct", "spot", "next_earnings")} for t, v in ivem.items()}}).encode()))
        notes.append("archived")
    except Exception as e:
        notes.append(f"archive failed: {e}")
    # 2. vol history, with each name's pick of the day so the app can show how it changes
    prop_tk = {p["ticker"] for p in scr.get("proposed") or []}
    picks_by = {p["ticker"]: {"label": p.get("label"), "structure": p.get("structure"), "expiry": p.get("expiry"),
                              "expiry_type": p.get("expiry_type"), "ev_pct": p.get("ev_pct"), "ev_mkt": p.get("ev_1"),
                              "pop": p.get("pop_hv") or p.get("pop_exit"), "bias": p.get("bias"), "proposed": p["ticker"] in prop_tk}
                for p in scr.get("picks") or []}
    try:
        rows = []
        for tk, c in (ch.get("names") or {}).items():
            S = c.get("spot"); atm = {}
            for r in c.get("rows") or []:
                if r[4] and (r[0] not in atm or abs(float(r[2]) - S) < abs(atm[r[0]][0] - S)):
                    atm[r[0]] = (float(r[2]), float(r[4]))
            vv = (scr.get("vol") or {}).get(tk) or {}
            iv30 = vv.get("iv30") or _ic_iv30(c.get("rows"), S, today)
            rows.append({"d": d, "ticker": tk, "spot": S, "hv30": (ivem.get(tk) or {}).get("rv30_pct"),
                         "iv_atm": {e: round(v[1] * 100, 2) for e, v in sorted(atm.items())},
                         "iv30": round(iv30, 4) if iv30 else None, "hv30s": vv.get("hv30s"),
                         "grp": vv.get("group") or (ch.get("groups") or {}).get(tk),
                         "pick": picks_by.get(tk)})
        if rows:
            _sb_write("POST", "ic_vol_history", rows, extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
        notes.append(f"vol {len(rows)}")
    except Exception as e:
        notes.append(f"vol failed: {e}")
    # 3a. mark everything still open — and keep marking closed trades until their expiry ("post_exit" marks),
    # so the test can ask afterwards whether the planned exit beat holding (31 Oct 2026). Each mark records the
    # P&L, the position's greeks, today's breakevens, the short legs' IV and the name's dealer levels that day.
    marked = closed = broken = 0
    try:
        mm = json.load(open(os.path.join(OUTPUTS_DIR, "mme_map.json")))
        mmrows = {r_["ticker"]: r_ for g in (mm.get("groups") or {}).values() for r_ in g}; mmrows.update(mm.get("etf_rows") or {})
    except Exception:
        mmrows = {}
    # PENDING trades (13 Nov 2026): trades recorded from a published board without a price (the coach's Daily Doze
    # board) are filled here at the MID of this morning's chain, as the coach scores them. The fill date and the
    # board date are both kept on the row; nothing else about the trade is changed.
    try:
        for row in _sb_get("ic_forward", {"status": "eq.pending", "select": "*"}, limit=500) or []:
            c = (ch.get("names") or {}).get(row["ticker"])
            if not c:
                continue
            exp = str(row["expiry"])[:10]
            q_ = _ic_quotes(c.get("rows"), exp)
            L = _ic_legs(row["legs"])
            mids = [((q_.get((cp, K)) or (None, None))[0], (q_.get((cp, K)) or (None, None))[1]) for cp, K, sg in L]
            if any(b is None or a is None or a <= 0 for b, a in mids):
                print(f"[icrec] pending {row['ticker']} {exp}: a leg has no quote yet; stays pending"); continue
            credit = round(sum(-sg * (b + a) / 2 for (cp, K, sg), (b, a) in zip(L, mids)), 2)
            lg = row["legs"]
            width = max(abs(float(lg.get("short_put", 0)) - float(lg.get("long_put", 0))) if lg.get("short_put") is not None else 0,
                        abs(float(lg.get("long_call", 0)) - float(lg.get("short_call", 0))) if lg.get("short_call") is not None else 0)
            fees = _ic_fees_real(lg)
            if credit <= 0 or credit >= width:
                print(f"[icrec] pending {row['ticker']} {exp}: mid credit {credit} not usable; stays pending"); continue
            model = dict(row.get("model") or {}, filled_at_mid=d, fill_spot=c.get("spot"))
            _sb_write("PATCH", "ic_forward", {"status": "open", "opened": d, "credit": credit, "fees_1": fees,
                                               "max_loss_1": round((width - credit) * 100 + fees, 2), "spot_entry": c.get("spot"),
                                               "entry_quotes": {f"{cp}{K:g}": {"bid": b, "ask": a} for (cp, K, sg), (b, a) in zip(L, mids)},
                                               "model": model}, params={"id": f"eq.{row['id']}"})
            print(f"[icrec] pending {row['ticker']} {exp} filled at the mid: credit {credit}, max loss {round((width - credit) * 100 + fees, 2)}")
    except Exception as e:
        print(f"[icrec] pending fills skipped ({e})")
    try:
        live = (_sb_get("ic_forward", {"status": "eq.open", "select": "*"}, limit=5000) or []) + \
               (_sb_get("ic_forward", {"status": "eq.closed", "expiry": f"gte.{d}", "select": "*"}, limit=5000) or [])
        for row in live:
            c = (ch.get("names") or {}).get(row["ticker"])
            if not c:
                continue
            exp = str(row["expiry"])[:10]
            dte = (datetime.strptime(exp, "%Y-%m-%d").date() - today).days
            q_ = _ic_quotes(c.get("rows"), exp)
            pnl = _ic_mark(row["legs"], float(row["credit"]), float(row["fees_1"] or 0), q_, c.get("spot"), dte)
            n_est = 0
            if pnl is None:                                      # a leg has no quote: price it, do not drop the trade
                pnl, n_est = _ic_mark_est(row["legs"], float(row["credit"]), float(row["fees_1"] or 0), q_, c.get("spot"), dte)
            marks = row.get("marks") or []
            if any(m.get("date") == d for m in marks):
                continue                                         # already marked today
            post = row.get("status") == "closed"
            res = dict(row.get("result") or {})
            patch = {}
            mr = mmrows.get(row["ticker"]) or {}
            extra = {"post_exit": True} if post else {}
            try:
                pr = _ic_position_read(row["legs"], float(row["credit"]), float(row["fees_1"] or 0), q_, c.get("spot"), dte) if pnl is not None else None
            except Exception:
                pr = None
            if pr:
                extra.update(pr)
            if mr:
                extra["dealer"] = {"flip": mr.get("flip"), "call_wall": mr.get("resist"), "put_wall": mr.get("support"), "em": mr.get("em")}
            if pnl is not None and row.get("max_loss_1"):
                extra["pnl_pct_risk"] = round(pnl / float(row["max_loss_1"]), 4)
            if post:
                marks.append(dict({"date": d, "dte": dte, "spot": c.get("spot"), "pnl_1": pnl}, **extra))
                if dte <= 0 and pnl is not None:
                    res["expiry"] = pnl                           # what holding to expiry would have made
                _sb_write("PATCH", "ic_forward", {"marks": marks, "result": res}, params={"id": f"eq.{row['id']}"})
                marked += 1
                continue
            if n_est:
                extra["est_legs"] = n_est                         # flagged: this mark priced n legs from the neighbours
            if pnl is None:
                marks.append({"date": d, "dte": dte, "spot": c.get("spot"), "pnl_1": None})   # stays open; counted as unmarked
            else:
                marks.append(dict({"date": d, "dte": dte, "spot": c.get("spot"), "pnl_1": pnl}, **extra))
                res["last"] = {"date": d, "dte": dte, "spot": c.get("spot"), "pnl_1": pnl}   # the app lists from this
                _vx = _ic_row_exits(row)
                # LIVE EXITS (Condor v1, 6 Dec 2026): rows that carry live_exits close for real at the take profit
                # (a quarter of the credit) or the stop (two thirds of the max loss), on the daily closing mark
                _mdl = row.get("model") or {}
                if _mdl.get("live_exits") and "exit" not in res:
                    _tp = _mdl.get("take_profit"); _sf = _mdl.get("stop_loss_frac")
                    _why = ("take profit" if _tp is not None and pnl >= float(_tp) else
                            ("stop" if _sf and row.get("max_loss_1") and pnl <= -float(_sf) * float(row["max_loss_1"]) else None))
                    if _why:
                        res["exit"] = {"reason": _why, "date": d, "dte": dte, "spot": c.get("spot"), "pnl_1": pnl}
                        for x in _vx:
                            res.setdefault(str(x), pnl)
                for x in _vx:
                    if str(x) not in res and dte <= x:
                        res[str(x)] = pnl                        # first mark at or inside each exit
                if all(str(x) in res for x in _vx) or dte <= 0:
                    patch.update({"status": "closed", "closed": d}); closed += 1
                    if row.get("role") == "condor_v1":
                        try:
                            _why = (res.get("exit") or {}).get("reason") or f"planned exit ({dte} days to expiry)"
                            _close = round(float(row["credit"]) - (pnl + float(row.get("fees_1") or 0)) / 100.0, 2)
                            _L = row["legs"]
                            _cv1_push(f"Condor v1 \u00b7 close {row['ticker']} ({_why})",
                                    f"{row['ticker']} {str(row['expiry'])[:10]} {_L['long_put']:g}/{_L['short_put']:g}P {_L['short_call']:g}/{_L['long_call']:g}C\n"
                                    f"Buy the combo back at about {_close:.2f} (yesterday's close, mid + slippage), DAY order at mid\n"
                                    f"P&L on Phoenix's mark ${pnl:+,.0f} on ${float(row['max_loss_1']):,.0f} at risk",
                                    priority="high", tags="bird")
                        except Exception as _e:
                            print(f"[condor_v1] exit push failed: {_e}")
            res.update(_ic_stop_results(row, marks, res))
            patch.update({"marks": marks, "result": res})
            _sb_write("PATCH", "ic_forward", patch, params={"id": f"eq.{row['id']}"})
            marked += 1
    except Exception as e:
        notes.append(f"mark failed: {e}")
    # 3b. open today's trades: the proposed list ("proposed") and every other name's winner ("calibration",
    # so the model is tested where it says no as well). One open trade per name and expiry: a winner that
    # repeats on the same expiry is the same trade and is not counted twice.
    opened = 0
    ev_name = os.environ.get("GITHUB_EVENT_NAME")
    if ev_name and ev_name != "schedule" and not os.environ.get("PHOENIX_FORWARD"):
        # a manual run mid-day would open trades at intraday quotes and a second batch on the same date
        notes.append(f"no opens ({ev_name} run without scheduled=true — the forward test opens in the morning run only)")
        print(f"[icrec] {d}: {', '.join(notes)} · marked {marked} · closed {closed} · broken {broken}")
        sb_heartbeat("ic_record", not any("failed" in n for n in notes), f"marked {marked} · {', '.join(notes)}")
        return
    # the decision log: every name's outcome today (proposed, calibration, skipped) with the market context, so the
    # weekly review can ask which contexts the options engine gets right — the same footing as the stock signals
    ctx = _context_now()
    try:
        ctx["dial_state"] = _market_dial().get("state")
    except Exception:
        ctx["dial_state"] = None
    try:
        prop_set = {p["ticker"] for p in scr.get("proposed") or []}
        dec = []
        for p in scr.get("picks") or []:
            dec.append({"ticker": p["ticker"], "action": "proposed" if p["ticker"] in prop_set else "calibration",
                        "detail": {"label": p.get("label"), "structure": p.get("structure"), "expiry": p.get("expiry"), "expiry_type": p.get("expiry_type"),
                                   "ev_pct": p.get("ev_pct"), "ev_cons_pct": p.get("ev_cons_pct"), "ev_mkt": p.get("ev_1"), "win": p.get("pop_hv"),
                                   "bias": p.get("bias"), "iv": p.get("iv_atm"), "hv": p.get("hv30s"), "group": p.get("group"),
                                   "patterns": [x.get("label") for x in ((scr.get("vol") or {}).get(p["ticker"]) or {}).get("patterns") or []][:4]},
                        "context": ctx, "ref": f"{p['ticker']}|{p.get('expiry')}"})
        for tk, why in (scr.get("skipped") or {}).items():
            dec.append({"ticker": tk, "action": "skipped", "detail": {"reason": why, "bias": ((scr.get("vol") or {}).get(tk) or {}).get("bias")}, "context": ctx, "ref": None})
        notes.append(f"decisions {_log_decisions('options', d, dec)}")
    except Exception as e:
        notes.append(f"decisions failed: {e}")
    # CONDOR v1 (6 Dec 2026, Gabriel): its own arm, not bound by the old arms' last-open date
    try:
        notes.append(_cv1_run(d, ch, ctx, notes))
    except Exception as e:
        notes.append(f"condor_v1 failed: {e}")
    # 18 Nov 2026 (Gabriel): the forward test takes no new trades after the 30 Nov morning run. Open trades keep
    # being marked and close at their planned exit (DTE), and the decision log above keeps recording what the rules
    # would have done, so December can be reviewed and the rules adjusted before anything new is opened.
    if datetime.utcnow().date().isoformat() > IC_FORWARD_LAST_OPEN:
        notes.append(f"no opens (test closed to new trades after {IC_FORWARD_LAST_OPEN}; open trades run to their exit)")
        print(f"[icrec] {d}: {', '.join(notes)} · marked {marked} · closed {closed} · broken {broken}")
        sb_heartbeat("ic_record", not any("failed" in n for n in notes), f"marked {marked} · closed {closed} · {', '.join(notes)}")
        return
    try:
        held_rows = _sb_get("ic_forward", {"status": "eq.open", "select": "ticker,expiry,role"}, limit=5000) or []
        held = {(r["ticker"], str(r["expiry"])[:10]) for r in held_rows if r.get("role") in ("proposed", "calibration")}
        held_b = {(r["ticker"], str(r["expiry"])[:10]) for r in held_rows if r.get("role") == "rules_b"}
        prop = {(p["ticker"], p["expiry"]) for p in scr.get("proposed") or []}
        new = []
        # rule set B, side by side (its proposed list only): same days, same chains, its own role
        try:
            scr_b = json.load(open(os.path.join(OUTPUTS_DIR, "ic_screen_b.json")))
            if str(scr_b.get("date")) != str(scr.get("date")):
                scr_b = {}
        except Exception:
            scr_b = {}
        cand = [(rank, p, "proposed" if (p["ticker"], p["expiry"]) in prop else "calibration") for rank, p in enumerate(scr.get("picks") or [], 1)]
        cand += [(rank, p, "rules_b") for rank, p in enumerate(scr_b.get("proposed") or [], 1)]
        for rank, p, role_ in cand:
            if IC.get("forward_one_per_expiry") and (p["ticker"], p["expiry"]) in (held_b if role_ == "rules_b" else held):
                continue
            c = (ch.get("names") or {}).get(p["ticker"]) or {}
            q = _ic_quotes(c.get("rows"), p["expiry"])
            L = p["legs"]
            eq = {k: dict(zip(("bid", "ask", "iv"), q.get(("P" if "put" in k else "C", float(L[k])), (None, None, None)))) for k in L}
            new.append({"opened": d, "ticker": p["ticker"], "expiry": p["expiry"], "rank_on_day": rank,
                        "role": role_,
                        "structure": p.get("structure", "IC"), "grp": p.get("group"),
                        "legs": L, "entry_quotes": eq, "spot_entry": p.get("spot"), "credit": p["credit"],
                        "max_loss_1": round(float(p["max_loss_1"]) - float(p.get("fees_1") or 0) + _ic_fees_real(p["legs"]), 2), "fees_1": _ic_fees_real(p["legs"]),
                        "model": {"ev": p.get("ev"), "best_exit_dte": p.get("best_exit_dte"), "lean": p.get("lean"),
                                  "net_delta": p.get("net_delta"), "deltas": p.get("deltas"), "label": p.get("label"),
                                  "ev_pct": p.get("ev_pct"), "rank_measure": p.get("rank_measure"), "dte_entry": p.get("dte"),
                                  "structure": p.get("structure", "IC"), "group": p.get("group"), "bias": p.get("bias"), "chart_why": p.get("chart_why"),
                                  "iv30": p.get("iv30"), "hv30s": p.get("hv30s"), "ev_cons_pct": p.get("ev_cons_pct"),
                                  "expiry_type": p.get("expiry_type"), "context": ctx, "iv30_wk": p.get("iv30_wk"),
                                  "ruleset": "B" if role_ == "rules_b" else "A"},
                        "iv_atm": p.get("iv_atm"), "hv": p.get("hv")})
        if new:
            _sb_write("POST", "ic_forward", new, extra_headers={"Prefer": "resolution=ignore-duplicates,return=minimal"})
            opened = len(new)
    except Exception as e:
        notes.append(f"open failed: {e}")
    print(f"[icrec] {d}: {', '.join(notes)} · opened {opened} · marked {marked} · closed {closed} · broken {broken}")
    sb_heartbeat("ic_record", not any("failed" in n for n in notes), f"opened {opened} · marked {marked} · closed {closed} · broken {broken} · {', '.join(notes)}")


def run_ic_backtest(start=None, end=None, min_days=2):
    """
    Replay the archive. For every archived morning, every structure on every name's board (the top 20 of
    the tournament, winner included) is marked forward with the archived chains of the following days,
    exactly as the forward test marks its trades, and its realised P&L at 25, 18 and 10 days to expiry is
    recorded. Writes outputs/ic_backtest.json: realised vs predicted EV by board rank, by exit, by name,
    and whether the winner beat the rest. Needs at least a few weeks of archive to say anything.
    """
    import os, json
    from datetime import datetime, timedelta
    url, key = _sb_env()
    if not (url and key):
        print("[icbt] no Supabase credentials"); return
    import requests
    r = requests.post(f"{url}/storage/v1/object/list/phoenix-archive", headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                      json={"prefix": "chains", "limit": 1000}, timeout=60)
    days = sorted(x["name"][:10] for x in (r.json() if r.status_code == 200 else []) if x.get("name", "").endswith(".json.gz"))
    days = [x for x in days if (not start or x >= start) and (not end or x <= end)]
    if len(days) < min_days:
        print(f"[icbt] {len(days)} archived day(s) — the replay starts at {min_days}"); return
    chains = {}
    def chain(dd):
        if dd not in chains:
            chains[dd] = _sb_storage_get(f"chains/{dd}.json.gz") or {}
        return chains[dd]
    trades = []
    for d0 in days:
        scr = (_sb_storage_get(f"screens/{d0}.json.gz") or {}).get("screen") or {}
        for p in scr.get("picks") or []:
            for rank, b in enumerate(p.get("board") or [], 1):
                res, exp = {}, b["expiry"]
                for d1 in [x for x in days if x > d0]:
                    c = (chain(d1).get("names") or {}).get(b["ticker"])
                    if not c:
                        continue
                    dte = (datetime.strptime(exp, "%Y-%m-%d").date() - datetime.strptime(d1, "%Y-%m-%d").date()).days
                    pnl = _ic_mark(b["legs"], b["credit"], b.get("fees_1", 8 * IC["commission_leg"]), _ic_quotes(c.get("rows"), exp), c.get("spot"), dte)
                    if pnl is None:
                        continue
                    _vx = _ic_valid_exits((datetime.strptime(exp, "%Y-%m-%d").date() - datetime.strptime(d0, "%Y-%m-%d").date()).days)
                    for x in _vx:
                        if str(x) not in res and dte <= x:
                            res[str(x)] = pnl
                    if len(res) >= len(_vx) or dte <= 0:
                        break
                trades.append({"opened": d0, "ticker": b["ticker"], "rank": rank, "expiry": exp, "legs": b["legs"],
                               "predicted": {x: ((b.get("ev") or {}).get("market") or {}).get(str(x), {}).get("ev_1") for x in IC["exits"]},
                               "predicted_hist": {x: ((b.get("ev") or {}).get("historical") or {}).get(str(x), {}).get("ev_1") for x in IC["exits"]},
                               "realised": res})
    def avg(v): v = [x for x in v if x is not None]; return round(sum(v) / len(v), 2) if v else None
    by_rank = {}
    for t in trades:
        for x in IC["exits"]:
            k = str(x)
            if k in t["realised"]:
                g = by_rank.setdefault(t["rank"], {}).setdefault(k, {"realised": [], "predicted": []})
                g["realised"].append(t["realised"][k]); g["predicted"].append(t["predicted"][x])
    summary = {rk: {x: {"n": len(v["realised"]), "avg_realised": avg(v["realised"]), "avg_predicted": avg(v["predicted"]),
                        "win_rate": round(sum(1 for z in v["realised"] if z > 0) / len(v["realised"]), 3)} for x, v in ex.items()}
               for rk, ex in sorted(by_rank.items())}
    write_json("ic_backtest", {"asof": _now(), "days": days, "n_trades": len(trades), "by_rank": summary,
                               "note": "rank 1 = the tournament's winner; realised P&L per contract after slippage and fees",
                               "trades": trades[-2000:]})
    print(f"[icbt] {len(days)} archived days · {len(trades)} structures replayed")


def run_gex_stocks_cboe(tickers=None, limit=None):
    """
    Per-ticker GEX for the names that matter: what you hold, then the screener's
    gate passers, then the biggest by market cap. One request each, so this is
    capped rather than run across the whole universe.
    """
    import os, json, time
    out_dir = os.path.join(OUTPUTS_DIR, "gex_stocks")
    os.makedirs(out_dir, exist_ok=True)
    limit = int(limit or os.environ.get("GEX_STOCK_CAP", "150"))

    if tickers is None:
        tickers = []
        # ORDER MATTERS (27 Aug 2026): Elliott's list comes FIRST so all 27 are
        # recomputed every day. Until today the seed list came after ~1,000
        # screener rows sorted by trade score, so with the 150 cap the seed
        # names were never reached unless they happened to be top-150 by
        # score - PLTR and others showed yesterday's chain marked STALE.
        # OPEN and PLANNED positions first (21 Sep 2026): OKTA was held for a week with no
        # dealer read because the list was seed -> every ticker ever traded -> screener, and
        # the book's history pushed live positions behind names closed in May.
        try:
            _tb = json.load(open(os.path.join(OUTPUTS_DIR, "trades.json")))
            _tb = _tb.get("trades") if isinstance(_tb, dict) else _tb
            tickers += [str(t.get("ticker")).upper() for t in (_tb or [])
                        if t.get("ticker") and t.get("status") in ("open", "plan")]
        except Exception as e:
            print(f"[gexc] open positions unreadable: {e}")
        try:
            tickers += list(GEX_UNIVERSE.get("seed") or [])
        except Exception:
            pass
        tickers += MME_SECTOR5                             # Sector Top 5 on the MME map (17 Nov 2026)
        try:
            tickers += [t for t in (_held_and_planned_tickers() or [])]
        except Exception:
            pass
        try:
            st = json.load(open(os.path.join(OUTPUTS_DIR, "stocks.json")))
            rows = sorted((st.get("stocks") or []),
                          key=lambda r: -(r.get("trade_score") or 0))
            tickers += [r["ticker"] for r in rows if r.get("ticker")]
        except Exception as e:
            print(f"[gexc] stocks.json unreadable: {e}")
        # Every name that has a research report gets a full-chain GEX, whether
        # or not it made the hand-written seed. SOFI is the case that proved
        # this: a full L3 report with a gamma panel, and no entry in seed or
        # scan_2026_08, so nothing computed it. A report without Phoenix's own
        # chain has to fall back to a sampled one, and the method doc measures
        # that error at 19 points of flip on AAPL.
        try:
            tickers += _research_tickers()
        except Exception as e:
            print(f"[gexc] research tickers unavailable: {e}")

    seen, order = set(), []
    for t in tickers:
        t = (t or "").upper()
        if t and t not in seen:
            seen.add(t); order.append(t)
    order = order[:limit]
    first_fail = None
    print(f"[gexc] per-ticker GEX for {len(order)} names (cap {limit}) - open positions, then Elliott's list; "
          f"spot = regular-session close of {_closed_cutoff()} where available (23/5)")
    # A chain file for a name that is NOT on today's list is a leftover from a
    # day when that name was a screener candidate; left in place it shows on
    # the ticker page as STALE for weeks (BAC was the case). Remove leftovers
    # older than 3 days; today's list overwrites its own files below, and a
    # name whose fetch fails today keeps yesterday's file, honestly marked.
    try:
        import time as _time
        keep = set(order) | {"SPY", "QQQ", "IWM"}
        cutoff = _time.time() - 3 * 86400
        gone = 0
        for fn in os.listdir(out_dir):
            if not fn.endswith(".json"):
                continue
            sym = fn[:-5]
            fp = os.path.join(out_dir, fn)
            if sym not in keep and os.path.getmtime(fp) < cutoff:
                os.remove(fp); gone += 1
        if gone:
            print(f"[gexc] removed {gone} leftover chain file(s) for names no longer on the list")
    except Exception as e:
        print(f"[gexc] leftover sweep skipped: {e}")

    ok, thin, fail = 0, 0, 0
    for i, sym in enumerate(order):
        try:
            res, note = run_gex_ticker(sym, out_dir=out_dir)
        except Exception as e:
            note = f"{type(e).__name__}: {str(e)[:60]}"; res = None
        if res:
            ok += 1
        elif "thin" in (note or ""):
            thin += 1
        else:
            fail += 1
            if first_fail is None:
                first_fail = f"{sym}: {str(note)[:80]}"
        if (i + 1) % 25 == 0:
            print(f"[gexc]   {i+1}/{len(order)}  ok={ok} thin={thin} fail={fail}")
        time.sleep(0.35)
    print(f"[gexc] wrote {ok} per-ticker GEX files "
          f"({thin} thin chains, {fail} failures) · spot sources {_CBOE_SPOT_SRC}")
    try:
        _open = [t for t in order[:12]]
        _have = [t for t in _open if os.path.exists(os.path.join(out_dir, t.replace("/", "-").replace(".", "-") + ".json"))]
        sb_heartbeat("gex_stocks", ok > 0, f"{ok} written · {thin} thin · {fail} failed of {len(order)} · "
                     f"first names {','.join(_open)} · files present {len(_have)}/{len(_open)}"
                     + (f" · first failure: {first_fail}" if first_fail else ""))
    except Exception:
        pass
    if order and ok == 0:
        raise RuntimeError(f"per-ticker GEX wrote nothing ({thin} thin, {fail} failed) — first failure: {first_fail}")
    return ok


_OSI = __import__("re").compile(r"([A-Z^_]+)(\d{6})([CP])(\d{8})$")


def _cboe_rows(chain, spot, band=0.15, max_dte=180, min_dte=1):
    """CBOE contracts -> the row shape gex_engine wants. Returns (rows, skipped)."""
    from datetime import datetime, date
    today = date.today()
    lo, hi = spot * (1 - band), spot * (1 + band)
    rows, skipped = [], 0
    for c in chain:
        m = _OSI.search((c.get("option") or c.get("symbol") or "").replace(" ", ""))
        if not m:
            skipped += 1
            continue
        k = int(m.group(4)) / 1000.0
        if not (lo <= k <= hi):
            continue
        try:
            dte = (datetime.strptime(m.group(2), "%y%m%d").date() - today).days
        except Exception:
            continue
        # Same-day expiries carry enormous at-the-money gamma and none at all
        # a hundred points away. Including them spikes the chart at spot,
        # flattens every other strike, and pins the flip to wherever spot is.
        # Structural dealer positioning is what we want, so skip 0DTE.
        if dte < min_dte or dte > max_dte:
            continue
        try:
            oi = float(c.get("open_interest") or 0)
        except Exception:
            oi = 0.0
        if oi <= 0:
            continue
        try:
            iv = float(c.get("iv") or 0)
        except Exception:
            iv = 0.0
        if iv <= 0:
            continue
        rows.append({"strike": k, "T_years": max(dte, 1) / 365.0,
                     "kind": "call" if m.group(3) == "C" else "put",
                     "open_interest": oi, "iv": iv})
    return rows, skipped


def _gex_freeze_levels(res):
    """
    Hold the day's levels steady.

    Gamma is a function of live spot and live IV, so recomputing intraday moves
    the flip and the walls on every run. Open interest - the thing that defines
    where dealers are positioned - only changes overnight. So: the first run of
    a new trading day sets the levels; later runs the same day refresh the live
    numbers (spot, net gamma, the profile) but keep the levels frozen.

    Set GEX_FORCE_LEVELS=1 to override.
    """
    import os, json
    from datetime import datetime, timezone

    if os.environ.get("GEX_FORCE_LEVELS") == "1":
        return res
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = os.path.join(OUTPUTS_DIR, "gex.json")
    try:
        prev = json.load(open(path))
    except Exception:
        prev = None
    if not prev:
        res["levels_date"] = today
        return res
    ver = GEX.get("levels_engine", "")
    if (prev.get("levels_date") or "")[:10] != today:
        res["levels_date"] = today
        res["levels_engine"] = ver
        print(f"[gexlock] new session - levels set for {today}")
        return res
    if (prev.get("levels_engine") or "") != ver:
        res["levels_date"] = today
        res["levels_engine"] = ver
        print(f"[gexlock] level math changed ({prev.get('levels_engine') or 'unversioned'}"
              f" -> {ver}) - recomputing rather than holding stale levels")
        return res

    keep_lv = prev.get("levels")
    keep_ov = prev.get("overview") or {}
    if not keep_lv:
        res["levels_date"] = today
        return res
    res["levels"] = keep_lv
    ov = res.setdefault("overview", {})
    for k in ("gamma_flip",):
        if keep_ov.get(k) is not None:
            ov[k] = keep_ov[k]
    spot = ov.get("spx_spot") or ov.get("spot")
    if spot and ov.get("gamma_flip"):
        ov["dist_to_flip_pct"] = round((ov["gamma_flip"] / spot - 1) * 100, 2)
    res["levels_date"] = today
    res["levels_engine"] = ver
    res["levels_locked"] = True
    print(f"[gexlock] levels held from this morning ({today}); "
          f"spot/profile refreshed")
    return res



# ============================================================
# MME SPEC — Elliott's exact computation, received 10 Aug 2026.
#
# The re-solve hypothesis was CONFIRMED. His flip is not a crossing in the
# strike profile: it is the level L at which total dealer gamma, RECOMPUTED at
# L (Black-Scholes from each row's own IV, dollar term using L², sticky-strike
# — IV fixed per row, no smile re-anchor), first changes sign on a 120-point
# grid spanning 0.8-1.2x spot, linearly interpolated.
#
# TWO GAMMA SOURCES BY DESIGN — do not unify them:
#   PATH 1  flip + headline net GEX : pure BS, recomputed per contract
#   PATH 2  walls + magnet/pin     : the vendor gamma columns, scaled at spot
#
# Other spec points that differ from what Phoenix did before:
#   - expiry filter: keep expirations strictly AFTER the scrape date. Nothing
#     else. No DTE cap — the fixture uses 55 expiries.
#   - T in BUSINESS days / 262, floored at 1/262. r = 0, q = 0.
#   - spot is the real SPX cash close passed in, NEVER the header "Last".
#   - walls: the CLOSEST significant strike, not the heaviest. Strikes must be
#     multiples of 50. Floor = 0.25 x the side's max |gex| inside the band.
#     (This is exactly why Phoenix used to pick 7,725 while he published 7,800.)
#
# Verification fixture (his, from the Aug 10 2026 CSV at spot 7757.64):
#   contracts 15,497 · expiries 55 · net +84.72B · flip 7,647.01
#   call wall 7,800 · put wall 7,700          -> run:  --engine gexverify
# ============================================================

_MME_INV_SQRT2PI = 0.3989422804014327


def _mme_busdays(d0, d1):
    """Business days in [d0, d1) — numpy busday_count parity, weekends only."""
    if d1 <= d0:
        return 0
    days = (d1 - d0).days
    full, rem = divmod(days, 7)
    n = full * 5
    w = d0.weekday()
    for i in range(rem):
        if (w + i) % 7 < 5:
            n += 1
    return n


def _mme_T(scrape_date, expiry):
    return max(_mme_busdays(scrape_date, expiry), 1) / 262.0


def _mme_contracts_from_chain(chain, scrape_date):
    """CBOE JSON options -> per-contract rows for both paths."""
    from datetime import datetime
    out, skipped = [], 0
    for c in chain:
        m = _OSI.search((c.get("option") or c.get("symbol") or "").replace(" ", ""))
        if not m:
            skipped += 1
            continue
        try:
            expiry = datetime.strptime(m.group(2), "%y%m%d").date()
        except Exception:
            skipped += 1
            continue
        if expiry <= scrape_date:          # strictly AFTER the scrape date
            continue
        try:
            oi = float(c.get("open_interest") or 0)
        except Exception:
            oi = 0.0
        if oi <= 0:
            continue
        def _f(k):
            try:
                v = float(c.get(k))
                return v if v == v else 0.0
            except Exception:
                return 0.0
        out.append({"K": int(m.group(4)) / 1000.0,
                    "cp": "C" if m.group(3) == "C" else "P",
                    "iv": _f("iv"), "gamma_vendor": _f("gamma"),
                    "oi": oi, "expiry": expiry})
    return out, skipped


def mme_flip_net(contracts, spot, scrape_date, lo_mult=0.8, hi_mult=1.2, n_pts=120, nearest=False):
    """
    PATH 1. Sweep L over linspace(0.8*spot, 1.2*spot, 120); at each L recompute
    every contract's BS gamma from its own IV (sticky-strike) and dollar terms
    with L^2. curve(L) = calls - puts. Flip = first sign change, interpolated.
    Net = the same sum at L = spot, in $B.
    """
    import math
    pre = []
    tcache = {}
    iv_skipped = 0
    for c in contracts:
        sig = c["iv"]
        if sig <= 0:
            iv_skipped += 1
            continue
        T = tcache.get(c["expiry"])
        if T is None:
            T = tcache[c["expiry"]] = _mme_T(scrape_date, c["expiry"])
        st = sig * math.sqrt(T)
        a = 1.0 / st
        c2 = a * (-math.log(c["K"]) + 0.5 * sig * sig * T)
        w = (c["oi"] if c["cp"] == "C" else -c["oi"]) * a
        pre.append((a, c2, w))

    if not pre:
        return None, 0.0, {"grid": 0, "iv_skipped": iv_skipped, "expiries": 0}

    def curve(L):
        lnL = math.log(L)
        s = 0.0
        for a, c2, w in pre:
            d1 = lnL * a + c2
            s += w * math.exp(-0.5 * d1 * d1)
        return s * L * _MME_INV_SQRT2PI      # OI*100*L^2*0.01*gamma folds to this

    lo, hi, n = lo_mult * spot, hi_mult * spot, n_pts
    step = (hi - lo) / (n - 1)
    flip, prevL, prevG = None, None, None
    crossings = []
    for i in range(n):
        L = lo + i * step
        g = curve(L)
        # A real sign change only. Far from every strike the curve underflows to exactly 0 on both
        # grid points (the 0.6-1.4x stock sweep reaches there) and the old test divided 0 by 0.
        if prevG is not None and ((prevG < 0 < g) or (prevG > 0 > g) or (g == 0 and prevG != 0)):
            if g == 0:
                crossings.append(L)
            else:
                K_neg, g_neg = (prevL, prevG) if prevG < 0 else (L, g)
                K_pos, g_pos = (L, g) if g > 0 else (prevL, prevG)
                crossings.append(K_pos - (K_pos - K_neg) * g_pos / (g_pos - g_neg))
            if not nearest:
                break
        prevL, prevG = L, g
    if crossings:
        # SPX keeps Elliott's "first sign change from the bottom". A single stock's curve can cross more
        # than once (a put cluster far below spot); for stocks the flip is the crossing nearest spot.
        flip = min(crossings, key=lambda x: abs(x - spot)) if nearest else crossings[0]
    net_B = curve(spot) / 1e9
    return flip, round(net_B, 2), {"grid": n, "iv_skipped": iv_skipped,
                                   "expiries": len(tcache)}


def mme_walls(contracts, spot, grid=50.0, prox_pct=0.05):
    """
    PATH 2. Vendor gamma, scaled at spot only. Per-strike aggregation across
    all surviving expiries; bands off spot; strike%50==0; the TOP-1 wall is
    the CLOSEST qualifying strike (floor = 0.25 * side max |gex|), NOT the
    heaviest. Magnets inside the margin; PIN when opposite OI >= 0.5 * primary.
    """
    agg = {}
    for c in contracts:
        k = c["K"]
        a = agg.setdefault(k, {"call_gex": 0.0, "put_gex": 0.0,
                               "call_oi": 0.0, "put_oi": 0.0})
        d = c["gamma_vendor"] * c["oi"] * 100.0 * spot * spot * 0.01
        if c["cp"] == "C":
            a["call_gex"] += d
            a["call_oi"] += c["oi"]
        else:
            a["put_gex"] += -d               # explicit -1: negative by construction
            a["put_oi"] += c["oi"]

    margin, prox = spot * 0.0025, spot * prox_pct

    def is50(k):                                  # the strike grid: 50 for SPX, the listed round strikes for a stock
        return abs(k - round(k / grid) * grid) < 1e-6

    def side(kind):
        if kind == "put":
            band = [k for k in agg if spot - prox <= k <= spot - margin
                    and is50(k) and agg[k]["put_gex"] < 0]
            tiered = sorted(band, key=lambda k: agg[k]["put_gex"])        # most negative first
            val = lambda k: agg[k]["put_gex"]
        else:
            band = [k for k in agg if spot + margin <= k <= spot + prox
                    and is50(k) and agg[k]["call_gex"] > 0]
            tiered = sorted(band, key=lambda k: -agg[k]["call_gex"])      # most positive first
            val = lambda k: agg[k]["call_gex"]
        if not tiered:
            return None, [], 0.0
        floor = 0.25 * max(abs(val(k)) for k in tiered)
        qual = [k for k in tiered if abs(val(k)) >= floor]
        top1 = (min(qual, key=lambda k: abs(k - spot)) if qual else tiered[0])
        rows = [{"strike": k, "gex_B": round(val(k) / 1e9, 3),
                 "call_oi": int(agg[k]["call_oi"]), "put_oi": int(agg[k]["put_oi"])}
                for k in tiered]
        return top1, rows, floor

    call_top, call_tiered, _ = side("call")
    put_top, put_tiered, _ = side("put")

    cw_oi = agg.get(call_top, {}).get("call_oi", 0) if call_top else 0
    pw_oi = agg.get(put_top, {}).get("put_oi", 0) if put_top else 0
    magnets = []
    for k in agg:
        if not (spot - margin < k < spot + margin) or not is50(k):
            continue
        toi = agg[k]["call_oi"] + agg[k]["put_oi"]
        if toi <= 0:
            continue
        if toi >= 100000 or toi >= 0.5 * max(cw_oi, pw_oi, 1):
            magnets.append({"strike": k, "total_oi": int(toi)})
    magnets.sort(key=lambda m: -m["total_oi"])

    def pin(k, primary):
        if k is None:
            return False
        a = agg[k]
        p, o = (a["call_oi"], a["put_oi"]) if primary == "C" else (a["put_oi"], a["call_oi"])
        return p > 0 and o >= 0.5 * p

    # per-strike rows for the histogram (display band, default +/-10%)
    import os
    band = float(os.environ.get("GEX_BAND", "0.10"))
    prof = []
    for k in sorted(agg):
        if abs(k / spot - 1) > band:
            continue
        a = agg[k]
        prof.append({"strike": k,
                     "call_gex_B": round(a["call_gex"] / 1e9, 4),
                     "put_gex_B": round(a["put_gex"] / 1e9, 4),
                     "net_gex_B": round((a["call_gex"] + a["put_gex"]) / 1e9, 4),
                     "coi": int(a["call_oi"]), "poi": int(a["put_oi"])})

    return {"call_wall": call_top, "put_wall": put_top,
            "call_tiered": call_tiered[:8], "put_tiered": put_tiered[:8],
            "magnets": magnets[:5], "profile": prof,
            "call_wall_pin": pin(call_top, "C"), "put_wall_pin": pin(put_top, "P")}


def _mme_read_csv(path):
    """
    Replay a CBOE delayed_quotes SPX CSV exactly as the spec parses it:
    skip leading blanks, then 3 header rows, 22 columns; scrape date from
    header line 2 ("Date: ..."). Each row yields a call and a put contract.
    """
    import csv, re, os
    from datetime import datetime
    with open(path, newline="") as f:
        raw = [ln for ln in f]
    i = 0
    while i < len(raw) and not raw[i].strip():
        i += 1
    header = raw[i:i + 3]
    body = raw[i + 3:]
    scrape = None
    m = re.search(r"Date:\s*([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", " ".join(header))
    if m:
        try:
            scrape = datetime.strptime(f"{m.group(1)[:3]} {m.group(2)} {m.group(3)}",
                                       "%b %d %Y").date()
        except Exception:
            scrape = None
    if scrape is None:
        env = os.environ.get("GEX_SCRAPE_DATE")
        if env:
            scrape = datetime.strptime(env, "%Y-%m-%d").date()
    if scrape is None:
        raise ValueError("cannot parse scrape date from CSV header; set GEX_SCRAPE_DATE=YYYY-MM-DD")

    def fdate(s):
        s = s.strip()
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%a %b %d %Y", "%b %d %Y"):
            try:
                return datetime.strptime(s, fmt).date()
            except Exception:
                pass
        return None

    out, skipped = [], 0
    for row in csv.reader(body):
        if len(row) < 22:
            if any(x.strip() for x in row):
                skipped += 1
            continue
        exp = fdate(row[0])
        if exp is None:
            skipped += 1
            continue
        if exp <= scrape:                    # strictly AFTER
            continue
        def num(idx):
            try:
                v = float(row[idx])
                return v if v == v else 0.0
            except Exception:
                return 0.0
        K = num(11)
        if K <= 0:
            skipped += 1
            continue
        coi, poi = num(10), num(21)
        if coi > 0:
            out.append({"K": K, "cp": "C", "iv": num(7),
                        "gamma_vendor": num(9), "oi": coi, "expiry": exp})
        if poi > 0:
            # 22-col order: ...17 PutVol, 18 PutIV, 19 PutDelta, 20 PutGamma,
            # 21 PutOpenInt. Index 19 is DELTA — reading it as gamma flipped
            # the put sign and emptied the put wall band. Caught by the
            # synthetic-fixture test.
            out.append({"K": K, "cp": "P", "iv": num(18),
                        "gamma_vendor": num(20), "oi": poi, "expiry": exp})
    return out, scrape, skipped


def run_gex_verify():
    """
    --engine gexverify : print the six fixture numbers for reconciliation.

    Source: GEX_CSV=<path> replays a committed CSV exactly as the coach's
    script reads it (spot from GEX_SPOT, defaulting to the fixture's 7757.64
    with a note). Without GEX_CSV it fetches the live JSON chain (spot from
    GEX_SPOT, else the payload close, with a warning — the spec wants the
    real cash close passed in).
    Fixture (Aug 10 2026 file @ 7757.64): contracts 15,497 · expiries 55 ·
    net +84.72B · flip 7,647.01 · call wall 7,800 · put wall 7,700.
    """
    import os
    from datetime import datetime, timezone
    csvp = os.environ.get("GEX_CSV")
    if csvp:
        contracts, scrape, skipped = _mme_read_csv(csvp)
        spot = float(os.environ.get("GEX_SPOT") or 7757.64)
        src = f"CSV {os.path.basename(csvp)} (scrape {scrape})"
        if not os.environ.get("GEX_SPOT"):
            print("[gexverify] GEX_SPOT not set — using the fixture's 7757.64")
    else:
        spot0, chain, note = _cboe_chain("_SPX")
        if not chain:
            print(f"[gexverify] no chain: {note}")
            return None
        scrape = datetime.now(timezone.utc).date()
        contracts, skipped = _mme_contracts_from_chain(chain, scrape)
        spot = float(os.environ.get("GEX_SPOT") or spot0)
        src = "live CBOE JSON"
        if not os.environ.get("GEX_SPOT"):
            print(f"[gexverify] WARNING: spot {spot} is the payload value, not the "
                  f"official cash close — set GEX_SPOT for a clean comparison")
    flip, net_B, meta = mme_flip_net(contracts, spot, scrape)
    walls = mme_walls(contracts, spot)
    print(f"[gexverify] source {src} · spot {spot:,.2f} · skipped {skipped}")
    print(f"  contracts after filter : {len(contracts)}")
    print(f"  expiries               : {meta['expiries']}")
    print(f"  iv<=0 rows skipped     : {meta.get('iv_skipped', 0)}   "
          f"(if this is large pre-open, run again after the close)")
    print(f"  Net GEX at spot (BS)   : {net_B:+.2f} B")
    print(f"  gamma flip             : {flip:,.2f}" if flip else "  gamma flip             : none in 0.8-1.2x")
    print(f"  call wall (top-1)      : {walls['call_wall']}"
          + ("  PIN" if walls["call_wall_pin"] else ""))
    print(f"  put wall (top-1)       : {walls['put_wall']}"
          + ("  PIN" if walls["put_wall_pin"] else ""))
    if walls["call_tiered"]:
        print("  call tiered:", ", ".join(f"{r['strike']:.0f} ({r['gex_B']:+.2f}B)"
                                          for r in walls["call_tiered"][:5]))
    if walls["put_tiered"]:
        print("  put tiered: ", ", ".join(f"{r['strike']:.0f} ({r['gex_B']:+.2f}B)"
                                          for r in walls["put_tiered"][:5]))
    if walls["magnets"]:
        print("  magnets:    ", ", ".join(f"{m['strike']:.0f} ({m['total_oi']:,})"
                                          for m in walls["magnets"]))
    return {"flip": flip, "net_B": net_B, "walls": walls,
            "contracts": len(contracts), "expiries": meta["expiries"]}

def run_gex_cboe(symbol="_SPX", label="SPX"):
    """
    Real SPX gamma from CBOE's free delayed chain, scored by the SAME
    gex_engine() every other GEX path uses.

    The first version reimplemented the rules and got them wrong: it picked
    walls by dollar gamma across ALL strikes with no above/below-spot
    constraint, so one huge round strike (8000) won call wall, put wall and pin
    at once. gex_engine already encodes the rules -
      * call wall = nearest strike ABOVE spot whose call OI >= 30% of the
        largest call OI above spot (the biggest is kept as the magnet)
      * put wall = the same below spot on put OI
      * pin      = max(call OI + put OI) across the profile
      * flip     = net-GEX sign change nearest spot, interpolated
    - so this now only fetches and normalises, then delegates.
    """
    import os
    from datetime import datetime, date

    try:
        spot, chain, note = _cboe_chain(symbol)
    except Exception as e:
        print(f"[gexcboe] fetch failed: {e}")
        return None
    if not spot or not chain:
        print(f"[gexcboe] {note} - keeping previous gex.json")
        return None
    print(f"[gexcboe] {len(chain)} contracts, spot {spot:,.2f}")

    # Spot: the spec wants the REAL cash close passed in — never the header
    # "Last". Order: GEX_SPOT override, then the engine's own spx_daily close,
    # then the payload value with a warning.
    spot_source = "payload"
    env_spot = os.environ.get("GEX_SPOT")
    if env_spot:
        spot, spot_source = float(env_spot), "GEX_SPOT override"
    else:
        try:
            import json as _j
            _sd = _j.load(open(os.path.join(OUTPUTS_DIR, "spx_daily.json")))
            _bars = _sd.get("bars") or []
            # walk BACK to the newest bar with a real close. A NaN/None close
            # on the newest bar used to become the spot, and every downstream
            # number (net GEX, flip, both walls) came out NaN/None from it.
            _c, _cd = None, None
            import math as _m
            for _b in reversed(_bars):
                _x = _b.get("c")
                try:
                    _x = float(_x)
                except (TypeError, ValueError):
                    continue
                if not (_m.isnan(_x) or _m.isinf(_x)):
                    _c, _cd = _x, _b.get("date"); break
            if _c:
                spot, spot_source = _c, "spx_daily close (%s)" % _cd
        except Exception:
            pass
    if spot_source == "payload":
        print("[gexcboe] WARNING: using payload spot — set GEX_SPOT or ensure "
              "spx_daily.json for the official cash close")

    band = float(os.environ.get("GEX_BAND", "0.10"))
    min_dte = int(os.environ.get("GEX_MIN_DTE", "1"))
    # Was 90 ("near 3-month chain"). The coach's own spec (10 Aug) filters by
    # expiry > scrape date and NOTHING else — his fixture carries 55 expiries.
    # Full chain is the rule now; the env stays for experiments.
    max_dte = int(os.environ.get("GEX_MAX_DTE", "3650"))
    # The legacy engine is BEST-EFFORT now. It garnishes vanna, charm and the
    # deep magnets; the decision numbers come from the MME spec below, and a
    # legacy failure must never block them.
    legacy = None
    try:
        rows, skipped = _cboe_rows(chain, spot, band, max_dte, min_dte)
        if len(rows) >= 40:
            _eng = gex_engine(rows, spot, scale=1.0)
            if not _eng.get("error"):
                legacy = _eng
            else:
                print(f"[gexcboe] legacy engine: {_eng['error']} "
                      f"(vanna/charm unavailable today)")
        else:
            print(f"[gexcboe] legacy rows thin ({len(rows)}) - vanna/charm skipped")
    except Exception as e:
        print(f"[gexcboe] legacy engine failed: {e}")

    res = legacy if legacy else {"overview": {}, "levels": {}, "profile": []}
    res["asof"] = _now()
    res["source"] = f"CBOE delayed chain (free) - real {label} OI, full chain (MME spec)"
    res["symbol"] = label
    ov = res.get("overview") or {}
    lv = res.get("levels") or {}

    def _lv(k):
        v = lv.get(k)
        return v.get("strike") if isinstance(v, dict) else v

    # ---- MME SPEC OVERRIDE (10 Aug 2026) ----------------------------------
    # The legacy engine still runs above for vanna/charm and the deep magnets,
    # but the numbers that gate decisions — flip, headline net, walls, pin —
    # now come from the coach's exact computation. Two gamma sources by
    # design: BS re-solve for flip/net, vendor gamma for walls. Do not unify.
    try:
        from datetime import timezone as _tz
        _scrape = datetime.now(_tz.utc).date()
        _contracts, _skip2 = _mme_contracts_from_chain(chain, _scrape)
        if len(_contracts) < 50:
            raise ValueError(f"only {len(_contracts)} contracts after the expiry filter")
        _flip, _net_B, _meta = mme_flip_net(_contracts, spot, _scrape)
        _walls = mme_walls(_contracts, spot)
        ov = res.setdefault("overview", {})
        lv = res.setdefault("levels", {})
        ov["spx_spot"] = round(spot, 2)
        ov["net_gex_B"] = _net_B
        ov["regime"] = "positive" if _net_B > 0 else "negative"
        if _flip:
            ov["gamma_flip"] = round(_flip, 2)
            lv["gamma_flip"] = ov["gamma_flip"]      # ONE flip. levels used to keep the legacy
                                                     # engine's solve (10 pts off) and the app
                                                     # showed both, depending on the page.
        lv["call_wall"] = _walls["call_wall"]
        lv["put_wall"] = _walls["put_wall"]
        if _walls["magnets"]:
            lv["pin"] = _walls["magnets"][0]["strike"]
        if _walls.get("profile"):
            res["profile"] = _walls["profile"]
        res["confidence"] = {
            "levels": "high", "regime_sign": "high",
            "note": "Coach's exact spec (10 Aug 2026). Flip/net: BS re-solve. "
                    "Walls: vendor gamma, closest significant.",
        }
        _exps = sorted({c["expiry"] for c in _contracts})
        res["assumptions"] = {
            "spot": round(spot, 2), "spot_source": spot_source,
            "scrape_date": str(_scrape),
            "day_count": "business days / 262 (T floored at 1 business day)",
            "iv": "sticky-strike: each contract priced from its own vendor IV",
            "expiries": "strictly AFTER the scrape date — contracts expiring today are EXCLUDED",
            "expiry_first": str(_exps[0]) if _exps else None, "expiry_last": str(_exps[-1]) if _exps else None,
            "expiry_count": len(_exps), "contracts": len(_contracts),
            "opex_note": "On a monthly OPEX morning the AM-settled block is already out of this solve; "
                         "a tool that still counts it will show a different flip until the open. "
                         "Removing negative gamma lowers the flip.",
            "flip_method": "Black-Scholes re-solve of net dealer gamma across a 0.8-1.2x spot grid, "
                           "zero-crossing nearest spot",
            "walls": "closest significant strike on vendor gamma, strikes divisible by 50, "
                     "floor 25% of that side's maximum",
        }
        res["mme"] = {
            "method": "MME spec (coach, 10 Aug 2026): BS re-solve flip on a "
                      "120-pt 0.8-1.2x grid, sticky-strike IV, business-day T, "
                      "L^2 dollar term; walls = closest significant on vendor "
                      "gamma, strike%50, floor 25% of side max",
            "spot_source": spot_source,
            "contracts": len(_contracts), "expiries": _meta["expiries"],
            "iv_skipped": _meta.get("iv_skipped", 0),
            "call_tiered": _walls["call_tiered"], "put_tiered": _walls["put_tiered"],
            "magnets": _walls["magnets"],
            "call_wall_pin": _walls["call_wall_pin"],
            "put_wall_pin": _walls["put_wall_pin"],
        }
        # the running acceptance record: one line per day, spec vs briefing
        try:
            import json as _j2
            os.makedirs(os.path.join(OUTPUTS_DIR, "history"), exist_ok=True)
            with open(os.path.join(OUTPUTS_DIR, "history",
                                   "gex_spec_daily.jsonl"), "a") as _f:
                _f.write(_j2.dumps({"date": str(_scrape), "spot": round(spot, 2),
                                    "flip": ov.get("gamma_flip"),
                                    "net_B": _net_B,
                                    "call_wall": _walls["call_wall"],
                                    "put_wall": _walls["put_wall"],
                                    "contracts": len(_contracts)}) + "\n")
        except Exception:
            pass
        print(f"[gexcboe] MME spec: flip {ov.get('gamma_flip')}, net {_net_B:+.2f}B, "
              f"walls {_walls['call_wall']}/{_walls['put_wall']}, "
              f"{len(_contracts)} contracts / {_meta['expiries']} expiries, "
              f"iv-skipped {_meta.get('iv_skipped', 0)} (spot: {spot_source})")
    except Exception as e:
        if legacy:
            print(f"[gexcboe] MME spec FAILED ({e}) — legacy numbers stand for today")
        else:
            print(f"[gexcboe] MME spec FAILED ({e}) and no legacy fallback - "
                  f"keeping previous gex.json")
            return None

    # Open interest only updates overnight, so the LEVELS should too. Without
    # this the flip and walls move on every run purely because spot and IV
    # moved - unusable for a level you are meant to trade against all day.
    res = _gex_freeze_levels(res)
    ov = res.get("overview") or {}
    lv = res.get("levels") or {}
    write_json("gex", res)
    print(f"[gexcboe] net {ov.get('net_gex_B')}B ({ov.get('regime')}), "
          f"flip {ov.get('gamma_flip')}, call wall {_lv('call_wall')}, "
          f"put wall {_lv('put_wall')}, pin {_lv('pin')}, "
          f"{len(res.get('profile') or [])} strikes")
    return len(res.get("profile") or [])


def run_gex_best():
    """
    GEX source of record, in order of trust:
      1. a committed briefing PDF (ground truth when present)
      2. CBOE's real SPX chain
      3. nothing. There is no third source.

    The SPY x10 proxy was REMOVED on 7 Aug 2026. It was not a calibration
    problem: an ETF chain underweights institutional put hedging, so the proxy
    structurally reads positive gamma when SPX is in negative gamma. A fallback
    that produces a confidently WRONG regime is worse than no data, because the
    app renders it identically to a real reading. CBOE now matches the coach's
    published open interest to within a handful of contracts across every
    strike tested, so the proxy has no remaining purpose.
    """
    try:
        import glob as _g
        cand = sorted(_g.glob("briefings/*.pdf"))
        # run_gex_from_briefing does its own newest-by-filename-date selection
        # and returns falsy on a failed parse, so no pre-check is needed here.
        # (A phantom _briefing_is_readable() guard used to sit on this line; it
        # was never defined, so the NameError silently skipped the briefing
        # EVERY day and CBOE ran instead of ground truth.)
        if cand and run_gex_from_briefing():
            print("[gex] source: briefing PDF")
            return True
    except Exception as e:
        print(f"[gex] briefing unavailable ({e})")
    try:
        if run_gex_cboe():
            print("[gex] source: CBOE real SPX chain")
            return True
    except Exception as e:
        print(f"[gex] CBOE failed ({e})")
    # No fallback by design. gex.json keeps yesterday's file, which the app
    # renders with a stale badge — an honest "we don't know today" beats a
    # confident wrong regime.
    print("[gex] NO SOURCE: no briefing and CBOE failed. gex.json NOT rewritten.")
    raise RuntimeError("no GEX source available (briefing absent, CBOE failed)")


def run_gex_from_briefing(path=None):
    """
    Write gex.json from a briefing PDF. If no path is given, use the newest PDF
    in ./briefings/. This is the SPX GEX source of record; CBOE is second.
    """
    import os, glob, re
    from datetime import datetime
    if path is None:
        cands = glob.glob("briefings/*.pdf") + glob.glob("briefings/*.PDF")
        if not cands:
            print("[gexbrief] no briefing in ./briefings/")
            return False
        # pick the LATEST by date parsed from the filename (mtime is unreliable
        # after actions/checkout resets it). Handles "..July_21_2026.pdf" and
        # ISO "..2026-07-21.pdf"; falls back to mtime if neither parses.
        MONTHS = {m: i for i, m in enumerate(
            ["january","february","march","april","may","june","july","august",
             "september","october","november","december"], 1)}
        def file_date(fp):
            name = os.path.basename(fp).lower()
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", name)
            if m:
                return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            m = re.search(r"(" + "|".join(MONTHS) + r")[_\s-]+(\d{1,2})[_\s-]+(\d{4})", name)
            if m:
                return (int(m.group(3)), MONTHS[m.group(1)], int(m.group(2)))
            return (0, 0, 0)
        dated = [(file_date(f), f) for f in cands]
        # if no filename parsed a date, fall back to mtime ordering
        if all(d == (0, 0, 0) for d, _ in dated):
            path = sorted(cands, key=os.path.getmtime, reverse=True)[0]
        else:
            path = sorted(dated, reverse=True)[0][1]
        print(f"[gexbrief] {len(cands)} briefing(s) found; using {os.path.basename(path)}")
    data = parse_gex_briefing(path)
    if not data:
        print("[gexbrief] parse failed — keeping existing gex.json")
        return None
    write_json("gex", data)
    ov = data["overview"]
    print(f"[gexbrief] gex.json from briefing: {ov['regime']}, net {ov['net_gex_B']}B, "
          f"flip {ov['gamma_flip']} ({ov['dist_to_flip_pct']}% from spot)")
    return data


# ============================================================
# SMART MONEY — congressional (PTR) + institutional (13F) activity
# Two public, legal disclosure regimes that both answer "who with an edge is
# positioned in this ticker, and when":
#   - Congress: Periodic Transaction Reports (STOCK Act 2012), 45-day lag,
#     amounts as dollar RANGES. Individual conviction.
#   - Institutions: Form 13F-HR (managers >$100M), quarterly HOLDINGS snapshots
#     (45 days after quarter-end), so buys/sells = quarter-over-quarter deltas.
#     Big flows.
# Both are inherently STALE by design — this is a pattern/context layer, never a
# real-time signal (and legally cannot be).
# ============================================================
SMART_MONEY = {
    # Free aggregated PTR feeds (static JSON). Tried in order; first that parses
    # wins. These mirror the official House Clerk + Senate eFD data.
    # BOTH chambers. These are flat arrays (one object per transaction); the
    # per-senator files are nested. The parser handles either shape.
    # The House Stock Watcher S3 bucket started returning HTTP 403 in early 2026
    # and is dead. The GitHub mirrors are what still serve. Several path
    # conventions are tried per chamber; a 404 costs one request and is logged,
    # and results are MERGED into the existing file so a partial fetch never
    # wipes verified history.
    "congress_feeds": [
        # --- Senate (confirmed live: aggregate/all_transactions.json) ---------
        "https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data/master/aggregate/all_transactions.json",
        "https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data/main/aggregate/all_transactions.json",
        # --- House (mirror; stale but multi-year history is still useful) -----
        "https://raw.githubusercontent.com/timothycarambat/house-stock-watcher-data/master/data/all_transactions.json",
        "https://raw.githubusercontent.com/timothycarambat/house-stock-watcher-data/main/data/all_transactions.json",
        "https://raw.githubusercontent.com/timothycarambat/house-stock-watcher-data/master/aggregate/all_transactions.json",
        "https://raw.githubusercontent.com/timothycarambat/house-stock-watcher-data/main/aggregate/all_transactions.json",
        # --- community backfill collaborating with Senate Stock Watcher -------
        "https://raw.githubusercontent.com/jeremiak/us-senate-financial-disclosure-data/main/data/transactions.json",
    ],
    # Curated institutional managers (name -> SEC CIK). Edit freely. CIKs are the
    # stable SEC identifier; edgartools resolves the latest 13F-HR from them.
    # Concentrated, discretionary managers only. Quant and market-making books
    # (Renaissance, Citadel, Bridgewater) were 88% of every row and carry no
    # conviction — a 13F from a stat-arb book is inventory, not a view. CIKs are
    # verified against EDGAR's registrant name at run time (see managers block
    # in the output); a wrong CIK prints STALE/MISMATCH instead of going quiet.
    "managers": {
        "Berkshire Hathaway (Buffett)":        1067983,
        "Pershing Square (Ackman)":            1336528,
        # 1006438 is Appaloosa MANAGEMENT LP, which stopped filing after 2015. The active filer
        # is Appaloosa LP. The EDGAR identity check caught this on the first run: "STALE, newest
        # 13F-HR is 2015-12-31". A manager that re-registers under a new entity is the standard
        # way a hard-coded CIK goes quietly wrong.
        "Appaloosa (Tepper)":                  1656456,
        "Duquesne Family Office (Druckenmiller)": 1536411,
        "Third Point (Loeb)":                  1040273,
        "Baupost (Klarman)":                   1061768,
        "Tiger Global (Coleman)":              1167483,
        "Lone Pine (Mandel)":                  1061165,
        "Viking Global (Halvorsen)":           1103804,
        "TCI Fund (Hohn)":                     1647251,
        "Soros Fund Management":               1029160,
        "Coatue (Laffont)":                    1135730,
        "Elliott (Singer)":                    1791786,
        "Icahn Capital":                       921669,
        # Greenlight Capital Inc (1079114) last filed 2023; the funds now report through
        # DME Capital Management, LP. Same manager, different registrant.
        "Greenlight (Einhorn)":                1489933,
        "Scion (Burry)":                       1649339,   # genuinely retired: last 13F-HR 2025-09-30, kept for the history
        "Castle Hook":                         1687241,
        "Pentwater":                           1425851,
        "ARK (Wood)":                          1697748,
        "Independent Franchise Partners":      1483866,
    },
    "congress_lookback_days": 1200,  # ~3yr: keep multi-year history for backtests
    "min_trade_value_hint": 1000,    # STOCK Act threshold
}

# Per-daily-run cap on the Yahoo ratings fetch (largest caps first). Names are
# skipped for RATINGS_FRESH_DAYS after a successful fetch, so the run advances
# through the universe and daily load drops once coverage is built.
RATINGS_DAILY_CAP = 400
RATINGS_FRESH_DAYS = 10

# Earnings dates VERIFIED from company IR / SEC filings. These override the
# cadence estimate (which is only +/- about a week because reporting lag varies
# by company). The weekly Yahoo refresh also overwrites estimates with real
# dates; this table is for names we've confirmed by hand.
EARNINGS_CONFIRMED = {
    "NVDA": {"next_date": "2026-08-26"},
    "TSLA": {"last_reported": "2026-07-22"},
}


def _norm_name(s):
    import re
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def run_congress_trades():
    """
    Fetch congressional PTR trades from a free aggregated feed, keep those whose
    ticker is in our universe (and recent), and write congress_trades.json
    grouped by ticker. Non-fatal on any network/parse failure.
    """
    import json, os, requests
    import re as re
    from datetime import datetime, timedelta

    universe = load_universe_from_csv()
    uni_tickers = set(universe.keys())
    if not uni_tickers:
        print("[congress] universe is EMPTY — keeping every ticker rather than "
              "filtering everything away. Fix the universe CSV to restore filtering.")
    cutoff = datetime.now() - timedelta(days=SMART_MONEY["congress_lookback_days"])
    print(f"[congress] universe has {len(uni_tickers)} tickers; "
          f"keeping trades newer than {cutoff.strftime('%Y-%m-%d')}")

    def norm_side(t):
        t = (t or "").lower()
        if "purchase" in t or t.strip() in ("p", "buy"):
            return "buy"
        if "sale" in t or "sold" in t or t.strip() in ("s", "sell"):
            return "sell"
        if "exchange" in t or t.strip() == "e":
            return "exchange"
        return None

    def parse_date(s):
        s = (s or "").strip()
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
            try:
                return datetime.strptime(s, fmt)
            except Exception:
                continue
        return None

    _reject = {"no_ticker": 0, "not_in_universe": 0, "no_side": 0, "too_old": 0}

    def emit(tx, member, chamber, reported):
        """Normalise ONE transaction record into our schema, or None."""
        # Senate Stock Watcher has no "ticker" field on most rows - the symbol
        # lives in asset_description as "Apple Inc. (AAPL)" or in a differently
        # named key. Reading only tx["ticker"] threw away all 8,350 records.
        tk = (tx.get("ticker") or tx.get("symbol") or tx.get("asset_ticker")
              or "").strip().upper()
        if tk in ("--", "N/A", "NONE", "-"):
            tk = ""
        if not tk:
            desc = (tx.get("asset_description") or tx.get("asset_name")
                    or tx.get("asset") or tx.get("description") or "")
            m = re.search(r"\(([A-Z][A-Z0-9.\-]{0,5})\)", desc)
            if m:
                tk = m.group(1).upper()
            elif desc:
                tk = (_cusip_ticker_from_universe(desc.split("(")[0].strip(),
                                                  _sen_names) or "")
        if not tk:
            _reject["no_ticker"] += 1
            return None
        # Collect EVERY ticker. Filtering here throws away data we cannot get
        # back later - the universe will grow (EU names, other assets) and the
        # dashboard already shows only what it looks up. Coverage is recorded,
        # not enforced.
        if uni_tickers and tk not in uni_tickers:
            _reject["not_in_universe"] += 1
        side = norm_side(tx.get("type") or tx.get("transaction_type")
                         or tx.get("transaction") or tx.get("order_type"))
        if not side:
            _reject["no_side"] += 1
            return None
        td = parse_date(tx.get("transaction_date") or tx.get("date"))
        if td and td < cutoff:
            _reject["too_old"] += 1
            return None
        return tk, {
            "member": member, "chamber": chamber,
            "date": td.strftime("%Y-%m-%d") if td else (tx.get("transaction_date") or ""),
            "reported": reported or tx.get("disclosure_date") or "",
            "side": side, "amount": tx.get("amount") or "",
            "owner": tx.get("owner") or "",
            "asset_type": tx.get("asset_type") or "Stock",
        }

    _sen_names = _sec_name_ticker_map()
    by_ticker = {}
    n_trades, n_seen = 0, 0
    chambers_done = set()
    for url in SMART_MONEY["congress_feeds"]:
        _ch = "senate" if "senate" in url else "house"
        if _ch in chambers_done:
            continue   # already got this chamber from an earlier mirror
        try:
            r = requests.get(url, timeout=90,
                             headers={"User-Agent": "phoenix-smartmoney/1.0"})
            if r.status_code != 200 or not r.content:
                print(f"[congress] {url.split('/')[-1]}: HTTP {r.status_code}")
                continue
            raw = r.json()
        except Exception as e:
            print(f"[congress] feed failed ({url.split('/')[2]}): {e}")
            continue
        if not isinstance(raw, list):
            print(f"[congress] {url.split('/')[2]}: unexpected payload type")
            continue

        got_here = 0
        for rec in raw:
            if not isinstance(rec, dict):
                continue
            n_seen += 1
            # WHO filed it — field name varies by feed
            member = (rec.get("representative") or rec.get("senator")
                      or rec.get("office") or rec.get("member")
                      or (f"{rec.get('first_name','')} {rec.get('last_name','')}").strip()
                      or "Unknown")
            member = member.replace("Hon. ", "").strip()
            chamber = ("Senate" if (rec.get("senator") or "senator" in member.lower()
                                    or "senate" in url) else "House")
            reported = rec.get("disclosure_date") or rec.get("date_recieved") or ""
            nested = rec.get("transactions")
            if isinstance(nested, list):
                # NESTED shape: filer -> transactions[]
                for tx in nested:
                    if not isinstance(tx, dict):
                        continue
                    out = emit(tx, member, chamber, reported)
                    if out:
                        by_ticker.setdefault(out[0], []).append(out[1])
                        n_trades += 1; got_here += 1
            else:
                # FLAT shape: the record IS the transaction
                out = emit(rec, member, chamber, reported)
                if out:
                    by_ticker.setdefault(out[0], []).append(out[1])
                    n_trades += 1; got_here += 1
        print(f"[congress] {_ch}: {len(raw)} records -> {got_here} usable trades "
              f"({url.split('/')[-2]}/{url.split('/')[-1]})")
        if not got_here and raw:
            print(f"[congress]   rejected: {_reject}")
            _k = raw[0] if isinstance(raw[0], dict) else {}
            print(f"[congress]   first record keys: {sorted(_k)[:14]}")
        if got_here:
            chambers_done.add(_ch)

    if n_seen == 0:
        print("[congress] no feed reachable — keeping existing file")
        return None

    # MERGE with what's already on file (fix 2026-07-23). The committed file may
    # hold hand-verified historical trades that predate the lookback window, and
    # a flaky/partial feed must never wipe them. Dedupe on
    # (member, date, side, amount).
    existing = {}
    ep = os.path.join(OUTPUTS_DIR, "congress_trades.json")
    if os.path.exists(ep):
        try:
            existing = json.load(open(ep)).get("tickers", {})
        except Exception:
            existing = {}
    if n_trades == 0:
        print("[congress] feed returned 0 usable trades — keeping existing file intact")
        return None
    merged = {tk: list(rows) for tk, rows in existing.items()}
    added = 0
    for tk, rows in by_ticker.items():
        seen = {(r.get("member"), r.get("date"), r.get("side"), r.get("amount"))
                for r in merged.get(tk, [])}
        for r in rows:
            key = (r.get("member"), r.get("date"), r.get("side"), r.get("amount"))
            if key not in seen:
                merged.setdefault(tk, []).append(r)
                seen.add(key)
                added += 1
    for tk in merged:
        merged[tk].sort(key=lambda x: x.get("date", ""), reverse=True)
    total = sum(len(v) for v in merged.values())
    payload = {"asof": _now(), "source": "STOCK Act PTR (aggregated public feed + committed history)",
               "note": "45-day disclosure lag; amounts are ranges as filed. "
                       "Merged with committed history so verified older trades persist.",
               "ticker_count": len(merged), "trade_count": total,
               "tickers": merged}
    write_json("congress_trades", payload)
    print(f"[congress] congress_trades.json: {total} trades across {len(merged)} tickers "
          f"({added} new from feed, {total-added} retained)")
    return payload


# 13F issuer names carry filing suffixes our universe names never do:
# "ALPHABET INC CL C", "APPLE INC COM", "META PLATFORMS INC CL A". Strip them
# before matching, otherwise most holdings fall through to a CUSIP key and the
# dashboard - which looks up by TICKER - finds nothing.
_13F_SUFFIXES = ("classa", "classb", "classc", "clsa", "clsb", "clsc",
                 "cla", "clb", "clc", "com", "cmn", "commonstock", "shs",
                 "sharesclassa", "sponsoredadr", "spadr", "adr", "ads",
                 "newcom", "new", "reit", "unit", "units", "del", "md",
                 "par", "usd", "ordshs", "ord")


def _strip_issuer_suffix(key):
    changed = True
    while changed and len(key) > 4:
        changed = False
        for suf in _13F_SUFFIXES:
            if key.endswith(suf) and len(key) - len(suf) > 3:
                key = key[: -len(suf)]
                changed = True
    return key


def _sec_name_ticker_map():
    """
    name -> ticker for ~10k US registrants, from SEC's own free file.

    THIS IS WHY 13F MAPPING WAS 0%: universe.csv has only ticker, sector,
    industry, market_cap - no company name - so the issuer-name map built from
    it was always empty. SEC's company_tickers.json carries the registrant
    titles, which is exactly the naming convention 13F filings use.
    Cached in outputs/ so it is fetched once a day at most.
    """
    import os, json, time, requests
    cache = os.path.join(OUTPUTS_DIR, "sec_name_map.json")
    try:
        if os.path.exists(cache) and (time.time() - os.path.getmtime(cache)) < 86400:
            return json.load(open(cache))
    except Exception:
        pass
    ident = os.environ.get("SEC_IDENTITY", "Phoenix research bot")
    out = {}
    try:
        r = requests.get("https://www.sec.gov/files/company_tickers.json",
                         headers={"User-Agent": ident}, timeout=60)
        r.raise_for_status()
        data = r.json()
        rows = data.values() if isinstance(data, dict) else data
        for row in rows:
            tk = (row.get("ticker") or "").strip().upper()
            nm = _norm_name(row.get("title"))
            if tk and nm and nm not in out:
                out[nm] = tk
                stripped = _strip_issuer_suffix(nm)
                if stripped and stripped not in out:
                    out[stripped] = tk
        print(f"[secmap] {len(out)} company names from SEC company_tickers.json")
        try:
            json.dump(out, open(cache, "w"))
        except Exception:
            pass
    except Exception as e:
        print(f"[secmap] fetch failed ({e}) - issuer-name mapping will be weak")
    return out


def _cusip_ticker_from_universe(issuer_name, universe_by_name):
    """Best-effort issuer-name -> ticker match against our universe."""
    key = _norm_name(issuer_name)
    if not key:
        return None
    if key in universe_by_name:
        return universe_by_name[key]
    stripped = _strip_issuer_suffix(key)
    if stripped in universe_by_name:
        return universe_by_name[stripped]
    best = None
    for nm, tk in universe_by_name.items():
        if not nm or len(nm) <= 4:
            continue
        if nm == stripped or nm.startswith(stripped) or stripped.startswith(nm):
            # prefer the closest-length match: "alphabetinc" over "alphabetincb"
            if best is None or abs(len(nm) - len(stripped)) < best[0]:
                best = (abs(len(nm) - len(stripped)), tk)
    return best[1] if best else None


def _sec_entity(cik, identity):
    """EDGAR's own name for a CIK and the report date of its newest 13F-HR.

    The one check that makes a wrong or retired CIK visible: Greenlight sat on 2023 filings for
    months and nothing said so. Returns {"name", "latest_13f", "n_13f"} or {} on failure.
    """
    import requests
    H = {"User-Agent": identity, "Accept-Encoding": "gzip, deflate"}
    cik_int = int(str(cik).lstrip("CIK").lstrip("0") or 0)
    try:
        sub = requests.get(f"https://data.sec.gov/submissions/CIK{cik_int:010d}.json", headers=H, timeout=30)
        sub.raise_for_status()
        j = sub.json()
        rec = (j.get("filings") or {}).get("recent") or {}
        forms, rds = rec.get("form") or [], rec.get("reportDate") or []
        dates = sorted((rds[i] for i, f in enumerate(forms) if f in ("13F-HR", "13F-HR/A") and i < len(rds)), reverse=True)
        return {"name": j.get("name"), "latest_13f": dates[0] if dates else None, "n_13f": len(dates)}
    except Exception as e:
        return {"error": str(e)[:120]}


def _sec_13f_snaps(cik, quarters, identity, universe_by_name):
    """
    Read a manager's recent 13F-HR information tables straight from SEC EDGAR
    over plain HTTP. No third-party client: edgartools was a single point of
    failure for this whole feature and failed silently per manager.

    Returns [(period_end, {key: {shares, value, ticker, name}}), ...] newest first.
    """
    import requests
    import xml.etree.ElementTree as ET
    from time import sleep

    H = {"User-Agent": identity, "Accept-Encoding": "gzip, deflate"}
    cik_int = int(str(cik).lstrip("CIK").lstrip("0") or 0)
    sub = requests.get(f"https://data.sec.gov/submissions/CIK{cik_int:010d}.json",
                       headers=H, timeout=30)
    sub.raise_for_status()
    rec = (sub.json().get("filings") or {}).get("recent") or {}
    forms = rec.get("form") or []
    accs = rec.get("accessionNumber") or []
    rds = rec.get("reportDate") or []
    picks = [(accs[i], rds[i]) for i, f in enumerate(forms)
             if f in ("13F-HR", "13F-HR/A")][:quarters]

    out = []
    for acc, rd in picks:
        base = (f"https://www.sec.gov/Archives/edgar/data/"
                f"{cik_int}/{str(acc).replace('-', '')}")
        try:
            items = requests.get(base + "/index.json", headers=H,
                                 timeout=30).json()["directory"]["item"]
        except Exception as e:
            print(f"[13f]   index failed for {acc}: {e}")
            continue
        table = None
        for it in items:
            n = it.get("name", "")
            if not n.lower().endswith(".xml"):
                continue
            try:
                txt = requests.get(f"{base}/{n}", headers=H, timeout=30).text
            except Exception:
                continue
            if "infoTable" in txt:
                table = txt
                break
            sleep(0.12)
        if not table:
            continue
        try:
            root = ET.fromstring(table)
        except Exception as e:
            print(f"[13f]   xml parse failed for {acc}: {e}")
            continue

        hold = {}
        for el in root.iter():
            if not el.tag.endswith("infoTable"):
                continue
            vals = {}
            for c in el.iter():
                tag = c.tag.split("}")[-1]
                if c.text and c.text.strip():
                    vals.setdefault(tag, c.text.strip())
            name = vals.get("nameOfIssuer", "")
            cusip = vals.get("cusip", "")
            try:
                value = float(vals.get("value") or 0)
            except Exception:
                value = 0.0
            try:
                shares = float(vals.get("sshPrnamt") or 0)
            except Exception:
                shares = 0.0
            tk = _cusip_ticker_from_universe(name, universe_by_name) or ""
            key = tk or cusip
            if not key:
                continue
            cur = hold.setdefault(key, {"shares": 0, "value": 0,
                                        "ticker": tk, "name": name})
            cur["shares"] += shares
            cur["value"] += value
        if hold:
            out.append((str(rd)[:10], hold))
        sleep(0.15)

    out.sort(key=lambda x: x[0], reverse=True)
    return out


def run_house_ptr(year=None, max_filings=None):
    """
    Current-year House PTRs straight from the Clerk of the House. This is the
    official source and it is free: the S3/GitHub mirrors we used before are
    either dead (403 since early 2026) or frozen at mid-2025.

    NOTE: politician trades are NOT in SEC EDGAR. The STOCK Act routes them to
    the Clerk of the House and the Senate Office of Public Records.

      {YEAR}FD.zip  ->  {YEAR}FD.xml  ->  filter FilingType='P'
                    ->  /ptr-pdfs/{YEAR}/{DocID}.pdf  ->  pdftotext  ->  rows

    Each PDF transaction row carries a "(TICKER) [TYPE]" marker, which is what we
    anchor the parse on. Merges into congress_trades.json; never overwrites.
    """
    import io, os, re, json, zipfile, subprocess, requests
    from datetime import datetime, timedelta

    year = year or datetime.now().year
    max_filings = int(max_filings or os.environ.get("HOUSE_PTR_MAX", "400"))
    base = "https://disclosures-clerk.house.gov/public_disc"
    # The Clerk answers a plain browser; a bare bot UA has been getting a fast
    # non-200 (the step "succeeded" in 0.1s for 27 days). Say who we are in the
    # UA string, but look like a browser to the CDN.
    H = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 " +
                       os.environ.get("SEC_IDENTITY", "phoenix-research"),
         "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9",
         "Referer": "https://disclosures-clerk.house.gov/FinancialDisclosure"}

    try:
        z = requests.get(f"{base}/financial-pdfs/{year}FD.zip", headers=H, timeout=120)
        if z.status_code != 200:                     # one retry after a pause; CDNs rate-limit bursts
            import time as _tm; _tm.sleep(3)
            z = requests.get(f"{base}/financial-pdfs/{year}FD.zip", headers=H, timeout=120)
        if z.status_code != 200:
            _snip = (z.text or "")[:160].replace("\n", " ")
            print(f"[house] {year}FD.zip -> HTTP {z.status_code} · {dict(z.headers).get('Server','')} · {_snip}")
            sb_heartbeat("house_ptr", False, f"{year}FD.zip HTTP {z.status_code} · {_snip[:120]}")
            return None
        zf = zipfile.ZipFile(io.BytesIO(z.content))
        xml_name = next((n for n in zf.namelist() if n.lower().endswith(".xml")), None)
        if not xml_name:
            print(f"[house] no XML inside {year}FD.zip")
            return None
        import xml.etree.ElementTree as ET
        root = ET.fromstring(zf.read(xml_name))
    except Exception as e:
        print(f"[house] index fetch failed: {type(e).__name__}: {e}")
        sb_heartbeat("house_ptr", False, f"index fetch failed: {type(e).__name__}: {str(e)[:160]}")
        return None

    filings = []
    for m in root.iter():
        if not m.tag.endswith("Member"):
            continue
        g = {}
        for c in m:
            g[c.tag.split("}")[-1]] = (c.text or "").strip()
        if (g.get("FilingType") or "").upper() != "P":
            continue
        doc = g.get("DocID")
        if not doc:
            continue
        filings.append({
            "doc": doc,
            "member": " ".join(x for x in (g.get("First"), g.get("Last")) if x).strip(),
            "filed": g.get("FilingDate") or "",
            "state": g.get("StateDst") or "",
        })

    def _fd(s_):
        for f_ in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
            try:
                return datetime.strptime(s_, f_)
            except Exception:
                continue
        return None

    seen_path = os.path.join(OUTPUTS_DIR, "house_ptr_seen.json")
    try:
        seen_docs = set(json.load(open(seen_path)))
    except Exception:
        seen_docs = set()
    # v1 seen-file marked docs seen before checking whether anything was parsed;
    # on 8 Sep it swallowed ~140 filings (Pelosi's 21 Aug PTR among them) on a run
    # that extracted nothing. v2 keeps only ids the file can vouch for.
    if seen_docs and not any(str(x).startswith("v2:") for x in seen_docs):
        _keep = {x for x in seen_docs if not (str(x).isdigit() and 20035000 < int(x) < 90000000)}
        print(f"[house] seen-file is v1: keeping {len(_keep)} ids, re-parsing {len(seen_docs) - len(_keep)} "
              "post-12-Aug docs that were marked seen without rows")
        seen_docs = _keep
    seen_docs.discard("v2:")
    import shutil as _sh
    if not _sh.which("pdftotext"):
        print("[house] pdftotext is not installed on this runner — cannot parse PTR PDFs")
        sb_heartbeat("house_ptr", False, "pdftotext missing on runner (apt-get install poppler-utils)")
        return None
    before = len(filings)
    filings = [f for f in filings if f["doc"] not in seen_docs]
    if before != len(filings):
        print(f"[house] {before - len(filings)} filings already parsed on an "
              f"earlier run - skipping them")
    filings.sort(key=lambda f: (_fd(f["filed"]) or datetime(1900, 1, 1)), reverse=True)
    print(f"[house] {year}FD.xml: {len(filings)} PTR filings; "
          f"parsing the {min(max_filings, len(filings))} most recent")
    filings = filings[:max_filings]

    universe = load_universe_from_csv()
    uni = set(universe.keys())
    TICK = re.compile(r"\(([A-Z][A-Z0-9.\-]{0,5})\)")
    DATE = re.compile(r"(\d{2}/\d{2}/\d{4})")
    MONEY = re.compile(r"\$[\d,]+")
    by_ticker, n_rows, n_pdf, fails = {}, 0, 0, 0
    parsed_docs = set()                       # only these become "seen"
    fail_kinds = {}

    for f in filings:
        url = f"{base}/ptr-pdfs/{year}/{f['doc']}.pdf"
        try:
            r = requests.get(url, headers=H, timeout=60)
            if r.status_code != 200:
                fails += 1
                fail_kinds[f"HTTP {r.status_code}"] = fail_kinds.get(f"HTTP {r.status_code}", 0) + 1
                continue
            p = subprocess.run(["pdftotext", "-layout", "-", "-"],
                               input=r.content, capture_output=True, timeout=60)
            text = p.stdout.decode("utf-8", "ignore")
            if p.returncode != 0 or not text.strip():
                fails += 1
                fail_kinds["pdftotext empty"] = fail_kinds.get("pdftotext empty", 0) + 1
                continue
        except Exception as e:
            fails += 1
            fail_kinds[type(e).__name__] = fail_kinds.get(type(e).__name__, 0) + 1
            if fails <= 3:
                print(f"[house]   {f['doc']}: {type(e).__name__}: {e}")
            continue
        n_pdf += 1
        parsed_docs.add(f["doc"])
        lines = text.split("\n")
        for i, ln in enumerate(lines):
            mt = TICK.search(ln)
            if not mt:
                continue
            tk = mt.group(1).upper()
            _in_uni = (not uni) or (tk in uni)   # recorded below, never a filter
            # "(BE) [ST]" = stock, "[OP]" = option, "[AB]" = asset-backed... A call
            # option purchase is not a share purchase; keep the type on the row.
            _mat = re.search(r"\(" + re.escape(tk) + r"\)\s*\[([A-Z]{2})\]", ln)
            _atype = {"ST": "Stock", "OP": "Stock Option", "AB": "Asset-Backed", "CS": "Corporate Bond",
                      "GS": "Government Security", "MF": "Mutual Fund", "EF": "ETF", "OT": "Other"}.get(
                _mat.group(1) if _mat else "", "Stock")
            # The ticker sits on the line BELOW the transaction row - the asset
            # name wraps, so "(CCI) [ST]" follows "Crown Castle Inc. Common
            # Stock  S  06/30/2026 ...". Looking forward found nothing; look back.
            window = " ".join(lines[max(0, i - 3): i + 2])
            dts = DATE.findall(window)
            if not dts:
                continue
            _cut = window.find(dts[0])
            _pre, _post = window[:_cut], window[_cut:]
            side = None
            for _m in re.finditer(r"\b(P|S|E)\b(?:\s*\(partial\))?", _pre):
                side = {"P": "buy", "S": "sell", "E": "exchange"}[_m.group(1)]
            if re.search(r"urchase", _pre):
                side = "buy"
            if re.search(r"\bSale\b|\bsold\b", _pre):
                side = "sell"
            _money = MONEY.findall(_post)   # after the date, so the "$200?" header is excluded
            amt = (f"{_money[0]} - {_money[1]}" if len(_money) >= 2 else "")
            if not side or side == "exchange":
                continue
            d = _fd(dts[0])
            if not d:
                continue
            # sanity: a transaction cannot post-date the filing that discloses
            # it, and a pre-2020 date inside a current filing is a bond maturity
            # misread as a trade date
            _rep = _fd(f["filed"])
            if d.year < 2020 or (_rep and d.date() > _rep.date()):
                continue
            _own = re.search(r"\b(SP|JT|DC)\b", window[:_cut])
            by_ticker.setdefault(tk, []).append({
                "in_universe": _in_uni,
                "date": d.strftime("%Y-%m-%d"),
                "member": f["member"],
                "chamber": "House",
                "side": side,
                "amount": amt,
                "asset_type": _atype,
                "owner": _own.group(1) if _own else "",
                "reported": (_fd(f["filed"]).strftime("%Y-%m-%d")
                             if _fd(f["filed"]) else ""),
                "source": "House Clerk PTR",
            })
            n_rows += 1

    try:
        seen_docs.update(parsed_docs)         # fetched and text-extracted; a failed doc is retried tomorrow
        json.dump(sorted(seen_docs | {"v2:"}), open(seen_path, "w"))
    except Exception:
        pass
    _inuni = sum(1 for v in by_ticker.values() for r in v if r.get("in_universe"))
    print(f"[house] parsed {n_pdf} PDFs -> {n_rows} transactions across "
          f"{len(by_ticker)} tickers ({fails} fetch/parse failures)")
    print(f"[house] {_inuni} rows are in the current universe, "
          f"{n_rows - _inuni} kept for later expansion")
    sb_heartbeat("house_ptr", True, f"{n_pdf} PDFs · {n_rows} rows · {len(by_ticker)} tickers · {fails} failures {fail_kinds}")
    if not n_rows:
        print("[house] nothing parsed - keeping existing file")
        sb_heartbeat("house_ptr", n_pdf == 0 and len(filings) == 0,
                     f"{len(filings)} unseen filings · {n_pdf} PDFs parsed · {fails} fetch/parse failures {fail_kinds} · 0 rows")
        return None

    ep = os.path.join(OUTPUTS_DIR, "congress_trades.json")
    existing = {}
    if os.path.exists(ep):
        try:
            existing = json.load(open(ep)).get("tickers", {}) or {}
        except Exception:
            existing = {}
    merged = {tk: list(rows) for tk, rows in existing.items()}
    added = 0
    for tk, rows in by_ticker.items():
        # asset type is part of identity: Pelosi's 24 Jul BE stock and BE call option
        # share member/date/side/band and collapsed into one row without it
        seen = {(r.get("member"), r.get("date"), r.get("side"), r.get("amount"), r.get("asset_type") or "Stock")
                for r in merged.get(tk, [])}
        for r in rows:
            k = (r.get("member"), r.get("date"), r.get("side"), r.get("amount"), r.get("asset_type") or "Stock")
            if k in seen:
                continue
            merged.setdefault(tk, []).append(r)
            _note_new_filing("House Clerk PTR", r["member"], tk, r["side"], r["date"], r.get("reported",""), r.get("amount",""), {"asset_type": r.get("asset_type","")})
            seen.add(k)
            added += 1
    for tk in merged:
        merged[tk].sort(key=lambda x: x.get("date", ""), reverse=True)
    write_json("congress_trades", {
        "asof": _now(),
        "source": "House Clerk PTR (official) + Senate mirror + committed history",
        "ticker_count": len(merged),
        "trade_count": sum(len(v) for v in merged.values()),
        "tickers": merged,
    })
    # member-keyed index: the basis for politician pages, kept in step with
    # the ticker-keyed file so the daily run never leaves the two out of sync.
    by_member = {}
    for tk, rows in merged.items():
        for r in rows:
            nm = r.get("member")
            if not nm:
                continue
            by_member.setdefault(nm, []).append(dict(r, ticker=tk))
    MID = {"$1,001 - $15,000": 8000, "$15,001 - $50,000": 32500,
           "$50,001 - $100,000": 75000, "$100,001 - $250,000": 175000,
           "$250,001 - $500,000": 375000, "$500,001 - $1,000,000": 750000,
           "$1,000,001 - $5,000,000": 3000000}
    members = {}
    for nm, rows in by_member.items():
        rows.sort(key=lambda x: x.get("date", ""), reverse=True)
        counts = {}
        for r in rows:
            counts[r["ticker"]] = counts.get(r["ticker"], 0) + 1
        members[nm] = {
            "member": nm,
            "chamber": rows[0].get("chamber", ""),
            "state": rows[0].get("state", ""),
            "trade_count": len(rows),
            "buy_notional_est": sum(MID.get(r.get("amount"), 0)
                                    for r in rows if r.get("side") == "buy"),
            "sell_notional_est": sum(MID.get(r.get("amount"), 0)
                                     for r in rows if r.get("side") == "sell"),
            "first_trade": rows[-1].get("date", ""),
            "last_trade": rows[0].get("date", ""),
            "top_tickers": sorted(counts.items(), key=lambda x: -x[1])[:12],
            "trades": rows[:400],
        }
    write_json("politicians", {
        "asof": _now(),
        "source": "House Clerk PTR + Senate mirror",
        "member_count": len(members),
        "members": members,
    })
    print(f"[house] merged {added} new House transactions; "
          f"file now has {len(merged)} tickers, {len(members)} members")
    return added


def run_institutional_13f(identity=None, quarters=5):
    """
    Build a ROLLING HISTORY of institutional position changes from SEC 13F-HR.

    First run walks back `quarters` filings per manager (~1 year) and computes the
    change between each consecutive pair. Later runs only process (manager,
    quarter) pairs that aren't already stored — everything previously computed is
    kept as an archive. So history is built once, then extended incrementally.

    edgartools is a free, no-API-key SEC EDGAR client. SEC's fair-access policy
    wants a real contact in the User-Agent: set SEC_IDENTITY. Non-fatal on failure.
    """
    import json, os
    identity = identity or os.environ.get("SEC_IDENTITY") or "Phoenix Research phoenix@example.com"
    print(f"[13f] identity={identity!r} — reading SEC EDGAR over HTTP")

    universe = load_universe_from_csv()
    # secondary classes share the issuer's name; iterate them first so the
    # primary line (cap_primary) overwrites and wins the map
    universe_by_name = {_norm_name(v.get("name")): tk
                        for tk, v in sorted(universe.items(),
                                            key=lambda kv: bool(kv[1].get("cap_primary", True)))
                        if v.get("name")}
    # universe.csv carries no company name, so this map is normally empty.
    # SEC's own registrant list is the reliable source; keep universe entries
    # on top of it where they exist.
    sec_names = _sec_name_ticker_map()
    if sec_names:
        merged_names = dict(sec_names)
        merged_names.update(universe_by_name)
        universe_by_name = merged_names
    print(f"[13f] issuer-name map has {len(universe_by_name)} entries")

    # ---- load the archive so we only compute what's missing ----
    # The archive is REBUILT from scratch whenever the roster or the storage rules change
    # (roster_hash), because rows written by older code cannot be told apart from new ones.
    import hashlib
    roster_hash = hashlib.sha1(json.dumps(sorted(SMART_MONEY["managers"].items()), default=str).encode()
                               + b"|rules=v2-hold-stored-done-when-mapped").hexdigest()[:12]
    path = os.path.join(OUTPUTS_DIR, "institutional_holdings.json")
    by_ticker, done, mgr_meta = {}, set(), {}
    if os.path.exists(path):
        try:
            prev = json.load(open(path))
            if prev.get("roster_hash") == roster_hash and os.environ.get("PHOENIX_13F_REBUILD") != "1":
                by_ticker = prev.get("tickers", {}) or {}
                done = {tuple(x) for x in (prev.get("_done") or [])}
                mgr_meta = prev.get("managers") or {}
            else:
                print(f"[13f] roster/rules changed ({prev.get('roster_hash')} -> {roster_hash}): REBUILDING the archive")
        except Exception:
            by_ticker, done, mgr_meta = {}, set(), {}
    before = sum(len(v) for v in by_ticker.values())

    def holdings_map(obj):
        """{key: {shares, value, ticker, name}} for one 13F filing."""
        out = {}
        df = getattr(obj, "holdings", None)
        if df is None:
            return out
        rows = df.to_dict("records") if hasattr(df, "to_dict") else df
        for row in rows:
            cusip = str(row.get("Cusip") or row.get("cusip") or "").strip()
            name = row.get("Issuer") or row.get("issuer") or row.get("nameOfIssuer") or ""
            tk = (row.get("Ticker") or row.get("ticker") or "").strip().upper()
            if not tk:
                tk = _cusip_ticker_from_universe(name, universe_by_name) or ""
            shares = row.get("Shares") or row.get("shares") or row.get("sshPrnamt") or 0
            value = row.get("Value") or row.get("value") or 0
            try:
                shares = float(shares); value = float(value)
            except Exception:
                shares, value = 0, 0
            key = tk or cusip
            if not key:
                continue
            cur = out.setdefault(key, {"shares": 0, "value": 0, "ticker": tk, "name": name})
            cur["shares"] += shares
            cur["value"] += value
        return out

    def qdate(obj):
        for attr in ("report_period", "period_of_report", "periodOfReport"):
            v = getattr(obj, attr, None)
            if v:
                return str(v)[:10]
        return None

    added, mgrs_ok = 0, 0
    import datetime as _dt
    for mgr, cik in SMART_MONEY["managers"].items():
        try:
            ent = _sec_entity(cik, identity)
            meta = {"cik": cik, "edgar_name": ent.get("name"), "latest_13f": ent.get("latest_13f"),
                    "quarters": [], "status": "ok"}
            if ent.get("error"):
                meta["status"] = "unreachable: " + ent["error"]
            elif ent.get("latest_13f"):
                age = (_dt.date.today() - _dt.date.fromisoformat(ent["latest_13f"])).days
                if age > 200:
                    meta["status"] = (f"STALE: newest 13F-HR is {ent['latest_13f']}, {age} days old — "
                                      + ("this manager has stopped filing" if age < 500 else
                                         "almost certainly the wrong CIK; check whether the manager re-registered "
                                         "under a new entity, as Appaloosa and Greenlight both did"))
            else:
                meta["status"] = "NO 13F-HR filings under this CIK — wrong CIK"
            print(f"[13f] {mgr} -> EDGAR '{ent.get('name')}', newest 13F {ent.get('latest_13f')}"
                  + ("" if meta["status"] == "ok" else f"  <-- {meta['status']}"))
            mgr_meta[mgr] = meta
            if meta["status"] != "ok" and not ent.get("latest_13f"):
                continue
            snaps = _sec_13f_snaps(cik, quarters, identity, universe_by_name)
            meta["quarters"] = [q for q, _ in snaps]
            _pos = sum(len(h) for _, h in snaps)
            _tk = sum(1 for _, h in snaps for v in h.values() if v.get("ticker"))
            meta["positions"], meta["mapped"] = _pos, _tk
            print(f"[13f] {mgr}: {len(snaps)} filings, {_pos} positions, "
                  f"{_tk} mapped to tickers"
                  + ("  <-- LOW, issuer-name matching is failing"
                     if _pos and _tk < _pos * 0.4 else ""))
            if len(snaps) < 2:
                print(f"[13f] {mgr}: SKIPPED — need 2 filings to diff")
                meta["status"] = "fewer than 2 filings"
                continue
            mgrs_ok += 1
            # diff each consecutive pair -> events dated at the NEWER quarter
            for i in range(len(snaps) - 1):
                qd, cur = snaps[i]
                _, prv = snaps[i + 1]
                if (mgr, qd) in done:
                    continue          # already archived
                mapped_here = sum(1 for h in cur.values() if h.get("ticker"))
                if mapped_here < 5:
                    # A quarter with nothing mapped is a parse or mapping failure, not a
                    # quiet fund. Ten managers sat "done" for five quarters with zero rows.
                    print(f"[13f] {mgr} {qd}: only {mapped_here} holdings mapped — NOT marking done, will retry")
                    meta["status"] = f"mapping failed for {qd} ({mapped_here} mapped)"
                    continue
                for key, h in cur.items():
                    tk = h["ticker"]
                    if not tk or (universe and tk not in universe):
                        continue
                    p = prv.get(key, {"shares": 0, "value": 0})
                    dsh = h["shares"] - p["shares"]
                    if p["shares"] == 0 and h["shares"] > 0:
                        action = "NEW"
                    elif h["shares"] == 0 and p["shares"] > 0:
                        action = "EXIT"   # a zero-share line in the newer filing is a sale to zero, not a trim
                    elif h["shares"] == 0:
                        continue          # zero both sides: nothing to say
                    elif h["shares"] > p["shares"]:
                        action = "ADD"
                    elif h["shares"] < p["shares"]:
                        action = "TRIM"
                    else:
                        action = "HOLD"   # stored: the grid needs "=" to mean "held, unchanged"
                    by_ticker.setdefault(tk, []).append({
                        "manager": mgr, "action": action,
                        "shares": int(h["shares"]), "value_usd": int(h["value"]),
                        "shares_delta": int(dsh),
                        "pct_change": (round(dsh / p["shares"] * 100, 1) if p["shares"] else None),
                        "quarter": qd,
                    })
                    added += 1
                for key, p in prv.items():
                    if key in cur or not p.get("ticker") or (universe and p["ticker"] not in universe):
                        continue
                    by_ticker.setdefault(p["ticker"], []).append({
                        "manager": mgr, "action": "EXIT",
                        "shares": 0,
                        # keep the value they held so the exit has a real size
                        "value_usd": int(p.get("value") or 0),
                        "prior_value_usd": int(p.get("value") or 0),
                        "shares_delta": -int(p["shares"]), "pct_change": -100.0,
                        "quarter": qd,
                    })
                    added += 1
                done.add((mgr, qd))
        except Exception as e:
            print(f"[13f] {mgr} (CIK {cik}) failed: {e}")
            continue

    if not by_ticker:
        print("[13f] nothing fetched and no archive — leaving file untouched")
        return None
    # dedupe + sort newest-first within each ticker
    prio = {"NEW": 0, "ADD": 1, "HOLD": 2, "TRIM": 3, "EXIT": 4}
    for tk in by_ticker:
        seen, uniq = set(), []
        for h in by_ticker[tk]:
            k = (h.get("manager"), h.get("quarter"), h.get("action"), h.get("shares_delta"))
            if k in seen:
                continue
            seen.add(k); uniq.append(h)
        uniq.sort(key=lambda x: (x.get("quarter") or "", -prio.get(x.get("action"), 9)), reverse=True)
        by_ticker[tk] = uniq

    total = sum(len(v) for v in by_ticker.values())
    latest_q = max((q for m in mgr_meta.values() for q in (m.get("quarters") or [])), default=None)
    for m in mgr_meta.values():          # filed the latest quarter, or not in yet (Pershing on 3 Sep)
        m["latest_in"] = bool(latest_q and latest_q in (m.get("quarters") or []))
    write_json("institutional_holdings", {
        "asof": _now(),
        "source": "SEC Form 13F-HR (quarterly institutional holdings)",
        "note": f"Rolling ~{quarters}-quarter history of position changes incl. HOLD. Rebuilt when the "
                f"roster or rules change (roster_hash); otherwise extended incrementally.",
        "roster_hash": roster_hash,
        "latest_quarter": latest_q,
        "managers_tracked": len(SMART_MONEY["managers"]),
        "managers_fetched": mgrs_ok,
        "managers": mgr_meta,
        "quarters_span": quarters,
        "ticker_count": len(by_ticker), "change_count": total,
        "_done": sorted([list(x) for x in done]),
        "tickers": by_ticker})
    print(f"[13f] institutional_holdings.json: {total} changes across {len(by_ticker)} tickers "
          f"({added} new this run, {before} archived) from {mgrs_ok}/{len(SMART_MONEY['managers'])} managers")
    return by_ticker



# Committee jurisdiction -> the Phoenix sectors it touches. Deliberately coarse: the question a
# reader asks is "does this person's job touch the thing they just bought", and a coarse yes is
# more honest than a fine-grained guess. Names match the unitedstates/congress-legislators data.
COMMITTEE_SECTORS = {
    "Armed Services": ["Electronic technology", "Industrial services", "Producer manufacturing"],
    "Energy and Commerce": ["Energy minerals", "Health technology", "Health services", "Utilities", "Technology services", "Communications"],
    "Energy and Natural Resources": ["Energy minerals", "Utilities", "Non-energy minerals"],
    "Financial Services": ["Finance"],
    "Banking, Housing, and Urban Affairs": ["Finance"],
    "Agriculture": ["Process industries", "Consumer non-durables"],
    "Health, Education, Labor, and Pensions": ["Health technology", "Health services"],
    "Commerce, Science, and Transportation": ["Technology services", "Electronic technology", "Transportation", "Communications"],
    "Transportation and Infrastructure": ["Transportation", "Industrial services"],
    "Science, Space, and Technology": ["Electronic technology", "Technology services"],
    "Intelligence": ["Electronic technology", "Technology services"],
    "Homeland Security": ["Electronic technology", "Industrial services"],
    "Judiciary": ["Technology services", "Communications"],
    "Ways and Means": ["Finance", "Health services"],
    "Appropriations": [],
}
SMART_MONEY["legislators"] = {
    "people": "https://unitedstates.github.io/congress-legislators/legislators-current.json",
    "committees": "https://unitedstates.github.io/congress-legislators/committees-current.json",
    "membership": "https://unitedstates.github.io/congress-legislators/committee-membership-current.json",
}
# Executive-branch figures who move markets but file NO transaction reports. Listed so the app
# says so instead of leaving a hole that looks like missing data.
SMART_MONEY["executive"] = [
    {"name": "Donald J. Trump", "role": "President of the United States",
     "disclosure": "Files OGE Form 278-T periodic transaction reports (executive-branch twin of a PTR) "
                   "plus the annual 278e. The 2025 278-Ts disclosed several hundred purchases, almost all "
                   "municipal and corporate bonds; equities sit in a trust. No structured feed exists — "
                   "the PDFs go through the oge step (drop them in outputs/oge/). Not in congress_trades.json "
                   "because he is not in Congress."}
]


def _committee_sector_hits(committees, sector):
    """Committees a member sits on whose jurisdiction touches this sector."""
    if not sector:
        return []
    hits = []
    for c in committees or []:
        for key, secs in COMMITTEE_SECTORS.items():
            if key.lower() in (c or "").lower() and sector in secs:
                hits.append(c)
    return sorted(set(hits))


def run_congress_meta():
    """Who each trading member is: party, state, chamber, committees — from the maintained
    unitedstates/congress-legislators dataset (public domain). Joined on name, which is what
    the PTR rows carry. Writes outputs/congress_meta.json; failures are recorded, not hidden."""
    import json, os, re, requests, datetime as _dt
    H = {"User-Agent": os.environ.get("SEC_IDENTITY", "Phoenix Research phoenix@example.com")}
    def get(url):
        r = requests.get(url, headers=H, timeout=60); r.raise_for_status(); return r.json()
    status, people, committees, membership = {}, [], [], {}
    for key, url in SMART_MONEY["legislators"].items():
        try:
            data = get(url)
            if key == "people": people = data
            elif key == "committees": committees = data
            else: membership = data
            status[key] = "ok"
        except Exception as e:
            status[key] = f"failed: {str(e)[:80]}"
            print(f"[congress-meta] {key}: {status[key]}")
    cname = {}
    for c in committees or []:
        cname[c.get("thomas_id")] = c.get("name")
        for sc in c.get("subcommittees") or []:
            cname[(c.get("thomas_id") or "") + (sc.get("thomas_id") or "")] = f"{c.get('name')} / {sc.get('name')}"
    by_bioguide = {}
    for cid, members in (membership or {}).items():
        for m in members or []:
            by_bioguide.setdefault(m.get("bioguide"), []).append(cname.get(cid) or cid)
    def norm(n):
        return re.sub(r"[^a-z]", "", (n or "").lower())
    out = {}
    for p in people or []:
        nm = p.get("name") or {}; ids = p.get("id") or {}; terms = p.get("terms") or []
        t = terms[-1] if terms else {}
        full = f"{nm.get('first','')} {nm.get('last','')}".strip()
        official = nm.get("official_full") or full
        rec = {"name": official, "party": t.get("party"), "state": t.get("state"), "chamber": "Senate" if t.get("type") == "sen" else "House",
               "district": t.get("district"), "bioguide": ids.get("bioguide"),
               "committees": sorted(set(by_bioguide.get(ids.get("bioguide"), []))),
               "term_end": t.get("end"), "url": t.get("url")}
        for k in {norm(full), norm(official), norm(f"{nm.get('nickname','') or nm.get('first','')} {nm.get('last','')}")}:
            if k: out[k] = rec
    # the executive entries, stated honestly
    for e in SMART_MONEY["executive"]:
        out[norm(e["name"])] = {"name": e["name"], "chamber": "Executive", "role": e["role"], "committees": [],
                                "disclosure": e["disclosure"], "no_transaction_feed": False,
                                "feed": "OGE 278-T via Open Cabinet (executive step)"}
    payload = {"asof": _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "source": "unitedstates/congress-legislators (public domain)",
               "status": status, "people": len(people), "with_committees": sum(1 for v in out.values() if v.get("committees")),
               "committee_sectors": COMMITTEE_SECTORS, "members": out}
    write_json("congress_meta", payload)
    print(f"[congress-meta] {len(people)} legislators, {payload['with_committees']} keys with committees, status {status}")
    return payload


# ============================ THE FACT PACK ============================
# Mission Control is a document Phoenix writes, not a page of cards. A writer that reads the
# whole outputs/ directory would be reading eleven shapes and inventing the joins; instead every
# module contributes to ONE typed summary, and the writer only ever sees this.
#
# Three properties matter more than the fields:
#   1. Provenance. Every block records where it came from and how old it is. A pack with a stale
#      block must be able to say so, because a confident sentence built on four-day-old data is
#      the failure mode this whole system is built to avoid.
#   2. Archive. Each day's pack is kept. Yesterday's pack against today's IS "what changed" — a
#      computed diff, not a feed of events. Without memory the writer produces the same paragraph
#      every morning.
#   3. One definition per number. Open heat is computed HERE, once. Two pages previously divided
#      risk by different denominators and disagreed by two orders of magnitude on the same book.
PACK_DIR = os.path.join(OUTPUTS_DIR, "history")


def _pk_read(name):
    """Read an output written earlier in this run. Returns (data, note) — never raises."""
    p = os.path.join(OUTPUTS_DIR, name + ".json")
    if not os.path.exists(p):
        return None, f"{name}.json absent"
    try:
        return json.load(open(p)), None
    except Exception as e:
        return None, f"{name}.json unreadable: {str(e)[:60]}"


def _pk_age_min(asof):
    """Minutes since an 'YYYY-MM-DD HH:MM UTC' stamp, or None."""
    import datetime as _dt
    if not asof:
        return None
    for fmt in ("%Y-%m-%d %H:%M UTC", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return round((_dt.datetime.utcnow() - _dt.datetime.strptime(str(asof)[:19], fmt)).total_seconds() / 60)
        except Exception:
            continue
    return None


def _fred_daily(series_id, start):
    """Daily FRED observations as {date: value}. Empty dict on any failure.

    The daily macro series used to carry the WEEKLY values of DGS2, DFII10 and BAMLH0A0HYM2
    forward across every trading day, so the 2-year yield sat unchanged for a week at a time and
    a brief reading it concluded the market was not repricing the Fed. It was, daily; the series
    just could not see it.
    """
    import requests as _rq
    key = os.environ.get("FRED_API_KEY", "")
    if not key:
        return {}
    u = (f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}"
         f"&api_key={key}&file_type=json&observation_start={start}&frequency=d&sort_order=asc")
    try:
        obs = _rq.get(u, timeout=30).json().get("observations", [])
        return {o["date"]: float(o["value"]) for o in obs if o.get("value") not in (".", "", None)}
    except Exception:
        return {}


def _pk_macro_block(series, macro):
    """The cross-asset picture, computed once so the brief never has to eyeball a chart.

    macro_series.json carries 252 daily rows of spx/ndx/dow/rut, vix, dxy, tnx (10y), us02,
    real10, hy, gold, wti, btc and cpi_yoy. For each we give the level and the 1-day, 1-week and
    1-month change, in the unit that matters: percent for prices, BASIS POINTS for yields and
    spreads. A brief that says "yields rose 1.2%" when it means 5bp is a brief nobody can act on.

    USDJPY is NOT here. Phoenix does not fetch it (see symbols_fetched). It is listed in `absent`
    so the writer says so instead of reaching for memory.
    """
    rows = (series or {}).get("series") or []
    if not rows:
        return {"absent": ["macro_series.json"], "note": "no cross-asset series"}
    def col(k):
        return [r.get(k) for r in rows if r.get(k) is not None]
    def at(k, back):
        v = col(k)
        return v[-1 - back] if len(v) > back else None
    PCT = ("spx", "ndx", "dow", "rut", "gold", "wti", "btc", "dxy", "vix", "usdjpy")
    BPS = ("tnx", "us02", "real10", "hy")
    out, absent = {}, []
    for k in PCT + BPS:
        now = at(k, 0)
        if now is None:
            absent.append(k); continue
        d = {"last": round(now, 2 if k not in ("btc",) else 0)}
        for label, back in (("d1", 1), ("w1", 5), ("m1", 21)):
            prev = at(k, back)
            if prev is None or not prev:
                continue
            if k in BPS:
                # hy is already in bp; the yields are in percent, so x100
                d[label + "_bp"] = round((now - prev) * (1 if k == "hy" else 100))
            else:
                d[label + "_pct"] = round((now / prev - 1) * 100, 2)
        out[k] = d
    cpi = col("cpi_yoy")
    if cpi:
        out["cpi_yoy"] = {"last": cpi[-1], "prev_print": next((v for v in reversed(cpi) if v != cpi[-1]), None)}
    # the curve, because a level without its slope says nothing about the policy path
    t, u2 = at("tnx", 0), at("us02", 0)
    if t is not None and u2 is not None:
        out["curve_2s10s_bp"] = round((t - u2) * 100)
        p_t, p_u2 = at("tnx", 21), at("us02", 21)
        if p_t is not None and p_u2 is not None:
            out["curve_2s10s_chg_1m_bp"] = round(((t - u2) - (p_t - p_u2)) * 100)
    out["absent"] = absent
    out["rows"] = len(rows)
    return out


def _pk_market(macro, gex, spx):
    inp = (macro or {}).get("inputs") or {}
    ov = (gex or {}).get("overview") or {}
    bars = (spx or {}).get("bars") or []
    def _c(b):
        v = b.get("c", b.get("close"))
        return float(v) if v is not None else None
    closes = [x for x in (_c(b) for b in bars) if x is not None]
    last = closes[-1] if closes else inp.get("spx")
    def ma(n):
        return sum(closes[-n:]) / n if len(closes) >= n else None
    m50, m200 = ma(50), ma(200)
    out = {
        "regime": (macro or {}).get("regime"),
        "regime_held_weeks": ((macro or {}).get("explain") or {}).get("held_weeks"),
        "spx": {"last": round(last, 2) if last else None,
                "chg_1d_pct": (round((last / closes[-2] - 1) * 100, 2) if last and len(closes) > 1 else None),
                "vs_50d_pct": (round((last / m50 - 1) * 100, 2) if last and m50 else None),
                "vs_200d_pct": (round((last / m200 - 1) * 100, 2) if last and m200 else None)},
        "vix": inp.get("vix"), "dxy": inp.get("dxy"), "us10y": inp.get("us10y"),
        "gold": inp.get("gold"), "wti": inp.get("wti"),
        "gex": {"net_B": ov.get("net_gex_B"), "regime": ov.get("regime"), "flip": ov.get("flip"),
                "dist_to_flip_pct": ov.get("dist_to_flip_pct"),
                "call_wall": ov.get("call_wall"), "put_wall": ov.get("put_wall"),
                "spot": ov.get("spx_spot")},
    }
    return out


def _pk_screener(stocks, top_n=8):
    """Today's setups, from the engine's own ranked list. Gates, not opinions."""
    if not stocks:
        return {"n_candidates": 0, "top": [], "note": "stocks.json absent"}
    tr = stocks.get("trade_ranked") or []
    keep = ("ticker", "sector", "industry", "trade_score", "opp_score", "atr14_pct", "mcap_B",
            "breakout", "days_on_list", "profitability", "pos_vs_high", "surge", "dollar_vol_M")
    top = []
    for r in tr[:top_n]:
        d = {k: r.get(k) for k in keep if r.get(k) is not None}
        if r.get("atr14_pct"):
            d["stop_pct_2_5atr"] = round(float(r["atr14_pct"]) * 2.5, 2)
        top.append(d)
    by_sec = {}
    for r in tr:
        s = r.get("sector")
        if s:
            by_sec[s] = by_sec.get(s, 0) + 1
    lean = sorted(by_sec.items(), key=lambda x: -x[1])[:4]
    return {"n_candidates": len(tr), "top": top,
            "leaning": [{"sector": s, "n": n} for s, n in lean],
            "counts": (stocks.get("counts") or {})}


def _pk_smart(inst, cong, universe_sector, days=45):
    """Where institutions and Congress are accumulating and distributing.

    Net action per sector: (NEW + ADD) minus (TRIM + EXIT), newest quarter only, HOLD excluded
    because holding is not a decision. Values are the filings' own quarter-end figures.
    """
    import datetime as _dt
    out = {"quarter": (inst or {}).get("latest_quarter"), "accumulating": [], "distributing": [],
           "notable": [], "congress_recent": [], "note": None}
    if not inst:
        out["note"] = "institutional_holdings.json absent"
    else:
        q = out["quarter"]
        net, val = {}, {}
        for tk, rows in (inst.get("tickers") or {}).items():
            sec = universe_sector.get(tk)
            for c in rows or []:
                if c.get("quarter") != q or c.get("action") == "HOLD":
                    continue
                sign = 1 if c.get("action") in ("NEW", "ADD") else -1
                if sec:
                    net[sec] = net.get(sec, 0) + sign
                    val[sec] = val.get(sec, 0) + sign * (c.get("value_usd") or 0)
                if (c.get("value_usd") or 0) >= 2.5e8:
                    out["notable"].append({"ticker": tk, "manager": c.get("manager"),
                                           "action": c.get("action"), "value_usd": c.get("value_usd"),
                                           "sector": sec})
        ranked = sorted(net.items(), key=lambda x: -x[1])
        out["accumulating"] = [{"sector": s, "net_moves": n, "net_usd": round(val.get(s, 0))}
                               for s, n in ranked if n > 0][:5]
        out["distributing"] = [{"sector": s, "net_moves": n, "net_usd": round(val.get(s, 0))}
                               for s, n in reversed(ranked) if n < 0][:5]
        out["notable"] = sorted(out["notable"], key=lambda x: -(x["value_usd"] or 0))[:8]
    if not cong:
        out["note"] = (out["note"] or "") + " congress_trades.json absent"
    else:
        cut = (_dt.date.today() - _dt.timedelta(days=days)).isoformat()
        rows = []
        for tk, trades in (cong.get("tickers") or {}).items():
            for r in trades or []:
                f = r.get("reported") or r.get("date")
                if f and f >= cut:
                    rows.append({"ticker": tk, "member": r.get("member"), "side": r.get("side"),
                                 "amount": r.get("amount"), "filed": f,
                                 "sector": universe_sector.get(tk)})
        out["congress_recent"] = sorted(rows, key=lambda r: r["filed"], reverse=True)[:10]
        out["congress_status"] = cong.get("status") or {}
    return out


def _pk_portfolio(trades, live, risk_pct=0.01):
    """The book in R. ONE definition of heat: risk dollars over 1% of the account.

    Two pages used to divide by different denominators and disagreed by two orders of magnitude
    on the same three positions. The pack settles it; the app reads this number rather than
    recomputing it.
    """
    out = {"open": [], "heat_R": 0.0, "cap_R": 3.0, "unsized": 0, "note": None}
    if not trades:
        out["note"] = "trades.json absent"
        return out
    rows = trades if isinstance(trades, list) else (trades.get("trades") or trades.get("open") or [])
    bal = None
    if isinstance(trades, dict):
        bal = trades.get("balance") or trades.get("account_size")
    heat = 0.0
    for t in rows:
        if str(t.get("status") or "open") != "open":
            continue
        tk = t.get("ticker")
        entry = float(t.get("entry") or 0)
        stop = float(t.get("stop") or t.get("current_stop") or 0)
        qty = float(t.get("qty") or 0)
        acct = float(t.get("account_size") or bal or 0)
        cur = (live or {}).get(tk)
        R = ((cur - entry) / abs(entry - stop)) if (cur and entry and stop and entry != stop) else None
        unsized = not (stop > 0)
        if unsized:
            out["unsized"] += 1
        elif entry and qty and acct:
            heat += abs(entry - stop) * qty / (acct * risk_pct)
        out["open"].append({"ticker": tk, "entry": entry or None, "stop": stop or None,
                            "last": cur, "R": round(R, 2) if R is not None else None,
                            "managed": bool(t.get("managed")), "unsized": unsized,
                            "dist_stop_pct": (round((stop - cur) / cur * 100, 2) if cur and stop else None),
                            "sector": t.get("sector"), "event_in_days": t.get("event_in_days")})
    out["heat_R"] = round(heat, 2)
    out["over_cap"] = heat > out["cap_R"]
    return out


def _pk_news(wire, account="gabriel"):
    a = ((wire or {}).get("accounts") or {}).get(account) or {}
    p = a.get("parsed") or a
    return {"date": a.get("date"), "asof": (wire or {}).get("generated") or (wire or {}).get("asof"),
            "headline": p.get("headline"), "standfirst": p.get("standfirst"),
            "themes": (p.get("themes") or [])[:6], "ondeck": p.get("ondeck"),
            "note": None if a else "wire.json has no entry for " + account}


def pack_diff(today, prev):
    """What materially changed, computed from two packs. Not a feed — a difference.

    Only moves that cross a threshold are reported, because a diff that fires on every decimal
    is a feed with extra steps.
    """
    if not prev:
        return {"first_pack": True, "changes": []}
    ch = []
    def add(kind, what, was, now, why):
        ch.append({"kind": kind, "what": what, "was": was, "now": now, "why": why})
    tm, pm = today.get("market") or {}, prev.get("market") or {}
    if tm.get("regime") != pm.get("regime"):
        add("regime", "engine regime", pm.get("regime"), tm.get("regime"),
            "the regime label drives which setups the engine favours")
    tg, pg = tm.get("gex") or {}, pm.get("gex") or {}
    if tg.get("regime") != pg.get("regime"):
        add("gex", "index gamma", pg.get("regime"), tg.get("regime"),
            "dealers switch between dampening and amplifying moves")
    for k, thr, why in (("vix", 2.0, "volatility repriced"),
                        ("us10y", 0.10, "the discount rate moved"),
                        ("dxy", 1.0, "the dollar moved")):
        a, b = pm.get(k), tm.get(k)
        if a is not None and b is not None and abs(float(b) - float(a)) >= thr:
            add("market", k, a, b, why)
    ta, pa = today.get("smart_money") or {}, prev.get("smart_money") or {}
    if ta.get("quarter") != pa.get("quarter"):
        add("smart_money", "13F quarter", pa.get("quarter"), ta.get("quarter"), "a new filing quarter landed")
    was_acc = {x["sector"] for x in (pa.get("accumulating") or [])}
    now_dis = {x["sector"] for x in (ta.get("distributing") or [])}
    for s in sorted(was_acc & now_dis):
        add("smart_money", s, "accumulating", "distributing", "institutional flow reversed in this sector")
    tp, pp = today.get("portfolio") or {}, prev.get("portfolio") or {}
    if tp.get("heat_R") is not None and pp.get("heat_R") is not None and abs(tp["heat_R"] - pp["heat_R"]) >= 0.25:
        add("portfolio", "open heat", pp["heat_R"], tp["heat_R"], "committed risk moved materially")
    if tp.get("unsized", 0) > pp.get("unsized", 0):
        add("portfolio", "positions without a stop", pp.get("unsized"), tp.get("unsized"),
            "an unsized position cannot be read in R and carries no defined exit")
    prev_tk = {r["ticker"] for r in (pp.get("open") or [])}
    now_tk = {r["ticker"] for r in (tp.get("open") or [])}
    for tk in sorted(prev_tk - now_tk):
        add("portfolio", tk, "open", "closed", "the position left the book")
    ts, ps = today.get("screener") or {}, prev.get("screener") or {}
    prev_top = {r.get("ticker") for r in (ps.get("top") or [])}
    fresh = [r.get("ticker") for r in (ts.get("top") or []) if r.get("ticker") not in prev_top]
    if fresh:
        add("screener", "new in the top setups", None, ", ".join(fresh[:6]),
            "names the engine ranked highest that were not there yesterday")
    return {"first_pack": False, "prev_date": prev.get("date"), "changes": ch}


def run_fact_pack(account="gabriel"):
    """Assemble every module's view into one typed summary, archive it, and diff it."""
    import datetime as _dt
    macro, n1 = _pk_read("macro")
    mseries, n9 = _pk_read("macro_series")
    gex, n2 = _pk_read("gex")
    spx, n3 = _pk_read("spx_daily")
    stocks, n4 = _pk_read("stocks")
    inst, n5 = _pk_read("institutional_holdings")
    cong, n6 = _pk_read("congress_trades")
    wire, n7 = _pk_read("wire")
    trades, n8 = _pk_read("trades")
    missing = [x for x in (n1, n2, n3, n4, n5, n6, n7, n8, n9) if x]

    sector = {}
    for r in ((stocks or {}).get("trade_ranked") or []) + ((stocks or {}).get("invest_ranked") or []):
        if r.get("ticker") and r.get("sector"):
            sector[r["ticker"]] = r["sector"]
    live = {}
    for r in ((stocks or {}).get("trade_ranked") or []):
        if r.get("ticker") and r.get("price") is not None:
            live[r["ticker"]] = r["price"]

    today = _dt.date.today().isoformat()
    pack = {
        "schema": "phoenix-fact-pack/1",
        "date": today,
        "asof": _now(),
        "market": _pk_market(macro, gex, spx),
        "macro": _pk_macro_block(mseries, macro),
        "regime_gates": ((macro or {}).get("explain") or {}),
        "screener": _pk_screener(stocks),
        "smart_money": _pk_smart(inst, cong, sector),
        "portfolio": _pk_portfolio(trades, live),
        "news": _pk_news(wire, account),
        "provenance": {
            "macro": {"asof": (macro or {}).get("asof"), "age_min": _pk_age_min((macro or {}).get("asof"))},
            "gex": {"asof": (gex or {}).get("asof"), "age_min": _pk_age_min((gex or {}).get("asof"))},
            "stocks": {"asof": (stocks or {}).get("asof"), "age_min": _pk_age_min((stocks or {}).get("asof"))},
            "institutional_holdings": {"asof": (inst or {}).get("asof"), "quarter": (inst or {}).get("latest_quarter")},
            "congress_trades": {"asof": (cong or {}).get("asof"), "status": (cong or {}).get("status")},
            "wire": {"asof": (wire or {}).get("generated") or (wire or {}).get("asof")},
        },
        "missing": missing,
    }
    # archive, then diff against the most recent EARLIER pack
    os.makedirs(PACK_DIR, exist_ok=True)
    prev = None
    try:
        older = sorted(f for f in os.listdir(PACK_DIR)
                       if f.startswith("pack_") and f.endswith(".json") and f < f"pack_{today}.json")
        if older:
            prev = json.load(open(os.path.join(PACK_DIR, older[-1])))
    except Exception:
        prev = None
    pack["changed"] = pack_diff(pack, prev)
    with open(os.path.join(PACK_DIR, f"pack_{today}.json"), "w") as f:
        json.dump(pack, f, indent=1, allow_nan=False)
    write_json("fact_pack", pack)
    print(f"[pack] {today}: regime={pack['market']['regime']} "
          f"screener={pack['screener'].get('n_candidates')} "
          f"open={len(pack['portfolio']['open'])} heat={pack['portfolio']['heat_R']}R "
          f"changes={len(pack['changed']['changes'])}"
          + (f"  <-- MISSING: {', '.join(missing)}" if missing else ""))
    return pack


def backtest_smart_money(windows=(30, 90, 180)):
    """
    Measure whether disclosed smart-money BUYING precedes gains — the honest way:
    forward return vs an equal-weight market benchmark (alpha), not raw "did it
    go up" (in a bull market everything does). Reads congress_trades.json +
    institutional_holdings.json + the committed weekly price CSV. Writes
    smart_money_backtest.json and prints a summary. Runs on the Action (all
    committed data, no network).

    Reports per window and per actor bucket: n, avg raw return, avg ALPHA,
    % positive, % that beat the market. Congressional buys use real trade
    dates; institutional adds use the filing quarter date (coarser).
    """
    import csv, json, os
    from datetime import datetime, timedelta
    from collections import defaultdict

    # prices
    price_csv = None
    for c in ("macroflow_prices_weekly.csv", "stock_weekly.csv", "stock_weekly_2.csv"):
        if os.path.exists(c):
            price_csv = c; break
    if not price_csv:
        print("[backtest] no weekly price CSV found"); return None
    prices = defaultdict(list)
    with open(price_csv) as f:
        for r in csv.DictReader(f):
            try:
                prices[r["ticker"]].append((r["date"], float(r["close"])))
            except Exception:
                pass
    for t in prices:
        prices[t].sort()

    def px_on_after(tk, ds):
        try:
            d0 = datetime.strptime(ds, "%Y-%m-%d")
        except Exception:
            return None
        for dd, c in prices.get(tk, []):
            if datetime.strptime(dd, "%Y-%m-%d") >= d0:
                return (dd, c)
        return None

    def fwd(tk, ds, days):
        p0 = px_on_after(tk, ds)
        if not p0:
            return None
        tgt = (datetime.strptime(p0[0], "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")
        p1 = px_on_after(tk, tgt)
        return (p1[1] / p0[1] - 1) * 100 if p1 else None

    bench = [t for t in prices if len(prices[t]) >= 200]
    _mkt_cache = {}
    def mkt(ds, days):
        k = (ds, days)
        if k in _mkt_cache:
            return _mkt_cache[k]
        rs = [fwd(t, ds, days) for t in bench]
        rs = [x for x in rs if x is not None]
        v = sum(rs) / len(rs) if rs else None
        _mkt_cache[k] = v
        return v

    # collect events: (bucket, ticker, date, is_buy, actor)
    events = []
    p = os.path.join(OUTPUTS_DIR, "congress_trades.json")
    if os.path.exists(p):
        for tk, lst in json.load(open(p)).get("tickers", {}).items():
            for t in lst:
                if t.get("side") in ("buy", "sell") and t.get("date"):
                    events.append(("congress_" + t["side"], tk, t["date"],
                                   t["side"] == "buy", t.get("member", "?")))
    p = os.path.join(OUTPUTS_DIR, "institutional_holdings.json")
    if os.path.exists(p):
        for tk, lst in json.load(open(p)).get("tickers", {}).items():
            for h in lst:
                if h.get("quarter"):
                    buy = h.get("action") in ("NEW", "ADD")
                    events.append(("inst_" + ("add" if buy else "trim"), tk,
                                   h["quarter"], buy, h.get("manager", "?")))

    # index benchmarks: use SPY / QQQ from the price CSV if present (add those
    # rows to the weekly CSV to get true SPX/Nasdaq), else the equal-weight
    # universe is the market proxy. Absolute return is reported either way.
    def index_fwd(sym, ds, days):
        return fwd(sym, ds, days) if sym in prices else None

    # per-actor breakout (buys only — "who actually drove the performance")
    actor_buys = defaultdict(lambda: {w: [] for w in windows})
    for bucket, tk, ds, is_buy, actor in events:
        if is_buy:
            for w in windows:
                r = fwd(tk, ds, w)
                if r is not None:
                    actor_buys[actor][w].append(r)

    buckets = defaultdict(lambda: {w: {"ret": [], "alpha": []} for w in windows})
    for bucket, tk, ds, is_buy, actor in events:
        for w in windows:
            r = fwd(tk, ds, w); m = mkt(ds, w)
            if r is not None and m is not None:
                buckets[bucket][w]["ret"].append(r)
                buckets[bucket][w]["alpha"].append(r - m)

    report = {"asof": _now(), "price_source": price_csv, "n_events": len(events),
              "windows": list(windows), "buckets": {}}
    print(f"\n=== SMART MONEY BACKTEST ({len(events)} events, benchmark = equal-weight universe) ===")
    for bucket in sorted(buckets):
        report["buckets"][bucket] = {}
        print(f"\n{bucket}:")
        for w in windows:
            ret = buckets[bucket][w]["ret"]; al = buckets[bucket][w]["alpha"]
            if not ret:
                continue
            avg = sum(ret) / len(ret); ava = sum(al) / len(al)
            hit = sum(1 for x in ret if x > 0) / len(ret) * 100
            beat = sum(1 for x in al if x > 0) / len(al) * 100
            report["buckets"][bucket][f"{w}d"] = {
                "n": len(ret), "avg_return": round(avg, 2), "avg_alpha": round(ava, 2),
                "pct_positive": round(hit, 1), "pct_beat_market": round(beat, 1)}
            flag = " [n<30: not significant]" if len(ret) < 30 else ""
            print(f"  +{w:3d}d: n={len(ret):4d} | avg {avg:+.1f}% | ALPHA {ava:+.1f}% | "
                  f"{hit:.0f}% up, {beat:.0f}% beat mkt{flag}")
    # per-actor buy performance (absolute return first — what you asked for)
    report["by_actor"] = {}
    actor_rows = []
    for actor, wd in actor_buys.items():
        n_any = max((len(wd[w]) for w in windows), default=0)
        if n_any < 2:
            continue
        row = {"actor": actor, "n_buys": n_any}
        for w in windows:
            v = wd[w]
            if v:
                row[f"avg_{w}d"] = round(sum(v) / len(v), 1)
                row[f"n_{w}d"] = len(v)
        actor_rows.append(row)
        report["by_actor"][actor] = row
    actor_rows.sort(key=lambda r: -(r.get(f"avg_{windows[-1]}d", r.get(f"avg_{windows[0]}d", -999)) or -999))
    if actor_rows:
        print("\n=== PER-ACTOR BUY PERFORMANCE (absolute avg return) ===")
        hdr = "  " + "actor".ljust(26) + "buys  " + "  ".join(f"+{w}d".rjust(7) for w in windows)
        print(hdr)
        for r in actor_rows:
            line = "  " + str(r["actor"])[:24].ljust(26) + str(r["n_buys"]).rjust(4) + "  "
            line += "  ".join((f"{r.get(f'avg_{w}d'):+.0f}%".rjust(7) if r.get(f'avg_{w}d') is not None else "n/a".rjust(7)) for w in windows)
            print(line)

    # note which benchmarks were available
    report["benchmarks"] = {"SPY": "SPY" in prices, "QQQ": "QQQ" in prices,
                            "equal_weight_universe": True}
    write_json("smart_money_backtest", report)
    return report



# ---- OGE 278-T / 278e: EXECUTIVE BRANCH disclosures -------------------------
# The executive-branch twin of a congressional PTR. Same STOCK Act regime, same
# $1,000 threshold, 30-45 day deadline — but filed with the Office of Government
# Ethics, and published as PDFs with NO structured feed. So we parse the PDF,
# exactly like the GEX briefings: drop files in ./oge/ and commit.
#   OGE Form 278-T  = Periodic Transaction Report (individual trades)  <- the useful one
#   OGE Form 278e   = Annual Public Financial Disclosure (holdings + some trades)
OGE = {
    # Everything lives under outputs/, which already exists in the repo — the
    # operator never has to create a folder. Drop a filing PDF straight into
    # outputs/ (or outputs/oge/, which downloads auto-create) and it's parsed.
    "sources_file": "oge_sources.txt",   # inside OUTPUTS_DIR
    "pdf_subdir": "oge",                 # inside OUTPUTS_DIR, auto-created
    "legacy_dir": "oge",                 # repo-root folder, still honoured
    # transaction-type letters used in the filings
    "types": {"P": "buy", "S": "sell", "S (partial)": "sell", "E": "exchange"},
}


def _oge_paths():
    """Where to look for the URL list and for filing PDFs, in priority order."""
    import os
    out = OUTPUTS_DIR
    src_candidates = [
        os.path.join(out, OGE["sources_file"]),                    # outputs/oge_sources.txt  <- preferred
        os.path.join(out, OGE["pdf_subdir"], "sources.txt"),       # outputs/oge/sources.txt
        os.path.join(OGE["legacy_dir"], "sources.txt"),            # oge/sources.txt (legacy)
    ]
    pdf_dirs = [
        os.path.join(out, OGE["pdf_subdir"]),   # outputs/oge/   (downloads land here)
        out,                                    # outputs/       (drop a PDF here directly)
        OGE["legacy_dir"],                      # oge/           (legacy)
    ]
    return src_candidates, pdf_dirs


def parse_oge_278t(path, universe_by_name=None):
    """
    Parse an OGE 278-T (or the transactions part of a 278e) into trades.

    These PDFs are frequently SCANNED and OCR'd, so the text is noisy ("Yos" for
    "Yes", broken columns). The parser is deliberately tolerant: it anchors on
    rows that contain BOTH a date and a filed dollar range, then attributes the
    nearest preceding asset name. Anything it can't resolve to a universe ticker
    is dropped rather than guessed at.

    Returns {"filer":..., "trades":[...]} or None.
    """
    import subprocess, os, re
    if not os.path.exists(path):
        return None
    txt = ""
    try:
        r = subprocess.run(["pdftotext", "-layout", path, "-"],
                           capture_output=True, text=True, timeout=180)
        if r.returncode == 0:
            txt = r.stdout
    except Exception as e:
        print(f"[oge] pdftotext failed on {os.path.basename(path)}: {e}")
        return None
    if len(txt) < 200:
        print(f"[oge] {os.path.basename(path)}: no extractable text "
              f"(likely a scan without an OCR layer) — skipping")
        return None

    # filer name: from the form fields, else the filename
    filer = None
    m = re.search(r"Last\s*Nam[eo]\s*[:\-]?\s*([A-Z][A-Za-z'\-]+)", txt)
    if m:
        last = m.group(1)
        m2 = re.search(r"First\s*Nam[eo]\s*[:\-]?\s*([A-Z][A-Za-z'\-]+)", txt)
        filer = (m2.group(1) + " " + last) if m2 else last
    if not filer:
        base = os.path.basename(path)
        m3 = re.match(r"([A-Za-z]+),?\s*([A-Za-z]*)", base)
        filer = (m3.group(1) if m3 else base).replace("_", " ").strip()

    AMT = r"\$[\d,]+(?:\s*[\-\u2013]\s*\$[\d,]+)?"
    DATE = r"(\d{1,2}/\d{1,2}/\d{2,4})"
    trades, last_asset = [], None
    for raw in txt.split("\n"):
        line = raw.rstrip()
        if not line.strip():
            continue
        # a row with a date AND an amount range is a transaction row
        dm = re.search(DATE, line)
        am = re.search(AMT, line)
        if dm and am:
            # transaction type: a lone P/S/E column, or the spelled-out word
            typ = None
            if re.search(r"\bPurchas", line, re.I):
                typ = "buy"
            elif re.search(r"\bSale|\bSold", line, re.I):
                typ = "sell"
            elif re.search(r"\bExchang", line, re.I):
                typ = "exchange"
            else:
                # The type is a lone P/S/E COLUMN sitting between the asset name
                # and the date. Require whitespace on both sides (so the "S" in
                # "S&P 500" isn't read as a Sale) and take the last one before
                # the date, which is the column itself.
                seg = line[:dm.start()]
                cands = re.findall(r"(?:^|\s)([PSE])(?=\s|$)", seg)
                if cands:
                    typ = OGE["types"].get(cands[-1])
            asset = last_asset
            # the asset may sit at the start of this same row
            head = line[:dm.start()].strip(" |\t")
            head = re.sub(r"^[\d.\)\s]+", "", head)
            if len(head) > 3 and not re.match(r"^[\$\d]", head):
                asset = head
            if not asset:
                continue
            d = dm.group(1)
            try:
                mo, dy, yr = d.split("/")
                yr = ("20" + yr) if len(yr) == 2 else yr
                iso = f"{int(yr):04d}-{int(mo):02d}-{int(dy):02d}"
            except Exception:
                continue
            amt = re.sub(r"\s*[\-\u2013]\s*", " - ", am.group(0))
            trades.append({"asset": asset[:80], "date": iso,
                           "side": typ or "buy", "amount": amt})
        else:
            # asset-name rows: text, no date, no money
            cand = line.strip(" |\t")
            if (3 < len(cand) < 90 and re.search(r"[A-Za-z]{3}", cand)
                    and not re.search(r"\$|\d{1,2}/\d{1,2}/", cand)
                    and not re.match(r"^(Note|Page|OGE|Filer|Comments|Signature|Date|Summary|If you)", cand, re.I)):
                last_asset = cand
    if not trades:
        print(f"[oge] {os.path.basename(path)}: no transaction rows recognised")
        return None
    return {"filer": filer, "trades": trades, "file": os.path.basename(path)}


def fetch_oge_sources():
    """
    Download any filing listed in oge/sources.txt that we don't already have.

    There is NO bulk feed or API for OGE 278-T/278e filings — they're posted as
    individual PDFs. So this is the practical middle ground: keep a plain list of
    URLs (one per line, # for comments) and every daily run pulls anything new.
    Add a line when a new filing is published and it's picked up automatically
    from then on; already-downloaded files are never refetched.
    """
    import os, requests
    srcs, _ = _oge_paths()
    src_file = next((p for p in srcs if os.path.exists(p)), None)
    if not src_file:
        return 0
    d = os.path.join(OUTPUTS_DIR, OGE["pdf_subdir"])
    os.makedirs(d, exist_ok=True)
    urls = []
    for line in open(src_file):
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    got = 0
    for u in urls:
        name = u.split("/")[-1].split("?")[0] or "filing.pdf"
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        dest = os.path.join(d, name)
        if os.path.exists(dest):
            continue                     # already have it
        try:
            r = requests.get(u, timeout=90, headers={
                "User-Agent": "phoenix-research/1.0 (+public disclosure archival)"})
            if r.status_code == 200 and r.content[:4] == b"%PDF":
                with open(dest, "wb") as f:
                    f.write(r.content)
                print(f"[oge] downloaded {name} ({len(r.content)//1024}KB)")
                got += 1
            else:
                print(f"[oge] {name}: HTTP {r.status_code} or not a PDF — skipped")
        except Exception as e:
            print(f"[oge] fetch failed for {name}: {e}")
    if got:
        print(f"[oge] {got} new filing(s) downloaded from sources.txt")
    return got


def run_oge_disclosures():
    """
    Parse every OGE PDF in ./oge/ into executive-branch trades and MERGE them
    into congress_trades.json alongside the congressional PTRs, tagged
    branch="Executive". Never overwrites: dedupes on (member,date,side,amount).
    Pulls any new filings listed in oge/sources.txt first.
    """
    import os, glob, json, re
    try:
        fetch_oge_sources()
    except Exception as e:
        print(f"[oge] source fetch skipped: {e}")
    _, pdf_dirs = _oge_paths()
    files, seen_names = [], set()
    for pd in pdf_dirs:
        for f in sorted(glob.glob(os.path.join(pd, "*.pdf")) + glob.glob(os.path.join(pd, "*.PDF"))):
            b = os.path.basename(f)
            if b in seen_names:
                continue
            seen_names.add(b)
            files.append(f)
    if not files:
        print(f"[oge] no filing PDFs found — drop a 278-T/278e into "
              f"{OUTPUTS_DIR}/ (or list its URL in {OUTPUTS_DIR}/{OGE['sources_file']})")
        return None

    universe = load_universe_from_csv()
    by_name = {_norm_name(v.get("name")): tk
               for tk, v in sorted(universe.items(),
                                   key=lambda kv: bool(kv[1].get("cap_primary", True)))
               if v.get("name")}      # primary line wins a shared issuer name
    # universe.csv carries no company-name column, so by_name is normally empty
    # and every asset string fails to resolve - that is why the last run said
    # "29 assets outside the universe". SEC's registrant list fixes it, exactly
    # as it did for the 13F reader.
    sec_names = _sec_name_ticker_map()
    if sec_names:
        merged = dict(sec_names)
        merged.update(by_name)
        by_name = merged
    print(f"[oge] name map has {len(by_name)} entries")
    if not universe:
        print("[oge] universe is EMPTY — only assets with an explicit (TICKER) "
              "in the filing can be matched.")
    # asset strings also often contain the ticker in parens: "Comcast Corp (CMCSA)"
    tick_re = re.compile(r"\(([A-Z]{1,5})\)")

    def to_ticker(asset):
        m = tick_re.search(asset or "")
        if m and (not universe or m.group(1) in universe):
            return m.group(1)
        a = (asset or "")
        # OGE asset lines carry holding-type noise the issuer name never has:
        # "Apple Inc. - Common Stock (NYSE)", "Vanguard 500 Index Fund Adm"
        for junk in (" - Common Stock", " Common Stock", " Ordinary Shares",
                     " Class A", " Class B", " Class C", " (NYSE)", " (NASDAQ)",
                     " ADR", " Corp.", " Inc.", " Co."):
            a = a.replace(junk, "")
        a = a.split("(")[0].split(",")[0].strip()
        return _cusip_ticker_from_universe(a, by_name)

    path = os.path.join(OUTPUTS_DIR, "congress_trades.json")
    existing = {}
    if os.path.exists(path):
        try:
            existing = json.load(open(path)).get("tickers", {})
        except Exception:
            existing = {}
    merged = {tk: list(rows) for tk, rows in existing.items()}

    added, parsed, unmapped = 0, 0, []
    for f in files:
        got = parse_oge_278t(f)
        if not got:
            continue
        parsed += 1
        for t in got["trades"]:
            tk = to_ticker(t["asset"])
            if not tk:
                unmapped.append(t["asset"])
                continue
            rec = {"member": got["filer"], "chamber": "Executive", "branch": "Executive",
                   "date": t["date"], "reported": "", "side": t["side"],
                   "amount": t["amount"], "owner": "", "asset_type": "Stock",
                   "source": "OGE 278-T"}
            seen = {(r.get("member"), r.get("date"), r.get("side"), r.get("amount"))
                    for r in merged.get(tk, [])}
            key = (rec["member"], rec["date"], rec["side"], rec["amount"])
            if key in seen:
                continue
            merged.setdefault(tk, []).append(rec)
            added += 1
    if unmapped:
        print(f"[oge] {len(unmapped)} unmapped assets, first few:")
        for u in sorted(set(unmapped))[:12]:
            print(f"[oge]   ? {u[:70]}")
    if not added:
        print(f"[oge] parsed {parsed}/{len(files)} file(s), 0 new mappable trades "
              f"({len(unmapped)} assets outside the universe)")
        return None
    for tk in merged:
        merged[tk].sort(key=lambda x: x.get("date", ""), reverse=True)
    total = sum(len(v) for v in merged.values())
    write_json("congress_trades", {
        "asof": _now(),
        "source": "STOCK Act disclosures — congressional PTR + OGE 278-T (executive branch)",
        "note": "45-day lag; amounts are filed ranges. Executive-branch rows come "
                "from OGE Form 278-T PDFs parsed from ./oge/.",
        "ticker_count": len(merged), "trade_count": total, "tickers": merged})
    print(f"[oge] +{added} executive-branch trades from {parsed} filing(s) "
          f"({len(unmapped)} assets not in universe) — congress_trades.json now {total} trades")
    return merged


def run_mme_test():
    """Phoenix 2.0, Trading module: the MME forward test (rules v1.4.3, protocol FT-1.3). The engine is
    trading/mme_ft.py and the rules are the Controls rule set controls/mme_rules_v1.4.3.json; this is only the hook
    that runs its morning review inside the daily run (after mme_map, so it sees today's walls, flip and EM). The 10:00 ET
    decision runs in its own workflow (.github/workflows/mme-test.yaml)."""
    import sys, os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from trading import mme_ft
    return mme_ft.run_morning()


def run_full():
    """
    ONE job, every step. Each step is non-fatal and independently timed, and
    meta.json is rewritten after every one of them — so if the run is cut short
    you can see exactly which step it reached and how long each took, instead of
    inferring it from file timestamps.

    Order matters: cheap, high-signal steps run before the slow accumulators, so
    a truncated run still refreshes the things the dashboard reads first.
    """
    import time as _t
    print("=== Phoenix full run ===")
    warnings, flags, progress = [], {}, []
    t0 = _t.time()
    budget = float(os.environ.get("PHOENIX_BUDGET_MIN", "300")) * 60.0

    try:
        sb_heartbeat("run_full", True, f"started ({os.environ.get('GITHUB_EVENT_NAME') or 'local'})")
    except Exception:
        pass

    def step(label, fn, optional=False):
        elapsed = _t.time() - t0
        if optional and elapsed > budget:
            print(f"[{label}] SKIPPED — {elapsed/60:.1f}m used of "
                  f"{budget/60:.0f}m budget")
            progress.append({"step": label, "status": "skipped_budget"})
            return
        st = _t.time()
        try:
            fn()
            progress.append({"step": label, "status": "ok",
                             "seconds": round(_t.time() - st, 1)})
            print(f"[{label}] ok in {_t.time()-st:.1f}s")
        except Exception as e:
            warnings.append(f"{label} failed: {e}")
            progress.append({"step": label, "status": "failed",
                             "seconds": round(_t.time() - st, 1), "error": str(e)[:300]})
            print(f"[{label}] FAILED (non-fatal): {e}")
            # a failure is reported to the database at once, so it is visible even if the run never commits
            try:
                sb_heartbeat("step:" + label, False, f"failed after {round(_t.time() - st, 1)}s: {str(e)[:200]}")
            except Exception:
                pass
        # rewrite meta after EVERY step: a killed run still leaves a trail
        try:
            write_meta(source_flags=flags, warnings=warnings, progress=progress)
        except Exception:
            pass

    # --- the live book first, then the gate: everything downstream trusts it --
    step("trade_book",     pull_trade_book)
    step("trades",         run_trades)
    step("trade_metrics",  run_trade_metrics)
    step("research",       run_research_library, optional=True)
    step("universe_gaps",  run_universe_gaps,    optional=True)

    # --- core: what the dashboard reads first -------------------------------
    step("macro",          run_macro)
    step("spx_daily",      run_spx_daily)
    step("macro_series",   run_macro_series_daily)   # daily, for the brief
    step("macro_daily",    run_macro_daily,   optional=True)   # AFTER macro_series: reads its HY OAS for the credit line
    step("vix_term",       run_vix_term)
    step("gex",            run_gex_best)
    # AFTER gex on purpose: the score reads gex.json, and running before it
    # would grade every morning on yesterday's gamma and self-cap at 45.
    step("dayscore",       run_dayscore,      optional=True)
    step("wire",           run_wire,          optional=True)
    step("calendar",       run_calendar)
    step("sectors",        run_sectors)          # yfinance: keep it next to the
                                                 # other Yahoo pulls, before the
                                                 # heavy CBOE loop
    step("gex_universe",   run_gex_universe)   # feeds the screener - never optional
    step("gex_stocks",     run_gex_stocks_cboe)   # real per-ticker OI, feeds the screener
    step("universe_charts", run_universe_charts, optional=True)
    step("stocks",         run_stocks)

    # --- smart money: cheap, and it was starving at the end of the run ------
    step("perf_series",    run_perf_series)   # needs industry.json from stocks
    step("etf_profiles",   run_etf_profiles, optional=True)   # ETF pages: holdings, mix, 5y returns
    step("rotation_daily", run_rotation_daily, optional=True)
    step("group_strength", run_group_strength, optional=True)   # sector/industry vs SPX, above 50d, rank
    step("rotation_nav",   run_rotation_nav,  optional=True)
    step("congress",       run_congress_trades)
    step("congress_meta",  run_congress_meta, optional=True)
    step("house_ptr",      run_house_ptr)
    step("senate_efd",     run_senate_efd,    optional=True)
    step("oge",            run_oge_disclosures)        # manual PDFs, if any are dropped in
    step("executive",      run_executive_trades, optional=True)   # OGE 278-T via Open Cabinet
    step("insider",        run_insider_transactions, optional=True)   # SEC Form 4 via EDGAR
    step("institutional_13f", run_institutional_13f)

    # --- earnings + fundamentals -------------------------------------------
    step("earnings_calendar", run_earnings_calendar, optional=True)   # Finnhub calendar: next dates for every name, before anything reads them
    step("earnings_refresh", run_earnings_refresh)
    step("iv_em",          run_iv_em,         optional=True)   # implied vol + expected move, two-tier
    step("mme_chains",     run_mme_chains,    optional=True)   # raw CBOE chains for the universe, one file, for the MME task
    step("mme_map",        run_mme_map,       optional=True)   # the dealer map: every name vs its walls and flip
    step("mme_test",       run_mme_test,      optional=True)   # Phoenix 2.0 Trading module: the MME forward test (FT-1.3) morning review
    step("ic_screen",      run_ic_screen,     optional=True)   # iron condor tournament
    step("ic_screen_b",    lambda: run_ic_screen("B"), optional=True)   # rule set B side by side (November test)
    step("ic_record",      run_ic_record,     optional=True)   # archive chains + vol, forward-test the winners, mark open ones
    step("news",           run_news,          optional=True)   # Finnhub company + market news (headlines only)
    step("ic_recap",       run_ic_recap,      optional=True)   # the forward test added up: daily book, week/month, edge by entry context
    step("dossier",        run_dossier,       optional=True)   # one record per name: every engine's view, archived for the review
    step("portfolios",     run_portfolios,    optional=True)   # every book's candidates + Phoenix's split, for the proposed portfolios
    step("pf_track",       run_pf_track,      optional=True)   # the locked book: exceptions daily, the review drafted when it is due
    step("auto_brief",     run_auto_brief,    optional=True)   # the brief Phoenix writes itself, beside the 4am Claude brief
    # the backtest replays the archive; it runs itself on Fridays (it returns early until ten days are archived)
    from datetime import datetime as _dt, timezone as _tz
    if _dt.now(_tz.utc).weekday() == 4:
        step("ic_backtest", lambda: run_ic_backtest(min_days=10), optional=True)
    step("financials_all", run_financials_all)
    step("detail_bundle",  run_detail_bundle)

    # --- the expensive accumulators, budget-aware ---------------------------
    step("research",       run_research,      optional=True)
    step("ratings_all",    lambda: run_ratings_all(limit=RATINGS_DAILY_CAP), optional=True)
    step("theses",         run_theses,        optional=True)
    step("alerts",         run_alerts,        optional=True)
    step("filings_alert",  run_filings_alert)
    step("group_backfill", backfill_group_strength, optional=True)   # stamp group state onto logged signals, direct to Supabase
    step("context_backfill", backfill_signal_context, optional=True)   # regime/GEX/VIX/SPX onto every logged signal, from git history

    # The pack reads every module above, so it must be the LAST step. Placed earlier it would
    # have summarised yesterday's 13F and today's everything else, and nothing would have said so.
    step("fact_pack",      run_fact_pack,     optional=True)
    step("health",         run_health,        optional=True)   # LAST: re-checks the run's outputs and says what broke and where
    try:
        failed = [p_["step"] for p_ in progress if p_.get("status") == "failed"]
        sb_heartbeat("run_full", not failed, f"finished in {(_t.time() - t0)/60:.1f} min" + (f"; failed: {', '.join(failed)}" if failed else "; every step ok"))
    except Exception:
        pass

    if PUBLISH_HOLDS:
        print("=== PUBLISH GATE HELD BACK %d FILE(S) ===" % len(PUBLISH_HOLDS))
        for h in PUBLISH_HOLDS:
            print(f"    !! {h}")
        print("    (old data kept on purpose - fix the source, not the gate)")
    ok = sum(1 for p in progress if p["status"] == "ok")
    print(f"=== done — {ok}/{len(progress)} steps ok in {(_t.time()-t0)/60:.1f}m ===")
    for p in progress:
        if p["status"] != "ok":
            print(f"    !! {p['step']}: {p['status']} {p.get('error','')}")

def run_engine(name):
    print(f"=== Phoenix engine: {name} ===")
    if name == "gex":
        run_gex_best()
    elif name == "trades":
        run_trades()
    elif name == "trademetrics":
        run_trade_metrics()
    elif name == "research":
        run_research_library()
    elif name == "unigaps":
        run_universe_gaps()
    elif name == "mme_test":
        run_mme_test()
    elif name in ("earnings_calendar", "earncal"):
        run_earnings_calendar()
    elif name == "mme_decide":
        from trading import mme_ft
        mme_ft.run_decide(force=True)
    elif name == "gexsweep":
        run_gex_sweep()
    elif name == "gexverify":
        run_gex_verify()
    elif name == "wire":
        run_wire()
        # a push to research/ also triggers this fast run: re-index the library so new reports show in minutes
        try:
            run_research_library()
        except Exception as e:
            print(f"[research] index skipped in the wire run: {e}")
        # a push to wire/ is also how the MME file arrives; build the map in the same fast run
        try:
            run_mme_map()
        except Exception as e:
            print(f"[mmemap] skipped in the wire run: {e}")
    elif name == "mme_map":
        run_mme_map()
    elif name == "mme_chains":
        run_mme_chains()
    elif name == "ic_screen":
        run_ic_screen()
    elif name == "ic_record":
        run_ic_record()
    elif name == "ic_backtest":
        run_ic_backtest()
    elif name == "dossier":
        run_dossier()
    elif name == "ic_recap":
        run_ic_recap()
    elif name == "ic_screen_b":
        run_ic_screen("B")
    elif name == "news":
        run_news()
    elif name == "auto_brief":
        run_auto_brief()
    elif name == "portfolios":
        run_portfolios()
    elif name == "pf_track":
        run_pf_track()
    elif name == "health":
        run_health()
    elif name == "dayscore":
        run_dayscore()
    elif name == "signals":
        run_signals_index()
    elif name == "macro":
        run_macro()
    elif name == "macro_daily":
        run_macro_daily()
    elif name == "rotation_nav":
        run_rotation_nav()
    elif name == "rotation_daily":
        run_rotation_daily()
    elif name == "spx_daily":
        run_spx_daily()
    elif name == "research":
        run_research()
    elif name == "detailbundle":
        run_detail_bundle()
    elif name == "congress":
        run_congress_trades()
    elif name == "institutional":
        run_institutional_13f()
    elif name == "oge":
        run_oge_disclosures()
    elif name == "ogefetch":
        fetch_oge_sources()
    elif name == "backtest":
        backtest_smart_money()
    elif name == "financialsall":
        run_financials_all()
    elif name == "ratingsall":
        run_ratings_all()
    elif name == "universe_charts":
        run_universe_charts()
    elif name == "senate":
        run_senate_efd()
    elif name == "stocks":
        run_stocks()
    elif name == "theses":
        run_theses()
    elif name == "alerts":
        run_alerts()
    elif name == "gexuniverse":
        run_gex_universe()
    elif name == "gexbriefing":
        run_gex_from_briefing(sys.argv[3] if len(sys.argv) > 3 else None)
    elif name == "etfprofiles":
        run_etf_profiles()
    elif name == "gexstocks":
        run_gex_stocks()
    elif name == "vixterm":
        run_vix_term()
    else:
        print(f"[{name}] not yet wired — coming next")

# ============================================================
# ENTRYPOINT
# ============================================================
def main():
    p = argparse.ArgumentParser(description="Project Phoenix (flat v0)")
    p.add_argument("--full", action="store_true")
    p.add_argument("--engine", type=str)
    p.add_argument("--calib-add", nargs="+", metavar="V",
                   help="log source values: DATE NET_GEX VANNA CHARM [FLIP] "
                        "(e.g. 2026-07-17 -14.11 47.0 13.7 7495.40)")
    p.add_argument("--calib-analyze", action="store_true", help="show calibration ratios + suggested factors")
    p.add_argument("--calib-backfill", action="store_true",
                   help="pair calib_source.csv (briefing archive) with the git history of outputs/gex.json")
    a = p.parse_args()
    if a.full: run_full()
    elif a.engine: run_engine(a.engine)
    elif a.calib_add:
        args = a.calib_add
        if len(args) not in (4, 5):
            print("--calib-add needs DATE NET_GEX VANNA CHARM [FLIP]"); sys.exit(1)
        d, ng, vn, cm = args[:4]
        fl = float(args[4]) if len(args) == 5 else None
        calib_log_add(d, float(ng), float(vn), float(cm), source_flip=fl)
    elif a.calib_analyze: calib_analyze()
    elif a.calib_backfill: calib_backfill()
    else: p.print_help(); sys.exit(1)

if __name__ == "__main__":
    main()
