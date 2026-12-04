from .power import check_ordinary_segment, gate_start, record_exception
from .scope import turnout_ready
from .service import opening
from .values import Rejected, name, number, pair, require, unique


def register(step, p):
    top = step.get('topologies', name(p['topology']))
    relation = top['turnouts'].get(step.obj)
    require(relation, 'invalid_relationship')
    units = list(dict.fromkeys(relation['units'] + relation['bases']))
    require(set(unique(p['units'])) == set(units), 'invalid_relationship')
    state = opening(step, p, units)
    travel = pair(p['travel'], 0)
    require(all(travel), 'number_out_of_range')
    require(p['state'] in ('A', 'B', 'unknown') and type(p['baseline_ready']) is bool and
            type(p['baseline_rail']) is bool, 'invalid_opening')
    state.update(relation, travel=travel, generation=0, active=None, locking=None,
                 last_locking=None, arrival=None, rectification=None, witness_after=step.time,
                 directions=['A', 'B'],
                 baseline_ready=p['baseline_ready'], baseline_rail=p['baseline_rail'])
    if state['baseline_ready'] or state['baseline_rail']:
        state['baseline_evidence'] = state['opening']
    positions = endpoint(state, p['state']) if p['state'] != 'unknown' else [None, None]
    step.scope('turnouts', scope_units(state))
    step.put('turnouts', step.obj, state, new=True)
    set_position(step, state, positions, trusted=p['state'] != 'unknown', observation=p['observation'])


def endpoint(state, direction):
    require(direction in ('A', 'B'), 'invalid_direction')
    return [0, 0] if direction == 'A' else state['travel']


def scope_units(state):
    return set(state['units'] + state['bases'])


def set_position(step, state, positions, *, trusted=True, observation=None):
    direction = next((end for end in ('A', 'B') if positions == endpoint(state, end)), None)
    step.put('blade_positions', step.obj, step.evidence(positions=positions, direction=direction,
             generation=state['generation'], trusted=trusted, observation=observation or step.fact))
    state['positions'] = positions
    state['position_trusted'] = trusted


def position(step, state):
    evidence = step.get('blade_positions', step.obj)
    require(evidence['trusted'] and evidence['generation'] == state['generation'], 'position_unknown')
    return evidence['positions']


def limits(step, state, p):
    require(number(p['generation'], 0, integer=True) == state['generation'], 'old_generation')
    return step.get('rules', state['rules'])


def start(step, p):
    state = step.get('turnouts', step.obj)
    target = p['target']
    endpoint(state, target)
    origin = 'A' if target == 'B' else 'B'
    require(position(step, state) == endpoint(state, origin), 'not_at_origin')
    require(state['active'] is None, 'active_conversion')
    turnout_ready(step, state)
    rect = None
    if state['rectification']:
        rect = step.get('rectifications', state['rectification'])
    needs_validation = rect is not None and rect['status'] != 'complete'
    purpose = p.get('purpose', 'normal')
    require(purpose in ('normal', 'validation'), 'invalid_purpose')
    require((purpose == 'validation') == needs_validation, 'validation_required')
    if needs_validation:
        require(len(rect['legs']) < 2 and (not rect['legs'] or target == rect['origin']), 'validation_direction')
    # 电源排程资格闸口：未加入电源批次的道岔返回 None，沿用原报送流程。
    power_grant = gate_start(step, state, target, purpose)
    step.scope('turnouts', scope_units(state))
    ident = name(p['conversion'])
    step.put('conversions', ident, dict(turnout=step.obj, target=target, origin=origin,
             generation=state['generation'], status='moving', segments=[], returns=[], energy=0,
             return_energy=0, last_end=step.time,
             purpose='validation' if needs_validation else 'normal',
             power=power_grant), new=True)
    state.update(active=ident, locking=None, arrival=None)
    step.put('turnouts', step.obj, state)


def active(step, p):
    state = step.get('turnouts', step.obj)
    ident = name(p['conversion'])
    require(state['active'] == ident, 'conversion_not_active')
    work = step.get('conversions', ident)
    step.scope('turnouts', scope_units(state))
    return ident, state, work


def control(step, p):
    ident, state, work = active(step, p)
    action = step.request['kind']
    if action == 'cancel':
        require(work['status'] in ('moving', 'blocked', 'suspended', 'returning', 'return_arrived', 'arrived'), 'conversion_state')
        work['status'] = 'cancelled'
        state['arrival'] = None
    elif action == 'resume':
        require(work['status'] == 'suspended' and work['generation'] == state['generation'], 'conversion_state')
        turnout_ready(step, state)
        position(step, state)
        work['status'] = work.pop('resume_status')
    elif action == 'begin_return':
        require(work['status'] in ('blocked', 'cancelled', 'suspended'), 'conversion_state')
        turnout_ready(step, state)
        position(step, state)
        work.update(status='returning', last_end=step.time, return_generation=state['generation'])
    else:
        require(work['status'] == 'return_arrived' and work['return_generation'] == state['generation'], 'conversion_state')
        turnout_ready(step, state)
        limits(step, state, p)
        observed = pair(p['positions'], 0)
        require(observed == position(step, state) == endpoint(state, work['origin']), 'not_at_origin')
        set_position(step, state, observed, observation=name(p['observation']))
        state.update(active=None, arrival=step.evidence(direction=work['origin'], generation=state['generation'],
                                                        conversion=ident))
        work['status'] = 'returned'
    step.put('conversions', ident, work)
    step.put('turnouts', step.obj, state)


