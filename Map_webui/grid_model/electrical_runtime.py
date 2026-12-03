"""Use the electrical model (grid_model/electrical/*.csv, written by build_electrical.py) for a damage scenario:
which substations lose supply when others are switched out, what overloads, and the OpenDSS file of that state.

  evaluate(out_ids, reach_large=3, reach_small=1)  -> dict: per substation energized / supply / feeders / overloaded,
                                                      unserved load, overloaded elements, generator-fed islands
  dss_text(out_ids, note, reach_large, reach_small) -> text of model.dss with that state applied

A substation that is out takes with it: every line section that ends at it (a line running through it is cut there;
a tapped line stays whole, only the tap is lost), its transformers, loads, generators and source.

Supply of the substations that are not out
  1. Connected to a source (9999 / 9997, long-distance transmission): energized. Loading is checked with a DC power
     flow at average load and average generation; an overloaded line or transformer marks its substations "reduced".
  2. Cut off from every source, but with generation in the island: each generating substation supplies load up to its
     capacity, nearest substations first, within its reach counted in substations along the remaining lines
     (junctions and taps do not count):
        large generation (grid_level 6)        reach_large substations away (default 3)
        local generation (any other level)     reach_small substations away (default 1 = itself and its neighbours)
     The largest generator of the island goes first. A substation whose load is only partly covered is "reduced";
     substations beyond the reach or beyond the capacity are out.
  3. Neither: out by network.
"""
import csv
import heapq
import re
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
EL = HERE / 'electrical'
SUBS = HERE.parent / 'damage_model' / 'data' / 'substations.csv'
SB = 100.0
_cache = {'stamp': None, 'm': None}


def _solve(A, rhs):
    """Solve the symmetric sparse system A x = rhs (A: {i: {j: value}}, rhs: {i: value}) by elimination in
    minimum-degree order. Pure Python, so the dashboard needs no numpy; the network is close to a tree, so it is fast."""
    left, steps = set(A), []
    while left:
        k = min(left, key=lambda i: len(A[i]))
        row = A.pop(k)
        left.discard(k)
        piv = row.pop(k, 0.0)
        bk = rhs.get(k, 0.0)
        steps.append((k, piv, row, bk))
        if abs(piv) < 1e-12:
            for i in row:
                A[i].pop(k, None)
            continue
        for i, aik in row.items():
            Ai = A[i]
            Ai.pop(k, None)
            f = aik / piv
            for j, akj in row.items():
                Ai[j] = Ai.get(j, 0.0) - f * akj
            rhs[i] = rhs.get(i, 0.0) - f * bk
    x = {}
    for k, piv, row, bk in reversed(steps):
        x[k] = 0.0 if abs(piv) < 1e-12 else (bk - sum(v * x[j] for j, v in row.items())) / piv
    return x


def available():
    return (EL / 'model.dss').exists() and (EL / 'lines.csv').exists()


