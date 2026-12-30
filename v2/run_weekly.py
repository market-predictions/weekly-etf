"""The weekly run: prices → checks → decision → new state → report → delivery.

Atomic by construction: this script only changes files in the checkout; the
workflow commits them only if the whole run (including delivery) succeeded. A
failed run therefore leaves the saved state untouched and can simply be rerun.

Environment:
  V2_REPORT_DATE   override the report date (YYYY-MM-DD, a Wednesday)
  V2_DRY_RUN=1     do everything except sending email
  V2_REHEARSAL=1   replay the latest saved week on a scratch copy of the state
                   (saved state is never touched; email only in trial mode, to the owner)
"""
from __future__ import annotations

import csv
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

from v2 import market, mailer
from v2 import mirror as MR
from v2 import narrate as N
from v2 import render as R
from v2 import sources as S
from v2.engine import Prices, apply, benchmark_return, decide, scan
from v2.facts import build

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
TOLERANCE_PCT = 1.0


def report_date() -> str:
    if os.environ.get("V2_REPORT_DATE"):
        return os.environ["V2_REPORT_DATE"]
    now = datetime.now(timezone.utc)
    d = now.date() - timedelta(days=(now.weekday() - 2) % 7)  # latest Wednesday
    if d == now.date() and now.hour < 18:  # Wednesday close not complete yet
        d -= timedelta(days=7)
    return d.isoformat()


def read_csv(name: str) -> list[dict]:
    return list(csv.DictReader((STATE / name).open()))


def append_csv(name: str, rows: list[dict]) -> None:
    if not rows:
        return
    path = STATE / name
    fields = list(csv.DictReader(path.open()).fieldnames or rows[0].keys())
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writerows(rows)


def cross_check(held: dict[str, int], uni: dict[str, dict], prices: Prices, d: str) -> tuple[dict[str, str], list[str]]:
    """Primary (Yahoo) USD close vs Alpha Vantage for every held position (prices = USD closes)."""
    status, blockers = {}, []
    for iid in sorted(held):
        p = prices.close(iid, d, max_stale_days=2)
        pdate = max((x for x in prices.dates.get(iid, []) if x <= d), default=None)
        if p is None:
            blockers.append(f"{iid}: no current primary close for {d}")
            status[iid] = "missing_primary"
            continue
        av = S.alpha_vantage(iid, "US")
        S.pause(13)
        newer = [x for x in av.closes if pdate < x <= d]
        if newer:  # the verifier has a later close than the primary: the primary is stale (e.g. Yahoo left the bar empty)
            status[iid] = "stale_primary"
            blockers.append(f"{iid}: primary close is from {pdate}, verifier has {max(newer)}")
            continue
        v = av.closes.get(pdate)  # compare like with like: same date
        if v is None:
            status[iid] = "unverified"
        elif abs(p - v) / p * 100 > TOLERANCE_PCT:
            status[iid] = "disagreement"
            blockers.append(f"{iid}: primary {p:.4f} vs verifier {v:.4f}")
        else:
            status[iid] = "verified"
    return status, blockers


