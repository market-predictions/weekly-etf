"""Acceptance: does the product meet OUTCOME.md? Offline, deterministic, a few minutes.

Each check names the concrete failure it prevents. Run: python -m v2.acceptance
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import tempfile
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
failures: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("PASS " if ok else "FAIL ") + what)
    if not ok:
        failures.append(what)


def history_reconciles() -> None:
    """Prevents: a report whose portfolio value does not equal its holdings plus cash."""
    hist = list(csv.DictReader((ROOT / "state" / "history.csv").open()))
    vals = defaultdict(float)
    for v in csv.DictReader((ROOT / "state" / "valuations.csv").open()):
        vals[v["date"]] += float(v["shares"]) * float(v["close"])
    bad = [h["date"] for h in hist if abs(float(h["cash_eur"]) + vals[h["date"]] - float(h["nav_eur"])) > 0.02]
    check(not bad, f"every saved week reconciles to the cent ({len(hist)} weeks){' — off: ' + ', '.join(bad) if bad else ''}")


def mirror_reconciles() -> None:
    """Prevents: a mirror portfolio whose holdings, cash or value cannot be traced to its trades and prices."""
    from v2.engine import Prices
    m = json.loads((ROOT / "state" / "mirror.json").read_text())
    mh = list(csv.DictReader((ROOT / "state" / "mirror_history.csv").open()))
    cost = yaml.safe_load((ROOT / "policy.yml").read_text())["mirror"]["cost_bps"] / 10000
    hold, cash = defaultdict(int), float(mh[0]["nav_eur"])
    for t in csv.DictReader((ROOT / "state" / "mirror_trades.csv").open()):
        if not t["date"]:
            continue
        amt = float(t["shares"]) * float(t["price_eur"])
        if t["type"] == "buy":
            hold[t["line"]] += int(t["shares"]); cash -= amt * (1 + cost)
        else:
            hold[t["line"]] -= int(t["shares"]); cash += amt * (1 - cost)
    saved = {p["line"]: p["shares"] for p in m["positions"]}
    check({k: v for k, v in hold.items() if v} == saved and abs(cash - m["cash_eur"]) <= 0.05,
          f"mirror holdings and cash follow from its trade ledger (cash {cash:.2f} vs saved {m['cash_eur']:.2f})")
    px = Prices(list(csv.DictReader((ROOT / "state" / "mirror_prices.csv").open())))
    nav = m["cash_eur"] + sum(sh * px.close(ln, m["as_of"], max_stale_days=4) for ln, sh in saved.items())
    check(abs(nav - m["nav_eur"]) <= 0.05 and abs(float(mh[-1]["nav_eur"]) - m["nav_eur"]) <= 0.05,
          f"mirror value = holdings at closing prices + cash ({nav:.2f} vs saved {m['nav_eur']:.2f})")


def mirror_maps() -> None:
    """Prevents: a mirror holding a fund the US portfolio does not hold (outside the approved twin/approximation list)."""
    uni = yaml.safe_load((ROOT / "universe.yml").read_text())["instruments"]
    line_of = {i["id"]: i["mirror"]["line"] for i in uni}
    port = json.loads((ROOT / "state" / "portfolio.json").read_text())
    m = json.loads((ROOT / "state" / "mirror.json").read_text())
    us_lines = {line_of[p["id"]] for p in port["positions"]}
    stray = [p["line"] for p in m["positions"] if p["line"] not in us_lines]
    check(not stray or bool(m.get("pending")), f"every mirror line belongs to a US holding (or a planned trade is pending){' — stray: ' + ', '.join(stray) if stray else ''}")


def report_renders() -> None:
    """Prevents: a broken, too long or internally-worded report; invented numbers in the text."""
    from v2 import narrate as N
    from v2 import render as R
    from v2.facts import build
    d = json.loads((ROOT / "state" / "portfolio.json").read_text())["as_of"]
    facts = build(d, with_macro=False)
    commentary = N.narrate(facts)  # fallback text without a key; raises if it fails the number check
    check(commentary["source"]["nl"] in ("fallback",) or commentary["source"]["nl"].startswith("ai:"), "commentary produced (NL)")
    with tempfile.TemporaryDirectory() as tmp:
        res = R.render(facts, commentary, Path(tmp))
    for lang, r in res.items():
        check(r["pages"] <= 5 and not r["problems"], f"report {lang.upper()} ≤ 5 pages, no layout problems ({r['pages']} pages{'; ' + '; '.join(r['problems']) if r['problems'] else ''})")
    wf, wc = worst_week(facts, commentary)
    with tempfile.TemporaryDirectory() as tmp:
        res = R.render(wf, wc, Path(tmp))
    for lang, r in res.items():
        check(r["pages"] <= 5 and not r["problems"], f"busiest plausible week, report {lang.upper()} ≤ 5 pages ({r['pages']} pages{'; ' + '; '.join(r['problems']) if r['problems'] else ''})")


def worst_week(facts: dict, commentary: dict) -> tuple[dict, dict]:
    """The busiest week the rules allow, on top of the current state.

    Prevents: the 26-11 failure, where the first week with mirror trades pushed the report to 6 pages and
    blocked every run after it; the plain render above only sees the current (often quiet) week.
    Sizes: 12 trades (2 fund changes = 4 trades, plus a resize of every other holding), 5 deferred
    changes, every mirror line traded and replanned, 3 mirror lines still to sell, and commentary at
    the longest length the prompt allows (3 sentences per part, 3 watch items).
    """
    import copy
    f, c = copy.deepcopy(facts), copy.deepcopy(commentary)
    pos = f["positions"] or [{"id": "SPY", "name": "SPDR S&P 500 ETF Trust"}]
    long_why = "Weight 21.0% against target 8.0%, resized because the difference is larger than the band of 2 percentage points."
    f["trades"] = [{"side": "sell" if k % 2 else "buy", "id": pos[k % len(pos)]["id"], "name": pos[k % len(pos)]["name"], "amount_eur": 12345,
                    "kind": "resize", "why": "resize", "detail": long_why} for k in range(12)]
    f["deferred"] = [{"id": pos[k % len(pos)]["id"], "name": pos[k % len(pos)]["name"], "kind": "exit" if k % 2 else "entry"} for k in range(5)]
    m = f["mirror"]
    m["positions"] = m["positions"] + [{"line": f"SOLD{k}.DE", "ticker": f"SOLD{k}", "name": "iShares MSCI World ex USA Small Cap Value Factor UCITS",
                                         "us_ids": [], "kind": "sold", "weight_pct": 5.0, "us_weight_pct": 0.0, "value_eur": 5000.0} for k in range(3)]
    lines = [(p["line"], p["ticker"], p["name"]) for p in m["positions"]] + [(p["mirror_line"], p["mirror_line"].split(".")[0], p["name"]) for p in pos if p.get("mirror_line")]
    m["executed"] = [{"date": f["report_date"], "side": "sell" if k % 2 else "buy", "line": ln, "ticker": tk, "name": nm, "amount_eur": 12345}
                     for k, (ln, tk, nm) in enumerate((lines * 2)[:14])]
    m["planned"] = [{"line": ln, "ticker": tk, "name": nm, "target_pct": 8.0} for ln, tk, nm in (lines * 2)[:12]]
    for lang in ("en", "nl"):
        s = c[lang]
        sentence = "The portfolio moved with its benchmark this week while the largest satellites explained most of the difference in return since the start. "
        for k in ("what_happened", "why", "what_we_do"):
            s[k] = sentence * 3
        s["markets"] = sentence * 4
        s["watch"] = [sentence.strip()] * 3
        s["trades"] = [{"id": tr["id"], "text": long_why} for tr in f["trades"]]
    return f, c


def rules_hold() -> None:
    """Prevents: a rule change that silently breaks the agreed limits."""
    from v2 import simulate as sim
    from v2.engine import Prices
    pol = yaml.safe_load((ROOT / "policy.yml").read_text())
    uni = [i for i in yaml.safe_load((ROOT / "universe.yml").read_text())["instruments"] if i.get("status") == "verified"]
    prices = Prices(list(csv.DictReader((ROOT / "state" / "prices.csv").open())))
    port = json.loads((ROOT / "state" / "portfolio.json").read_text())
    hold = {"CIBR": 253, "GSG": 374, "IEFA": 312, "PAVE": 107, "SMH": 59, "URNM": 48, "XBI": 40, "XLU": 14, "XLV": 37}
    last = date.fromisoformat(port["as_of"])
    with contextlib.redirect_stdout(io.StringIO()), tempfile.TemporaryDirectory() as tmp:
        sim.ROOT = Path(tmp)
        s = sim.run("acceptance", hold, 2534.36, "2026-08-07", sim.wednesdays(date(2026, 8, 12), last), prices, uni, pol)
        weekly = json.loads(next(Path(tmp).rglob("simulation_acceptance.json")).read_text())["checks"]
        sim.ROOT = ROOT
    rc = s["rule_checks"]
    check(rc["max_changes_in_a_week"] <= pol["turnover"]["max_instrument_changes_per_week"] + 1,
          f"at most {pol['turnover']['max_instrument_changes_per_week']} fund changes a week (+1 for a bond-core switch): max {rc['max_changes_in_a_week']}")
    check(rc["max_satellite_weight_pct"] <= pol["satellites"]["max_weight_each"] * 100 + 0.5, f"satellite weight ≤ {pol['satellites']['max_weight_each']:.0%}: max {rc['max_satellite_weight_pct']}%")
    # The start portfolio (9 satellites, no core) needs weeks to convert at 2 changes a week: the count may
    # not grow while it is above the limit, and must be within limit + 1 once the transition is over.
    lim = pol["satellites"]["count"]["risk_on"]
    n = [c["n_sats"] for c in weekly]
    grew = any(b > a and b > lim for a, b in zip(n, n[1:]))
    first_ok = next((k for k, v in enumerate(n) if v <= lim + 1), None)
    later_bad = first_ok is None or any(v > lim + 1 for v in n[first_ok:])
    check(not grew and not later_bad, f"satellites held: never growing above {lim}, and ≤ {lim} (+1) once converted (weekly counts {n})")


def fresh_state() -> None:
    """Prevents: a report built on a portfolio that stopped being updated (the old 'frozen since August' failure)."""
    port = json.loads((ROOT / "state" / "portfolio.json").read_text())
    age = (date.today() - date.fromisoformat(port["as_of"])).days
    check(age <= 15, f"saved portfolio is at most 15 days old ({age} days)")


def size_budget() -> None:
    """Prevents: the document and workflow growth that buried v1 (577 control documents, 58 workflows)."""
    docs = [p for p in REPO.rglob("*.md") if ".git" not in p.parts and "evidence" not in p.parts]
    flows = list((REPO / ".github" / "workflows").glob("*.yml"))
    check(len(docs) <= 5, f"≤ 5 documentation files ({len(docs)}: {', '.join(sorted(str(p.relative_to(REPO)) for p in docs))})")
    check(len(flows) <= 5, f"≤ 5 workflows ({len(flows)})")


def main() -> None:
    for step in (history_reconciles, mirror_reconciles, mirror_maps, fresh_state, rules_hold, report_renders, size_budget):
        try:
            step()
        except Exception as exc:  # a crashing check is a failing check
            check(False, f"{step.__name__} crashed: {type(exc).__name__}: {exc}")
    print(f"\nACCEPTANCE {'OK' if not failures else 'FAILED'} ({len(failures)} failing)")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
