from __future__ import annotations

import csv
import io
import json
import mimetypes
import os
import re
import shutil
import sys
import threading
import time
import traceback
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from email.parser import BytesParser
from email.policy import default as email_policy

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from damage_model.model import Model, LEGACY_DIFFERENCES, REVISIONS, GROUPS, INVENTORY, to_rows  # noqa: E402

sys.path.insert(0, str(BASE_DIR / "grid_model"))
ELEC_ERROR = ""
try:
    import electrical_runtime as ELEC  # noqa: E402
except Exception as exc:  # the dashboard still works without the electrical model
    ELEC = None
    ELEC_ERROR = f"{type(exc).__name__}: {exc}"
    print("Electrical model not loaded:", ELEC_ERROR)


def network_method():
    if not MODEL.D["settings"].get("use_electrical_network", True):
        return "table (grid levels and connected_to; use_electrical_network is off)"
    if ELEC is None:
        return f"table (electrical model could not be loaded: {ELEC_ERROR})"
    if not ELEC.available():
        return "table (electrical model files missing: run grid_model/build_electrical.py)"
    return "electrical model" if LAST.get("electrical") is not None else "table (electrical model failed, see the console)"

DATA_DIR = BASE_DIR / "data"
PLANT_LOADS = BASE_DIR / "grid_model" / "industrial_loads.csv"
INDEX_HTML = BASE_DIR / "index.html"
MODEL_DATA = BASE_DIR / "damage_model" / "data"
MODEL_DEFAULTS = BASE_DIR / "damage_model" / "data_default"
HISTORY_DIR = MODEL_DATA / "history"
BLOCKS_GEOJSON = DATA_DIR / "dashboard_blocks.geojson"

_lock = threading.RLock()
MODEL = Model(MODEL_DATA)
DEFAULT_SCENARIO = {"source": "H", "category": "2"}
LAST = {"scenario": dict(DEFAULT_SCENARIO), "depths": None, "results": None, "custom_info": {"matched": 0, "rows": 0}}


def _float_or_none(v):
    try:
        return float(v) if str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None

LOAD_FIELDS = [
    "LD_CLINIC", "LD_HOSP", "LD_SCHOOL", "LD_FIRE", "LD_OPO", "LD_SOCIAL", "LD_COURT", "LD_GOV",
    "LD_RETAIL", "LD_FOOD", "LD_ENT", "LD_EV", "LD_CHURCH", "LD_POLICE", "LD_POST", "LD_INDUSTRIAL",
]
LOAD_LABELS = {
    "LD_CLINIC": "Clinics", "LD_HOSP": "Hospitals", "LD_SCHOOL": "Schools", "LD_FIRE": "Fire stations",
    "LD_OPO": "Other public offices", "LD_SOCIAL": "Social services", "LD_COURT": "Courts",
    "LD_GOV": "Government", "LD_RETAIL": "Retail", "LD_FOOD": "Food retail", "LD_ENT": "Entertainment",
    "LD_EV": "EV charging", "LD_CHURCH": "Churches", "LD_POLICE": "Police", "LD_POST": "Post offices",
    "LD_INDUSTRIAL": "Industrial",
}

# editable tables: file name -> description shown on the Assumptions page
TABLES = {
    "component_heights": "Lowest and highest point of each component above the pad [ft]. Water up to the lowest "
                         "point: dry. Up to the highest point: partly under water. Above: fully under water.",
    "damage_probabilities": "Chance that ONE unit needs replacement or repair, when partly or fully under water.",
    "lead_times": "Days until a repaired or replacement unit is back in service.",
    "unit_costs": "Cost per unit (material + installation) by voltage class [USD]. Repair = installation + a "
                  "fraction of material (General settings).",
    "transformer_cost_per_mva": "Transformer cost [USD per MVA]; row = substation's highest voltage (or second "
                                "highest below 345 kV), column = winding voltage.",
    "voltage_class_settings": "Share of motor-operated disconnects and of vacuum/oil breakers per voltage class [%].",
    "voltage_groups": "How each line-voltage group maps to a cost/height voltage class, and the assumed line "
                      "capacity used to size transformers [MVA].",
}
SUBSTATION_INPUTS = [
    "name", "lat", "lon", "connected_to", "grid_level", "industrial", *[f"lines_{g}" for g in GROUPS],
    "transformers_seen", "good_image", "tiger_dam_ft", "elevation_ft", *[f"surge_color_cat{k}" for k in range(1, 6)],
]


