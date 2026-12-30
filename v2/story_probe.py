"""One-off probe (removed before merge; run 2: whole percentages, one story per driver kind): write the stories of the week with the real Sonnet model on saved weeks.

Reads saved facts from v2/evidence, keeps the dossier in a scratch folder (the real state is not touched), renders the
last week's report with its stories into v2/evidence/story_probe_<date>/. Sends nothing.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
WEEKS = {"weekly-etf-eu": ["report_20261216", "report_20261223"]}  # two real weeks with the same thesis ids: shows a continuation


def market_from(facts: dict) -> dict[str, dict]:
    """Rank, score, trend and holding per instrument, from whatever lists this report's facts carry."""
    out: dict[str, dict] = {}

    def take(r: dict) -> None:
        m = out.setdefault(r["id"], {})
        for k in ("rank", "score", "return_12m_pct", "return_3m_pct", "carry_pts", "rate_pct"):
            if r.get(k) is not None:
                m[k] = r[k]
        if r.get("trend_up") is not None:
            m["trend_up"] = bool(r["trend_up"])
        elif r.get("trend") in ("up", "down"):
            m["trend_up"] = r["trend"] == "up"
        for k in ("trend_gap_pct", "vs_200d_pct"):
            if r.get(k) is not None:
                m["vs_200d_pct"] = r[k]

    def walk(x, depth=0):
        if depth > 2:
            return
        if isinstance(x, list):
            for r in x:
                if isinstance(r, dict) and r.get("id") and ("rank" in r or "score" in r):
                    take(r)
        elif isinstance(x, dict):
            for k, v in x.items():
                if k not in ("theses", "chart", "stories"):
                    walk(v, depth + 1)
    walk(facts)
    for p in facts.get("positions") or []:
        out.setdefault(p["id"], {})["held"] = True
    uni = yaml.safe_load((ROOT / "universe.yml").read_text())
    for i in (uni.get("instruments") or []):
        mir = i.get("mirror") or {}
        if mir and i["id"] in out:
            out[i["id"]]["ucits"] = "none" if mir.get("kind") == "cash" else f"{mir.get('kind')}: {mir.get('name')}"
    return out


def main() -> None:
    sys.path.insert(0, str(ROOT.parent))
    from v2 import stories as S
    from v2 import render as R
    repo = ROOT.parent.name if ROOT.parent.name.startswith("weekly") else sys.argv[1]
    weeks = WEEKS.get(repo, ["report_20261223"])
    cfg = S.config()
    scratch = Path(tempfile.mkdtemp())
    if (ROOT / "state" / "theses.json").exists():
        shutil.copy(ROOT / "state" / "theses.json", scratch / "theses.json")
    log = {}
    for w in weeks:
        facts = json.loads((ROOT / "evidence" / w / "facts.json").read_text())
        d = facts["report_date"]
        sec = S.run(d, facts, market_from(facts), scratch, cfg)
        facts["stories"] = sec
        log[d] = sec
        print("STORY_PROBE", d, json.dumps({k: sec.get(k) for k in ("available", "source", "problems")}, ensure_ascii=False), flush=True)
    out = ROOT / "evidence" / f"story_probe_{weeks[-1][-8:]}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "stories.json").write_text(json.dumps(log, indent=1, ensure_ascii=False))
    (out / "dossier.json").write_text((scratch / "stories.json").read_text())
    commentary = json.loads((ROOT / "evidence" / weeks[-1] / "commentary.json").read_text())
    res = R.render(facts, commentary, out)
    print("STORY_PROBE_RENDER", json.dumps({k: {"pages": v["pages"], "problems": v["problems"], "warnings": v.get("warnings")} for k, v in res.items()}))


if __name__ == "__main__":
    main()
