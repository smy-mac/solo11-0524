"""便携电源共用的普通正程试车送电排程单。

一张排程单只办同一台电源、最多六项、每项对应一个不同的现有道岔。每项只能
整列平移（选择一个允许的整数秒开动时刻），不能拆段、改序或改动现场给定的
分段时长与功率上限。功率按原行程的半开时间段 ``[start, end)`` 叠加到整数秒
桶上：第 ``t`` 秒桶代表 ``[t, t+1)``；前一段在 ``end`` 结束，后一段恰从
``end`` 开始，二者不重叠，结束瞬间归下一段。

两种签单排序（在签单请求的 ``policy`` 中选定）：

* ``priority_first``（默认，交班时刻优先）：先让指定道岔（``priority``，
  缺省为申请序列第一项）的正程完工时刻最早；在同等完工时刻的可行安排中再把
  整批峰值功率压到最低；最后以申请顺序的开动时刻元组作确定性兜底。
* ``peak_first``：先把整批同一秒叠加功率的峰值降到最低；在同等峰值的安排中
  再让指定道岔尽早完工；同样以开动时刻元组兜底。

排程只管理供电资格：签单是一个原子事务，求解失败则整单拒绝、不留下任何电源
或资格行；签单不写道岔实位与锁闭，那些仍由 ``turnout`` / ``witnesses`` 按原
账办理。``turnout start`` 与普通 ``segment`` 在原报送事务内调用本模块的闸口；
``exception_stroke`` 确认的超上限异常会在同一事务内把电源置为停供并记
``power_incidents``，具名 ``reinspect`` 回执引用该异常后恢复送电资格。
"""

from collections import defaultdict
from fractions import Fraction

from .values import Rejected, name, number, require

DEFAULT_POLICY = 'priority_first'

POLICY_PRIORITY_FIRST = 'priority_first'
POLICY_PEAK_FIRST = 'peak_first'

POLICY_ALIASES = {
    'priority_first': POLICY_PRIORITY_FIRST,
    'priority': POLICY_PRIORITY_FIRST,
    'jia_first': POLICY_PRIORITY_FIRST,
    'handover_first': POLICY_PRIORITY_FIRST,
    'early_finish': POLICY_PRIORITY_FIRST,
    'early': POLICY_PRIORITY_FIRST,
    'peak_first': POLICY_PEAK_FIRST,
    'peak': POLICY_PEAK_FIRST,
    'min_peak': POLICY_PEAK_FIRST,
    'minimum_peak': POLICY_PEAK_FIRST,
    'peak_min': POLICY_PEAK_FIRST,
    'lowest_peak': POLICY_PEAK_FIRST,
}

MAX_ITEMS = 6
ZERO = 0


def normalize_policy(value):
    if value is None:
        return DEFAULT_POLICY
    require(isinstance(value, str), 'invalid_input')
    policy = POLICY_ALIASES.get(value.strip())
    require(policy is not None, 'invalid_input', f'unknown policy {value!r}')
    return policy


def parse_allowed_starts(item):
    """Return the sorted list of allowed integer start seconds for one item."""
    if 'choices' in item or 'start_choices' in item:
        raw = item.get('choices', item.get('start_choices'))
        require(isinstance(raw, list) and raw, 'invalid_input')
        values = [number(v, 0, integer=True) for v in raw]
    elif 'start_range' in item or 'range' in item:
        raw = item.get('start_range', item.get('range'))
        require(isinstance(raw, list) and len(raw) == 2, 'invalid_input')
        lo = number(raw[0], 0, integer=True)
        hi = number(raw[1], 0, integer=True)
        require(lo <= hi, 'invalid_input')
        values = list(range(lo, hi + 1))
    elif 'start_min' in item or 'start_max' in item:
        lo = number(item.get('start_min', 0), 0, integer=True)
        hi = number(item['start_max'], 0, integer=True)
        require(lo <= hi, 'invalid_input')
        values = list(range(lo, hi + 1))
    elif 'start' in item:
        raw = item['start']
        if isinstance(raw, list):
            require(raw, 'invalid_input')
            values = [number(v, 0, integer=True) for v in raw]
        elif isinstance(raw, dict):
            lo = number(raw.get('min', raw.get('lo')), 0, integer=True)
            hi = number(raw.get('max', raw.get('hi')), 0, integer=True)
            require(lo <= hi, 'invalid_input')
            values = list(range(lo, hi + 1))
        else:
            values = [number(raw, 0, integer=True)]
    else:
        raise Rejected('invalid_input', 'item requires allowed start range/choices')
    require(values, 'invalid_input')
    return sorted(set(values))


