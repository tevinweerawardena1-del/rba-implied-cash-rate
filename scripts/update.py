"""
Daily job: collect market data, rebuild every chart series, and write the files
the web page reads (docs/data/).

    python scripts/update.py             # normal daily run
    python scripts/update.py --backfill  # also (re)load futures history from 2025

Each run:
  1. adds today's ASX futures strip to docs/data/futures_history.csv
  2. downloads RBA tables F1 and F2 and FRED series (full history each time)
  3. recalculates everything from that raw data and writes the outputs
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sources as src  # noqa: E402
from build import (daily_analytics, decisions, holds, extend_target, extend_series, month_end_curves,  # noqa: E402
                   outcome_probabilities, rate_inputs, align, yield_curves,
                   merge_meetings, health_check, forwards_series, real_cash_rate,
                   taylor_series, taylor_projection, term_premium_series)
from calc import implied_path, results_as_dicts, month_start  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "data"
MEETINGS_FILE = ROOT / "config" / "rba_meetings.json"
FUTURES_HISTORY = DATA / "futures_history.csv"

BACKFILL_FROM = date(2025, 1, 1)
DECISIONS_FROM = date(2016, 1, 1)
MONEY_FROM = date(2023, 1, 1)
BONDS_FROM = date(2016, 1, 1)
FX_FROM = date(2018, 1, 1)
US_FROM = date(2000, 1, 1)
FORWARDS_FROM = date(2016, 1, 1)
REAL_FROM = date(2011, 1, 1)
TP_FROM = date(1990, 1, 1)


def load_meetings() -> list[date]:
    cfg = json.loads(MEETINGS_FILE.read_text())
    return sorted(date.fromisoformat(d) for d in cfg["decision_dates"])


def load_futures_history() -> dict[date, dict[date, float]]:
    if not FUTURES_HISTORY.exists():
        return {}
    df = pd.read_csv(FUTURES_HISTORY)
    out: dict[date, dict[date, float]] = {}
    for a, m, y in zip(df["as_at"], df["contract_month"], df["implied_yield"]):
        out.setdefault(date.fromisoformat(a), {})[date.fromisoformat(m)] = float(y)
    return out


def save_futures_history(fh: dict[date, dict[date, float]]):
    rows = [(a.isoformat(), m.isoformat(), y)
            for a in sorted(fh) for m, y in sorted(fh[a].items())]
    pd.DataFrame(rows, columns=["as_at", "contract_month", "implied_yield"]) \
        .to_csv(FUTURES_HISTORY, index=False)


def r(x, dp=4):
    return None if x is None else round(x, dp)


def try_step(label: str, status: dict, fn):
    try:
        out = fn()
        status[label] = "ok"
        return out
    except Exception as e:
        print(f"{label} failed: {type(e).__name__}: {e}")
        traceback.print_exc(file=sys.stdout)
        status[label] = f"failed: {type(e).__name__}"
        return None


def run(backfill: bool):
    DATA.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    status: dict[str, str] = {}

    # ---- 0. RBA meeting schedule (config + RBA's published dates) ----------
    scraped = try_step("RBA meeting schedule", status, src.fetch_rba_schedule)
    meetings = merge_meetings(load_meetings(), scraped)
    (DATA / "rba_meetings.json").write_text(json.dumps(
        {"source": "config/rba_meetings.json + RBA board meeting schedule page",
         "years_from_rba": sorted(scraped) if scraped else [],
         "decision_dates": [d.isoformat() for d in meetings]}, indent=2))

    # ---- 1. Futures ------------------------------------------------------
    fh = load_futures_history()
    if backfill or not fh:
        hist = try_step("futures backfill", status,
                        lambda: src.fetch_backup_history(BACKFILL_FROM))
        if hist:
            for d, f in hist.items():
                fh.setdefault(d, f)      # never overwrite days we scraped ourselves
            print(f"Futures history: {len(fh)} days")

    source = "ASX website"
    got = try_step("ASX futures", status, src.scrape_asx)
    if got is None:
        got = try_step("futures backup", status, src.fetch_backup_latest)
        source = "backup scrape (aaronw22/ois-curve-tracker)"
        if got:
            notes.append("The ASX page couldn't be read today, so a backup "
                         "scrape (rounded to 2 decimal places) was used.")
    if got:
        fut, as_at = got
        print(f"Futures as at {as_at}: {len(fut)} contracts")
        fh[as_at] = fut
    if not fh:
        raise RuntimeError("No futures data at all")
    save_futures_history(fh)
    as_at = max(fh)

    # ---- 2. RBA and FRED -------------------------------------------------
    f1 = try_step("RBA F1", status, lambda: src.fetch_rba("f1")) or {}
    target = src.pick_exact(f1, "Cash Rate Target")
    ibocr = src.pick_exact(f1, "Interbank Overnight Cash Rate")
    if not target:
        f11 = try_step("RBA F1.1", status, lambda: src.fetch_rba("f1.1")) or {}
        target = src.pick_exact(f11, "Cash Rate Target")
        ibocr = src.pick_exact(f11, "Interbank Overnight Cash Rate")
        notes.append("Daily RBA data unavailable; used the monthly table.")
    if not target:
        raise RuntimeError("No cash rate target available from the RBA")
    # F1 lags an RBA decision by a day or more. Bring in the new target from the
    # RBA cash rate page (updated on decision day) and config/cash_rate_decisions.json.
    announced = {}
    page = try_step("RBA cash rate page", status, src.fetch_cash_rate_page) or {}
    announced.update(page)
    for d in json.loads((ROOT / "config" / "cash_rate_decisions.json").read_text()).get("decisions", []):
        eff = date.fromisoformat(d["decision_date"]) + timedelta(days=1)
        announced.setdefault(eff, float(d["rate"]))
    before = f1_last = target.last_date
    target = extend_target(target, announced)
    # A hold never appears on the cash rate page (it lists changes only). Once a
    # meeting's decision is out (2:30pm Sydney, plus a buffer) and the page was read,
    # carry the current target to that meeting's effective date so it counts as done.
    syd = ZoneInfo("Australia/Sydney")
    now_syd = datetime.now(syd)
    if page and target.last_date:
        for m in meetings:
            eff = m + timedelta(days=1)
            if eff > target.last_date and datetime.combine(m, dtime(15, 0), syd) <= now_syd:
                target = extend_target(target, {eff: target.on_or_before(target.last_date)[1]})
    if target.last_date != before:
        print(f"Cash rate target extended past F1 ({before}) to {target.last_date}: "
              f"{target.on_or_before(target.last_date)[1]}%")
    bab = {k: (src.pick(f1, f"{k}-month", "bab") or src.pick(f1, "bank accepted", f"{k} month")
               or src.pick(f1, f"{k} month", "bab"))
           for k in (1, 3, 6)}

    f2 = try_step("RBA F2", status, lambda: src.fetch_rba("f2")) or {}

    def acgb(tenor):
        for must in (("australian government", tenor), ("commonwealth", tenor), (tenor,)):
            s = src.pick(f2, *must, exclude=("indexed", "treasury corp", "nsw", "tcorp"))
            if s:
                return s
        return src.Series()
    acgb2, acgb10 = acgb("2 year"), acgb("10 year")

    bond_list = try_step("RBA F16", status, src.fetch_bonds) or []

    # AUD/USD: FRED (Fed H.10) for long history, which only updates weekly;
    # RBA table F11.1 (published daily) fills in every day since FRED's last.
    fred_fx = try_step("FRED AUD/USD", status, lambda: src.fetch_fred("DEXUSAL"))
    rba_fx = try_step("RBA AUD/USD (F11.1)", status, src.fetch_rba_audusd)
    audusd = src.merge_series(fred_fx, rba_fx)
    if audusd and not fred_fx:
        status.pop("FRED AUD/USD", None)
    print(f"AUD/USD: FRED to {fred_fx.last_date if fred_fx else None}, "
          f"RBA to {rba_fx.last_date if rba_fx else None}, combined to {audusd.last_date if audusd else None}")
    ust2 = try_step("FRED US 2y", status, lambda: src.fetch_fred("DGS2"))
    if not ust2:
        ust2 = try_step("US Treasury 2y", status, lambda: src.fetch_treasury_2y(FX_FROM.year))
        if ust2:
            status.pop("FRED US 2y", None)
    audusd, ust2 = audusd or src.Series(), ust2 or src.Series()
    ust10 = try_step("FRED US 10y", status, lambda: src.fetch_fred("DGS10"))
    if not ust10:
        ust10 = try_step("US Treasury 10y", status, lambda: src.fetch_treasury(US_FROM.year, "10 Yr"))
        if ust10:
            status.pop("FRED US 10y", None)
    ust10 = ust10 or src.Series()
    kw_y10 = try_step("FRED Kim-Wright 10y yield", status, lambda: src.fetch_fred("THREEFY10")) or src.Series()
    kw_tp10 = try_step("FRED Kim-Wright term premium", status, lambda: src.fetch_fred("THREEFYTP10")) or src.Series()

    g1 = try_step("RBA G1 (CPI)", status, lambda: src.fetch_rba("g1")) or {}
    cpi_headline = (src.pick_exact(g1, "Year-ended inflation")
                    or src.pick(g1, "year-ended", "inflation", exclude=("trimmed", "weighted", "excluding", "tradable", "non-tradable", "seasonally")))
    cpi_trimmed = src.pick(g1, "year-ended", "trimmed mean")
    unemp = try_step("RBA H5 (unemployment)", status, src.fetch_unemployment) or src.Series()
    rba_cpi_last, rba_unemp_last = cpi_trimmed.last_date if cpi_trimmed else None, unemp.last_date
    # RBA H5/G1 lag the ABS releases. Extend them with the ABS Data API on release day,
    # then with any figures added by hand to config/macro_releases.json.
    abs_u = try_step("ABS unemployment (Labour Force)", status, src.fetch_abs_unemployment)
    if abs_u:
        unemp = extend_series(unemp, abs_u)
    abs_cpi = try_step("ABS monthly CPI", status, src.fetch_abs_cpi) or {}
    if abs_cpi.get("trimmed"):
        cpi_trimmed = extend_series(cpi_trimmed or src.Series(), abs_cpi["trimmed"])
    if abs_cpi.get("headline"):
        cpi_headline = extend_series(cpi_headline or src.Series(), abs_cpi["headline"])
    manual = json.loads((ROOT / "config" / "macro_releases.json").read_text())
    def _manual(k):
        return {src._month_end(*map(int, x["month"].split("-"))): float(x["value"]) for x in manual.get(k, [])}
    unemp = extend_series(unemp, _manual("unemployment_rate"))
    cpi_trimmed = extend_series(cpi_trimmed or src.Series(), _manual("trimmed_mean_yy"))
    cpi_headline = extend_series(cpi_headline or src.Series(), _manual("headline_cpi_yy"))
    print(f"Unemployment to {unemp.last_date} ({unemp.values[-1] if unemp else None}%), "
          f"trimmed mean to {cpi_trimmed.last_date} ({cpi_trimmed.values[-1] if cpi_trimmed else None}%) "
          f"[RBA H5 to {rba_unemp_last}, G1 to {rba_cpi_last}]")

    # ---- 3. Analytics ----------------------------------------------------
    meeting_rows, horizon_rows = daily_analytics(fh, target, ibocr, meetings)
    pd.DataFrame(meeting_rows).to_csv(DATA / "meeting_history.csv", index=False)
    pd.DataFrame(horizon_rows).to_csv(DATA / "implied_horizons.csv", index=False)

    tgt, tgt_asof, spread = rate_inputs(target, ibocr, as_at)
    # Decisions announced after the latest futures settlement still count: treat
    # every meeting up to the latest known target date as done.
    if target.last_date and target.last_date > tgt_asof:
        tgt_asof, tgt = target.last_date, target.on_or_before(target.last_date)[1]
    fut = fh[as_at]
    results = results_as_dicts(implied_path(fut, tgt, tgt_asof, spread, meetings))
    last_month = max(fut)
    latest = {
        "as_at": as_at.isoformat(),
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "source": source,
        "cash_rate_target": tgt,
        "target_as_of": tgt_asof.isoformat(),
        "ibocr_spread_bp": round(spread * 100, 2),
        "futures": [{"month": m.isoformat(), "implied_yield": y,
                     "target_equivalent": round(y - spread, 4)}
                    for m, y in sorted(fut.items())],
        "meetings": results,
        "meetings_beyond_futures": [d.isoformat() for d in meetings
                                    if d > as_at and month_start(d) > last_month],
        "notes": notes,
    }
    (DATA / "latest.json").write_text(json.dumps(latest, indent=2))
    for x in results:
        print(f"  {x['decision_date']}: {x['implied_rate']:.3f}%  "
              f"({x['change_bp']:+.1f}bp, {x['method']})")

    # Market series
    money = [{"date": row["date"], "bab1": r(row["base"]), "bab3": r(row["b3"]),
              "bab6": r(row["b6"]),
              "spread_bp": None if row["b6"] is None else r((row["b6"] - row["base"]) * 100, 2)}
             for row in align(bab[1], {"b3": bab[3], "b6": bab[6]}, MONEY_FROM)]
    acgb3 = acgb("3 year")
    bonds = [{"date": row["date"], "acgb2": r(row["base"]), "acgb3": r(row["y3"]), "acgb10": r(row["y10"]),
              "s2s10s_bp": None if row["y10"] is None else r((row["y10"] - row["base"]) * 100, 1),
              "s3s10s_bp": None if None in (row["y3"], row["y10"]) else r((row["y10"] - row["y3"]) * 100, 1)}
             for row in align(acgb2, {"y3": acgb3, "y10": acgb10}, BONDS_FROM)]
    fx = [{"date": row["date"], "audusd": r(row["base"]), "ust2": r(row["ust2"]),
           "acgb2": r(row["acgb2"]),
           "aus_minus_us": None if None in (row["ust2"], row["acgb2"]) else r(row["acgb2"] - row["ust2"])}
          for row in align(audusd, {"ust2": ust2, "acgb2": acgb2}, FX_FROM)]
    for name, rows in (("money_market", money), ("bonds", bonds), ("fx_differential", fx)):
        pd.DataFrame(rows).to_csv(DATA / f"{name}.csv", index=False)

    acgb5 = acgb("5 year")
    fly = [{"date": row["date"],
            "fly_bp": None if None in (row["y5"], row["y10"]) else r((2 * row["y5"] - row["base"] - row["y10"]) * 100, 1)}
           for row in align(acgb2, {"y5": acgb5, "y10": acgb10}, BONDS_FROM)]
    forwards = forwards_series(bond_list, FORWARDS_FROM)
    cash_daily = [{"date": d.isoformat(), "rate": v} for d, v in target.items(FORWARDS_FROM)]
    real = real_cash_rate(target, cpi_headline, cpi_trimmed, REAL_FROM)
    us = [{"date": row["date"], "ust2": r(row["base"]), "ust10": r(row["y10"])}
          for row in align(ust2, {"y10": ust10}, US_FROM)]
    tp = term_premium_series(kw_y10, kw_tp10, TP_FROM)
    pd.DataFrame(tp).to_csv(DATA / "us_term_premium.csv", index=False)
    print("Term premium:", tp[-1] if tp else None)
    taylor_params = json.loads((ROOT / "config" / "taylor.json").read_text())
    taylor = taylor_series(target, cpi_trimmed, unemp, taylor_params)
    taylor_proj = taylor_projection(taylor, target.on_or_before(as_at)[1], taylor_params)
    pd.DataFrame(taylor).to_csv(DATA / "taylor_rule.csv", index=False)
    print("Taylor:", taylor[-1] if taylor else None, taylor_proj)
    for name, rows in (("butterfly_2s5s10s", fly), ("forward_rates", forwards),
                       ("real_cash_rate", real), ("us_treasury_yields", us)):
        pd.DataFrame(rows).to_csv(DATA / f"{name}.csv", index=False)
    print(f"Forwards {len(forwards)} days, fly {len(fly)}, real {len(real)} quarters, "
          f"US {len(us)}")

    curves_by_maturity = yield_curves(bond_list)
    pd.DataFrame([{"curve": c["label"], "as_at": c["as_at"], **p}
                  for c in curves_by_maturity for p in c["points"]]) \
        .to_csv(DATA / "yield_curve.csv", index=False)

    # ---- 4. Health ---------------------------------------------------------
    bond_last = max((b["series"].last_date for b in bond_list if b["series"]), default=None)
    last_dates = {"ASX futures": as_at,
                  "RBA cash rate & bank bills (F1)": f1_last,
                  "RBA bond yields (F2)": acgb2.last_date,
                  "RBA bond lines (F16)": bond_last,
                  "AUD/USD": audusd.last_date,
                  "US 2-year Treasury": ust2.last_date,
                  "US 10-year Treasury": ust10.last_date,
                  "CPI (RBA G1 / ABS)": cpi_trimmed.last_date,
                  "Unemployment (RBA H5 / ABS)": unemp.last_date,
                  "US term premium (Kim-Wright)": kw_tp10.last_date}
    today = datetime.now(ZoneInfo("Australia/Sydney")).date()
    health = health_check(today, last_dates, meetings, last_month)
    health["failed_steps"] = [k for k, v in status.items() if v != "ok"]
    health["last_dates"] = {k: (v.isoformat() if v else None) for k, v in last_dates.items()}
    (DATA / "health.json").write_text(json.dumps(health, indent=2))
    print("Health:", json.dumps(health))

    charts = {
        "as_at": as_at.isoformat(),
        "health": health,
        "asof": {"futures": as_at.isoformat(),
                 "f1": f1_last.isoformat() if f1_last else None,
                 "money": money[-1]["date"] if money else None,
                 "bonds": bonds[-1]["date"] if bonds else None,
                 "ycurve": curves_by_maturity[0]["as_at"] if curves_by_maturity else None,
                 "fx": fx[-1]["date"] if fx else None,
                 "forwards": forwards[-1]["date"] if forwards else None,
                 "fly": next((x["date"] for x in reversed(fly) if x["fly_bp"] is not None), None),
                 "real": real[-1]["date"] if real else None,
                 "us": us[-1]["date"] if us else None,
                 "taylor": taylor[-1]["date"] if taylor else None,
                 "tp": tp[-1]["date"] if tp else None},
        "generated_utc": latest["generated_utc"],
        "status": status,
        "decisions": decisions(target, DECISIONS_FROM),
        # Meetings where the RBA held, for the next-meeting chart's "no change" lines.
        "holds": holds(meetings, decisions(target, DECISIONS_FROM), target.last_date),
        "horizons": horizon_rows,
        "curves": month_end_curves(fh),
        "outcomes": outcome_probabilities(results, tgt),
        "money_market": money,
        "bonds": bonds,
        "yield_curves": curves_by_maturity,
        "forwards": forwards,
        "cash_daily": cash_daily,
        "fly": fly,
        "real_cash": real,
        "us_yields": us,
        "term_premium": tp,
        "taylor": taylor,
        "taylor_projection": taylor_proj,
        "taylor_params": {k: v for k, v in taylor_params.items() if not k.startswith("_")},
        "fx": fx,
    }
    # Bank RBA calls are maintained by hand (or by the bank-calls scheduled task)
    # in config/bank_calls.json; publish a copy for the page.
    import shutil
    shutil.copyfile(ROOT / "config" / "bank_calls.json", DATA / "bank_calls.json")
    # Same for the data and events calendar (config/events.json).
    shutil.copyfile(ROOT / "config" / "events.json", DATA / "events.json")

    (DATA / "charts.json").write_text(json.dumps(charts, separators=(",", ":")))
    print("Status:", json.dumps(status))
    print(f"Wrote charts: horizons={len(horizon_rows)} money={len(money)} "
          f"bonds={len(bonds)} fx={len(fx)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true")
    run(ap.parse_args().backfill)
