# Substation flood damage model

The calculation that used to live in `files/Substations_default.ods` (695 columns, recalculated through
LibreOffice), as one Python file, `model.py`, plus plain tables in `data/`. The dashboard (`app.py`) calls it
directly, so LibreOffice is no longer needed to run the dashboard.

Ported from `Substations_default.ods` of 2026-10-03 (the version whose relay house "most likely outcome", column WF,
counts ties as damaged: `>=`).

## Files

| File | What it holds | Spreadsheet origin |
|---|---|---|
| `data/substations.csv` | one row per substation: lines per voltage, transformers seen, good image, grid level, connected substations, tiger dam, elevation, surge colors cat 1–5, info columns | Substations A–U, BE–BO, AA, YY–ZS |
| `data/overrides.csv` | per-substation corrections of estimated quantities (`id, field, value, note`), e.g. `transformers_unknown` | cells typed over formulas (CA10, CB10, CC10, CC147, AV63) |
| `data/component_heights.csv` | lowest / highest point of each component per voltage class [ft] | Cost data 242–271 |
| `data/damage_probabilities.csv` | per-unit chance of replacement / repair, partly or fully under water | Cost data 278–292 |
| `data/lead_times.csv` | repair / replacement lead times [days] | Cost data 302–316 |
| `data/unit_costs.csv` | material and installation cost per unit and voltage class; the relay house is split into `relay_house` (building + installation), `relay_house_battery`, `relay_house_communication`, `relay_house_station_service` | Cost data 74–161 (relay house: MISO Table 2.3-9, rows 142–145) |
| `data/transformer_cost_per_mva.csv` | transformer $/MVA (bus voltage × winding voltage) | Substations BW197:CC203 |
| `data/voltage_class_settings.csv` | % motor-operated disconnects, % vacuum/oil breakers | Cost data 273–276 |
| `data/voltage_groups.csv` | line-voltage group → height/cost class, line capacity [MVA] | Substations BW216, Cost data 202–209 |
| `data/settings.json` | flood rise/decay rate, tiger dam override, default depth / sea level, hurricane color→depth table, repair cost fraction, thresholds | Substations I1–R2, C197:H202 |
| `data_default/` | untouched copy of the above (the dashboard's "Restore original values" copies it back) | |
| `data/history/` | every save on the Assumptions page keeps the previous file here | |
| `extract_from_spreadsheet.py` | one-time migration that produced `data/` from the .ods | |
| `check_against_spreadsheet.py` + `spreadsheet_reference.json` | proof that the port is faithful (see below) | |

## Running it without the dashboard

```
python damage_model\model.py --source H --category 3 --out results_cat3.csv
python damage_model\model.py --source G --depth 5
python damage_model\model.py --source S --sea-level 30
```

From Python:

```python
from damage_model.model import Model
m = Model()
res = m.run('H', category=3)                    # or run('G', depths={12: 4.5, 40: 2.0})
res[12]['p_complete_outage'], res[12]['detail']['inventory']['breakers']
```

## What it computes (per substation)

1. **Inventory**: transformers (windings), breakers, control/motor boxes, relay panels, PTs and surge arresters per
   voltage, estimated from lines per voltage, transformers seen and topology type; then `overrides.csv` is applied
   (a transformer override also changes the breakers estimated from it).
2. **Depth**: hurricane color pair → depth table, a fixed depth, or water level minus elevation; a tiger dam keeps
   the yard dry until it is overtopped.
3. **Status** of each component type and voltage: dry / partly / fully under water, from its heights.
4. **Per-unit probabilities** of replacement and repair, from the status.
5. **Station**: P(no outage), P(complete outage), P(reduced capacity), combining all units.
6. **Cost**: most likely number of damaged units → repair + replacement cost, longest lead time, number of damaged
   long-lead units.
7. **Network**: a substation is also out when no substation that can feed it is working, and reduced when some are out.

## Faithfulness check

`Model(compat=True)` reproduces the spreadsheet, including its formula mistakes. `check_against_spreadsheet.py`
compares it with LibreOffice's results for 18 scenarios × 184 substations × 11 output columns: everything matches
except substation 184's repair cost, which the spreadsheet itself shows as `#N/A` (mistake 7 below reaches into an
empty row). The intermediate columns (inventory, transformer cost, per-component survival, breaker terms,
equipment value EJ) were checked the same way during the port.

## Mistakes found in the spreadsheet (fixed in the normal model)

See `LEGACY_DIFFERENCES` in `model.py`, also listed on the dashboard's Assumptions page. In short:

1. Repair probabilities (KB–MS) used the flood status of the neighbouring column (off by one).
2. Relay panel repair (KA) used transformer status and relay house probabilities.
3. Control boxes (RB–RH) used relay panel / transformer survival instead of accessory box survival.
4. "Exactly one breaker damaged" (TF–TL) had `-1` outside the exponent → negative probabilities.
5. Breaker counts CJ/CK/CL tested BT/BU/BV instead of BS (formula copied sideways).
6. PTs at unknown voltage (DH) ignored under-100 kV lines.
7. Transformer replacement allocation (VA) summed rows 4 and 5 (the next substation).
8. Breaker repair cost (WC) used the next substation's 735 kV count (VV5).
9. Unknown-voltage breaker repair (WB) used the under-100 kV count.
10. Breaker costs (WC, WD) used disconnect switch prices.
11. Total repair cost (AF) skipped surge arrester repair (pointed at the header YV3).
12. Accessory box lead time (XP) used the relay panel row (same value).
13. Surge arresters partly under water were treated as dry (GY–HE return 0 for partial).
14. Transformer cost for substations with a highest voltage ≥ 345 kV always used the 735 kV $/MVA row (broken
    SWITCH case `4ab$164`).
15. Unknown-voltage transformer power (EB) used an unanchored reference, so it was 0 MVA (cost 0) for every row but
    the first.

Inconsistencies between rows (not single formula errors): rows 4–24 of CC used a different single-transformer
rule than rows 25+ (setting `unknown_voltage_windings_single_transformer`; affects 3 substations), DQ (disconnect
cost, equipment value only) lacked the ×2 in rows 4–64, and BW differed in rows 4–23 (no effect, no 735 kV lines).

Corrected model vs spreadsheet, hurricane scenarios: the set of substations out of service is unchanged for
categories 1–5; the total most-likely repair cost drops by roughly 20–35 %, mostly from mistakes 1–2.

## Revised assumptions (deliberate changes, not formula mistakes)

Recorded in `REVISIONS` in `model.py` and shown on the Assumptions page. Add an entry there whenever an
assumption is changed on purpose, so the difference from the spreadsheet stays traceable.

- 2026-11-09 — Relay house cost now includes battery and charger, communication equipment and station service power
  (Cost data rows 143–145), not only the enclosure (row 142). Foundation (row 146) still excluded. Hurricane
  scenarios: total most-likely repair cost +9 % (cat 3: $98.4M → $107.0M; cat 5: $197.7M → $218.7M).
- 2026-11-10 — Breakers at substations with lines at one voltage only: switching stations keep one breaker per line;
  with transformers, the line bus counts lines + windings as positions and follows its topology type's rule
  (1–2 → 1, 3 → ring, 4+ → breaker-and-a-half in large substations); transformer secondaries without lines get no
  breakers (single, often industrial load). 58 substations, +310 breakers in total; Hurdle Rd 3 → 8, Allen Ln
  (no transformers) stays 4. Repair cost, hurricane cat 3: $126.6M → $146.2M (whole model, before the Linde exclusion).