def stroke(step, p):
    ident, state, work = active(step, p)
    kind = step.request['kind']
    abnormal = kind == 'exception_stroke'
    returning = kind == 'return_segment' or abnormal and p.get('returning') is True
    required_status = 'returning' if returning else 'moving'
    generation = work.get('return_generation') if returning else work['generation']
    require(generation == state['generation'], 'old_generation')
    require(work['status'] == required_status or abnormal and work['status'] in ('suspended', 'blocked', 'cancelled'),
            'conversion_state')
    rules = limits(step, state, p)
    reasons = []
    try:
        turnout_ready(step, state)
    except Rejected as error:
        if not abnormal:
            raise
        reasons.append(error.code)
    if abnormal:
        require(p.get('confirmed') is True, 'unconfirmed_fact')
        reasons.append('exception_stroke')
    before, after = pair(p['from'], 0), pair(p['to'], 0)
    require(before == position(step, state), 'physical_identity_conflict')
    require(all(value <= max_value for value, max_value in zip(after, state['travel'])), 'position_out_of_range')
    step.start = number(p['start'], 0, integer=True)
    require(work['last_end'] <= step.start < step.time, 'time_conflict')
    segments = work['returns' if returning else 'segments']
    no = number(p['no'], integer=True, positive=True)
    require(no == len(segments) + 1, 'segment_sequence')
    target = work['origin'] if returning else work['target']
    sign = -1 if target == 'A' else 1
    if any((b-a)*sign < 0 for a, b in zip(before, after)):
        reasons.append('nonmonotone')
    thrust = number(p['thrust'], 0)
    power = number(p['power'], 0)
    energy = power * (step.time - step.start)
    energy_key = 'return_energy' if returning else 'energy'
    work[energy_key] += energy
    for condition, code in ((thrust > rules['thrust'], 'thrust_limit'),
                            (energy > rules['segment_energy'], 'segment_energy_limit'),
                            (work[energy_key] > rules['total_energy'], 'total_energy_limit')):
        if condition:
            reasons.append(code)
    power_grant = work.get('power')
    if kind == 'segment' and power_grant:
        # 供电时段与本段上限是硬资格：违规整笔拒绝，位置/能量/下一段序号均不前进。
        check_ordinary_segment(step, power_grant, p, no)
    if abnormal and power_grant:
        # 已确认的异常行程照常入账，并在同一事务内停止该电源的普通送电。
        reasons.extend(record_exception(step, power_grant, ident=ident, no=no,
                                        start=step.start, end=step.time, power=power,
                                        positions=after, energy=energy))
    segments.append(step.fact)
    work['last_end'] = step.time
    set_position(step, state, after)
    state['arrival'] = None
    rect = None
    if reasons:
        work['status'] = 'blocked'
    elif after == endpoint(state, target):
        work['status'] = 'return_arrived' if returning else 'arrived'
        state['arrival'] = step.evidence(direction=target, generation=state['generation'], conversion=ident)
        if not returning and work['purpose'] == 'validation':
            rect = step.get('rectifications', state['rectification'])
            if not rect['legs']:
                rect['origin'] = work['origin']
            rect['legs'].append(step.fact)
            rect['status'] = 'awaiting_witnesses' if len(rect['legs']) == 2 else 'validating'
            step.put('rectifications', state['rectification'], rect)
            if len(rect['legs']) == 1:
                work['status'] = 'validation_leg_complete'
                state['active'] = None
    step.put('stroke_receipts', step.fact, step.evidence(conversion=ident, no=no, start=step.start,
             end=step.time, before=before, after=after, power=power, thrust=thrust, energy=energy,
             accumulated=work[energy_key], returning=returning, generation=state['generation'], reasons=reasons), new=True)
    step.put('conversions', ident, work)
    step.put('turnouts', step.obj, state)
    return dict(reasons=reasons, positions=after, energy=energy, accumulated=work[energy_key])


REGISTER = {'turnout': register}
EXECUTE = {'start': start, 'segment': stroke, 'return_segment': stroke, 'exception_stroke': stroke,
           'cancel': control, 'begin_return': control, 'confirm_return': control, 'resume': control}
