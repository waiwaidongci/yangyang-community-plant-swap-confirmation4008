"""Rack borrowing orders for a stall's six slots with a two-objective plan."""
from copy import deepcopy
import json
import threading

from ..codec import encode
from ..errors import ServiceError
from .editions import identifier, integer

SLOTS = 6
MAX_POTS = 40
MAX_SEGMENTS = 3
PRIORITIES = ('cost', 'waste')


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS stall_report(
        sequence INTEGER PRIMARY KEY,
        scope TEXT NOT NULL,
        slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 6),
        pots INTEGER NOT NULL CHECK(pots BETWEEN 0 AND 40),
        at INTEGER NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS reports_by_scope ON stall_report(scope,sequence)')
    db.execute('''CREATE TABLE IF NOT EXISTS rack_policy(
        scope TEXT PRIMARY KEY,
        priority TEXT NOT NULL CHECK(priority IN ('cost','waste'))
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS rack_order(
        seq INTEGER PRIMARY KEY,
        order_id TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL,
        priority TEXT NOT NULL,
        demand TEXT NOT NULL,
        segments TEXT NOT NULL,
        coverage TEXT NOT NULL,
        cost INTEGER NOT NULL,
        max_waste INTEGER NOT NULL,
        at INTEGER NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS rack_issuance(
        order_id TEXT PRIMARY KEY REFERENCES rack_order(order_id),
        at INTEGER NOT NULL,
        result TEXT NOT NULL
    )''')


def demand_vector(db, scope):
    """Latest reported pots per slot; re-reporting the same count changes nothing."""
    demand = [0] * SLOTS
    rows = db.execute('SELECT slot,pots FROM stall_report WHERE scope=? ORDER BY sequence', (scope,))
    for row in rows:
        demand[row['slot'] - 1] = row['pots']
    return demand


def _offer(frontier, cost, waste, witness):
    """Keep only Pareto-undominated (cost, max_waste) plans and their segments."""
    for old_cost, old_waste in frontier:
        if old_cost <= cost and old_waste <= waste:
            return
    for point in [pair for pair in frontier if cost <= pair[0] and waste <= pair[1]]:
        del frontier[point]
    frontier[(cost, waste)] = witness


def _measure(demand, packed):
    """Max wasted cells in one slot for a packed coverage vector, or None if short."""
    waste = 0
    for slot in range(len(demand)):
        have = (packed >> (8 * slot)) & 0xFF
        if have < demand[slot]:
            return None
        if have - demand[slot] > waste:
            waste = have - demand[slot]
    return waste


def _compute_plan(demand, priority):
    """Exact Pareto frontier over multisets of at most MAX_SEGMENTS segments.

    A segment borrows `cells` racks for one consecutive run of slots. Segment
    heights only need to range over differences of demand levels: lowering any
    coverage to the next demand level never raises cost or waste, and a sweep
    closing the newest open run first keeps every run height a level difference.
    For each pair of segments the best third segment per interval is the one
    exactly meeting the residual demand, so triples need no height loop.
    """
    if priority not in PRIORITIES:
        raise ValueError('priority must be one of: cost, waste')
    n = len(demand)
    levels = sorted({0} | set(demand))
    heights = sorted({high - low for high in levels for low in levels if high > low})
    types = []
    for lo in range(n):
        for hi in range(lo, n):
            cap = max(demand[lo:hi + 1])
            for cells in heights:
                if cells > cap:
                    break
                types.append((lo, hi, cells))
    covers, costs = [], []
    for lo, hi, cells in types:
        packed = 0
        for slot in range(lo, hi + 1):
            packed |= cells << (8 * slot)
        covers.append(packed)
        costs.append(cells * (hi - lo + 1))
    frontier = {}
    waste = _measure(demand, 0)
    if waste is not None:
        _offer(frontier, 0, waste, ())
    for i, kind in enumerate(types):
        waste = _measure(demand, covers[i])
        if waste is not None:
            _offer(frontier, costs[i], waste, (kind,))
    intervals = [(lo, hi) for lo in range(n) for hi in range(lo, n)]
    for i, first in enumerate(types):
        for j in range(i, len(types)):
            packed = covers[i] + covers[j]
            pair_cost = costs[i] + costs[j]
            waste = _measure(demand, packed)
            if waste is not None:
                _offer(frontier, pair_cost, waste, (first, types[j]))
            residual = [demand[slot] - ((packed >> (8 * slot)) & 0xFF) for slot in range(n)]
            for lo, hi in intervals:
                need, slack, outside, short = 0, None, 0, False
                for slot in range(n):
                    if lo <= slot <= hi:
                        need = max(need, residual[slot])
                        slack = residual[slot] if slack is None else min(slack, residual[slot])
                    elif residual[slot] > 0:
                        short = True
                        break
                    else:
                        outside = max(outside, -residual[slot])
                if need <= 0 or short:
                    continue
                waste = max(outside, need - slack)
                _offer(frontier, pair_cost + need * (hi - lo + 1), waste,
                       (first, types[j], (lo, hi, need)))
    if priority == 'waste':
        cost, waste = min(frontier, key=lambda pair: (pair[1], pair[0]))
    else:
        cost, waste = min(frontier, key=lambda pair: pair)
    coverage = [0] * n
    for lo, hi, cells in frontier[(cost, waste)]:
        for slot in range(lo, hi + 1):
            coverage[slot] += cells
    raw = sorted(frontier[(cost, waste)])
    segments = [{'from': lo + 1, 'to': hi + 1, 'cells': cells} for lo, hi, cells in raw]
    return {'segments': segments, 'coverage': coverage,
            'spare': [have - need for have, need in zip(coverage, demand)],
            'cost': cost, 'max_waste': waste}