def _rehearsal_state() -> str:
    """Copy state to a scratch dir with the latest week removed; return that week's date."""
    import shutil
    import tempfile
    global STATE
    scratch = Path(tempfile.mkdtemp(prefix="v2_rehearsal_")) / "state"
    shutil.copytree(STATE, scratch)
    hist = list(csv.DictReader((scratch / "history.csv").open()))
    last = hist[-1]["date"]
    for name in ("history.csv", "valuations.csv"):
        rows = list(csv.DictReader((scratch / name).open()))
        fields = list(rows[0].keys())
        with (scratch / name).open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(r for r in rows if r["date"] != last)
    trades = list(csv.DictReader((scratch / "trades.csv").open()))
    if any(t["date"] == last for t in trades):
        raise SystemExit("REHEARSAL_BLOCKED: latest week already has trades; rehearsal only replays a no-trade week")
    port = json.loads((scratch / "portfolio.json").read_text())
    port["as_of"] = hist[-2]["date"]
    (scratch / "portfolio.json").write_text(json.dumps(port, indent=1))
    mt = list(csv.DictReader((scratch / "mirror_trades.csv").open()))
    if any(t["date"] > hist[-2]["date"] for t in mt):
        raise SystemExit("REHEARSAL_BLOCKED: the mirror traded in the latest week; rehearsal only replays a no-trade week")
    mh = list(csv.DictReader((scratch / "mirror_history.csv").open()))
    with (scratch / "mirror_history.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(mh[0].keys()))
        w.writeheader()
        w.writerows(r for r in mh if r["date"] != last)
    m = json.loads((scratch / "mirror.json").read_text())
    m["as_of"] = hist[-2]["date"]
    if m.get("pending") and m["pending"]["decided"] == last:
        m["pending"] = None
    (scratch / "mirror.json").write_text(json.dumps(m, indent=1))
    STATE = scratch
    import v2.facts as F
    F.ROOT = scratch.parent  # facts reads state/ under ROOT
    (scratch.parent / "universe.yml").write_text((ROOT / "universe.yml").read_text())
    (scratch.parent / "policy.yml").write_text((ROOT / "policy.yml").read_text())
    return last


def radar_context(d: str, facts: dict, prices: Prices, sc: dict, uni_by: dict, held: set[str]) -> dict:
    """What the Kansenradar (v2/thesis.py) needs from this report: the funds, how to measure them, the regime."""
    def ret(iid: str, a: str, b: str) -> float | None:
        pa, pb = prices.close(iid, a, max_stale_days=5), prices.close(iid, b, max_stale_days=5)
        return (pb / pa - 1) if pa and pb else None

    inst = []
    for r in sc["rows"]:
        if r["sleeve"] != "satellite" or r.get("r252") is None or not r.get("sma200"):
            continue
        u = uni_by[r["id"]]
        mir = u.get("mirror") or {}
        inst.append({"id": r["id"], "name": u["name"], "class": u["asset_class"], "tag": ", ".join(t.split(":", 1)[1] for t in r["tags"]),
                     "ref": "AGG" if u["asset_class"] == "bond" else "SPY", "held": r["id"] in held, "rank": r.get("rank"),
                     "return_3m_pct": round(r["r63"] * 100, 1), "return_12m_pct": round(r["r252"] * 100, 1), "trend_up": bool(r["trend_up"]),
                     "vs_200d_pct": round((r["close"] / r["sma200"] - 1) * 100, 1),
                     "ucits": "none" if mir.get("kind") == "cash" else f"{mir.get('kind')}: {mir.get('name')}",
                     "note": "no UCITS version" if mir.get("kind") == "cash" else (f"UCITS: {mir.get('name')}" + (" (approximation)" if mir.get("kind") == "proxy" else ""))})
    data = [{"what": f"{m['label_en']} ({m['id']})", "week_pct": m["week_pct"], "return_3m_pct": m["return_3m_pct"], "return_12m_pct": m["return_12m_pct"]} for m in facts["market"]]
    data += [{"what": m["label_en"], "date": m["date"], "value": m["value"], "value_1m_ago": m.get("value_1m_ago"), "value_3m_ago": m.get("value_3m_ago"),
              "value_1y_ago": m.get("value_1y_ago")} for m in (facts.get("macro") or {}).values() if m.get("available") and not m.get("stale")]
    data.append({"what": "Share of satellite funds in an uptrend (breadth, %)", "value": sc["breadth_pct"]})

    def regime(series: dict) -> tuple[str, dict]:
        growth = bool(sc["benchmark_trend_up"]) and sc["breadth_pct"] >= 50
        cpi = (facts.get("macro") or {}).get("us_inflation") or {}
        known = bool(cpi.get("available")) and cpi.get("value") is not None and cpi.get("value_3m_ago") is not None
        infl = known and cpi["value"] > cpi["value_3m_ago"]
        # Without a CPI reading the regime does not pretend to know inflation (review 2026-12-30).
        return (f"growth_{'up' if growth else 'down'}_inflation_{('up' if infl else 'down') if known else 'unknown'}",
                {"spy_trend": "up" if sc["benchmark_trend_up"] else "down", "breadth_pct": sc["breadth_pct"], "us_cpi": cpi.get("value"),
                 "us_cpi_3m_ago": cpi.get("value_3m_ago"), "inflation_known": known})

    from v2.engine import benchmark_return
    pol = yaml.safe_load((ROOT / "policy.yml").read_text())
    themes = [{"theme": th["name_en"], "thesis": th["thesis_en"], "funds": th["funds"]} for th in yaml.safe_load((ROOT / "radar.yml").read_text()).get("themes", [])]
    return {"instruments": inst, "ret": ret, "benchmark": lambda a, b: benchmark_return(prices, pol, a, b), "cash_ret": lambda a, b: ret("BIL", a, b),
            "data": data, "regime": regime, "extra_inputs": {"owner_themes": themes}}


def main() -> None:
    rehearsal = os.environ.get("V2_REHEARSAL") == "1"
    d = _rehearsal_state() if rehearsal else report_date()
    dry = os.environ.get("V2_DRY_RUN") == "1"
    print(f"RUN report_date={d} dry_run={dry} rehearsal={rehearsal} delivery_mode={mailer.mode()}")
    if rehearsal and mailer.mode() != "trial":
        dry = True  # a rehearsal never reaches readers
    hist = read_csv("history.csv")
    if any(h["date"] == d for h in hist):
        print(f"ALREADY_DONE {d}: state already contains this week; nothing to do")
        return
    if hist and hist[-1]["date"] > d:
        raise SystemExit(f"RUN_BLOCKED: report date {d} is older than saved state {hist[-1]['date']}")

    # 1. Prices
    market.main()
    if rehearsal:  # market.main writes to the real state dir; copy fresh prices into scratch
        for name in ("prices.csv", "prices_usd.csv", "mirror_prices.csv", "fx.csv"):
            (STATE / name).write_text((ROOT / "state" / name).read_text())
    prices = Prices(read_csv("prices.csv"))
    prices_usd = Prices(read_csv("prices_usd.csv"))
    mprices = Prices(read_csv("mirror_prices.csv"))
    uni_all = yaml.safe_load((ROOT / "universe.yml").read_text())["instruments"]
    uni_by = {i["id"]: i for i in uni_all}
    uni = [i for i in uni_all if i.get("status") == "verified"]
    pol = yaml.safe_load((ROOT / "policy.yml").read_text())
    port = json.loads((STATE / "portfolio.json").read_text())
    hold = {p["id"]: p["shares"] for p in port["positions"]}
    cash = float(port["cash_eur"])
    if any(prices.close(i, d, max_stale_days=2) is None for i in pol["benchmark"]["weights"]):
        raise SystemExit(f"RUN_BLOCKED: no benchmark close for {d} (market closed or data missing)")

    # 2. Cross-check held positions
    status, blockers = cross_check(hold, uni_by, prices_usd, d)
    print("CROSS_CHECK " + json.dumps(status))
    if blockers:
        raise SystemExit("RUN_BLOCKED: " + "; ".join(blockers))

    # 3. Decide and apply (no inflation rule for the US portfolio; see policy.yml)
    sc = scan(prices, uni, pol, d)
    dec = decide(d, hold, cash, prices, uni, pol, sc)
    hold_after, cash_after = apply(hold, cash, dec)
    if cash_after < 0:
        raise SystemExit(f"RUN_BLOCKED: negative cash {cash_after}")
    px = {i: prices.close(i, d, max_stale_days=2) for i in hold_after}
    invested = round(sum(sh * px[i] for i, sh in hold_after.items()), 2)
    nav = round(cash_after + invested, 2)

    # 4. Save new state (committed by the workflow only if the whole run succeeds)
    prev = hist[-1]
    bench = prices.close(pol["trend_reference"], d, max_stale_days=2)
    b_idx = round(float(prev["benchmark_index"]) * (1 + (benchmark_return(prices, pol, prev["date"], d) or 0.0)), 6)
    first = hist[0]
    append_csv("trades.csv", [{
        "date": d, "type": t["side"], "id": t["id"], "isin": uni_by[t["id"]]["isin"], "shares": t["shares"],
        "price_eur": round(t["price"], 4), "amount_eur": t["amount"], "reason": f"{t['reason'].get('why')}: {t['reason'].get('detail')}",
    } for t in dec.trades])
    append_csv("valuations.csv", [{
        "date": d, "id": i, "isin": uni_by[i]["isin"], "shares": sh, "close_date": d, "close": round(px[i], 4),
        "value_eur": round(sh * px[i], 2), "price_status": status.get(i, "unverified_new_position"),
    } for i, sh in sorted(hold_after.items())])
    append_csv("history.csv", [{
        "date": d, "nav_eur": nav, "cash_eur": round(cash_after, 2), "invested_eur": invested, "benchmark_close": bench,
        "source": "weekly_run", "cum_return_pct": round((nav / float(first["nav_eur"]) - 1) * 100, 4),
        "week_return_pct": round((nav / float(prev["nav_eur"]) - 1) * 100, 4),
        "benchmark_cum_return_pct": round((b_idx / float(first["benchmark_index"]) - 1) * 100, 4), "benchmark_index": b_idx,
    }])
    (STATE / "portfolio.json").write_text(json.dumps({
        "as_of": d, "cash_eur": round(cash_after, 2), "nav_eur": nav, "track_record_start": port.get("track_record_start", first["date"]),
        "positions": [{"id": i, "isin": uni_by[i]["isin"], "exchange": uni_by[i]["exchange"], "shares": sh} for i, sh in sorted(hold_after.items())],
    }, indent=1) + "\n")
    print(f"STATE_SAVED nav={nav} cash={cash_after:.2f} trades={len(dec.trades)} deferred={len(dec.deferred)}")

    # 4b. European mirror: follow last week's decision, value, plan the next European close
    mstate = json.loads((STATE / "mirror.json").read_text())
    line_of = {i: u["mirror"]["line"] for i, u in uni_by.items()}
    mres = MR.week(d, mstate, line_of, pol, prices, mprices, hold_after, cash_after)
    mprev = read_csv("mirror_history.csv")
    mfirst, mlast = mprev[0], mprev[-1]
    mnav = mres["state"]["nav_eur"]
    mb_idx = round(float(mlast["benchmark_index"]) * (1 + (mres["benchmark_week_return"] or 0.0)), 6)
    append_csv("mirror_trades.csv", [{"date": t["date"], "type": t["side"], "line": t["line"], "shares": t["shares"],
                                      "price_eur": round(t["price"], 4), "amount_eur": t["amount"],
                                      "reason": f"follows US decision of {t['decided']}"} for t in mres["executed"]])
    us_base = next(float(h["nav_eur"]) for h in hist if h["date"] == mfirst["date"])
    append_csv("mirror_history.csv", [{
        "date": d, "nav_eur": mnav, "cash_eur": mres["state"]["cash_eur"], "invested_eur": round(mnav - mres["state"]["cash_eur"], 2),
        "cum_return_pct": round((mnav / float(mfirst["nav_eur"]) - 1) * 100, 4), "week_return_pct": round((mnav / float(mlast["nav_eur"]) - 1) * 100, 4),
        "benchmark_index": mb_idx, "benchmark_cum_return_pct": round((mb_idx / float(mfirst["benchmark_index"]) - 1) * 100, 4),
        "us_cum_return_pct": round((nav / us_base - 1) * 100, 4),
    }])
    (STATE / "mirror.json").write_text(json.dumps(mres["state"], indent=1) + "\n")
    print(f"MIRROR_SAVED nav={mnav} executed={len(mres['executed'])} pending={'yes' if mres['state']['pending'] else 'no'}")

    # 5. Report
    out = (STATE.parent / "rehearsal" if rehearsal else ROOT / "evidence") / f"report_{d.replace('-', '')}"
    out.mkdir(parents=True, exist_ok=True)
    facts = build(d, applied={"hold_before": hold, "cash_before": cash, "decision": dec, "hold_after": hold_after, "cash_after": cash_after,
                              "mirror": mres})
    facts["price_checks"] = status
    append_csv("radar_log.csv", [dict(x, date=d) for x in facts["radar"]["log"]])  # radar candidates per week, for the 13-week forward check
    try:  # Kansenradar (information only): a failure here never blocks the report
        from v2 import thesis as TH
        ctx = radar_context(d, facts, prices, sc, uni_by, set(hold_after))
        facts["theses"] = TH.run(d, ctx, STATE, out_dir=out)
    except Exception as exc:
        ctx = {"instruments": []}
        facts["theses"] = {"available": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    print("THESES " + json.dumps({k: facts["theses"].get(k) for k in ("source", "new_this_week", "problems", "error")}, ensure_ascii=False))
    try:  # Stories of the week (information only), written after the probabilities are fixed; never blocks the report
        from v2 import stories as SR
        facts["stories"] = SR.run(d, facts, {i["id"]: {k: v for k, v in i.items() if k not in ("id", "name")} for i in ctx["instruments"]}, STATE)
    except Exception as exc:
        facts["stories"] = {"available": False, "problems": [f"{type(exc).__name__}: {str(exc)[:200]}"]}
    print("STORIES " + json.dumps({k: facts["stories"].get(k) for k in ("available", "source", "problems")}, ensure_ascii=False), flush=True)
    (out / "facts.json").write_text(json.dumps(facts, indent=1, ensure_ascii=False))
    commentary = N.narrate(facts)
    (out / "commentary.json").write_text(json.dumps(commentary, indent=1, ensure_ascii=False))
    rendered = R.render(facts, commentary, out)
    problems = [p for r in rendered.values() for p in r["problems"]]
    warnings = [f"{k.upper()}: {w}" for k, r in rendered.items() for w in r.get("warnings", [])]  # e.g. too long: sent anyway, with a warning
    if warnings:
        print("REPORT_WARNING (sent anyway): " + "; ".join(warnings))
    if facts["mirror"]["value_eur"] != mnav:
        problems.append(f"facts mirror value {facts['mirror']['value_eur']} != saved mirror nav {mnav}")
    if facts["portfolio"]["value_eur"] != nav:
        problems.append(f"facts value {facts['portfolio']['value_eur']} != saved nav {nav}")
    checks = {"report_date": d, "commentary_source": commentary["source"], "commentary_problems": commentary["problems"],
              "render": {k: {"pages": v["pages"], "problems": v["problems"], "warnings": v.get("warnings", [])} for k, v in rendered.items()}, "price_checks": status,
              "macro": {k: {"available": v.get("available"), "date": v.get("date"), "stale": v.get("stale")} for k, v in facts["macro"].items()}}
    (out / "checks.json").write_text(json.dumps(checks, indent=1, ensure_ascii=False))
    if problems:
        raise SystemExit("RUN_BLOCKED: report checks failed: " + "; ".join(problems))

    # 6. Deliver
    try:  # the radar reasoning as a separate attachment; never blocks the weekly report
        cards = R.render_cards(facts, out)
    except Exception as exc:
        cards = {}
        print(f"THESIS_CARDS_FAILED {type(exc).__name__}: {exc}")
    delivery = mailer.deliver(facts, commentary, {k: Path(v["pdf"]) for k, v in rendered.items()}, dry_run=dry, label="REHEARSAL" if rehearsal else "TRIAL",
                              warnings=warnings, extras=cards)
    (out / "delivery.json").write_text(json.dumps(delivery, indent=1))
    print(f"RUN_OK {d}")


if __name__ == "__main__":
    main()
