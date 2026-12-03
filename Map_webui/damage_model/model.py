#!/usr/bin/env python3
r"""
Flood damage model for substations — the calculation that used to live in Substations_default.ods, as plain Python.

Inputs (all in data\, editable by hand or from the dashboard's Assumptions page):
  substations.csv              one row per substation: lines per voltage, transformers seen, connections, ...
  overrides.csv                optional per-substation corrections of any estimated quantity (id, field, value)
  component_heights.csv        lowest / highest point of every component type per voltage class
  damage_probabilities.csv     per-unit chance of replacement / repair when partly or fully under water
  unit_costs.csv, transformer_cost_per_mva.csv, lead_times.csv, voltage_class_settings.csv, voltage_groups.csv
  settings.json                global numbers (flood rise/decay rates, tiger dams, repair cost fraction, ...)

Use
  from damage_model.model import Model
  m = Model()                                    # loads data\
  res = m.run(source='H', category=3)            # or source='G', depth_ft=5 / depths={id: ft}; 'S', sea_level_ft=..; 'N'
  res[12]['p_complete_outage'], res[12]['repair_cost_usd'], res[12]['detail'] ...

The steps, per substation:
  1. inventory    estimate how many transformers, breakers, control boxes, relay panels, PTs and surge arresters
                  it has at each voltage, from the lines, the transformers seen and the topology (then apply overrides)
  2. depth        water depth at the substation for the scenario (minus nothing if a tiger dam is overtopped,
                  0 if the dam holds)
  3. status       for every component type and voltage: dry (0), partly under water (1) or fully under water (2)
  4. per unit     chance of replacement / repair for one unit, from its status
  5. station      combine over all units: chance of no outage, of complete outage, of reduced capacity
  6. cost         most likely number of damaged units -> repair + replacement cost, longest lead time
  7. network      a substation is also out when every substation that can feed it is out

compat=True reproduces the spreadsheet exactly, including the formula mistakes found while porting it (listed in
LEGACY_DIFFERENCES); it exists only to prove the port is faithful. The default (compat=False) uses the corrected logic.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path

DATA = Path(__file__).resolve().parent / 'data'

GROUPS = ['735kV', '500kV', '345kV', '220-287kV', '100-161kV', 'under100kV', 'unknown']
CODE = {g: 7 - i for i, g in enumerate(GROUPS)}            # spreadsheet voltage index: 735kV = 7 ... unknown = 1
BY_CODE = {v: k for k, v in CODE.items()}
COLORS = ['N', 'B', 'Y', 'O', 'R', 'L']

# component order of the spreadsheet's status columns (only needed to reproduce its off-by-one repair columns)
STATUS_ORDER = ['power_transformer', 'current_transformer', 'potential_transformer', 'disconnect_stick',
                'disconnect_motor', 'accessory_box', 'breaker_sf6', 'breaker_vacuum_oil', 'circuit_switcher',
                'surge_arrester']
INVENTORY = ['transformers', 'breakers', 'control_boxes', 'relay_panels', 'pts', 'surge_arresters']

# items in unit_costs.csv that together make up the relay house (control enclosure) and its contents
RELAY_HOUSE_ITEMS = ['relay_house', 'relay_house_battery', 'relay_house_communication', 'relay_house_station_service']

# deliberate changes of assumptions after the port (not formula mistakes); shown on the Assumptions page
REVISIONS = [
    ('2026-11-09', 'Relay house repair/replacement cost',
     'Spreadsheet used only "material and installation" of the control enclosure (Cost data row 142). Now also '
     'battery and charger, communication equipment and station service power (rows 143-145), which are inside the '
     'relay house and are damaged with it. Foundation (row 146) still excluded.'),
]

REVISIONS.append(
    ('2026-11-10', 'Breakers at substations with lines at one voltage only',
     'Without transformers (switching): one breaker per line, as before. With transformers: the bus with the lines '
     'counts lines + transformer windings as positions and follows the usual rule of its topology type (1-2 '
     'positions: 1 breaker, 3: ring bus, 4+: breaker-and-a-half in large substations); transformer secondaries '
     'without lines get no breakers, because they usually feed a single (often industrial) load that is '
     'disconnected together with the transformer.'))

LEGACY_DIFFERENCES = [
    ('Repair probabilities (columns KB-MS) read the flood status of the next column to the right: e.g. 735 kV '
     'transformers used the 500 kV transformer status, the "unknown" group used the next component\'s 735 kV status.',
     'each component uses its own status'),
    ('Relay panel repair (KA, used in QL-QR and XX-YD) used the 735 kV transformer status and the relay HOUSE repair '
     'probabilities.', 'relay panel repair probabilities with the relay house flood status, like relay panel '
     'replacement (HG): the panels are inside the relay house, so an elevated house also raises the panels'),
    ('Control boxes (RB-RH) multiplied the survival of relay panels and 735-69 kV transformers instead of accessory '
     'boxes.', 'accessory box survival'),
    ('"Exactly one breaker damaged" (TF-TL) had the -1 outside the exponent, giving negative probabilities and '
     'distorting the breaker outage chance (TN-TU).', 'correct binomial term'),
    ('Breaker counts at 100-161 kV, under 100 kV and unknown voltage (CJ, CK, CL) tested BT=1, BU=1, BV=1 instead of '
     'BS=1 (formula copied sideways).', 'all test "only one voltage present"'),
    ('PTs at unknown voltage (DH) ignored under-100 kV lines when deciding whether higher voltages exist.',
     'includes them'),
    ('Transformer replacement allocation at 220-287 kV (VA) summed rows 4 AND 5, i.e. included the next substation.',
     'own row only'),
    ('Breaker repair cost (WC) took the 735 kV repair count from the next substation (VV5).', 'own row'),
    ('Breakers at unknown voltage needing repair (WB) used the under-100 kV breaker count.', 'unknown-voltage count'),
    ('Breaker repair/replacement costs (WC, WD) used the disconnect switch prices (Cost data rows 110-111).',
     'breaker prices (rows 122-123)'),
    ('Total repair cost (AF) referenced YV3 (a header) so surge arrester repair cost was never added.',
     'added'),
    ('Accessory box lead time (XP) used the relay panel row.', 'accessory box row (same value today)'),
    ('Surge arrester status (GY-HE) returned 0 ("dry") for partly under water, so partial inundation never '
     'damaged them.', 'partly = 1'),
    ('Transformer cost (EC-EI): a broken SWITCH case ("4ab$164") made every substation whose highest voltage is '
     '345 kV or more use the 735 kV $/MVA row.', 'its own voltage row'),
    ('Transformer power at unknown voltage (EB): the 230 kV line capacity reference BZ216 was not anchored, so '
     'every row below the first read an empty cell (0 MVA, so 0 cost).', '380 MVA as intended'),
]


# ------------------------------------------------------------------------------------------------- loading
def _num(v, default=0.0):
    try:
        f = float(v)
        return default if f != f else f
    except (TypeError, ValueError):
        return default


def _read(path):
    with open(path, newline='', encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def load_data(data_dir=DATA):
    d = Path(data_dir)
    D = {'settings': json.load(open(d / 'settings.json', encoding='utf-8'))}
    D['groups'] = {r['group']: {'cost_class': r['cost_class'], 'capacity': _num(r['line_capacity_mva'], None)}
                   for r in _read(d / 'voltage_groups.csv')}
    D['heights'] = {}
    for r in _read(d / 'component_heights.csv'):
        D['heights'][(r['component'], r['voltage_class'])] = (_num(r['lowest_point_ft']), _num(r['highest_point_ft']))
    D['prob'] = {r['component']: {k: _num(r[k]) for k in r if k != 'component'} for r in _read(d / 'damage_probabilities.csv')}
    D['lead'] = {r['component']: (_num(r['repair_days']), _num(r['replacement_days'])) for r in _read(d / 'lead_times.csv')}
    D['cost'] = {(r['item'], r['voltage_class']): (_num(r['material_usd']), _num(r['installation_usd']))
                 for r in _read(d / 'unit_costs.csv')}
    D['vclass'] = {r['voltage_class']: (_num(r['pct_motor_operated_disconnects']), _num(r['pct_vacuum_oil_breakers']))
                   for r in _read(d / 'voltage_class_settings.csv')}
    D['tcost'] = {r['bus_group']: {g: _num(r[g]) for g in GROUPS} for r in _read(d / 'transformer_cost_per_mva.csv')}
    D['subs'] = []
    for r in _read(d / 'substations.csv'):
        s = dict(r)
        s['id'] = int(_num(r['id']))
        s['lines'] = {g: int(_num(r.get(f'lines_{g}'))) for g in GROUPS}
        s['connected'] = [int(x) for x in str(r.get('connected_to') or '').replace(',', ';').split(';') if x.strip()]
        for k in ('grid_level', 'transformers_seen', 'good_image'):
            s[k] = int(_num(r.get(k)))
        for k in ('tiger_dam_ft', 'elevation_ft', 'lat', 'lon'):
            s[k] = _num(r.get(k), None if k in ('lat', 'lon') else 0.0)
        s['colors'] = [str(r.get(f'surge_color_cat{k}') or 'N').strip().upper() or 'N' for k in range(1, 6)]
        D['subs'].append(s)
    D['overrides'] = {}
    if (d / 'overrides.csv').exists():
        for r in _read(d / 'overrides.csv'):
            if str(r.get('id') or '').strip() and str(r.get('field') or '').strip():
                D['overrides'].setdefault(int(_num(r['id'])), {})[r['field'].strip()] = _num(r['value'])
    return D


# ------------------------------------------------------------------------------------------------- the model
class Model:
    def __init__(self, data_dir=DATA, compat=False):
        self.data_dir = Path(data_dir)
        self.compat = compat
        self.reload()

    def reload(self):
        self.D = load_data(self.data_dir)
        self.by_id = {s['id']: s for s in self.D['subs']}

    # helpers -------------------------------------------------------------------------------------------
    def cls(self, g):
        return self.D['groups'][g]['cost_class']

    def unit_cost(self, item, cls):
        return self.D['cost'].get((item, cls), (0.0, 0.0))

    # 1. inventory ---------------------------------------------------------------------------------------
    def inventory(self, s):
        """Estimated component counts per voltage group (spreadsheet columns BP-DO)."""
        L = {CODE[g]: s['lines'][g] for g in GROUPS}                 # lines by code 7..1
        bn, bo = s['transformers_seen'], s['good_image']
        bq = next((c for c in (7, 6, 5, 4, 3) if L[c] > 0), 2)       # highest voltage (index), BQ
        br = 0                                                       # second highest, BR
        for c in range(bq - 1, 0, -1):
            if L[c] > 0:
                br = c
                break
        if bq <= 1:
            br = 0
        bs = sum(1 for c in L if L[c] > 0)                            # number of voltages, BS
        bt = bn - bs + 1 if bo == 1 else max(bn - bs + 1, 0)          # supernumerary transformers, BT
        bu = 1 if L[7] + L[6] + L[5] > 0 else 0
        bv = bn if bo == 1 else (bn if bn > bs - 1 else bs - 1)       # number of transformers, BV
        ce = 2 * bv + sum(L.values())
        cd = 0 if bt < 0 else 1 if bv == 1 else 4 if bq > 4 else 3 if ce > 6 else 2   # topology type

        # transformer windings per voltage (BW..CC)
        tw = {}
        tw[7] = 0 if cd in (0, 2, 3) else (1 if L[7] > 0 else 0) if cd == 1 else (1 + bt if L[7] > 0 else 0)
        if cd == 4:
            tw[6] = (((1 + bt) if sum(L[c] for c in (5, 4, 3, 2, 1)) > 0 else bv) if L[6] > 0 else 0) if L[7] == 0 \
                else (bt + 1 if L[6] > 0 else 0)
            tw[5] = (((1 + bt) if sum(L[c] for c in (4, 3, 2, 1)) > 0 else bv) if L[5] > 0 else 0) if L[7] + L[6] == 0 \
                else (bt + 1 if L[5] > 0 else 0)
        else:
            tw[6] = (1 if L[6] > 0 else 0) if cd == 1 else 0
            tw[5] = (1 if L[5] > 0 else 0) if cd == 1 else 0
        tw[4] = 0 if cd == 0 else (1 if L[4] > 0 else 0) if cd == 1 else (bv if L[4] > 0 else 0)
        if cd == 0:
            tw[3] = 0
        elif cd == 1:
            tw[3] = 1 if L[3] > 0 else 0
        elif cd in (2, 3):
            tw[3] = ((1 + bt if self._legacy_row4(s) else 1) if L[4] > 0 else bv) if L[3] > 0 else 0
        else:
            tw[3] = (1 if tw[4] > 0 else bv) if L[3] > 0 else 0
        tw[2] = 0 if cd == 0 else (1 if L[2] > 0 else 0) if cd == 1 else ((1 if L[4] + L[3] > 0 else bv) if L[2] > 0 else 0)
        rest = 2 * bv - sum(tw[c] for c in (7, 6, 5, 4, 3, 2))
        if cd == 0:
            tw[1] = 0
        elif cd == 1:
            remaining = self.D['settings'].get('unknown_voltage_windings_single_transformer', 'remaining') == 'remaining'
            if self.compat:
                remaining = self._legacy_cc_variant(s)
            tw[1] = rest if remaining else (1 if L[1] > 0 else 0)
        elif cd in (2, 3):
            tw[1] = rest
        else:
            tw[1] = ((1 if L[4] + L[3] + L[2] > 0 else bv) if L[1] > 0 else 0)

        ov = self.D['overrides'].get(s['id'], {})

        def apply_ov(kind, dct):             # overrides: field = <inventory>_<group>, e.g. transformers_unknown
            for g in GROUPS:
                v = ov.get(f'{kind}_{g}')
                if v is not None:
                    dct[CODE[g]] = int(v) if float(v).is_integer() else v
        apply_ov('transformers', tw)

        # breakers (CF..CL)
        brk = {}
        for c in (7, 6, 5, 4, 3, 2, 1):
            l, w = L[c], tw[c]
            if self.compat:
                single = {7: bs, 6: bs, 5: bs, 4: bs, 3: bt, 2: bu, 1: bv}[c] == 1
            else:
                single = bs == 1
            if single:
                if self.compat or bv <= 0 or l == 0:
                    # switching station: one breaker per line. With transformers but lines at one voltage only,
                    # the transformer secondaries feed a load (often industrial) without breakers of their own,
                    # so buses without lines get none (revision 2026-11-10)
                    brk[c] = l
                    continue
                # buses with lines: same rule as every other substation of this topology type (below)
            big = (math.ceil((l + w) * 1.5) if l + w > 3 else 3 if l + w == 3 else 1 if l + w > 0 else 0)
            if cd == 0:
                brk[c] = l
            elif cd == 1:
                brk[c] = l + w if l > 1 else l
            elif cd == 2:
                brk[c] = 0 if c >= 5 else (0 if l + w == 0 else (l + w if l + w > 2 else 1))
            elif cd == 3:
                brk[c] = 0 if c >= 5 else big
            else:
                brk[c] = big
        apply_ov('breakers', brk)

        # control/motor boxes (CM..CS), relay panels (CU..DA), PTs (DB..DH), surge arresters (DI..DO)
        cb, rp, pt, sa = {}, {}, {}, {}
        for c in (7, 6, 5, 4, 3, 2, 1):
            motor, vac = self.D['vclass'][self.cls(BY_CODE[c])]
            cb[c] = (bv if c == bq else 0) + math.ceil(brk[c] * (1 - vac / 100) - 1e-9) + math.ceil(brk[c] * (2 * motor / 100) - 1e-9)
            rp[c] = brk[c] + (2 if c == bq else 0)
            sa[c] = 3 * L[c]
        pt[7] = L[7]
        for c in (6, 5, 4, 3, 2):
            higher = sum(L[k] for k in range(c + 1, 8))
            pt[c] = L[c] if higher == 0 else (1 if L[c] > 0 else 0)
        higher1 = sum(L[k] for k in range(3 if self.compat else 2, 8))
        pt[1] = L[1] if higher1 == 0 else (1 if L[1] > 0 else 0)

        for kind, dct in (('control_boxes', cb), ('relay_panels', rp), ('pts', pt), ('surge_arresters', sa)):
            apply_ov(kind, dct)
        inv = {'transformers': tw, 'breakers': brk, 'control_boxes': cb, 'relay_panels': rp, 'pts': pt,
               'surge_arresters': sa}
        meta = dict(bq=bq, br=br, bs=bs, bt=bt, bv=bv, cd=cd, ce=ce, lines=L)
        return inv, meta

    def _legacy_row4(self, s):            # spreadsheet CA4 differed from the rest of the column
        return self.compat and s['id'] == 1

    def _legacy_cc_variant(self, s):      # spreadsheet CC4-CC24 (except CC10) used the "remaining windings" rule
        return 1 <= s['id'] <= 21 and s['id'] != 7

    # transformer power and cost (DV..EI) ------------------------------------------------------------------
    def transformer_cost(self, s, inv, meta):
        L, bq, br, cd = meta['lines'], meta['bq'], meta['br'], meta['cd']
        cap = {CODE[g]: (self.D['groups'][g]['capacity'] or 0.0) for g in GROUPS}
        mva = {}
        cap4 = cap[4] if not self.compat or s['id'] == 1 else 0.0    # spreadsheet EB: BZ216 drifted to BZ217, BZ218, ...
        mva[1] = (L[1] if L[1] > 0 else 0) * (cap[2] if L[2] > 0 else cap[3] if L[3] > 0 else cap4)
        for c in (2, 3, 4, 5, 6, 7):
            own = L[c] * cap[c]
            if cd == 4:
                if c == bq:
                    mva[c] = max(sum(mva[k] for k in range(1, c)), own)
                elif c < br:
                    mva[c] = own
                else:
                    mva[c] = 0.0
            else:
                higher = sum(L[k] for k in range(c + 1, 8)) + (L[7] if c == 7 else 0)
                mva[c] = 0.0 if higher < 1 else own
        row = bq if bq > 4 else br
        if self.compat and row > 4:          # spreadsheet EC-EI: a broken SWITCH case made every row >4 fall to 735 kV
            row = 7
        cost = {}
        for c in (7, 6, 5, 4, 3, 2, 1):
            cost[c] = 0.0 if row == 0 else mva[c] * self.D['tcost'][BY_CODE[row]][BY_CODE[c]]
        return mva, cost

    # 2. depth -------------------------------------------------------------------------------------------
    def depth(self, s, source, category=0, depth_ft=None, depths=None, sea_level_ft=None):
        st = self.D['settings']
        source = (source or 'N').upper()
        if source == 'H':
            cat = int(category or 0)
            if cat <= 0:
                w = 0.0
            else:
                now = s['colors'][cat - 1]
                prev = 'N' if cat == 1 else s['colors'][cat - 2]
                w = _num(st['surge_depth_ft_by_color'].get(now, {}).get(prev, 0.0))
        elif source == 'G':
            if depths is not None:
                w = max(0.0, _num(depths.get(s['id'], 0.0)))
            else:
                w = _num(depth_ft if depth_ft is not None else st['default_fixed_depth_ft'])
        elif source == 'S':
            level = sea_level_ft if sea_level_ft is not None else st['default_sea_level_ft']
            if depths is not None:                                   # per-substation water level above sea level
                level = depths.get(s['id'])
                if level is None:
                    return 0.0, 0.0
            w = max(0.0, _num(level) - s['elevation_ft'])
        else:
            w = 0.0
        dam = st['tiger_dam_override_ft'] if st.get('tiger_dam_override_enabled') else s['tiger_dam_ft']
        return w, (w if w > (dam or 0.0) else 0.0)

    # 3-6. one substation ---------------------------------------------------------------------------------
    def assess(self, s, depth_eff, w_raw=None):
        st = self.D['settings']
        inv, meta = self.inventory(s)
        mva, tcost = self.transformer_cost(s, inv, meta)
        bq = meta['bq']
        P = self.D['prob']

        def heights(comp, cls):
            lo, hi = self.D['heights'].get((comp, cls), (0.0, 0.0))
            if comp == 'surge_arrester' and st.get('surge_arrester_height_adds_transformer_height', True):
                tlo, thi = self.D['heights'].get(('power_transformer', cls), (0.0, 0.0))
                lo, hi = lo + tlo, hi + thi
            return lo, hi

        def status(comp, cls):
            lo, hi = heights(comp, cls)
            if self.compat and comp == 'surge_arrester':           # spreadsheet GY-HE returned 0 for "partly"
                return 0 if depth_eff <= hi else 2
            return 0 if depth_eff <= lo else 1 if depth_eff <= hi else 2

        def pr(comp, stt, kind):        # kind: replace | repair
            if stt == 0:
                return 0.0
            return P[comp][f'p_{kind}_{"partial" if stt == 1 else "full"}']

        # status per component/group, in spreadsheet column order
        rh_status = status('relay_house', self.cls(BY_CODE[bq]))
        stat = {comp: {c: status(comp, self.cls(BY_CODE[c])) for c in (7, 6, 5, 4, 3, 2, 1)} for comp in STATUS_ORDER}
        rep = {comp: {c: pr(comp, stat[comp][c], 'replace') for c in stat[comp]} for comp in STATUS_ORDER}
        p_rh_rep = pr('relay_house', rh_status, 'replace')
        p_rp_rep = pr('relay_panel', rh_status, 'replace')
        p_rh_fix = pr('relay_house', rh_status, 'repair')
        if self.compat:
            flat = [(comp, c) for comp in STATUS_ORDER for c in (7, 6, 5, 4, 3, 2, 1)]
            nxt = {}
            for i, (comp, c) in enumerate(flat):
                if i + 1 < len(flat):
                    nxt[(comp, c)] = stat[flat[i + 1][0]][flat[i + 1][1]]
                else:                                                 # MS -> HF (a probability read as a status)
                    nxt[(comp, c)] = 0 if p_rh_rep == 0 else 1 if p_rh_rep == 1 else 2
            fix = {comp: {c: pr(comp, nxt[(comp, c)], 'repair') for c in stat[comp]} for comp in STATUS_ORDER}
            p_rp_fix = pr('relay_house', stat['power_transformer'][7], 'repair')
        else:
            fix = {comp: {c: pr(comp, stat[comp][c], 'repair') for c in stat[comp]} for comp in STATUS_ORDER}
            p_rp_fix = pr('relay_panel', rh_status, 'repair')
        surv = {comp: {c: 1 - rep[comp][c] - fix[comp][c] for c in stat[comp]} for comp in STATUS_ORDER}
        surv_rh = 1 - p_rh_fix - p_rh_rep
        surv_rp = 1 - p_rp_fix - p_rp_rep

        G = (7, 6, 5, 4, 3, 2, 1)
        tw, brk, cb, rp, pt, sa = (inv[k] for k in INVENTORY)
        # transformers
        pn = {c: 1.0 if tw[c] == 0 else (1 - rep['power_transformer'][c] - fix['power_transformer'][c]) ** tw[c] for c in G}
        qd = {c: 0.0 if tw[c] == 0 else (rep['power_transformer'][c] + fix['power_transformer'][c]) ** tw[c] for c in G}
        pu = math.prod(pn.values())
        qk = 1 - math.prod(1 - qd[c] for c in G)
        # relay panels
        qs = math.prod(surv_rp ** rp[c] for c in G)
        ra = 1 - math.prod(1 - (1 - surv_rp ** rp[c]) for c in G)
        # control boxes
        if self.compat:
            seq = [surv_rp] + [surv['power_transformer'][c] for c in (7, 6, 5, 4, 3, 2)]
            cb_s = dict(zip(G, seq))
        else:
            cb_s = surv['accessory_box']
        rb = {c: cb_s[c] ** cb[c] for c in G}
        ri = math.prod(rb.values())
        rq = 1 - math.prod(1 - (1 - rb[c]) for c in G)
        # PTs and surge arresters
        rr = {c: surv['potential_transformer'][c] ** pt[c] for c in G}
        ry = math.prod(rr.values())
        sg = 1 - math.prod(rr[c] for c in G)
        sh = {c: surv['surge_arrester'][c] ** sa[c] for c in G}
        so = math.prod(sh.values())
        sw = 1 - math.prod(sh[c] for c in G)
        # breakers: SF6 share (1-f) and vacuum/oil share f
        sx, tf, tn = {}, {}, {}
        for c in G:
            f = self.D['vclass'][self.cls(BY_CODE[c])][1] / 100
            n = brk[c]
            a = rep['breaker_sf6'][c] + fix['breaker_sf6'][c]
            b = rep['breaker_vacuum_oil'][c] + fix['breaker_vacuum_oil'][c]
            ns, nv = n * (1 - f), n * f
            sx[c] = 1.0 if n == 0 else (1 - a) ** ns * (1 - b) ** nv
            try:
                if self.compat:
                    tf[c] = ((1 - a) ** ns * nv * b * (1 - b) ** (nv - 1)
                             + (1 - b) ** nv * ns * a * ((1 - a) ** ns - 1))
                else:
                    tf[c] = ((1 - a) ** ns * nv * b * (1 - b) ** (nv - 1) if nv > 0 else 0.0) \
                        + ((1 - b) ** nv * ns * a * (1 - a) ** (ns - 1) if ns > 0 else 0.0)
            except ZeroDivisionError:
                tf[c] = 0.0
            tn[c] = 1 - tf[c] - sx[c]
        te = math.prod(sx.values())
        tu = 1 - math.prod(1 - tn[c] for c in G)

        p_ok = (1 - p_rh_fix - p_rh_rep) * pu * qs * ri * ry * so * te
        p_out = 1 - (1 - qk) * (1 - ra) * (1 - rq) * (1 - sg) * (1 - sw) * (1 - tu)
        p_red = 1 - p_ok - p_out

        # ---------------------------------------------------------------- 6. most likely damage and cost
        rf = st.get('repair_cost_fraction_of_equipment', 0.75)
        fl = math.floor
        lead = self.D['lead']
        # transformers
        tv = {c: fl((tw[c] + 1) * fix['power_transformer'][c] + 1e-12) for c in G}     # need repair
        uq = {c: fl((tw[c] + 1) * rep['power_transformer'][c] + 1e-12) for c in G}     # need replacement

        def second(units, nxt_units=None):
            a = {7: 0}
            run_u, run_a = units[7], 0
            for c in (6, 5, 4, 3, 2, 1):
                x = run_u - run_a
                if self.compat and c == 4 and nxt_units is not None:
                    x += sum(nxt_units.get(k, 0) for k in (7, 6, 5))
                a[c] = (x if x < tw[c] else tw[c]) if x > 0 else 0
                run_u += units[c]
                run_a += a[c]
            return a

        uc = second(tv)
        ux = second(uq, getattr(self, '_next_uq', {}).get(s['id']) if self.compat else None)
        uj = {c: 0.0 if tw[c] == 0 else (tv[c] + uc[c]) * tcost[c] * rf / tw[c] for c in G}
        ve = {c: 0.0 if tw[c] == 0 else (uq[c] + ux[c]) * tcost[c] / tw[c] for c in G}
        t_repair, t_replace = sum(uj.values()), sum(ve.values())
        lt_t = max(lead['power_transformer'][0] if sum(tv.values()) > 0 else 0,
                   lead['power_transformer'][1] if sum(uq.values()) > 0 else 0)
        # breakers
        vo, vv = {}, {}
        for c in G:
            f = self.D['vclass'][self.cls(BY_CODE[c])][1] / 100
            n = brk[c]
            if self.compat and c == 1:
                n = brk[2]
                f = self.D['vclass'][self.cls('under100kV')][1] / 100
            nv = fl(n * f + 1e-12)
            vo[c] = fl((n - nv + 1) * rep['breaker_sf6'][c] + 1e-12) + fl((nv + 1) * rep['breaker_vacuum_oil'][c] + 1e-12)
            vv[c] = fl((n - nv + 1) * fix['breaker_sf6'][c] + 1e-12) + fl((nv + 1) * fix['breaker_vacuum_oil'][c] + 1e-12)
        if self.compat:      # VO for "unknown" uses the right count; only VV (repair) used CK
            c = 1
            f = self.D['vclass'][self.cls('unknown')][1] / 100
            n = brk[1]
            nv = fl(n * f + 1e-12)
            vo[c] = fl((n - nv + 1) * rep['breaker_sf6'][c] + 1e-12) + fl((nv + 1) * rep['breaker_vacuum_oil'][c] + 1e-12)
        item = 'disconnect' if self.compat else 'breaker'
        vv_cost = dict(vv)
        if self.compat:
            vv_cost[7] = getattr(self, '_next_vv7', {}).get(s['id'], 0)
        b_repair = sum(vv_cost[c] * (rf * self.unit_cost(item, self.cls(BY_CODE[c]))[0] + self.unit_cost(item, self.cls(BY_CODE[c]))[1]) for c in G)
        b_replace = sum(vo[c] * sum(self.unit_cost(item, self.cls(BY_CODE[c]))) for c in G)
        lt_b = max(max(lead['breaker_sf6'][0], lead['breaker_vacuum_oil'][0]) if sum(vv.values()) > 0 else 0,
                   max(lead['breaker_sf6'][1], lead['breaker_vacuum_oil'][1]) if sum(vo.values()) > 0 else 0)
        # relay house: most likely outcome
        wf = (2 if p_rh_rep >= surv_rh else 0) if p_rh_rep >= p_rh_fix else (1 if p_rh_fix >= surv_rh else 0)   # ties count as damaged (WF, Oct 2026)
        rh_items = ['relay_house'] if self.compat else RELAY_HOUSE_ITEMS
        rh_unit = sum(sum(self.unit_cost(it, self.cls(BY_CODE[bq]))) for it in rh_items)
        rh_cost = rh_unit * (0 if wf == 0 else rf if wf == 1 else 1)
        lt_rh = lead['relay_house'][0] if wf == 1 else lead['relay_house'][1] if wf == 2 else 0
        # PTs
        wi = {c: fl((pt[c] + 1) * rep['potential_transformer'][c] + 1e-12) for c in G}
        wp = {c: fl((pt[c] + 1) * fix['potential_transformer'][c] + 1e-12) for c in G}
        pc = lambda c: self.unit_cost('pt_set', self.cls(BY_CODE[c]))
        pt_repair = sum(wp[c] * (rf * pc(c)[0] + pc(c)[1]) for c in G)
        pt_replace = sum(wi[c] * (pc(c)[0] + pc(c)[1]) for c in G)
        lt_pt = max(lead['potential_transformer'][0] if sum(wp.values()) > 0 else 0,
                    lead['potential_transformer'][1] if sum(wi.values()) > 0 else 0)
        # accessory boxes (priced as a fraction of a relay panel)
        af = st.get('accessory_box_cost_fraction_of_relay_panel', 0.3)
        wz = {c: fl((cb[c] + 1) * rep['accessory_box'][c] + 1e-12) for c in G}
        xg = {c: fl((cb[c] + 1) * fix['accessory_box'][c] + 1e-12) for c in G}
        rc = lambda c: self.unit_cost('relay_panel', self.cls(BY_CODE[c]))
        ab_repair = sum(xg[c] * (rf * rc(c)[0] + rc(c)[1]) for c in G) * af
        ab_replace = sum(wz[c] * (rc(c)[0] + rc(c)[1]) for c in G) * af
        ab_lead = lead['relay_panel'] if self.compat else lead['accessory_box']
        lt_ab = max(ab_lead[0] if sum(xg.values()) > 0 else 0, ab_lead[1] if sum(wz.values()) > 0 else 0)
        # relay panels
        xq = {c: fl((rp[c] + 1) * p_rp_rep + 1e-12) for c in G}
        xx = {c: fl((rp[c] + 1) * p_rp_fix + 1e-12) for c in G}
        rp_repair = sum(xx[c] * (rf * rc(c)[0] + rc(c)[1]) for c in G)
        rp_replace = sum(xq[c] * (rc(c)[0] + rc(c)[1]) for c in G)
        lt_rp = max(lead['relay_panel'][0] if sum(xx.values()) > 0 else 0, lead['relay_panel'][1] if sum(xq.values()) > 0 else 0)
        # surge arresters
        yh = {c: fl((sa[c] + 1) * rep['surge_arrester'][c] + 1e-12) for c in G}
        yo = {c: fl((sa[c] + 1) * fix['surge_arrester'][c] + 1e-12) for c in G}
        sc = lambda c: self.unit_cost('surge_arrester', self.cls(BY_CODE[c]))[0]
        sa_repair = sum(yo[c] * sc(c) for c in G) * rf
        sa_replace = sum(yh[c] * sc(c) for c in G)
        lt_sa = max(lead['surge_arrester'][0] if sum(yo.values()) > 0 else 0, lead['surge_arrester'][1] if sum(yh.values()) > 0 else 0)

        cost = (0.0 if self.compat else sa_repair) + sa_replace + rp_repair + rp_replace + ab_repair + ab_replace \
            + pt_repair + pt_replace + rh_cost + b_replace + b_repair + t_repair + t_replace
        lead_max = max(lt_t, lt_b, lt_rh, lt_pt, lt_ab, lt_rp, lt_sa)
        ll = st.get('long_lead_time_days', 14)
        n_long = ((sum(uq.values()) + sum(tv.values())) if lt_t > ll else 0) \
            + ((sum(vo.values()) + sum(vv.values())) if lt_b > ll else 0) + (1 if lt_rh > ll else 0) \
            + ((sum(wi.values()) + sum(wp.values())) if lt_pt > ll else 0) \
            + ((sum(wz.values()) + sum(xg.values())) if lt_ab > ll else 0) \
            + ((sum(xq.values()) + sum(xx.values())) if lt_rp > ll else 0) \
            + ((sum(yh.values()) + sum(yo.values())) if lt_sa > ll else 0)

        named = lambda dct: {BY_CODE[c]: dct[c] for c in G}
        return {
            'id': s['id'], 'name': s.get('name', ''),
            'depth_ft': w_raw if w_raw is not None else depth_eff, 'depth_after_dam_ft': depth_eff,
            'flood_duration_h': (lambda w: (w / st['flood_rise_rate_ft_per_h'] + w / st['flood_decay_rate_ft_per_h'])
                                 if w > 0 and st.get('flood_rise_rate_ft_per_h') and st.get('flood_decay_rate_ft_per_h')
                                 else 0.0)(w_raw if w_raw is not None else depth_eff),
            'p_no_outage': p_ok, 'p_complete_outage': p_out, 'p_reduced_capacity': p_red,
            'repair_cost_usd': cost, 'lead_time_days': lead_max, 'n_damaged_long_lead': n_long,
            'out_of_service': p_ok < st.get('outage_probability_threshold', 0.5),
            'detail': {
                'inventory': {k: named(inv[k]) for k in INVENTORY},
                'topology': {k: meta[k] for k in ('bq', 'br', 'bs', 'bt', 'bv', 'cd')},
                'transformer_mva': named(mva), 'transformer_cost_usd': named(tcost),
                'status': dict({comp: named(stat[comp]) for comp in STATUS_ORDER}, relay_house=rh_status),
                'p_station': {'transformers_all_ok': pu, 'transformers_some_bus_dead': qk, 'relay_panels_ok': qs,
                              'control_boxes_ok': ri, 'pts_ok': ry, 'surge_arresters_ok': so, 'breakers_ok': te,
                              'breakers_two_plus_on_a_bus': tu, 'relay_house_ok': surv_rh},
                'cost_usd': {'transformers': t_repair + t_replace, 'breakers': b_repair + b_replace,
                             'relay_house': rh_cost, 'pts': pt_repair + pt_replace,
                             'accessory_boxes': ab_repair + ab_replace, 'relay_panels': rp_repair + rp_replace,
                             'surge_arresters': sa_repair + sa_replace},
                'hardware_cost_usd': self.hardware_cost(inv, meta, tcost, s['id']),
                '_raw': {'uq': uq, 'vv7': vv[7]},
            },
        }

    def hardware_cost(self, inv, meta, tcost, sid=0):
        """Total installed equipment value (spreadsheet EJ): transformers + breakers + disconnects + PTs + arresters
        + control enclosure + relay panels."""
        L, bq = meta['lines'], meta['bq']
        self._sid = sid
        top = BY_CODE[bq if bq > 1 else 4]
        mi = lambda item, c: sum(self.unit_cost(item, self.cls(BY_CODE[c])))
        brk, rp = inv['breakers'], inv['relay_panels']
        dpb = self.D['settings'].get('disconnects_per_breaker', 2)
        total = sum(tcost.values())
        bmi = (lambda c: mi('breaker', 3 if c == 2 else c)) if self.compat else (lambda c: mi('breaker', c))  # BW207..CB207
        total += sum(brk[c] * bmi(c) for c in (7, 6, 5, 4, 3, 2)) + brk[1] * bmi(CODE[top] if top != 'unknown' else 4)
        if self.compat and self._sid <= 61:  # DQ4-DQ64 lacked the 2x
            dpb = 1
        total += dpb * (sum(brk[c] * mi('disconnect', c) for c in (7, 6, 5, 4, 3, 2)) + brk[1] * sum(self.unit_cost('disconnect', self.cls(top))))
        total += sum(L[c] * mi('pt_set', c) for c in (7, 6, 5, 4, 3, 2)) + L[1] * sum(self.unit_cost('pt_set', self.cls(top)))
        total += sum(inv['surge_arresters'][c] * self.unit_cost('surge_arrester', self.cls(BY_CODE[c]))[0] for c in CODE.values())
        total += sum(sum(self.unit_cost(it, self.cls(top))) for it in RELAY_HOUSE_ITEMS)   # = Cost data row 147
        rp_top = BY_CODE[min(bq, 4) if bq > 1 else 4]
        total += sum(rp[c] * mi('relay_panel', c) for c in (7, 6, 5, 4, 3, 2)) + rp[1] * sum(self.unit_cost('relay_panel', self.cls(rp_top)))
        return total

    # 7. whole region ------------------------------------------------------------------------------------
    def run(self, source='H', category=0, depth_ft=None, depths=None, sea_level_ft=None):
        res = {}
        if self.compat:     # the spreadsheet's two cross-row references need the next row's values first
            self._next_uq, self._next_vv7 = {}, {}
        order = self.D['subs']
        pre = {}
        for s in order:
            w, eff = self.depth(s, source, category, depth_ft, depths, sea_level_ft)
            pre[s['id']] = (w, eff)
        if self.compat:
            tmp = {s['id']: self.assess(s, pre[s['id']][1], pre[s['id']][0]) for s in order}
            ids = [s['id'] for s in order]
            for i, sid in enumerate(ids):
                nid = ids[i + 1] if i + 1 < len(ids) else None
                self._next_uq[sid] = tmp[nid]['detail']['_raw']['uq'] if nid else {}
                self._next_vv7[sid] = tmp[nid]['detail']['_raw']['vv7'] if nid else 0
        for s in order:
            res[s['id']] = self.assess(s, pre[s['id']][1], pre[s['id']][0])
            res[s['id']]['detail'].pop('_raw', None)
        self.network(res)
        return res

    def network(self, res):
        """Can each substation still be fed? Uses grid_level (0-6) and connected_to; special connection codes:
        9999 = long-distance transmission (level 4, assumed working), 9997 = level 3 working, 9998 = level 0 out."""
        level = {s['id']: s['grid_level'] for s in self.D['subs']}
        for s in self.D['subs']:
            have, work = [0] * 7, [0] * 7
            for n in s['connected']:
                if n == 9999:
                    lv, ok = 4, True
                elif n == 9997:
                    lv, ok = 3, True
                elif n == 9998:
                    lv, ok = 0, False
                else:
                    lv = level.get(n, 0)
                    ok = n in res and not res[n]['out_of_service']
                if 0 <= lv <= 6:
                    have[lv] += 1
                    work[lv] += 1 if ok else 0
            ov = self.D['overrides'].get(s['id'], {})
            for k in range(7):
                if f'working_feeders_level{k}' in ov:
                    work[k] = int(ov[f'working_feeders_level{k}'])

            def feeders(cnt):
                return {0: sum(cnt[1:7]), 1: sum(cnt[1:7]), 2: sum(cnt[2:7]), 3: sum(cnt[3:7]) + cnt[1],
                        4: sum(cnt[4:7]) + cnt[1], 5: sum(cnt[3:7]) + cnt[1], 6: sum(cnt[4:7]) + cnt[1]}.get(s['grid_level'], 0)
            bc, bd = feeders(have), feeders(work)
            r = res[s['id']]
            r['feeders_normal'], r['feeders_during_flood'] = bc, bd
            r['reduced_by_network'] = bd < bc
            r['out_by_network'] = bd == 0
            r['outage'] = r['out_of_service'] or r['out_by_network']
        return res


def to_rows(res):
    """Flat table (one row per substation) for CSV export."""
    out = []
    for sid in sorted(res):
        r = res[sid]
        row = {k: r[k] for k in ('id', 'name', 'depth_ft', 'depth_after_dam_ft', 'flood_duration_h', 'p_no_outage', 'p_complete_outage',
                                  'p_reduced_capacity', 'repair_cost_usd', 'lead_time_days', 'n_damaged_long_lead',
                                  'out_of_service', 'reduced_by_network', 'out_by_network', 'outage',
                                  'feeders_normal', 'feeders_during_flood')}
        row['hardware_cost_usd'] = r['detail']['hardware_cost_usd']
        for k, v in r['detail']['cost_usd'].items():
            row[f'cost_{k}_usd'] = v
        for k, per in r['detail']['inventory'].items():
            row[f'n_{k}'] = sum(per.values())
        out.append(row)
    return out


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--source', default='H', choices=['H', 'G', 'S', 'N'])
    ap.add_argument('--category', type=int, default=3)
    ap.add_argument('--depth', type=float, help='fixed depth for source G')
    ap.add_argument('--sea-level', type=float, help='water level above sea level for source S')
    ap.add_argument('--out', help='write results CSV here')
    ap.add_argument('--compat', action='store_true', help='reproduce the spreadsheet including its formula mistakes')
    a = ap.parse_args()
    m = Model(compat=a.compat)
    res = m.run(a.source, a.category, a.depth, None, a.sea_level)
    rows = to_rows(res)
    if a.out:
        with open(a.out, 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.DictWriter(f, list(rows[0])); w.writeheader(); w.writerows(rows)
    print(f'{len(rows)} substations, out of service: {sum(r["outage"] for r in rows)}, '
          f'repair cost ${sum(r["repair_cost_usd"] for r in rows):,.0f}')