_PLANS = {}
_PLANS_LOCK = threading.Lock()


def plan_for(demand, priority):
    """Cached plan lookup: identical demand and priority always yield the same plan."""
    key = (tuple(demand), priority)
    with _PLANS_LOCK:
        cached = _PLANS.get(key)
        if cached is None and len(_PLANS) >= 256:
            _PLANS.clear()
    if cached is None:
        cached = _compute_plan(key[0], priority)
        with _PLANS_LOCK:
            _PLANS.setdefault(key, cached)
    return deepcopy(cached)


def slots_view(coverage, spare):
    return [{'slot': index + 1, 'stall': have, 'neighbor': extra}
            for index, (have, extra) in enumerate(zip(coverage, spare))]


def report(db, data):
    scope = identifier(data['scope'], 'scope')
    slot = integer(data['slot'], 'slot', 1, SLOTS)
    pots = integer(data['pots'], 'pots', 0, MAX_POTS)
    at = integer(data['at'], 'at')
    cursor = db.execute('INSERT INTO stall_report(scope,slot,pots,at) VALUES(?,?,?,?)',
                        (scope, slot, pots, at))
    return {'scope': scope, 'slot': slot, 'pots': pots, 'sequence': cursor.lastrowid,
            'demand': demand_vector(db, scope)}


def recent(db, data):
    scope = identifier(data['scope'], 'scope')
    limit = integer(data.get('limit', SLOTS), 'limit', 1, 100)
    rows = db.execute('''SELECT sequence,slot,pots,at FROM stall_report
        WHERE scope=? ORDER BY sequence DESC LIMIT ?''', (scope, limit)).fetchall()
    return {'scope': scope, 'records': [dict(row) for row in rows], 'demand': demand_vector(db, scope)}


def set_policy(db, data):
    scope = identifier(data['scope'], 'scope')
    priority = data.get('priority')
    if priority not in PRIORITIES:
        raise ValueError('priority must be one of: cost, waste')
    db.execute('''INSERT INTO rack_policy(scope,priority) VALUES(?,?)
        ON CONFLICT(scope) DO UPDATE SET priority=excluded.priority''', (scope, priority))
    return {'scope': scope, 'priority': priority}


def policy_for(db, scope):
    row = db.execute('SELECT priority FROM rack_policy WHERE scope=?', (scope,)).fetchone()
    return row['priority'] if row else 'cost'


def preview(db, data):
    scope = identifier(data['scope'], 'scope')
    priority = policy_for(db, scope)
    demand = demand_vector(db, scope)
    plan = plan_for(demand, priority)
    return {'scope': scope, 'priority': priority, 'demand': demand, 'segments': plan['segments'],
            'slots': slots_view(plan['coverage'], plan['spare']),
            'cost': plan['cost'], 'max_waste': plan['max_waste']}


def order_view(row, issued=False):
    demand = json.loads(row['demand'])
    coverage = json.loads(row['coverage'])
    spare = [have - need for have, need in zip(coverage, demand)]
    return {'order': row['order_id'], 'scope': row['scope'], 'priority': row['priority'],
            'at': row['at'], 'demand': demand, 'segments': json.loads(row['segments']),
            'slots': slots_view(coverage, spare), 'cost': row['cost'],
            'max_waste': row['max_waste'], 'issued': issued}


def get_order(db, order_id):
    row = db.execute('SELECT * FROM rack_order WHERE order_id=?', (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_order', 'Rack order does not exist')
    return row


def open_order(db, data):
    scope = identifier(data['scope'], 'scope')
    at = integer(data['at'], 'at')
    priority = policy_for(db, scope)
    demand = demand_vector(db, scope)
    plan = plan_for(demand, priority)
    seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM rack_order').fetchone()[0]
    order_id = f'rack-{seq:06d}'
    db.execute('''INSERT INTO rack_order(seq,order_id,scope,priority,demand,segments,coverage,cost,max_waste,at)
        VALUES(?,?,?,?,?,?,?,?,?,?)''',
               (seq, order_id, scope, priority, encode(demand), encode(plan['segments']),
                encode(plan['coverage']), plan['cost'], plan['max_waste'], at))
    return order_view(get_order(db, order_id))


def read_order(db, data):
    order_id = identifier(data['order'], 'order')
    row = get_order(db, order_id)
    issued = db.execute('SELECT 1 FROM rack_issuance WHERE order_id=?', (order_id,)).fetchone() is not None
    return order_view(row, issued)


def issue(db, data):
    order_id = identifier(data['order'], 'order')
    at = integer(data['at'], 'at')
    row = get_order(db, order_id)
    existing = db.execute('SELECT result FROM rack_issuance WHERE order_id=?', (order_id,)).fetchone()
    if existing is not None:
        return {**json.loads(existing['result']), 'reused': True}
    if at < row['at']:
        raise ServiceError(409, 'issuance_before_open', 'Cannot issue racks before the order was opened')
    demand = json.loads(row['demand'])
    coverage = json.loads(row['coverage'])
    current = demand_vector(db, row['scope'])
    slots = [{'slot': index + 1, 'stall': have, 'neighbor': have - demand[index],
              'backup': max(0, current[index] - have)}
             for index, have in enumerate(coverage)]
    result = {'order': order_id, 'scope': row['scope'], 'at': at, 'slots': slots,
              'totals': {'stall': sum(coverage),
                         'neighbor': sum(slot['neighbor'] for slot in slots),
                         'backup': sum(slot['backup'] for slot in slots)}}
    db.execute('INSERT INTO rack_issuance VALUES(?,?,?)', (order_id, at, encode(result)))
    return {**result, 'reused': False}
