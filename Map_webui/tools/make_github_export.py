"""Copy what the dashboard needs to run, and the files it offers for download, into _github_dashboard_only/Map_webui.

  python tools/make_github_export.py

The list below is the whole selection; everything else in the project (research scripts, rasters, downloads,
datasheets, review folders, backups) stays out. EXPORT_CONTENTS.csv lists what was copied.
"""
import csv
import glob
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / '_github_dashboard_only'
DEST = OUT / 'Map_webui'

NEEDED = [
    # the dashboard itself
    'app.py', 'index.html', 'styles.css', 'start_all.py', 'stop_dashboard.py', 'pages/*.html', 'images/*',
    # damage model and its editable assumptions (data) and their defaults
    'damage_model/__init__.py', 'damage_model/model.py', 'damage_model/README.md',
    'damage_model/data/*.csv', 'damage_model/data/settings.json', 'damage_model/data_default/*',
    # map layers
    'data/dashboard_blocks.geojson', 'data/dashboard_buildings.geojson',
    # electrical model used for network outages, the map and the OpenDSS download
    'grid_model/electrical_runtime.py', 'grid_model/graph.geojson', 'grid_model/industrial_loads.csv',
    'grid_model/electrical/buses.csv', 'grid_model/electrical/lines.csv', 'grid_model/electrical/transformers.csv',
    'grid_model/electrical/loads.csv', 'grid_model/electrical/generators.csv', 'grid_model/electrical/sources.csv',
    'grid_model/electrical/model.dss',
    # recorded outages shown on the outage page
    'flood_hazard/outage_data/eaglei_event_summary.csv',
    # this script
    'tools/make_github_export.py',
]
DOWNLOADABLE = [                                  # linked on the Resources page
    'files/Hurricane_probability/Attachment-C2-4_FINAL_5.15.2017.pdf', 'files/Substations_default.ods', 'files/Substations_calculated.ods',
    'files/90927-market-based-estimation-of-average-electricity-outage-costs-in-the-united-states.pdf',
    'files/ArcGis/Substations3/Substations3.aprx', 'files/IndustrialLoads.csv',
]


def main():
    rows, missing = [], []
    for group, patterns in (('needed to run', NEEDED), ('downloadable', DOWNLOADABLE)):
        for pat in patterns:
            hits = [p for p in glob.glob(str(ROOT / pat)) if Path(p).is_file()]
            if not hits:
                missing.append(pat)
            for p in hits:
                rel = Path(p).relative_to(ROOT).as_posix()
                dst = DEST / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, dst)
                rows.append((rel, group, Path(p).stat().st_size))
    with open(OUT / 'EXPORT_CONTENTS.csv', 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.writer(fh)
        w.writerow(['file', 'why', 'bytes'])
        w.writerows(sorted(rows))
    print(f"{len(rows)} files, {sum(r[2] for r in rows) / 1e6:.1f} MB -> {DEST}")
    print('missing:', missing or 'none')


if __name__ == '__main__':
    main()
