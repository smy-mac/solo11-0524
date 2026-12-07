from .values import name, number, require, unique
from .storage import canonical

DEFAULTS = dict(max_lift=8, force_min=10, force_max=100, cross=4, slope='0.02',
                slope_change='0.02', neutral_min=24000, neutral_max=32000,
                thrust=100, segment_energy=1000, total_energy=2000, gap=2)

NUMERIC = set(DEFAULTS) | set('km l w f capacity balance target_no no h force L0 T0 a k length coefficient gap delta peak capability temperature generation start end power thrust left right height amount verified_amount time position positions'.split())


def normalize_payload(payload, field=None):
    if field in NUMERIC or field in ('positions', 'from', 'to', 'travel', 'heights', 'coefficients'):
        if isinstance(payload, list):
            return [canonical(value) for value in payload]
        if field == 'coefficients' and isinstance(payload, dict):
            return {key: canonical(value) for key, value in payload.items()}
        if not (field == 'temperature' and isinstance(payload, dict)):
            return canonical(payload)
    if isinstance(payload, dict):
        return {key: normalize_payload(value, key) for key, value in payload.items()}
    if isinstance(payload, list):
        return [normalize_payload(value) for value in payload]
    return payload


def topology(step, p):
    require(not step.rows('topologies'), 'topology_frozen')
    units = p['units']
    require(isinstance(units, list) and units, 'invalid_topology')
    points = {}
    for row in units:
        ident = name(row['id'])
        require(ident not in points, 'duplicate_identity', ident)
        tracks = unique(row['tracks'])
        require(len(tracks) == 2, 'invalid_relationship')
        points[ident] = dict(km=number(row['km']), tracks=tracks,
                             prev=row.get('prev'), next=row.get('next'), topology=step.obj)
    require(len({v['km'] for v in points.values()}) == len(points), 'duplicate_mileage')
    for ident, row in points.items():
        for edge, reverse, sign in [('prev', 'next', -1), ('next', 'prev', 1)]:
            neighbor = row[edge]
            if neighbor is not None:
                require(neighbor in points and points[neighbor][reverse] == ident and
                        (points[neighbor]['km'] - row['km']) * sign > 0, 'invalid_neighbor', ident)
        step.put('track_units', ident, row, new=True)
    rails = {}
    for ident, coefficients in p.get('rails', {}).items():
        name(ident)
        require(isinstance(coefficients, dict) and coefficients and set(coefficients) <= points.keys(), 'invalid_relationship')
        rails[ident] = {u: number(c, positive=True, ratio=True) for u, c in coefficients.items()}
    turnouts = {}
    for ident, relation in p.get('turnouts', {}).items():
        name(ident)
        units = unique(relation['units'])
        bases = unique(relation['bases'])
        require(units and set(units + bases) <= points.keys(), 'invalid_relationship')
        turnouts[ident] = dict(units=units, bases=bases)
    step.put('topologies', step.obj, dict(rails=rails, turnouts=turnouts, units=list(points)), new=True)


def rules(step, p):
    require(set(p) <= DEFAULTS.keys(), 'invalid_rules')
    values = {key: number(p.get(key, default), None if key.startswith('neutral') else 0)
              for key, default in DEFAULTS.items()}
    require(values['force_min'] <= values['force_max'] and
            values['neutral_min'] <= values['neutral_max'], 'invalid_rules')
    step.put('rules', step.obj, values, new=True)


def opening(step, p, units):
    top = step.get('topologies', name(p['topology']))
    step.get('rules', name(p['rules']))
    require(bool(units) and set(units) <= set(top['units']), 'invalid_relationship')
    return dict(topology=p['topology'], rules=p['rules'],
                opening=step.evidence(observation=name(p['observation']), units=units, state=p['state']))


def handler(system, mode, kind):
    from . import bed, geometry, rail, turnout, witnesses, permit
    registry = {'bed': (bed.REGISTER | {'topology': topology, 'rules': rules}, bed.EXECUTE | geometry.EXECUTE),
                'rail': (rail.REGISTER | {'topology': topology, 'rules': rules}, rail.EXECUTE),
                'turnout': (turnout.REGISTER | {'topology': topology, 'rules': rules}, turnout.EXECUTE | witnesses.EXECUTE),
                'permit': (permit.REGISTER | {'topology': topology}, permit.EXECUTE)}
    require(system in registry and mode in ('register', 'execute'), 'unknown_action')
    actions = registry[system][mode == 'execute']
    require(kind in actions, 'unknown_action', kind)
    plans = {'topology', 'rules', 'job', 'pause', 'cancel', 'resume', 'start', 'begin_return',
             'sign', 'close', 'route'}
    return actions[kind], kind not in plans
