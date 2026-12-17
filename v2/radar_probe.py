"""TEMPORARY probe (removed after the check): the Kansenradar with the real Claude on the latest saved week.
Never touches the saved state: theses go to a scratch state, output to v2/evidence/radar_probe_<date>/. Trial mail to the owner only."""
import csv, json, shutil, tempfile
from pathlib import Path
import yaml
from v2 import mailer, render as R, run_weekly as RW, thesis as TH
from v2.engine import Prices, scan
from v2.facts import build

assert mailer.mode() == "trial", "probe only in trial mode"
d = json.loads(Path("v2/state/portfolio.json").read_text())["as_of"]
prices = Prices(list(csv.DictReader(open("v2/state/prices.csv"))))
uni_all = yaml.safe_load(open("v2/universe.yml"))["instruments"]
uni_by = {i["id"]: i for i in uni_all}
pol = yaml.safe_load(open("v2/policy.yml"))
sc = scan(prices, [i for i in uni_all if i.get("status") == "verified"], pol, d)
facts = build(d)
held = {p["id"] for p in facts["positions"]}
out = Path(f"v2/evidence/radar_probe_{d.replace('-', '')}")
out.mkdir(parents=True, exist_ok=True)
state = Path(tempfile.mkdtemp())
facts["theses"] = TH.run(d, RW.radar_context(d, facts, prices, sc, uni_by, held), state, out_dir=out)
print("THESES " + json.dumps({k: facts["theses"].get(k) for k in ("source", "new_this_week", "problems", "error")}, ensure_ascii=False))
for f in state.iterdir():
    shutil.copy(f, out / f.name)
c = json.loads((Path("v2/evidence") / f"report_{d.replace('-', '')}" / "commentary.json").read_text())
res = R.render(facts, c, out)
print("RENDER " + json.dumps({k: (v["pages"], v["problems"], v.get("warnings")) for k, v in res.items()}))
cards = R.render_cards(facts, out)
(out / "facts.json").write_text(json.dumps(facts, indent=1, ensure_ascii=False))
mailer.deliver(facts, c, {k: Path(v["pdf"]) for k, v in res.items()}, label="PROEF kansenradar", extras=cards)