# ------------------------------------------------------------------------------------------------ data files
def read_csv(path: Path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)


def write_csv(path: Path, columns, rows):
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copyfile(path, HISTORY_DIR / f"{path.stem}.{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}")
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: ("" if r.get(c) is None else r.get(c)) for c in columns})
    os.replace(tmp, path)


def normalize_name(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().lower()


# ------------------------------------------------------------------------------------------------ scenario
def custom_depths(upload, source: str):
    """CSV with a substation name (or id) and a depth [ft] (G) or a water level above sea level [ft] (S)."""
    if upload is None or not upload.filename:
        return None, {"matched": 0, "rows": 0}
    rows = list(csv.DictReader(io.StringIO(upload.read().decode("utf-8-sig"))))
    by_name = {normalize_name(s.get("name", "")): s["id"] for s in MODEL.D["subs"]}
    depths, matched = {}, 0
    for row in rows:
        sid = None
        raw_id = row.get("id") or row.get("ID") or row.get("no")
        if raw_id and str(raw_id).strip().isdigit() and int(raw_id) in MODEL.by_id:
            sid = int(raw_id)
        else:
            name = normalize_name(row.get("substation") or row.get("name") or row.get("Substation") or row.get("Name") or "")
            sid = by_name.get(name)
        raw = (row.get("inundation_ft") or row.get("depth_ft") or row.get("flood_depth_ft") or row.get("depth")
               or row.get("water_level_ft") or row.get("level_ft") or "")
        try:
            value = float(raw)
        except ValueError:
            continue
        if sid is None:
            continue
        depths[sid] = value
        matched += 1
    return depths, {"matched": matched, "rows": len(rows),
                    "note": "substations not in the CSV are treated as dry"}


def own_out_ids(res):
    """Substations out because of their own damage (not because of the network)."""
    thr = MODEL.D["settings"].get("outage_probability_threshold", 0.5)
    return [r["id"] for r in res.values() if r["out_of_service"] or r["p_complete_outage"] >= thr]


def island_reach():
    st = MODEL.D["settings"]
    return {"reach_large": int(st.get("island_reach_large_generation", 3)), "reach_small": int(st.get("island_reach_local_generation", 1))}


def apply_electrical_network(res):
    """Replace the table-based network check (grid levels and connected_to) by the electrical model: a substation is
    out by network when it is connected neither to a long-distance source (9999/9997) nor, within reach, to
    generation with capacity to spare (large generation = grid level 6, local generation = the rest); reduced when
    one of its lines or transformers is overloaded or generation covers only part of its load. Setting use_electrical_network = false returns to the table-based check."""
    LAST["electrical"] = None
    if ELEC is None or not MODEL.D["settings"].get("use_electrical_network", True) or not ELEC.available():
        return
    try:
        ev = ELEC.evaluate(own_out_ids(res), **island_reach())
    except Exception:
        traceback.print_exc()
        return
    own = set(ev["out"])
    for r in res.values():
        e = ev["substations"].get(r["id"])
        if e is None:                      # no line in the graph (Linde, Shell Chemical): not judged by the network
            r["out_by_network"] = r["reduced_by_network"] = False
            r["outage"] = bool(r["out_of_service"])
            continue
        r["feeders_normal"], r["feeders_during_flood"] = e["feeders_normal"], e["feeders_now"]
        r["out_by_network"] = r["id"] not in own and not e["energized"]
        r["reduced_by_network"] = bool(e["overloaded"] or e["partial"]) and e["energized"]
        r["supply"] = e["supply"]
        r["outage"] = bool(r["out_of_service"] or r["out_by_network"])
    LAST["electrical"] = {k: ev[k] for k in ("out", "out_by_network", "overloaded", "served_mw", "unserved_mw",
                                             "generation_lost_mw", "source_exchange_mw", "supplied_by_generation", "islands")}


def opendss_bytes():
    if LAST["results"] is None:
        recalculate()
    if ELEC is None or not ELEC.available():
        raise FileNotFoundError("Electrical model is missing. Run grid_model/build_electrical.py first.")
    sc = LAST["scenario"]
    note = ", ".join(f"{k}={v}" for k, v in sc.items() if v not in (None, ""))
    return ELEC.dss_text(own_out_ids(LAST["results"]), note, **island_reach()).encode("utf-8")


def grid_map_payload():
    """Substations (with status), line sections of the graph (with status), generation and sources for the map."""
    with _lock:
        if LAST["results"] is None:
            recalculate()
        res = LAST["results"]
    thr = MODEL.D["settings"].get("outage_probability_threshold", 0.5)
    ev, gens, srcs = None, {}, set()
    if ELEC is not None and ELEC.available():
        try:
            ev = ELEC.evaluate(own_out_ids(res), **island_reach())
            m = ELEC.load()
            gens, srcs = {g["sid"]: g for g in m["gens"]}, {s["sid"] for s in m["srcs"]}
        except Exception:
            traceback.print_exc()
    use_el = ev is not None and MODEL.D["settings"].get("use_electrical_network", True)
    subs = []
    for s in MODEL.D["subs"]:
        r = res.get(s["id"])
        if r is None or s.get("lat") is None or s.get("lon") is None:
            continue
        own = bool(r["out_of_service"] or r["p_complete_outage"] >= thr)
        full = own or bool(r["out_by_network"])
        damaged = r["p_reduced_capacity"] >= thr
        partial = (not full) and bool(r["reduced_by_network"] or damaged)
        cause = ("flooded" if own else "no supply from the network" if r["out_by_network"]
                 else "damaged, reduced capacity" if partial and damaged else "supply limited" if partial else "")
        g = gens.get(s["id"])
        subs.append({"id": s["id"], "name": s["name"], "lat": s["lat"], "lon": s["lon"],
                     "status": "full" if full else "partial" if partial else "good", "cause": cause,
                     "supply": r.get("supply") if use_el else None, "depth_ft": r["depth_ft"],
                     "repair_cost_usd": r["repair_cost_usd"], "flood_duration_h": r["flood_duration_h"],
                     "lead_time_days": r["lead_time_days"], "source": s["id"] in srcs,
                     "generation": {"avg_mw": g["mw"], "capacity_mw": g["cap"], "large": g["large"]} if g else None})
    lines = []
    gp = BASE_DIR / "grid_model" / "graph.geojson"
    if gp.exists():
        status = ev["line_status"] if ev else {}
        for f in json.loads(gp.read_text(encoding="utf-8"))["features"]:
            p = f["properties"]
            if p.get("layer") != "edge":
                continue
            geom = f["geometry"]
            lines.append({"edge": p["edge"], "kv": p.get("rating_kv"), "cls": p.get("voltage_class"), "a": p.get("from_node"),
                          "b": p.get("to_node"), "km": p.get("length_km"), "status": status.get(p["edge"], "on"),
                          "coords": [geom["coordinates"]] if geom["type"] == "LineString" else geom["coordinates"]})
    return {"success": True, "substations": subs, "lines": lines, "electrical": LAST.get("electrical") if use_el else None,
            "network_method": network_method()}


def plant_loads():
    """Industrial plants per substation [MW] from grid_model/industrial_loads.csv (model_mw, else avg_mw)."""
    out = {}
    if PLANT_LOADS.exists():
        with open(PLANT_LOADS, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                try:
                    mw = float(r["model_mw"]) if (r.get("model_mw") or "").strip() else float(r["avg_mw"])
                    out[int(r["substation_id"])] = out.get(int(r["substation_id"]), 0.0) + mw
                except (ValueError, KeyError):
                    pass
    return out


def run_scenario(scenario, depths=None):
    source = scenario["source"]
    kw = {}
    if source == "H":
        kw["category"] = int(scenario.get("category") or 0)
    elif source == "G":
        kw["depths"] = depths
        kw["depth_ft"] = _float_or_none(scenario.get("depth"))
    elif source == "S":
        kw["depths"] = depths
        kw["sea_level_ft"] = _float_or_none(scenario.get("sea_level"))
    res = MODEL.run(source, **kw)
    apply_electrical_network(res)
    return res


def classify(results):
    thr = MODEL.D["settings"].get("outage_probability_threshold", 0.5)
    out = {}
    for r in results.values():
        full = r["out_of_service"] or r["out_by_network"] or r["p_complete_outage"] >= thr
        partial = (not full) and (r["reduced_by_network"] or r["p_reduced_capacity"] >= thr)
        out[normalize_name(r["name"])] = {"name": r["name"], "full": full, "partial": partial}
    return out


def recalculate(source=None, category=None, upload=None, include_geojson=False, keep_custom=False,
                depth=None, sea_level=None):
    with _lock:
        if source is not None:
            depths, info = (None, {"matched": 0, "rows": 0})
            if source in ("G", "S"):
                depths, info = custom_depths(upload, source)
                if depths is None and keep_custom and LAST["scenario"].get("source") == source:
                    depths, info = LAST["depths"], LAST["custom_info"]
            LAST.update(scenario={"source": source, "category": category, "depth": depth, "sea_level": sea_level},
                        depths=depths, custom_info=info)
        LAST["results"] = run_scenario(LAST["scenario"], LAST["depths"])
        return build_dashboard_state(classify(LAST["results"]), LAST["custom_info"], include_geojson=include_geojson)


def results_csv_bytes():
    if LAST["results"] is None:
        recalculate()
    rows = to_rows(LAST["results"])
    buf = io.StringIO()
    w = csv.DictWriter(buf, list(rows[0]))
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


# ------------------------------------------------------------------------------------------------ map summary
def load_blocks():
    if not BLOCKS_GEOJSON.exists():
        raise FileNotFoundError("Dashboard GeoJSON is missing. Run tools/export_dashboard_geojson.py first.")
    return json.loads(BLOCKS_GEOJSON.read_text(encoding="utf-8"))


def feature_load_mw(props):
    residential_mw = float(props.get("Residential_kWh_day") or 0) / 24 / 1000
    building_mw = sum(float(props.get(field) or 0) for field in LOAD_FIELDS) / 1000
    return residential_mw + building_mw


def classify_feature(props, substations):
    names = [normalize_name(n) for n in str(props.get("CONCATENATE_title") or "").split("|") if normalize_name(n)]
    if not names:
        return "served", 0, 0, 0
    full = sum(1 for n in names if substations.get(n, {}).get("full"))
    partial = sum(1 for n in names if substations.get(n, {}).get("partial"))
    total = len(names)
    if full >= total:
        return "full", full, partial, total
    if full or partial:
        return "partial", full, partial, total
    return "served", full, partial, total


def build_dashboard_state(substations, custom_info=None, include_geojson=True):
    blocks = load_blocks()
    statuses = []
    summary = {
        "full_outage_mw": 0.0, "partial_outage_mw": 0.0,
        "residential_full_customers": 0, "residential_partial_customers": 0,
        "building_full_customers": {f: 0 for f in LOAD_FIELDS}, "building_partial_customers": {f: 0 for f in LOAD_FIELDS},
        "building_full_mw": {f: 0.0 for f in LOAD_FIELDS}, "building_partial_mw": {f: 0.0 for f in LOAD_FIELDS},
        "served_blocks": 0, "partial_blocks": 0, "full_blocks": 0,
    }
    for feature in blocks["features"]:
        props = feature["properties"]
        status, full_count, partial_count, total = classify_feature(props, substations)
        props["dashboard_status"] = status
        props["dashboard_full_substations"] = full_count
        props["dashboard_partial_substations"] = partial_count
        props["dashboard_total_substations"] = total
        statuses.append({"id": feature.get("id"), "status": status, "full": full_count,
                         "partial": partial_count, "total": total})
        load_mw = feature_load_mw(props)
        hh_units = int(float(props.get("HH_UNITS") or 0))
        if status == "full":
            summary["full_blocks"] += 1
            summary["full_outage_mw"] += load_mw
            summary["residential_full_customers"] += hh_units
            factor, bucket = 1.0, "full"
        elif status == "partial":
            summary["partial_blocks"] += 1
            outage_fraction = min(1.0, (full_count + 0.5 * partial_count) / max(total, 1))
            summary["partial_outage_mw"] += load_mw * outage_fraction
            summary["residential_partial_customers"] += round(hh_units * outage_fraction)
            factor, bucket = outage_fraction, "partial"
        else:
            summary["served_blocks"] += 1
            factor, bucket = 0.0, "served"
        if bucket in {"full", "partial"}:
            for field in LOAD_FIELDS:
                load_kw = float(props.get(field) or 0)
                if load_kw > 0:
                    summary[f"building_{bucket}_customers"][field] += 1
                    summary[f"building_{bucket}_mw"][field] += load_kw * factor / 1000
    summary["total_full_and_partial_mw"] = summary["full_outage_mw"] + summary["partial_outage_mw"]
    subs = substations.values()
    summary["substations_full"] = sum(1 for s in subs if s["full"])
    summary["substations_partial"] = sum(1 for s in subs if s["partial"])
    summary["repair_cost_usd"] = sum(r["repair_cost_usd"] for r in (LAST["results"] or {}).values())
    response = {"success": True, "summary": summary, "load_labels": LOAD_LABELS, "statuses": statuses,
                "custom_csv": custom_info or {"matched": 0, "rows": 0}, "scenario": LAST["scenario"]}
    if include_geojson:
        response["geojson"] = blocks
    return response


# ------------------------------------------------------------------------------------------------ outage estimate
EAGLEI_SUMMARY = BASE_DIR / "flood_hazard" / "outage_data" / "eaglei_event_summary.csv"
LOAD_CLASSES = ("residential", "building", "industrial")


def outage_estimate():
    """Hours to 50 % and unserved energy for the current scenario, for two restoration assumptions:
    'temporary' = load back a set number of hours after the water recedes, 'repair' = load off until the
    damaged equipment is repaired or replaced (model lead times)."""
    if LAST["results"] is None:
        recalculate()
    res, st = LAST["results"], MODEL.D["settings"]
    thr = st.get("outage_probability_threshold", 0.5)
    temp_h = float(st.get("temporary_restoration_hours", 24))
    conn = {}
    for row in MODEL.D["subs"]:
        ids = [int(x) for x in re.split(r"[;,\s]+", str(row.get("connected_to") or "")) if x.strip().isdigit()]
        conn[int(row["id"])] = ids
    subs = {}
    for r in res.values():
        full = r["out_of_service"] or r["out_by_network"] or r["p_complete_outage"] >= thr
        partial = (not full) and (r["reduced_by_network"] or r["p_reduced_capacity"] >= thr)
        if not (full or partial):
            continue
        own = bool(r["out_of_service"] or r["p_complete_outage"] >= thr or r["p_reduced_capacity"] >= thr)
        flood_h, lead_h = r["flood_duration_h"], r["lead_time_days"] * 24
        subs[r["id"]] = {
            "id": r["id"], "name": r["name"], "status": "full" if full else "partial", "weight": 1.0 if full else 0.5,
            "cause": "flooded" if own else "network", "depth_ft": r["depth_ft"], "flood_duration_h": flood_h,
            "lead_time_days": r["lead_time_days"],
            "t": {"temporary": flood_h + min(temp_h, lead_h), "repair": flood_h + lead_h} if own else None,
            "mw": {c: 0.0 for c in LOAD_CLASSES}, "customers": 0.0,
        }
    # a substation that is out only because its feeders are out comes back when the first of them does
    for mode in ("temporary", "repair"):
        known = {i: s["t"][mode] for i, s in subs.items() if s["t"]}
        fallback = max(known.values(), default=0.0)
        net = {i: None for i, s in subs.items() if not s["t"]}
        for _ in range(len(net) + 1):
            for i in net:
                ts = [known[j] if j in known else net[j] for j in conn.get(i, []) if j in known or net.get(j) is not None]
                if ts and (net[i] is None or min(ts) < net[i]):
                    net[i] = min(ts)
        for i in net:
            subs[i].setdefault("t_net", {})[mode] = net[i] if net[i] is not None else fallback
    for s in subs.values():
        if not s["t"]:
            s["t"] = s.pop("t_net")
    by_name = {normalize_name(s["name"]): s for s in subs.values()}
    plants = plant_loads()
    for sid, mw in plants.items():           # industrial plants are lumped on their substation
        if sid in subs:
            subs[sid]["mw"]["industrial"] += mw * subs[sid]["weight"]
    for feature in load_blocks()["features"]:
        props = feature["properties"]
        names = [normalize_name(n) for n in str(props.get("CONCATENATE_title") or "").split("|") if normalize_name(n)]
        hit = [by_name[n] for n in names if n in by_name]
        if not hit:
            continue
        load = {"residential": float(props.get("Residential_kWh_day") or 0) / 24 / 1000,
                "industrial": 0.0 if plants else float(props.get("LD_INDUSTRIAL") or 0) / 1000,
                "building": sum(float(props.get(f) or 0) for f in LOAD_FIELDS if f != "LD_INDUSTRIAL") / 1000}
        hh = float(props.get("HH_UNITS") or 0)
        for s in hit:                       # same share rule as the map: full = 1, reduced = 0.5, divided by the feeders
            share = s["weight"] / len(names)
            for c in LOAD_CLASSES:
                s["mw"][c] += load[c] * share
            s["customers"] += hh * share
    modes = {}
    for mode in ("temporary", "repair"):
        order = sorted(subs.values(), key=lambda s: s["t"][mode])
        out = {"mw": {c: sum(s["mw"][c] for s in order) for c in LOAD_CLASSES},
               "mwh": {c: sum(s["mw"][c] * s["t"][mode] for s in order) for c in LOAD_CLASSES},
               "customers": sum(s["customers"] for s in order),
               "customer_hours": sum(s["customers"] * s["t"][mode] for s in order)}
        out["mw_total"], out["mwh_total"] = sum(out["mw"].values()), sum(out["mwh"].values())
        remaining, curve = out["mw_total"], [[0.0, out["mw_total"]]]
        out["hours_to_50pct"] = out["hours_to_10pct"] = 0.0 if out["mw_total"] == 0 else None
        for s in order:
            remaining -= sum(s["mw"].values())
            curve.append([s["t"][mode], max(remaining, 0.0)])
            for pct in (50, 10):
                if out[f"hours_to_{pct}pct"] is None and remaining <= out["mw_total"] * pct / 100 + 1e-9:
                    out[f"hours_to_{pct}pct"] = s["t"][mode]
        out["curve"] = curve
        out["mw_from_mwh_over_2_t50"] = (out["mwh_total"] / (2 * out["hours_to_50pct"])) if out["hours_to_50pct"] else None
        modes[mode] = out
    recorded = []
    if EAGLEI_SUMMARY.exists():
        with open(EAGLEI_SUMMARY, encoding="utf-8-sig", newline="") as f:
            recorded = [r for r in csv.DictReader(f) if r.get("peak_customers")]
    return {"success": True, "scenario": LAST["scenario"], "temporary_restoration_hours": temp_h, "modes": modes,
            "substations": sorted(subs.values(), key=lambda s: -sum(s["mw"].values())), "recorded": recorded,
            "electrical": LAST.get("electrical")}



# ------------------------------------------------------------------------------------------------ assumptions API
def assumptions_payload():
    tables = {}
    for name, desc in TABLES.items():
        cols, rows = read_csv(MODEL_DATA / f"{name}.csv")
        tables[name] = {"columns": cols, "rows": rows, "description": desc}
    settings = json.loads((MODEL_DATA / "settings.json").read_text(encoding="utf-8"))
    return {"success": True, "tables": tables, "settings": settings,
            "legacy": [{"spreadsheet": a, "now": b} for a, b in LEGACY_DIFFERENCES],
            "revisions": [{"date": d, "what": w, "why": y} for d, w, y in REVISIONS]}


def substations_payload():
    if LAST["results"] is None:
        recalculate()
    cols, rows = read_csv(MODEL_DATA / "substations.csv")
    _, ov_rows = read_csv(MODEL_DATA / "overrides.csv")
    overrides = {}
    for r in ov_rows:
        if str(r.get("id") or "").strip():
            overrides.setdefault(str(int(float(r["id"]))), {})[r["field"]] = r["value"]
    estimated = {}
    saved = MODEL.D["overrides"]
    MODEL.D["overrides"] = {}            # estimates without overrides, so the page can show both
    try:
        for s in MODEL.D["subs"]:
            inv, meta = MODEL.inventory(s)
            estimated[str(s["id"])] = {k: {g: inv[k][7 - i] for i, g in enumerate(GROUPS)} for k in INVENTORY}
    finally:
        MODEL.D["overrides"] = saved
    last = {}
    for sid, r in (LAST["results"] or {}).items():
        last[str(sid)] = {k: r[k] for k in ("depth_ft", "depth_after_dam_ft", "p_no_outage", "p_complete_outage",
                                             "p_reduced_capacity", "repair_cost_usd", "lead_time_days", "outage",
                                             "out_by_network", "reduced_by_network")}
        last[str(sid)]["inventory"] = r["detail"]["inventory"]
        last[str(sid)]["cost_usd"] = r["detail"]["cost_usd"]
    return {"success": True, "columns": cols, "rows": rows, "editable": SUBSTATION_INPUTS, "overrides": overrides,
            "estimated": estimated, "last": last, "groups": GROUPS, "inventory": INVENTORY,
            "scenario": LAST["scenario"]}


def save_table(name, rows):
    if name not in TABLES:
        raise ValueError(f"Unknown table {name}")
    path = MODEL_DATA / f"{name}.csv"
    cols, old = read_csv(path)
    if len(rows) != len(old):
        raise ValueError("Rows cannot be added or removed here")
    key = cols[:2] if name in ("component_heights", "unit_costs") else cols[:1]
    for new, prev in zip(rows, old):
        if any(str(new.get(k)) != str(prev.get(k)) for k in key):
            raise ValueError("Row labels changed; reload the page")
        for c in cols:
            if c in key:
                continue
            if name == "voltage_groups" and c == "cost_class":
                continue
            v = str(new.get(c, "")).strip()
            if v != "":
                try:
                    float(v)
                except ValueError:
                    raise ValueError(f"'{v}' in column {c} is not a number") from None
    write_csv(path, cols, rows)


def save_settings(new):
    path = MODEL_DATA / "settings.json"
    old = json.loads(path.read_text(encoding="utf-8"))
    for k, v in new.items():
        if k not in old:
            raise ValueError(f"Unknown setting {k}")
        old[k] = v
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, HISTORY_DIR / f"settings.{time.strftime('%Y%m%d-%H%M%S')}.json")
    path.write_text(json.dumps(old, indent=2), encoding="utf-8")


def save_substation(sid, inputs, overrides):
    path = MODEL_DATA / "substations.csv"
    cols, rows = read_csv(path)
    row = next((r for r in rows if str(r["id"]) == str(sid)), None)
    if row is None:
        raise ValueError(f"No substation {sid}")
    for k, v in (inputs or {}).items():
        if k not in SUBSTATION_INPUTS:
            raise ValueError(f"{k} cannot be edited")
        row[k] = "" if v is None else str(v).strip()
    if inputs:
        write_csv(path, cols, rows)
    if overrides is not None:
        opath = MODEL_DATA / "overrides.csv"
        ocols, orows = read_csv(opath)
        keep = [r for r in orows if str(r.get("id")) != str(sid)
                or (r.get("field") not in overrides and not r.get("field", "").startswith(tuple(INVENTORY)))]
        for field, value in overrides.items():
            if value is None or str(value).strip() == "":
                continue
            try:
                float(value)
            except ValueError:
                raise ValueError(f"'{value}' for {field} is not a number") from None
            keep.append({"id": sid, "field": field, "value": value, "note": "set on the Assumptions page"})
        write_csv(opath, ocols, keep)


def reset_assumptions():
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    for f in MODEL_DEFAULTS.iterdir():
        if f.is_file():
            target = MODEL_DATA / f.name
            if target.exists():
                shutil.copyfile(target, HISTORY_DIR / f"{target.stem}.{stamp}{target.suffix}")
            shutil.copyfile(f, target)


# ------------------------------------------------------------------------------------------------ HTTP
class UploadedFile:
    def __init__(self, filename: str, content: bytes):
        self.filename = filename
        self._content = content

    def read(self):
        return self._content


def truthy_request_value(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


class DashboardHandler(SimpleHTTPRequestHandler):
    server_version = "EBRPDashboard/2.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def log_message(self, format, *args):
        print(format % args, flush=True)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body: bytes, filename: str, mime: str):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def send_download(self, path: Path, filename: str):
        if not path.exists():
            self.send_json({"success": False, "error": f"Missing file: {filename}"}, 404)
            return
        self.send_bytes(path.read_bytes(), filename, mimetypes.guess_type(str(path))[0] or "application/octet-stream")

    def read_json_body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def read_multipart_body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        head = f"Content-Type: {self.headers.get('Content-Type')}\r\nMIME-Version: 1.0\r\n\r\n".encode()
        msg = BytesParser(policy=email_policy).parsebytes(head + body)
        fields, files = {}, {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename:
                files[name] = UploadedFile(filename, payload)
            elif name:
                fields[name] = payload.decode("utf-8", "replace")
        return fields, files

    def shutdown_server(self):
        def stop():
            time.sleep(0.2)
            self.server.shutdown()
        threading.Thread(target=stop, daemon=True).start()
        self.send_json({"success": True, "message": "Dashboard shutting down"})

    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if path == "/":
                self.path = "/index.html"
                return super().do_GET()
            if path == "/state":
                return self.send_json(recalculate(include_geojson=True))
            if path == "/app-info":
                return self.send_json({"success": True, "base_dir": str(BASE_DIR),
                                       "index_mtime": INDEX_HTML.stat().st_mtime if INDEX_HTML.exists() else None})
            if path == "/shutdown":
                return self.shutdown_server()
            if path in ("/download", "/download-results"):
                return self.send_bytes(results_csv_bytes(), "substation_results.csv", "text/csv")
            if path == "/download-opendss":
                return self.send_bytes(opendss_bytes(), "scenario.dss", "text/plain")
            if path == "/download-map":
                return self.send_download(BLOCKS_GEOJSON, "dashboard_blocks.geojson")
            if path == "/api/assumptions":
                return self.send_json(assumptions_payload())
            if path == "/api/grid-map":
                return self.send_json(grid_map_payload())
            if path == "/api/outage-estimate":
                with _lock:
                    return self.send_json(outage_estimate())
            if path == "/api/substations":
                with _lock:
                    return self.send_json(substations_payload())
            return super().do_GET()
        except Exception as e:
            traceback.print_exc()
            self.send_json({"success": False, "error": str(e)}, 500)

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if path == "/shutdown":
                return self.shutdown_server()
            if path == "/reset":
                return self.send_json(recalculate(DEFAULT_SCENARIO["source"], DEFAULT_SCENARIO["category"]))
            if path == "/calculate":
                content_type = self.headers.get("Content-Type", "")
                upload = None
                if content_type.startswith("multipart/form-data"):
                    fields, files = self.read_multipart_body()
                    upload = files.get("customCsv")
                else:
                    fields = self.read_json_body()
                source = str(fields.get("source", "H")).strip().upper()
                category = str(fields.get("category", "1")).strip()
                if source not in {"H", "N", "G", "S"}:
                    return self.send_json({"success": False, "error": "Unknown scenario source"}, 400)
                return self.send_json(recalculate(source, category, upload,
                                                  include_geojson=truthy_request_value(fields.get("includeGeojson")),
                                                  keep_custom=False, depth=fields.get("depth"),
                                                  sea_level=fields.get("seaLevel")))
            # assumptions: every save reloads the model and recalculates the current scenario
            if path.startswith("/api/"):
                data = self.read_json_body()
                with _lock:
                    if path.startswith("/api/assumptions/table/"):
                        save_table(path.rsplit("/", 1)[1], data.get("rows") or [])
                    elif path == "/api/assumptions/settings":
                        save_settings(data.get("settings") or {})
                    elif path.startswith("/api/substation/"):
                        save_substation(path.rsplit("/", 1)[1], data.get("inputs"), data.get("overrides"))
                    elif path == "/api/assumptions/reset":
                        reset_assumptions()
                    else:
                        return self.send_json({"success": False, "error": "Unknown endpoint"}, 404)
                    MODEL.reload()
                recalculate()
                return self.send_json({"success": True})
            self.send_json({"success": False, "error": "Unknown endpoint"}, 404)
        except ValueError as e:
            self.send_json({"success": False, "error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            self.send_json({"success": False, "error": str(e)}, 500)


def main():
    os.chdir(BASE_DIR)
    port = int(os.environ.get("DASHBOARD_PORT", "5000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler)
    print(f"Dashboard server running at http://127.0.0.1:{port}/", flush=True)
    print(f"Serving files from {BASE_DIR}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
