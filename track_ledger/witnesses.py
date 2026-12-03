from .geometry import invalidate_dependents
from .scope import invalidate_turnouts, turnout_ready
from .turnout import endpoint, limits, position, scope_units, set_position
from .values import name, number, require, pair


def rectify(step, p):
    state = step.get('turnouts', step.obj)
    limits(step, state, p)
    require(p['method'] in ('rod_replacement', 'base_move') and
            type(p['affects_bed']) is bool, 'invalid_rectification')
    require(p['method'] != 'base_move' or p['affects_bed'], 'invalid_rectification')
    step.scope('turnouts', scope_units(state))
    if p['affects_bed']:
        for unit in state['bases']:
            cell = step.get('sleeper_cells', unit)
            cell['generation'] += 1
            cell['geometry'] = dict(status='unknown', survey=None, reasons=['rectification'])
            step.put('sleeper_cells', unit, cell)
            invalidate_dependents(step, unit)
            invalidate_turnouts(step, [unit], bases=True)
        state['baseline_ready'] = False
    state.update(generation=state['generation']+1, locking=None, arrival=None, rectification=step.fact)
    if state['active']:
        work = step.get('conversions', state['active'])
        work['status'] = 'cancelled'
        step.put('conversions', state['active'], work)
    old = step.get('blade_positions', step.obj)
    set_position(step, state, old['positions'], trusted=False)
    step.put('turnouts', step.obj, state)
    step.put('rectifications', step.fact, step.evidence(turnout=step.obj, method=p['method'],
             generation=state['generation'], affects_bed=p['affects_bed'], status='pending', legs=[]), new=True)


def observe(step, p):
    state = step.get('turnouts', step.obj)
    limits(step, state, p)
    observed = pair(p['positions'], 0)
    require(all(value <= cap for value, cap in zip(observed, state['travel'])), 'position_out_of_range')
    observation = name(p['observation'])
    step.scope('turnouts', scope_units(state))
    if state['positions'] != observed:
        state.update(locking=None, arrival=None)
        if state['active']:
            work = step.get('conversions', state['active'])
            work['status'] = 'blocked'
            step.put('conversions', state['active'], work)
    set_position(step, state, observed, observation=observation)
    step.put('observations', step.fact, step.evidence(turnout=step.obj, observation=observation,
             positions=observed, generation=state['generation']), new=True)
    step.put('turnouts', step.obj, state)


def witness(step, p):
    state = step.get('turnouts', step.obj)
    rules = limits(step, state, p)
    turnout_ready(step, state)
    arrival = state['arrival']
    require(arrival and arrival['fact_id'] == p['arrival'] and arrival['generation'] == state['generation'], 'arrival_required')
    target = arrival['direction']
    require(position(step, state) == endpoint(state, target), 'not_at_target')
    rect = step.get('rectifications', state['rectification']) if state['rectification'] else None
    require(rect is None or rect['status'] in ('awaiting_witnesses', 'complete'), 'validation_required')
    work = step.get('conversions', state['active']) if state['active'] else None
    require(work is None or work['status'] == 'arrived', 'conversion_state')
    readings = p['gaps']
    require(isinstance(readings, list) and len(readings) == 2, 'invalid_pair')

    def evidence(value):
        require(number(value['generation'], 0, integer=True) == state['generation'] and
                value['arrival'] == arrival['fact_id'], 'old_generation')
        time = number(value['time'], 0, integer=True)
        require(max(arrival['time'], state['witness_after']) <= time <= step.time, 'witness_time')
        return dict(id=name(value['id']), source=name(value['source']), time=time,
                    generation=state['generation'], arrival=arrival['fact_id'])

    gaps = [dict(evidence(reading), gap=number(reading['gap'], 0)) for reading in readings]
    mechanical = dict(evidence(p['mechanical']), direction=p['mechanical']['direction'])
    contact = dict(evidence(p['contact']), direction=p['contact']['direction'])
    require(len({item['id'] for item in [*gaps, mechanical, contact]}) == 4, 'duplicate_identity')
    reasons = []
    if any(item['gap'] > rules['gap'] for item in gaps):
        reasons.append('gap_limit')
    if mechanical['direction'] != target or contact['direction'] != target:
        reasons.append('witness_direction')
    if mechanical['source'] == contact['source']:
        reasons.append('witness_not_independent')
    step.scope('turnouts', scope_units(state))
    for item in [*gaps, mechanical, contact]:
        step.put('observations', item['id'], dict(item, turnout=step.obj), new=True)
    step.put('lock_witnesses', step.fact, step.evidence(turnout=step.obj, arrival=p['arrival'],
             generation=state['generation'], direction=target, gaps=gaps, mechanical=mechanical,
             contact=contact, reasons=reasons, gap_limit=rules['gap']), new=True)
    if not reasons:
        state.update(locking=step.fact, last_locking=step.fact, active=None)
        if work:
            work['status'] = 'complete'
            step.put('conversions', arrival['conversion'], work)
        if rect:
            rect['status'] = 'complete'
            step.put('rectifications', state['rectification'], rect)
    else:
        state['locking'] = None
    step.put('turnouts', step.obj, state)
    return dict(reasons=reasons, locking=state['locking'])


EXECUTE = {'rectify': rectify, 'observe': observe, 'witness': witness}