def normalize_item(index, raw):
    require(isinstance(raw, dict), 'invalid_input')
    turnout = name(raw['turnout'])
    target = raw.get('target', 'B')
    require(target in ('A', 'B'), 'invalid_direction')
    choices = parse_allowed_starts(raw)
    raw_segments = raw.get('segments')
    require(isinstance(raw_segments, list) and raw_segments, 'invalid_input')
    segments = []
    offset = 0
    for no, seg in enumerate(raw_segments, start=1):
        require(isinstance(seg, dict), 'invalid_input')
        duration = number(seg['duration'], 1, integer=True, positive=True)
        power = number(seg.get('power', 0), 0)
        segments.append(dict(no=no, duration=duration, power=power, offset=offset))
        offset += duration
    return dict(index=index, turnout=turnout, target=target, choices=choices,
                segments=segments, total_duration=offset)


def _score(policy, priority_index, items, starts, peak):
    tie = tuple(starts[it['turnout']] for it in items)
    finishes = {it['turnout']: starts[it['turnout']] + it['total_duration'] for it in items}
    priority_finish = finishes[priority_index['turnout']]
    if policy == POLICY_PRIORITY_FIRST:
        return (priority_finish, peak, tie)
    return (peak, priority_finish, tie)


def solve_order(capacity, raw_items, policy=DEFAULT_POLICY, priority=None):
    """Search the whole batch for the best feasible integer translation.

    Returns a plan dict, or ``None`` when no assignment respects the nameplate.
    ``capacity`` and segment powers may be ``Fraction``/int/decimal strings.
    """
    if isinstance(capacity, Fraction):
        require(capacity > 0 and abs(capacity) <= 10**12, 'invalid_number')
        capacity_value = capacity
    else:
        capacity_value = number(capacity, 0, positive=True)
    policy = normalize_policy(policy)
    require(isinstance(raw_items, list) and 1 <= len(raw_items) <= MAX_ITEMS,
            'invalid_input', 'batch must contain 1..6 items')
    items = [normalize_item(i, raw) for i, raw in enumerate(raw_items)]
    ids = [it['turnout'] for it in items]
    require(len(set(ids)) == len(ids), 'duplicate_relationship', 'turnout items must be distinct')
    if priority is None:
        priority_item = items[0]
    else:
        priority_id = name(priority)
        priority_item = next((it for it in items if it['turnout'] == priority_id), None)
        require(priority_item is not None, 'invalid_relationship', f'priority {priority_id} not in batch')

    load = defaultdict(int)
    starts = {}
    best = None

    def dfs(pos):
        nonlocal best
        if pos == len(items):
            peak = max(load.values())
            key = _score(policy, priority_item, items, starts, peak)
            if best is None or key < best[0]:
                best = (key, dict(starts), peak, dict(load))
            return
        item = items[pos]
        for start in item['choices']:
            added = []
            ok = True
            for seg in item['segments']:
                for k in range(seg['duration']):
                    second = start + seg['offset'] + k
                    current = load.get(second, ZERO)
                    if current + seg['power'] > capacity_value:
                        ok = False
                        break
                    load[second] = current + seg['power']
                    added.append((second, seg['power']))
                if not ok:
                    break
            if ok:
                starts[item['turnout']] = start
                dfs(pos + 1)
                del starts[item['turnout']]
            for second, power in added:
                load[second] -= power
                if load[second] == 0:
                    del load[second]

    dfs(0)
    if best is None:
        return None
    _, chosen_starts, peak, final_load = best
    plan_items = []
    for item in items:
        start = chosen_starts[item['turnout']]
        segments = []
        for seg in item['segments']:
            begin = start + seg['offset']
            duration = seg['duration']
            segments.append(dict(
                no=seg['no'], duration=duration, power=seg['power'], offset=seg['offset'],
                begin=begin, end=begin + duration,
                seconds=[begin + k for k in range(duration)]))
        plan_items.append(dict(turnout=item['turnout'], target=item['target'],
                               start=start, finish=start + item['total_duration'],
                               total_duration=item['total_duration'], segments=segments))
    return dict(policy=policy, default_policy=DEFAULT_POLICY,
               priority=priority_item['turnout'], capacity=capacity_value, peak=peak,
               loads={second: final_load[second] for second in sorted(final_load)},
               items=plan_items, starts=dict(chosen_starts))