def _rd(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def _sid(node):
    return int(node[1:]) if node[:1] == 'S' and node[1:].isdigit() else None


def load():
    stamp = ((EL / 'model.dss').stat().st_mtime, SUBS.stat().st_mtime)
    if _cache['stamp'] == stamp:
        return _cache['m']
    buses = _rd(EL / 'buses.csv')
    idx = {b['bus']: i for i, b in enumerate(buses)}
    bus_sub = [_sid(b['node']) for b in buses]
    level = {int(r['id']): int(float(r.get('grid_level') or 0)) for r in _rd(SUBS)}
    names = {int(r['id']): r['name'] for r in _rd(SUBS)}
    br = []
    for l in _rd(EL / 'lines.csv'):
        c = int(l['circuits'] or 1)
        x = float(l['x1_ohm_km']) * float(l['length_km']) / c / (float(l['kv']) ** 2 / SB)
        subs = {s for s in (_sid(l['from_node']), _sid(l['to_node'])) if s is not None}
        br.append(dict(kind='Line', name=l['name'], i=idx[l['bus1']], j=idx[l['bus2']], x=max(x, 1e-6), rating=float(l['rating_mva']),
                       subs=subs, label=f"{l['from_node']} - {l['to_node']} {float(l['kv']):g} kV", circuits=c, edge=l['edge']))
    for t in _rd(EL / 'transformers.csv'):
        sid = int(t['substation_id']) if str(t['substation_id']).isdigit() else None
        br.append(dict(kind='Transformer', name=t['name'], i=idx[t['bus_hv']], j=idx[t['bus_lv']], x=float(t['x_pct']) / 100 * SB / float(t['mva']),
                       rating=float(t['mva']), subs={sid} if sid is not None else set(), label=f"{t['node']} {t['kind']}", circuits=1))
    m = dict(buses=buses, idx=idx, br=br, bus_sub=bus_sub, names=names,
             loads=[dict(name=r['name'], sid=int(r['substation_id']), i=idx[r['bus']], mw=float(r['avg_mw'])) for r in _rd(EL / 'loads.csv')],
             gens=[dict(name=r['name'], sid=int(r['substation_id']), i=idx[r['bus']], mw=float(r['avg_mw']), cap=float(r['capacity_mw']),
                        bus=r['bus'], kv=float(r['kv']), large=level.get(int(r['substation_id']), 0) == 6) for r in _rd(EL / 'generators.csv')],
             srcs=[dict(name=r['name'], sid=int(r['substation_id']), i=idx[r['bus']], x=SB / float(r['short_circuit_mva'])) for r in _rd(EL / 'sources.csv')])
    sub_buses, feeders = defaultdict(list), defaultdict(list)
    for b in buses:
        s = _sid(b['node'])
        if s is not None and not b['kind'].startswith('load bus'):
            sub_buses[s].append(idx[b['bus']])
    for k, b in enumerate(br):
        if b['kind'] == 'Line':
            for s in b['subs']:
                feeders[s].append(k)
    m.update(sub_buses=dict(sub_buses), feeders=dict(feeders))
    _cache.update(stamp=stamp, m=m)
    return m


def evaluate(out_ids, reach_large=3, reach_small=1):
    m = load()
    out = set(int(x) for x in out_ids)
    nb = len(m['buses'])
    srcs = [s for s in m['srcs'] if s['sid'] not in out]
    n = nb + len(srcs)
    br = [(k, b) for k, b in enumerate(m['br']) if not (b['subs'] & out)]
    par = list(range(n))

    def find(a):
        while par[a] != a:
            par[a] = par[par[a]]
            a = par[a]
        return a
    for _, b in br:
        par[find(b['i'])] = find(b['j'])
    for k, s in enumerate(srcs):
        par[find(s['i'])] = find(nb + k)
    live = {find(nb + k) for k in range(len(srcs))}
    is_live = [find(i) in live for i in range(n)]

    # ---- 2. islands without a source: supply from their own generation
    sub_load = defaultdict(float)
    for ld in m['loads']:
        if ld['sid'] not in out:
            sub_load[ld['sid']] += ld['mw']
    adj = defaultdict(list)
    for _, b in br:
        adj[b['i']].append(b['j'])
        adj[b['j']].append(b['i'])
    frac, supply, islands = {}, {}, []        # substation -> served fraction of its load / kind of supply
    isl_gens = sorted([g for g in m['gens'] if g['sid'] not in out and not is_live[g['i']]], key=lambda g: -g['cap'])
    gen_used, isl_buses = {}, set()
    for g in isl_gens:
        reach = reach_large if g['large'] else reach_small
        dist = {}
        heap = [(0, i) for i in m['sub_buses'].get(g['sid'], [g['i']])]
        while heap:                               # hops = substations entered along the remaining network
            d, i = heapq.heappop(heap)
            if i in dist:
                continue
            dist[i] = d
            for j in adj[i]:
                if j not in dist:
                    sj = m['bus_sub'][j]
                    step = 1 if (sj is not None and sj != m['bus_sub'][i]) else 0
                    if d + step <= reach:
                        heapq.heappush(heap, (d + step, j))
        hops = {}
        for i, d in dist.items():
            s = m['bus_sub'][i]
            if s is not None and s not in out:
                hops[s] = min(d, hops.get(s, 99))
        cap, fed = g['cap'], []
        for s in sorted(hops, key=lambda s: (hops[s], s)):
            need = sub_load.get(s, 0.0) * (1 - frac.get(s, 0.0))
            if frac.get(s, 0.0) >= 1 or (s in frac and need <= 0):
                continue
            if need <= 1e-9:
                frac[s], supply[s] = 1.0, supply.get(s) or ('large generation' if g['large'] else 'local generation')
                fed.append(s)
                continue
            if cap <= 1e-9:
                continue
            take = min(need, cap)
            cap -= take
            frac[s] = frac.get(s, 0.0) + take / sub_load[s]
            supply[s] = 'large generation' if g['large'] else 'local generation'
            fed.append(s)
        gen_used[g['name']] = g['cap'] - cap
        if fed:
            isl_buses |= set(dist)
        islands.append(dict(generator_substation=g['sid'], name=m['names'].get(g['sid'], ''), kind='large' if g['large'] else 'local',
                            capacity_mw=round(g['cap'], 1), supplied_mw=round(g['cap'] - cap, 1), reach=reach, substations=fed))

    # ---- 1. DC power flow in the part connected to a source
    P = defaultdict(float)
    served = unserved = lost_gen = 0.0
    for ld in m['loads']:
        if ld['sid'] in out:
            unserved += ld['mw']
        elif is_live[ld['i']]:
            P[ld['i']] -= ld['mw'] / SB
            served += ld['mw']
        else:
            f = min(frac.get(ld['sid'], 0.0), 1.0)
            served += ld['mw'] * f
            unserved += ld['mw'] * (1 - f)
    for g in m['gens']:
        if g['sid'] not in out and is_live[g['i']]:
            P[g['i']] += g['mw'] / SB
        else:
            lost_gen += max(g['mw'] - gen_used.get(g['name'], 0.0), 0.0)
    A = {i: {i: 0.0} for i in range(nb) if is_live[i]}
    for _, b in br:
        i, j = b['i'], b['j']
        if i in A and j in A and i != j:
            y = 1 / b['x']
            A[i][i] += y
            A[j][j] += y
            A[i][j] = A[i].get(j, 0.0) - y
            A[j][i] = A[j].get(i, 0.0) - y
    for s in srcs:
        if s['i'] in A:
            A[s['i']][s['i']] += 1 / s['x']
    sol = _solve(A, {i: P[i] for i in A}) if A else {}
    th = defaultdict(float, sol)
    overloaded, over_subs = [], set()
    for k, b in br:
        if not is_live[b['i']]:
            continue
        f = float((th[b['i']] - th[b['j']]) / b['x'] * SB)
        if abs(f) > b['rating'] * 1.0001:
            overloaded.append(dict(element=f"{b['kind']}.{b['name']}", where=b['label'], mw=round(f, 1), rating_mva=b['rating'],
                                   loading_pct=round(abs(f) / b['rating'] * 100)))
            over_subs |= b['subs']
    in_service = {k for k, _ in br}
    subs = {}
    for s, bl in m['sub_buses'].items():
        fd = m['feeders'].get(s, [])
        on_source = (s not in out) and any(is_live[i] for i in bl)
        by_gen = (s not in out) and not on_source and frac.get(s, 0.0) > 0
        subs[s] = dict(energized=on_source or by_gen, supply='source' if on_source else supply.get(s) if by_gen else None,
                       served_fraction=1.0 if on_source else round(min(frac.get(s, 0.0), 1.0), 3) if by_gen else 0.0,
                       partial=by_gen and frac.get(s, 0.0) < 0.999,
                       feeders_normal=len(fd),
                       feeders_now=0 if s in out else sum(1 for k in fd if k in in_service),
                       overloaded=s in over_subs and s not in out)
    line_status = {}                           # edge id of graph.geojson -> 'out' (switched out) or 'dead' (no supply)
    for k, b in enumerate(m['br']):
        if b['kind'] != 'Line':
            continue
        if k not in in_service:
            line_status[b['edge']] = 'out'
        elif not (is_live[b['i']] or (b['i'] in isl_buses and b['j'] in isl_buses)):
            line_status[b['edge']] = 'dead'
    return dict(substations=subs, line_status=line_status, overloaded=sorted(overloaded, key=lambda r: -r['loading_pct']), served_mw=round(served, 1),
                unserved_mw=round(unserved, 1), generation_lost_mw=round(lost_gen, 1),
                source_exchange_mw=round(float(sum(-th[s['i']] / s['x'] * SB for s in srcs)), 1), out=sorted(out),
                out_by_network=sorted(s for s, v in subs.items() if s not in out and not v['energized']),
                supplied_by_generation=sorted(s for s, v in subs.items() if v['supply'] and v['supply'] != 'source'),
                islands=[i for i in islands if i['substations']])


def dss_text(out_ids, note='', reach_large=3, reach_small=1):
    """model.dss with the scenario applied: elements of the out substations disabled; in islands fed by their own
    generation a voltage source is added at the generator and the loads that are not supplied are disabled."""
    m = load()
    ev = evaluate(out_ids, reach_large, reach_small)
    out = set(ev['out'])
    src = (EL / 'model.dss').read_text(encoding='utf-8')
    names = set(re.findall(r'^New (\w+\.\S+)', src, flags=re.M))
    off = []
    for b in m['br']:
        if b['subs'] & out:
            off.append(f"{b['kind']}.{b['name']}")
            off += [f"Line.{b['name']}_c{c}" for c in range(2, b['circuits'] + 1)] if b['kind'] == 'Line' else []
    for cls, key in (('Load', 'loads'), ('Generator', 'gens'), ('Vsource', 'srcs')):
        off += [f"{cls}.{r['name']}" for r in m[key] if r['sid'] in out]
    off = [e for e in off if e in names]
    block = [f'! ---- scenario: {note}'.rstrip(), f"! substations switched out ({len(out)}): {' '.join(map(str, sorted(out))) or 'none'}"]
    block += [f'Disable {e}' for e in off]
    gen_fed = {s for i in ev['islands'] for s in i['substations']}
    if ev['islands']:
        block.append('! ---- islands without a long-distance source, fed by their own generation')
        for i in ev['islands']:
            g = next(g for g in m['gens'] if g['sid'] == i['generator_substation'])
            block.append(f"! {i['kind']} generation at {i['generator_substation']} {i['name']}: {i['supplied_mw']} of {i['capacity_mw']} MW, "
                         f"substations {' '.join(map(str, i['substations']))}")
            block.append(f"New Vsource.island_s{g['sid']} bus1={g['bus']} basekv={g['kv']:g} pu=1.0 angle=0 MVAsc3={max(g['cap'] * 5, 100):.0f} MVAsc1={max(g['cap'] * 5, 100):.0f}")
    dark = [ld for ld in m['loads'] if ld['sid'] not in out and not ev['substations'].get(ld['sid'], {}).get('energized', True)]
    if dark:
        block.append('! ---- loads without supply (out by network)')
        block += [f"Disable Load.{ld['name']}" for ld in dark]
    part = sorted(s for s in gen_fed if ev['substations'][s]['partial'])
    if part:
        block.append('! substations supplied only in part (load left at full value here): ' + ' '.join(map(str, part)))
    block.append('')
    lines = src.split('\n')
    k = next((i for i, ln in enumerate(lines) if ln.startswith('Set voltagebases')), len(lines))
    return '\n'.join(lines[:k] + block + lines[k:])
