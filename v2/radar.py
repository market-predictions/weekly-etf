"""Opportunity radar: funds the rules are watching, and the owner's themes checked against the data.

Information only: nothing here changes a decision. Every number comes from the scan (engine.scan);
the owner's themes (radar.yml) contribute only their names, funds and one-line thesis.

Stages (see radar.yml):
  watch      – not held, rank within the watch range, trend up
  candidate  – a watch fund that also: ranks within the keep limit this week and last week,
               has been in an uptrend both weeks, beats the trend reference over 12 months,
               scores higher than four weeks ago, and does not overlap a held satellite
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import yaml

from v2.engine import scan

ROOT = Path(__file__).resolve().parent


def config() -> dict:
    return yaml.safe_load((ROOT / "radar.yml").read_text())


def build(prices, uni: list[dict], pol: dict, d: str, sc: dict, sc_prev: dict, held: set[str], names: dict[str, str], cfg: dict | None = None) -> dict:
    cfg = cfg or config()
    p = cfg["parameters"]
    sat = pol["satellites"]
    slots = sat["count"]["risk_on"]
    keep_limit = slots * sat["hold_buffer_rank_multiple"]
    long_w = max(pol["scoring"]["momentum_windows_days"])
    sc_back = scan(prices, uni, pol, (date.fromisoformat(d) - timedelta(days=7 * p["compare_weeks"])).isoformat())
    prev = {r["id"]: r for r in sc_prev["ranked"]}
    back = {r["id"]: r for r in sc_back["ranked"]}
    ref = next((r for r in sc["rows"] if r["id"] == pol["trend_reference"]), {})
    ref_long = ref.get(f"r{long_w}")
    uni_by = {u["id"]: u for u in uni}
    held_sat = [r for r in sc["ranked"] if r["id"] in held]
    held_tags = {t for r in held_sat for t in r["tags"]}
    weakest = max(held_sat, key=lambda r: r["rank"], default=None)
    threshold = round(weakest["score"] + sat["replacement_margin_pts"]) if weakest and len(held_sat) >= slots else None

    def pct(x):
        return round(x * 100, 1) if x is not None else None

    def checks(r) -> dict[str, bool]:
        pr, bk = prev.get(r["id"]), back.get(r["id"])
        return {
            "top_two_weeks": r["rank"] <= keep_limit and pr is not None and pr["rank"] <= keep_limit,
            "trend_two_weeks": bool(r["trend_up"]) and pr is not None and bool(pr["trend_up"]),
            "beats_reference": ref_long is not None and r[f"r{long_w}"] is not None and r[f"r{long_w}"] > ref_long,
            "improving": bk is not None and r["score"] > bk["score"],
            "no_overlap": not (set(r["tags"]) & held_tags),
        }

    def item(r) -> dict:
        c = checks(r)
        bk = back.get(r["id"])
        return {"id": r["id"], "name": names.get(r["id"], r["id"]), "rank": r["rank"], "rank_before": bk["rank"] if bk else None,
                "score": round(r["score"]), "score_before": round(bk["score"]) if bk else None,
                "return_12m_pct": pct(r[f"r{long_w}"]), "trend": "up" if r["trend_up"] else "down",
                "stage": "candidate" if all(c.values()) else "watch", "missing": [k for k, ok in c.items() if not ok]}

    watch = [r for r in sc["ranked"] if r["id"] not in held and r["trend_up"] and p["watch_from_rank"] <= r["rank"] <= p["watch_to_rank"]]
    items = sorted((item(r) for r in watch), key=lambda x: (x["stage"] != "candidate", x["rank"]))

    themes = []
    by_rank = {r["id"]: r for r in sc["ranked"]}
    for th in cfg.get("themes", [])[: p["max_themes"]]:
        funds = [f for f in th["funds"] if f in uni_by]
        ranked = sorted((by_rank[f] for f in funds if f in by_rank), key=lambda r: r["rank"])
        best = ranked[0] if ranked else None
        if best is None:
            status = "no_data"
        else:
            c = checks(best)
            ok = [best["rank"] <= keep_limit, bool(best["trend_up"]), c["beats_reference"]]
            status = "confirmed" if all(ok) else "partly" if any(ok) else "not_confirmed"
        age = (date.fromisoformat(d) - date.fromisoformat(str(th["as_of"]))).days
        themes.append({"name_en": th["name_en"], "name_nl": th["name_nl"], "thesis_en": th["thesis_en"], "thesis_nl": th["thesis_nl"],
                       "approved": bool(th.get("approved_by_owner")), "as_of": str(th["as_of"]), "review_due": age > p["theme_review_days"],
                       "funds": funds, "best": best["id"] if best else None, "rank": best["rank"] if best else None,
                       "trend": ("up" if best["trend_up"] else "down") if best else None,
                       "return_12m_pct": pct(best[f"r{long_w}"]) if best else None, "held": any(f in held for f in funds), "status": status})

    return {"items": items[: p["show"]], "n_watch": len(items), "n_candidates": sum(1 for x in items if x["stage"] == "candidate"),
            "reference": pol["trend_reference"], "reference_return_12m_pct": pct(ref_long), "keep_limit": keep_limit,
            "compare_weeks": p["compare_weeks"], "entry_threshold_score": threshold, "themes": themes,
            "log": [{"kind": x["stage"], "id": x["id"], "theme": "", "rank": x["rank"], "score": x["score"]} for x in items]
                   + [{"kind": "theme", "id": t["best"] or "", "theme": t["name_en"], "rank": t["rank"], "score": by_rank[t["best"]]["score"] if t["best"] else None,
                       "status": t["status"]} for t in themes]}