def plan_for_turnout(plan, turnout):
    return next((item for item in plan['items'] if item['turnout'] == turnout), None)


# ---------------------------------------------------------------------------
# Ledger transaction handlers (system == 'power')
# ---------------------------------------------------------------------------

def sign(step, p):
    order_id = step.obj
    supply_id = name(p['supply'])
    policy = normalize_policy(p.get('policy'))
    priority = p.get('priority')
    plan = solve_order(p['capacity'], p['items'], policy=policy, priority=priority)
    if plan is None:
        raise Rejected('power_schedule_infeasible',
                       dict(supply=supply_id, capacity=p['capacity'], reason='capacity_overlay'))
    capacity = plan['capacity']
    # Every item must name an existing registered turnout in this ledger.
    for item in plan['items']:
        step.get('turnouts', item['turnout'])

    existing_supply = step.get('power_supplies', supply_id, optional=True)
    if existing_supply is not None:
        require(existing_supply['capacity'] == capacity, 'power_supply_conflict',
                dict(supply=supply_id, old=existing_supply['capacity'], new=capacity))
        supply = existing_supply
        if order_id not in supply.get('orders', []):
            supply['orders'] = [*supply.get('orders', []), order_id]
    else:
        supply = dict(id=supply_id, capacity=capacity, status='qualified',
                      orders=[order_id], stop=None, reinspection=None)

    order = dict(plan, id=order_id, supply=supply_id, state='signed')
    step.put('power_orders', order_id, order, new=True)
    step.put('power_supplies', supply_id, supply, new=existing_supply is None)

    for item in plan['items']:
        grant_id = f'{order_id}@{item["turnout"]}'
        grant = dict(id=grant_id, order=order_id, supply=supply_id,
                     turnout=item['turnout'], target=item['target'],
                     start=item['start'], finish=item['finish'],
                     policy=plan['policy'], priority=plan['priority'],
                     capacity=capacity, peak=plan['peak'],
                     segments=item['segments'], state='granted')
        step.put('power_grants', grant_id, grant, new=True)

    return dict(order=order_id, supply=supply_id, policy=plan['policy'],
                default_policy=DEFAULT_POLICY, priority=plan['priority'],
                capacity=capacity, peak=plan['peak'],
                loads={str(t): value for t, value in plan['loads'].items()},
                items=plan['items'])


def reinspect(step, p):
    supply_id = step.obj
    incident_id = name(p['anomaly'])
    observation = name(p['observation'])
    incident = step.get('power_incidents', incident_id)
    require(incident['supply'] == supply_id, 'invalid_relationship',
            dict(anomaly=incident_id, supply=supply_id))
    supply = step.get('power_supplies', supply_id)
    review_id = step.fact or step.request['key']
    review = dict(id=review_id, supply=supply_id, anomaly=incident_id,
                  observation=observation, time=step.time, source=step.source,
                  turnout=incident.get('turnout'), conversion=incident.get('conversion'),
                  result='restored')
    step.put('power_reinspections', review_id, review, new=True)
    supply['status'] = 'qualified'
    supply['reinspection'] = dict(id=review_id, anomaly=incident_id,
                                  observation=observation, time=step.time,
                                  source=step.source)
    step.put('power_supplies', supply_id, supply)
    return dict(supply=supply_id, reinspection=review_id, anomaly=incident_id,
                supply_status='qualified', restored=True)


# ---------------------------------------------------------------------------
# Gates called from track_ledger.turnout inside the original submission transaction
# ---------------------------------------------------------------------------

