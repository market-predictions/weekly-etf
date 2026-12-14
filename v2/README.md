# v2 — hoe het werkt

Eén vaste pijplijn per week (`run_weekly.py`, woensdag 22:23 UTC op de slotkoersen van die dag; reserve donderdag 02:23 UTC):

1. **Koersen** (`market.py`): Amerikaanse ETF's in USD (Yahoo), omgerekend naar EUR met EURUSD van dezelfde dag; de Europese spiegelfondsen in EUR.
2. **Controle**: elke positie wordt in USD vergeleken met Alpha Vantage; meer dan 1% verschil stopt de run.
3. **Beslissen** (`engine.py`, regels in `policy.yml`, universum in `universe.yml`): scan, kern SPY/AGG, satellieten, defensieve stand, max. 2 fondswissels per week.
4. **Spiegel** (`mirror.py`): voert het besluit van vorige week uit op de eerste Europese slotkoers erna, waardeert, en plant het volgende. Tweeling, benadering of geldmarkt per fonds staat in `universe.yml` (`mirror`).
5. **Feiten → tekst → rapport** (`facts.py`, `narrate.py`, `render.py`): de AI schrijft alleen tekst en elk getal daarin wordt gecontroleerd tegen de feiten; zonder AI-sleutel een vaste tekst (het rapport zegt dan niet dat AI het schreef). NL + EN, normaal 4 pagina's, ook in de drukst denkbare week ≤ 5 (getoetst in `acceptance.py`). De **kansenradar** (`radar.py`, thema's en drempels in `radar.yml`) toont kandidaten en eigen thema's, getoetst aan de data; alleen informatie, verandert geen besluit. Elke week vastgelegd in `state/radar_log.csv`.
6. **Verzenden** (`mailer.py`, modus in `delivery.yml`: off / trial / live).

De staat (`state/`) wordt alleen opgeslagen als de hele run slaagt; een tweede run voor dezelfde week doet niets.
Proefdraaien zonder de staat te raken: workflow handmatig starten met *rehearsal*. Een gemiste week inhalen: handmatig starten met *report_date* (die woensdag; staat wordt opgeslagen, er gaat geen mail uit).

Hulpmiddelen: `backfill.py` (eenmalig: historie vanaf 7 aug 2026), `discover.py` (spiegelfondsen zoeken en controleren),
`report.py` (voorbeeldrapport zonder opslaan), `acceptance.py` (de toets op `OUTCOME.md`).
