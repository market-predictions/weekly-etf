"""Stories of the week ("Verhalen van de week"): short, plain-language stories that give the Kansenradar a narrative.

The same file is in weekly-etf, weekly-etf-eu, weekly-fx and weekly-index; what differs per report (who reads it, which
angle, which words) is the "stories" block in v2/thesis.yml. Owner 2026-12-30: "goede lengte en toon, laten we beginnen met
3, voor alle vier, maar kijk goed naar de differentiatie".

Rules (pre-registered 2026-12-30, before any live story):
- Information only. A story never changes a probability, a thesis status or a decision of the rules.
- No anchoring of the measurement: this step runs AFTER v2/thesis.py has fixed every probability, and the dossier of earlier
  stories (state/stories.json) is never passed to the thesis step. The writer is the Sonnet model (the one that already writes
  the commentary); no extra Opus call, so the shared Opus budget is unchanged.
- The status of a story is set by code, not by the model: new, stronger, weaker, closed, warning (a "down" view on a held
  instrument), driver (a world-view driver), follow-up (a driver whose framing changed). A thesis without news is not retold:
  it gets one line "continues without news".
- At most `max_stories` stories (3), each within LIMITS below (about 110 words a story).
- Every number in a story must be in the inputs, every [N..] tag must be a source of that story; otherwise one retry, then the
  report goes out without stories (and with the usual method block). A failure here never blocks the report.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent
LANGS = ("nl", "en")
LIMITS = {"title": 8, "text": 70, "counter": 18, "wrong_if": 18}  # ~110 words a story (owner 2026-12-30: "goede lengte")
BANNED = {
    "en": ["you should", "we recommend", "guaranteed", "will rise", "will fall", "certain to", "buy now", "sell now"],
    "nl": ["u moet", "je moet", "wij raden", "we raden", "gegarandeerd", "zal stijgen", "zal dalen", "nu kopen", "nu verkopen"],
}
PRIORITY = {"warning": 0, "closed": 1, "stronger": 2, "weaker": 2, "new": 3, "follow_up": 4, "driver": 5}


def config() -> dict:
    cfg = yaml.safe_load((ROOT / "thesis.yml").read_text())
    return {"report": (cfg.get("narrative") or {}).get("report", ""), **(cfg.get("stories") or {})}


# ── Normalising the two thesis cores (weekly-etf-eu has its own pilot core; the other three share one) ──────────
def norm_card(c: dict) -> dict:
    return {"id": c["id"], "instrument": c.get("instrument") or c.get("fund"), "name": c.get("name"), "status": c.get("status"),
            "direction": c.get("direction") or "up", "horizon": c.get("horizon"), "probability": c.get("probability"),
            "history": c.get("history") or [], "title_en": c.get("title_en"), "title_nl": c.get("title_nl"),
            "trigger": c.get("trigger"), "chain": c.get("chain"), "priced_in": c.get("priced_in"), "falsified_if": c.get("falsified_if"),
            "counter": c.get("counter"), "created": c.get("created"),
            "sources": [{"nid": s.get("nid"), "title": s.get("title"), "date": s.get("date")} for s in c.get("sources") or [] if s.get("nid")]}


def _better(prev: dict, now: dict, direction: str) -> int:
    """+1 when the price confirms the thesis more than at the last story, -1 when less, 0 otherwise (code, not the model)."""
    sign = 1 if direction == "up" else -1
    score = 0
    if prev.get("stage") != now.get("stage"):
        return 1 if now.get("stage") == "active" else -1
    if prev.get("trend_up") is not None and now.get("trend_up") is not None and prev["trend_up"] != now["trend_up"]:
        score += sign * (1 if now["trend_up"] else -1)
    if prev.get("rank") and now.get("rank") and abs(prev["rank"] - now["rank"]) >= 3:
        score += sign * (1 if now["rank"] < prev["rank"] else -1)
    return (score > 0) - (score < 0)


def plan(d: str, theses: dict, market: dict[str, dict], dossier: dict, state_theses: list[dict], cfg: dict, busy: bool = False) -> dict:
    """Which stories this week, with their status. Pure code; returns {"stories": [...], "quiet": [...], "dossier": {...}}."""
    cards = [norm_card(c) for c in theses.get("cards") or []]
    st_by = {t["id"]: t for t in state_theses}
    entries = dossier.get("stories", {})
    cand, quiet = [], []
    for c in cards:
        m = market.get(c["instrument"]) or {}
        now = {"stage": c["status"], "rank": m.get("rank"), "trend_up": m.get("trend_up"),
               "recheck": c["history"][-1][1] if c["history"] else c["probability"]}
        held = bool(m.get("held"))
        prev = entries.get(c["id"])
        if c["status"] in ("rejected", "no_room"):
            if c["direction"] == "down" and held and c["created"] == d:  # a warning on a holding is worth telling even if rejected
                cand.append(dict(card=c, now=now, held=held, status="warning", rejected=True))
            continue
        if c["status"] not in ("idea", "active"):
            continue
        if c["direction"] == "down" and held:
            status = "warning" if not prev else {1: "stronger", -1: "weaker", 0: "unchanged"}[_better(prev["last"], now, "down")]
        elif not prev:
            status = "new"
        else:
            status = {1: "stronger", -1: "weaker", 0: "unchanged"}[_better(prev["last"], now, c["direction"])]
        item = dict(card=c, now=now, held=held, status=status, rejected=False)
        (quiet if status == "unchanged" else cand).append(item)
    # Closed: a story we told about a thesis that is no longer open.
    for tid, ent in entries.items():
        if ent.get("closed") or ent.get("kind") != "thesis":
            continue
        t = st_by.get(tid)
        if t and t.get("status") in ("idea", "active"):
            continue
        why = (t or {}).get("refuted_why") or ("horizon reached" if t and t.get("status") == "closed" else "no longer on the radar")
        cand.append(dict(card=dict(ent["card"], status=(t or {}).get("status")), now=None, held=False, status="closed", rejected=False,
                         closed_why=why, review=(t or {}).get("review")))
    # World-view drivers (shared core only): a story when new, or when its framing changed since the last story.
    seen = set()
    for w in theses.get("worldview") or []:
        key = f"driver:{w.get('type')}"
        if key in seen:  # one story per kind of driver a week
            continue
        seen.add(key)
        prev = entries.get(key)
        if prev and prev.get("title_en") == w.get("title_en"):
            continue
        cand.append(dict(driver=w, key=key, status="follow_up" if prev else "driver"))
    cand.sort(key=lambda x: (PRIORITY[x["status"]], x.get("card", {}).get("status") != "active", -(x.get("card", {}).get("probability") or 0)))
    pick = cand[: max(1, int(cfg.get("max_stories", 3)) - (1 if busy else 0))]
    return {"stories": pick, "quiet": [q["card"]["instrument"] for q in quiet]}


# ── The writer ───────────────────────────────────────────────────────────────
SYSTEM = """You write "Stories of the week" for the weekly report "{report}". {reader}

