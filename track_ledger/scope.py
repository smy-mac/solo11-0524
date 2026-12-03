from .values import require


def intersect(rows, units, field='units'):
    return [(ident, state) for ident, state in rows if set(state[field]).intersection(units)]


def open_cuts(step, units):
    return [ident for ident, cut in intersect(step.rows('cuts'), units)
            if cut['open'] and step.get('cuts', ident)]


def invalidate_turnouts(step, units, *, bases=False):
    for ident, state in intersect(step.rows('turnouts'), units, 'bases' if bases else 'units'):
        step.scopes.add(f'turnouts/{ident}')
        state['locking'] = None
        state['witness_after'] = step.time
        if bases:
            state['baseline_ready'] = False
        if state['active']:
            conversion = step.get('conversions', state['active'])
            if conversion['status'] in ('moving', 'returning', 'arrived', 'suspended'):
                conversion['resume_status'] = conversion.get('resume_status') or conversion['status']
                conversion['status'] = 'suspended'
                step.put('conversions', state['active'], conversion)
        step.put('turnouts', ident, state)


def lift(step, unit, h):
    if h:
        for ident, run in intersect(step.rows('rail_runs'), [unit]):
            step.scopes.add(f'rail_runs/{ident}')
            run['length'] += run['coefficients'][unit] * h
            run['generation'] += 1
            run['locking'] = None
            run['weld'] = None
            step.put('rail_runs', ident, run)
        invalidate_turnouts(step, [unit])
    invalidate_turnouts(step, [unit], bases=True)


def cut_opened(step, units):
    for ident, cell in step.rows('sleeper_cells'):
        if cell['unit'] in units and cell['active']:
            job = step.get('bed_jobs', cell['active'])
            if job['status'] == 'active':
                step.scopes.add(f"bed_jobs/{cell['active']}")
                job['status'] = 'paused'
                step.put('bed_jobs', cell['active'], job)
    invalidate_turnouts(step, units)


def turnout_ready(step, state):
    require(not open_cuts(step, state['units']), 'open_cut')
    for ident, _ in intersect(step.rows('rail_runs'), state['units']):
        require(step.get('rail_runs', ident)['locking'] is not None, 'rail_unlocked', ident)
    rails = intersect(step.rows('rail_runs'), state['units'])
    mapped = {u for _, rail in rails for u in rail['units']}
    require(set(state['units']) <= mapped or state['baseline_rail'], 'rail_unknown')
    for unit in state['bases']:
        cell = step.get('sleeper_cells', unit, optional=True)
        ready = cell['geometry']['status'] == 'pass' if cell else state['baseline_ready']
        require(ready, 'base_not_ready', unit)