def _supply_for(step, grant):
    supply = step.get('power_supplies', grant['supply'], optional=True)
    require(supply is not None, 'unknown_object', f'power_supplies/{grant["supply"]}')
    return supply


def gate_start(step, state, target, purpose):
    """Match an ordinary ``turnout start`` against signed grants.

    Returns the grant attached to the conversion, or ``None`` when this turnout
    never joined a power batch (the original reporting flow then applies).
    """
    if purpose != 'normal':
        return None
    turnout_id = step.obj
    grants = [grant for _, grant in step.rows('power_grants')
              if grant['turnout'] == turnout_id]
    if not grants:
        return None
    matches = [grant for grant in grants
               if grant['target'] == target and grant['start'] == step.time]
    if not matches:
        raise Rejected('power_start_not_scheduled', dict(
            turnout=turnout_id, target=target, time=step.time,
            choices=[dict(order=g['order'], target=g['target'], start=g['start'])
                     for g in grants]))
    stopped = []
    qualified = []
    for grant in matches:
        supply = _supply_for(step, grant)
        if supply['status'] == 'qualified':
            qualified.append(grant)
        else:
            stopped.append(dict(grant=grant['id'], supply=supply['id'],
                                stop=supply.get('stop')))
    if qualified:
        return qualified[0]
    raise Rejected('power_supply_stopped', dict(turnout=turnout_id, time=step.time,
                                                stopped=stopped))


def check_ordinary_segment(step, power_grant, payload, no):
    """Validate one ordinary forward segment against its signed occupancy/cap."""
    segments = power_grant.get('segments', [])
    scheduled = next((seg for seg in segments if seg['no'] == no), None)
    require(scheduled is not None, 'power_window_mismatch',
            dict(turnout=step.obj, no=no, reason='no_scheduled_segment'))
    reported_start = number(payload['start'], 0, integer=True)
    reported_end = step.time
    begin, end = scheduled['begin'], scheduled['end']
    require(reported_start >= begin and reported_end <= end and reported_start < reported_end,
            'power_window_mismatch',
            dict(turnout=step.obj, no=no, reported=[reported_start, reported_end],
                 scheduled=[begin, end]))
    reported_power = number(payload['power'], 0)
    require(reported_power <= scheduled['power'], 'power_cap_exceeded',
            dict(turnout=step.obj, no=no, actual=reported_power, limit=scheduled['power'],
                 window=[begin, end]))
    supply = _supply_for(step, power_grant)
    require(supply['status'] == 'qualified', 'power_supply_stopped',
            dict(supply=supply['id'], stop=supply.get('stop'), no=no))


def record_exception(step, power_grant, *, ident, no, start, end, power, positions, energy):
    """Persist a confirmed abnormal stroke and stop the linked supply.

    Runs in the same transaction as ``exception_stroke``. Returns extra reason
    codes to attach to the stroke receipt. Replayed requests never re-enter this
    function (request/fact dedup in storage.apply).
    """
    segments = power_grant.get('segments', [])
    scheduled = next((seg for seg in segments if seg['no'] == no), None)
    cap = scheduled['power'] if scheduled is not None else None
    over_cap = cap is not None and power > cap
    supply = _supply_for(step, power_grant)
    incident_id = step.fact or step.request['key']
    incident = dict(id=incident_id, supply=supply['id'], order=power_grant.get('order'),
                    grant=power_grant.get('id'), turnout=step.obj, conversion=ident,
                    no=no, start=start, end=end, power=power, cap=cap,
                    positions=positions, energy=energy, time=step.time,
                    source=step.source, confirmed=True, over_cap=over_cap)
    step.put('power_incidents', incident_id, incident, new=True)
    reasons = ['power_supply_stopped']
    if over_cap:
        reasons.append('power_segment_cap_exceeded')
    if supply['status'] != 'stopped':
        supply['status'] = 'stopped'
        supply['stop'] = dict(incident=incident_id, time=step.time,
                              reason='power_segment_cap_exceeded' if over_cap
                              else 'power_exception')
        step.put('power_supplies', supply['id'], supply)
    return reasons


REGISTER = {'sign': sign}
EXECUTE = {'sign': sign, 'reinspect': reinspect}