{angle}

Write like a good financial journalist for private investors: short sentences, plain words, a clear chain of cause and
effect, concrete actors (central banks, governments, companies, buyers, sellers). Each story is a hypothesis to explore, not a
prediction. Keep fact and hypothesis apart: a fact carries a source tag such as [N12] from that story's sources, or a number
from the inputs; reasoning is phrased as a possibility ("kan", "zou", "als"). {terms}

Hard rules:
1. Use only the inputs. Do not add any number, date, event, name or source that is not in them. Copy numbers exactly
   (Dutch: decimal comma). Only cite [N..] tags listed in the story's own "sources".
2. The status is fixed by code; write the story that fits it:
   - new: what is happening, why it could matter, what it means for the portfolio ("portfolio" field).
   - stronger / weaker: open with one short clause on what the earlier story said (dossier "last_text"), then what is new
     ("now" against "last": rank, trend, stage, the red team's re-check). Do not retell the whole story.
   - closed: what the story expected, what happened ("closed_why"), and that it is still scored at its horizon. Short.
   - warning: a view that a currency or fund the portfolio HOLDS may do worse; say clearly it is information, not a decision
     of the rules, and whether it passed the red team ("rejected": true means it did not, and is shown only as a warning).
   - driver / follow_up: a world-view driver; explain the mechanism and who could gain or lose among the listed instruments.
3. Never estimate, change or argue about a probability. You may quote the given probability as a whole percentage
   ("probability_pct", e.g. 57%), never as a fraction. Round scores to whole numbers; write rates with a % sign.
   Do not repeat what the line above each story already shows (held or not, the probability, the horizon) unless it is
   part of the argument. For a driver story, name instruments only when the inputs link them; never say that something is
   "not given" or "not specified".
4. No advice, no "you should", no promises. The portfolio is run by fixed rules; a story never changes them.
5. Never write field names or codes with underscores.

Return only JSON: {{"stories": [{{"key": str, "nl": {{"title": str, "text": str, "counter": str, "wrong_if": str}},
"en": {{"title": str, "text": str, "counter": str, "wrong_if": str}}}}]}} with one entry per input story, same keys.
Limits per language: title at most 8 words; text at most 70 words; counter (one sentence: the strongest argument against) at
most 18 words; wrong_if (one sentence: the signal that would show the story is wrong) at most 18 words. For "closed" the
counter and wrong_if may be empty strings."""


def _payload(d: str, p: dict, market: dict, dossier: dict, th: dict) -> list[dict]:
    out = []
    vs = {x.get("nid"): x for x in th.get("view_sources") or [] if isinstance(x, dict)}
    ent = dossier.get("stories", {})
    for x in p["stories"]:
        if x.get("driver"):
            w = x["driver"]
            prev = ent.get(x["key"]) or {}
            out.append({"key": x["key"], "status": x["status"], "driver": {k: w.get(k) for k in ("type", "title_en", "now", "priced", "breaks_if")},
                        "sources": [{"nid": n, "title": (vs.get(n) or {}).get("title"), "date": (vs.get(n) or {}).get("date")} for n in w.get("evidence") or [] if n in vs],
                        "evidence": w.get("evidence"), "last_text": prev.get("last_text_en")})
            continue
        c, prev = x["card"], ent.get(x["card"]["id"]) or {}
        m = market.get(c["instrument"]) or {}
        out.append({"key": c["id"], "status": x["status"], "rejected": x.get("rejected", False),
                    "probability_pct": None if c.get("probability") is None else round(c["probability"] * 100),
                    "thesis": {k: c.get(k) for k in ("instrument", "name", "direction", "horizon", "probability", "title_en", "trigger", "chain",
                                                     "priced_in", "falsified_if", "counter", "created")},
                    "sources": c.get("sources"), "now": x.get("now"), "last": prev.get("last"), "last_text": prev.get("last_text_en"),
                    "since": prev.get("opened"), "closed_why": x.get("closed_why"),
                    "portfolio": {"held": bool(m.get("held")), **{k: v for k, v in m.items() if k != "held"}}})
    return out


NUM_RE = re.compile(r"(?<![\w\[])-?\d[\d.,]*")


def _parse(tok: str, lang: str) -> float | None:
    t = tok.strip(".,")
    if not re.search(r"\d", t):
        return None
    if lang == "nl":
        t = t.replace(".", "").replace(",", ".") if "," in t else (t.replace(".", "") if re.fullmatch(r"-?\d{1,3}(\.\d{3})+", t) else t)
    else:
        t = t.replace(",", "")
    try:
        return abs(float(t))
    except ValueError:
        return None


def allowed_numbers(*objs: Any) -> set[float]:
    out: set[float] = set()

    def walk(x):
        if isinstance(x, bool) or x is None:
            return
        if isinstance(x, (int, float)):
            v = abs(float(x))
            out.update({v, round(v, 2), round(v, 1), float(round(v))})
            if v <= 1:  # probabilities and fractions may be quoted as percentages
                out.update({round(v * 100, 1), float(round(v * 100))})
        elif isinstance(x, str):
            for tok in NUM_RE.findall(x):
                v = _parse(tok, "en")
                if v is not None:
                    out.update({v, round(v, 2), round(v, 1)})
            out.update(float(int(n)) for n in re.findall(r"\d+", x))
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    for o in objs:
        walk(o)
    return out


def check(ans: dict, items: list[dict], allowed: set[float]) -> list[str]:
    probs = []
    by = {s.get("key"): s for s in ans.get("stories", []) if isinstance(s, dict)}
    for it in items:
        s = by.get(it["key"])
        if not s:
            probs.append(f"missing story {it['key']}")
            continue
        tags = {x.get("nid") for x in it.get("sources") or [] if isinstance(x, dict)} | set(it.get("evidence") or [])
        for lang in LANGS:
            part = s.get(lang) or {}
            for k, lim in LIMITS.items():
                txt = str(part.get(k, ""))
                if k in ("title", "text") and not txt.strip():
                    probs.append(f"{it['key']} {lang}: empty {k}")
                if len(txt.split()) > lim:
                    probs.append(f"{it['key']} {lang}: {k} longer than {lim} words")
            blob = " ".join(str(part.get(k, "")) for k in LIMITS)
            for tok in NUM_RE.findall(blob):
                v = _parse(tok, lang)
                if v is not None and v not in allowed:
                    probs.append(f"{it['key']} {lang}: number not in inputs: {tok}")
            for tag in re.findall(r"\b([ND]\d{2,3})\b", blob):
                if tag not in tags:
                    probs.append(f"{it['key']} {lang}: source {tag} not among this story's sources")
            if re.search(r"\b[a-z]+_[a-z_]+\b", blob):
                probs.append(f"{it['key']} {lang}: internal identifier")
            low = blob.lower()
            probs += [f"{it['key']} {lang}: banned phrase {b}" for b in BANNED[lang] if b in low]
    return probs


def _call(system: str, user: str, model: str) -> dict:
    """One call through the Claude Code CLI with the owner's subscription (CLAUDE_CODE_OAUTH_TOKEN); no tools, no session."""
    r = subprocess.run(["claude", "-p", "--model", model, "--system-prompt", system, "--tools", "", "--output-format", "json",
                        "--no-session-persistence"], input=user, capture_output=True, text=True, timeout=600)
    out = json.loads(r.stdout)
    if r.returncode != 0 or out.get("is_error"):
        raise RuntimeError(f"claude exit {r.returncode}: {str(out.get('result'))[:200]}")
    m = re.search(r"\{.*\}", out["result"], re.S)
    if not m:
        raise ValueError("no JSON object in answer")
    return json.loads(m.group(0))


def write(items: list[dict], facts: dict, cfg: dict, caller=None) -> tuple[dict | None, list[str], str]:
    system = SYSTEM.format(report=cfg.get("report", ""), reader=cfg.get("reader", ""), angle=cfg.get("angle", ""), terms=cfg.get("terms", ""))
    allowed = allowed_numbers(items, {k: v for k, v in facts.items() if k not in ("chart",)})
    user = "Stories to write (status fixed by code):\n" + json.dumps(items, ensure_ascii=False) + "\n\nAnswer with the JSON object only."
    model = os.environ.get("V2_STORY_MODEL", "sonnet")
    caller = caller or (lambda s, u: _call(s, u, model))
    problems: list[str] = []
    for attempt in (1, 2):
        ans = caller(system, user if attempt == 1 else user + f"\n\nYour previous answer was rejected: {'; '.join(problems[:8])}. Fix it.")
        problems = check(ans, items, allowed)
        if not problems:
            return ans, [], f"ai:claude-{model}:attempt{attempt}"
    return None, problems, "rejected"


# ── The weekly step ──────────────────────────────────────────────────────────
def run(d: str, facts: dict, market: dict[str, dict], state: Path, cfg: dict | None = None, caller=None) -> dict:
    """Plan, write, check and record. Returns the report section {"available", "stories", "quiet", ...}; never raises."""
    cfg = cfg or config()
    th = facts.get("theses") or {}
    if not th.get("available"):
        return {"available": False, "reason": "no radar this week"}
    path = state / "stories.json"
    dossier = json.loads(path.read_text()) if path.exists() else {"stories": {}}
    st_path = state / "theses.json"
    state_theses = (json.loads(st_path.read_text()).get("theses") or []) if st_path.exists() else []
    p = plan(d, th, market, dossier, state_theses, cfg, busy=len(facts.get("trades") or []) > 4)
    items = _payload(d, p, market, dossier, th)
    sec: dict[str, Any] = {"available": False, "quiet": sorted(set(p["quiet"])), "stories": [], "problems": []}
    if items and (caller or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")):
        try:
            ans, probs, source = write(items, facts, cfg, caller)
            sec["problems"], sec["source"] = probs, source
            if ans:
                by = {s["key"]: s for s in ans["stories"]}
                for it, x in zip(items, p["stories"]):
                    c = x.get("card") or {}
                    sec["stories"].append({"key": it["key"], "status": x["status"], "rejected": x.get("rejected", False),
                                           "instrument": c.get("instrument"), "held": x.get("held", False), "probability": c.get("probability"),
                                           "horizon": c.get("horizon"), "direction": c.get("direction"),
                                           "nl": by[it["key"]]["nl"], "en": by[it["key"]]["en"]})
                sec["available"] = True
        except Exception as exc:
            sec["problems"] = [f"{type(exc).__name__}: {str(exc)[:200]}"]
    elif not items:
        sec["problems"] = ["nothing new to tell"]
    else:
        sec["problems"] = ["no CLAUDE_CODE_OAUTH_TOKEN"]
    # Dossier: the price snapshot of every open thesis is kept each week (so "stronger/weaker" compares with the last story),
    # the text only when a story was written.
    ents = dossier.setdefault("stories", {})
    told = {s["key"]: s for s in sec["stories"]}
    for x in p["stories"]:
        key = x.get("key") or x["card"]["id"]
        if key not in told:
            continue
        e = ents.setdefault(key, {"opened": d, "kind": "driver" if x.get("driver") else "thesis"})
        e.update(last_told=d, last_status=x["status"], last_text_en=told[key]["en"]["text"], last_text_nl=told[key]["nl"]["text"])
        e.setdefault("timeline", []).append({"date": d, "status": x["status"]})
        if x.get("driver"):
            e["title_en"] = x["driver"].get("title_en")
        else:
            e["card"] = {k: x["card"].get(k) for k in ("id", "instrument", "name", "direction", "horizon", "probability", "title_en", "title_nl", "created")}
            if x["status"] == "closed":
                e["closed"] = d
    for c in (th.get("cards") or []):
        c = norm_card(c)
        if c["id"] in ents and c["status"] in ("idea", "active"):
            m = market.get(c["instrument"]) or {}
            ents[c["id"]]["last"] = {"date": d, "stage": c["status"], "rank": m.get("rank"), "trend_up": m.get("trend_up"),
                                     "recheck": c["history"][-1][1] if c["history"] else c["probability"]}
    path.write_text(json.dumps(dossier, indent=1, ensure_ascii=False) + "\n")
    return sec


def for_week(facts: dict) -> dict | None:
    """The stories as shown in this week's report: a busy week (more than 4 trades) needs the room for its decisions, so one
    story fewer and the report still fits (the same rule as in plan)."""
    s = facts.get("stories")
    if not s or not s.get("stories"):
        return s
    busy = len(facts.get("trades") or []) > 4
    return dict(s, stories=s["stories"][:-1]) if busy and len(s["stories"]) > 1 else s


def show_method(facts: dict) -> bool:
    """The "how this portfolio works" block yields its place to the stories, except in the first report of each month."""
    s = facts.get("stories") or {}
    return not s.get("available") or int(facts["report_date"][8:10]) <= 7


# ── Rendering (shared markup; each report's CSS styles it) ──────────────────
L = {
    "title": {"nl": "Verhalen van de week", "en": "Stories of the week"},
    "intro": {"nl": "Bij de Kansenradar. Feiten hebben een bron [N..] of een getal uit dit rapport, de rest is hypothese. Een verhaal verandert geen kans en geen besluit.",
              "en": "Behind the radar. Facts carry a source [N..] or a number from this report; the rest is hypothesis. A story changes no probability and no decision."},
    "new": {"nl": "nieuw", "en": "new"}, "stronger": {"nl": "vervolg, sterker", "en": "update, stronger"},
    "weaker": {"nl": "vervolg, zwakker", "en": "update, weaker"}, "closed": {"nl": "afgesloten", "en": "closed"},
    "warning": {"nl": "waarschuwing bij een positie", "en": "warning on a holding"}, "driver": {"nl": "drijvende kracht", "en": "driver"},
    "follow_up": {"nl": "drijvende kracht, vervolg", "en": "driver, update"},
    "rejected": {"nl": "door het rode team afgewezen", "en": "rejected by the red team"},
    "held": {"nl": "in bezit", "en": "held"}, "not_held": {"nl": "niet in bezit", "en": "not held"},
    "counter": {"nl": "Tegenargument", "en": "Counter-argument"}, "wrong_if": {"nl": "Klopt niet als", "en": "Wrong if"},
    "quiet": {"nl": "Loopt door zonder nieuws: {x}.", "en": "Continuing without news: {x}."},
    "chance": {"nl": "kans {p}%", "en": "chance {p}%"},
}
HZ = {"1m": {"nl": "1 mnd", "en": "1 mo"}, "3m": {"nl": "3 mnd", "en": "3 mo"}, "6m": {"nl": "6 mnd", "en": "6 mo"}, "12m": {"nl": "12 mnd", "en": "12 mo"}}


def html(sec: dict | None, lang: str, esc, label=lambda i: i) -> str:
    if not sec or not sec.get("available") or not sec.get("stories"):
        return ""
    blocks = []
    for s in sec["stories"]:
        txt = s[lang]
        meta = [L[s["status"]][lang]]
        if s.get("instrument"):
            meta.append(f'{label(s["instrument"])} · {L["held" if s.get("held") else "not_held"][lang]}')
        if s.get("probability") is not None and s["status"] != "closed":
            meta.append(L["chance"][lang].format(p=round(s["probability"] * 100)) + (f' · {HZ.get(s.get("horizon"), {}).get(lang, "")}' if s.get("horizon") else ""))
        if s.get("rejected"):
            meta.append(L["rejected"][lang])
        extra = " ".join(f'<i>{L[k][lang]}:</i> {esc(txt[k])}' for k in ("counter", "wrong_if") if str(txt.get(k, "")).strip())
        blocks.append(f'<div class="story"><p><b>{esc(txt["title"])}</b> <span class="sub-inline">· {esc(" · ".join(meta))}</span><br>'
                      f'{esc(txt["text"])}' + (f'<br><span class="small">{extra}</span>' if extra else "") + '</p></div>')
    return f'<h3>{L["title"][lang]}</h3>{"".join(blocks)}<p class="note">{esc(L["intro"][lang])}{(" " + esc(L["quiet"][lang].format(x=", ".join(label(q) for q in sec["quiet"])))) if sec.get("quiet") else ""}</p>'


CSS = ".story p { margin: 0 0 4pt; } .story .sub-inline { color: #6b6a66; font-size: 8pt; }"


def fullest(cfg: dict | None = None) -> dict:
    """The longest section the limits allow (for the page-budget test)."""
    w = lambda n: " ".join(["woord"] * n)
    st = {"title": w(LIMITS["title"]), "text": w(LIMITS["text"]), "counter": w(LIMITS["counter"]), "wrong_if": w(LIMITS["wrong_if"])}
    n = int((cfg or {}).get("max_stories", 3))
    return {"available": True, "quiet": ["AAA", "BBB", "CCC"], "problems": [],
            "stories": [{"key": f"T00{i}", "status": "stronger", "rejected": False, "instrument": "XXX", "held": False, "probability": 0.57,
                         "horizon": "3m", "direction": "up", "nl": st, "en": st} for i in range(n)]}


def acceptance_checks() -> list[tuple[bool, str]]:
    """Each check names the failure it prevents. Run by v2/acceptance.py in every report."""
    import tempfile
    out: list[tuple[bool, str]] = []
    card = {"id": "T001", "instrument": "AAA", "status": "active", "direction": "up", "horizon": "3m", "probability": 0.57, "history": [["2026-12-16", 0.57]],
            "title_en": "A thesis", "title_nl": "Een these", "trigger": "x", "chain": [], "falsified_if": ["y"], "counter": "z", "created": "2026-12-16",
            "sources": [{"nid": "N01", "title": "News", "date": "2026-12-15"}]}
    th = {"available": True, "cards": [card]}
    p1 = plan("2026-12-16", th, {"AAA": {"rank": 11, "trend_up": False}}, {"stories": {}}, [], {"max_stories": 3})
    out.append((p1["stories"] and p1["stories"][0]["status"] == "new", "a thesis told for the first time is 'new' (status set by code)"))
    dossier = {"stories": {"T001": {"kind": "thesis", "opened": "2026-12-16", "card": card, "last": {"stage": "active", "rank": 11, "trend_up": False}}}}
    p2 = plan("2026-12-23", th, {"AAA": {"rank": 6, "trend_up": True}}, dossier, [dict(card)], {"max_stories": 3})
    out.append((p2["stories"] and p2["stories"][0]["status"] == "stronger", "better rank and trend since the last story = 'stronger', not retold as new"))
    p3 = plan("2026-12-23", th, {"AAA": {"rank": 11, "trend_up": False}}, dossier, [dict(card)], {"max_stories": 3})
    out.append((not p3["stories"] and p3["quiet"] == ["AAA"], "a thesis without news is not retold (one 'continues' line only)"))
    p4 = plan("2026-12-23", {"available": True, "cards": []}, {}, dossier, [dict(card, status="refuted", refuted_why="signal hit")], {"max_stories": 3})
    out.append((p4["stories"] and p4["stories"][0]["status"] == "closed", "a refuted thesis that was told gets a visible 'closed' story"))
    items = [{"key": "T001", "sources": card["sources"], "now": {"rank": 6}}]
    good = {"stories": [{"key": "T001", "nl": {"title": "Titel", "text": "Rang 6 [N01].", "counter": "", "wrong_if": ""},
                         "en": {"title": "Title", "text": "Rank 6 [N01].", "counter": "", "wrong_if": ""}}]}
    allowed = allowed_numbers(items)
    out.append((not check(good, items, allowed), "a grounded story passes the check"))
    bad = json.loads(json.dumps(good)); bad["stories"][0]["nl"]["text"] = "Rang 7 [N09]."
    probs = check(bad, items, allowed)
    out.append((any("number" in x for x in probs) and any("source" in x for x in probs), "an invented number or an unknown source rejects the story"))
    long_ = json.loads(json.dumps(good)); long_["stories"][0]["en"]["text"] = " ".join(["word"] * (LIMITS["text"] + 1))
    out.append((any("longer" in x for x in check(long_, items, allowed)), "a story over the length limit is rejected (the page test assumes the limits)"))
    with tempfile.TemporaryDirectory() as tmp:
        facts = {"report_date": "2026-12-16", "trades": [], "theses": th}
        sec = run("2026-12-16", facts, {"AAA": {"rank": 6, "trend_up": False}}, Path(tmp), {"max_stories": 3}, caller=lambda s, u: good)
        saved = json.loads((Path(tmp) / "stories.json").read_text())
        out.append((sec["available"] and "T001" in saved["stories"], "a written story is shown and kept in the dossier for next week"))
        sec2 = run("2026-12-16", facts, {"AAA": {}}, Path(tmp) / "x" if (Path(tmp) / "x").mkdir() is None else Path(tmp),
                   {"max_stories": 3}, caller=lambda s, u: (_ for _ in ()).throw(RuntimeError("down")))
        out.append((sec2["available"] is False, "a failing writer gives a report without stories, never an error"))
    src = (ROOT / "thesis.py").read_text()
    out.append(("stories" not in src, "no anchoring: the thesis step (which sets the probabilities) never reads the stories or their dossier"))
    return out
