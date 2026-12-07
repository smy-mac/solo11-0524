from .scope import open_cuts
from .values import Rejected, name, require, unique


def register_route(step, p):
    topology = step.get('topologies', name(p['topology']))
    units = unique(p['units'])
    rails = unique(p['rails'])
    require(units and set(units) <= set(topology['units']), 'invalid_relationship')
    require(rails and set(rails) <= set(topology['rails']), 'invalid_relationship')
    for rail in rails:
        require(set(topology['rails'][rail]) <= set(units), 'route_rail_outside_units', rail)
    positions = p.get('turnouts', {})
    require(isinstance(positions, dict), 'invalid_input')
    turnout_map = {}
    for turnout, position in positions.items():
        name(turnout)
        require(position in ('A', 'B'), 'invalid_direction')
        require(turnout in topology['turnouts'], 'invalid_relationship', turnout)
        turnout_map[turnout] = position
    step.scope('routes', units)
    step.put('routes', step.obj, dict(topology=p['topology'], units=units, rails=rails,
             turnouts=turnout_map), new=True)


def active_batch(step):
    for ident, batch in step.rows('permit_batches'):
        if batch['status'] == 'active':
            return ident, batch
    return None, None


def route_violations(step, route, *, blocked_units=()):
    """账上当前状态下，进路不合格的具体原因。"""
    reasons = []
    blocked = set(blocked_units)
    if blocked.intersection(route['units']):
        reasons.append('route_unit_reserved')
    if open_cuts(step, route['units']):
        reasons.append('open_cut')
    for rail in route['rails']:
        run = step.get('rail_runs', rail)
        if run['continuity'] != 'continuous' or run['locking'] is None:
            reasons.append('rail_not_locked')
    for turnout, position in route['turnouts'].items():
        state = step.get('turnouts', turnout)
        witness = step.get('lock_witnesses', state['locking']) if state['locking'] else None
        if witness is None or witness['direction'] != position or \
                witness['generation'] != state['generation']:
            reasons.append('turnout_not_locked')
    return reasons


def route_resources(route):
    return set(route['units']) | set(route['turnouts'])


def _solve(step, vehicles, fixed, *, blocked_units=()):
    """为整批车辆求一组互不冲突的进路分配（确定性 DFS）。

    已定进路（签单时公布或车辆实际占用）先占用资源，且不得被静默改派。
    """
    used = set()
    chosen = dict(fixed)
    for vehicle, route_id in fixed.items():
        route = step.get('routes', route_id)
        resources = route_resources(route)
        if resources & used:
            return None
        used |= resources

    pending = [vehicle for vehicle, _routes in vehicles if vehicle not in chosen]
    route_catalog = {vehicle: routes for vehicle, routes in vehicles}

    def visit(index):
        if index == len(pending):
            return True
        vehicle = pending[index]
        for route_id in sorted(route_catalog[vehicle]):
            route = step.get('routes', route_id)
            reasons = route_violations(step, route, blocked_units=blocked_units)
            if reasons:
                continue
            resources = route_resources(route)
            if resources & used:
                continue
            used.update(resources)
            chosen[vehicle] = route_id
            if visit(index + 1):
                return True
            used.difference_update(resources)
            chosen.pop(vehicle, None)
        return False

    return chosen if visit(0) else None


def _vehicle_entries(p):
    require(isinstance(p.get('vehicles'), list) and p['vehicles'], 'invalid_input')
    entries = []
    seen = set()
    for item in p['vehicles']:
        require(isinstance(item, dict), 'invalid_input')
        vehicle = name(item['vehicle'])
        require(vehicle not in seen, 'duplicate_identity', vehicle)
        seen.add(vehicle)
        routes = unique(item['routes'])
        require(routes, 'route_required', vehicle)
        entries.append((vehicle, routes))
    return entries


def sign(step, p):
    require(active_batch(step)[0] is None, 'permit_batch_active')
    entries = _vehicle_entries(p)
    for vehicle, routes in entries:
        for route_id in routes:
            step.get('routes', route_id)
    mode = p.get('mode', 'deferred')
    require(mode in ('fixed', 'deferred'), 'invalid_input')
    fixed = {}
    if mode == 'fixed':
        for vehicle, routes in entries:
            require(len(routes) == 1, 'fixed_route_required', vehicle)
            route_id = routes[0]
            violations = route_violations(step, step.get('routes', route_id))
            require(not violations, 'permit_batch_infeasible',
                    {vehicle: {route_id: violations}})
            fixed[vehicle] = route_id
    assignment = _solve(step, entries, fixed)
    require(assignment is not None, 'permit_batch_infeasible',
            {vehicle: {route_id: route_violations(step, step.get('routes', route_id))
                       for route_id in routes} for vehicle, routes in entries})
    vehicles = {}
    for vehicle, routes in entries:
        vehicles[vehicle] = dict(routes=routes, state='pending', route=None,
                                 entry=None, clearance=None)
    batch = dict(status='active', mode=mode, vehicles=vehicles,
                 assignment=assignment, committed=dict(fixed))
    step.scope('permit_batches')
    step.put('permit_batches', step.obj, batch, new=True)
    return dict(mode=mode, assignment=assignment,
                fixed=sorted(fixed), pending=sorted(v for v in vehicles if v not in fixed))


def _batch(step, p):
    ident = name(p['batch'])
    batch = step.get('permit_batches', ident)
    require(batch['status'] == 'active', 'permit_batch_closed', ident)
    return ident, batch


def enter(step, p):
    ident, batch = _batch(step, p)
    vehicle = name(p['vehicle'])
    entry = batch['vehicles'].get(vehicle)
    require(entry is not None, 'vehicle_not_in_batch', vehicle)
    require(entry['state'] != 'occupied', 'vehicle_already_entered', vehicle)
    require(entry['state'] == 'pending', 'vehicle_not_pending', vehicle)
    requested = p.get('route')
    fixed = {v: data['route'] for v, data in batch['vehicles'].items()
             if data['state'] == 'occupied'}
    if requested is not None:
        requested = name(requested)
        require(requested in entry['routes'], 'route_not_offered', requested)
        fixed[vehicle] = requested
    assignment = _solve(step, [(v, data['routes']) for v, data in batch['vehicles'].items()],
                        fixed)
    require(assignment is not None, 'permit_batch_infeasible')
    route_id = assignment[vehicle]
    entry.update(state='occupied', route=route_id, entry=step.fact)
    batch['assignment'] = assignment
    batch['committed'][vehicle] = route_id
    step.put('vehicle_moves', step.fact, step.evidence(batch=ident, vehicle=vehicle,
             route=route_id, kind='entry'), new=True)
    step.scope('permit_batches')
    step.put('permit_batches', ident, batch)
    return dict(vehicle=vehicle, route=route_id, assignment=batch['assignment'])


def clear(step, p):
    ident, batch = _batch(step, p)
    vehicle = name(p['vehicle'])
    entry = batch['vehicles'].get(vehicle)
    require(entry is not None and entry['state'] == 'occupied', 'vehicle_not_occupied', vehicle)
    require(name(p['entry']) == entry['entry'], 'stale_fact_reference')
    route_id = entry['route']
    entry.update(state='cleared', clearance=step.fact)
    step.put('vehicle_moves', step.fact, step.evidence(batch=ident, vehicle=vehicle,
             route=route_id, kind='clearance', entry=entry['entry']), new=True)
    step.scope('permit_batches')
    step.put('permit_batches', ident, batch)
    return dict(vehicle=vehicle, route=route_id)


def close(step, p):
    ident, batch = _batch(step, p)
    require(all(data['state'] == 'cleared' for data in batch['vehicles'].values()),
            'permit_batch_busy')
    batch['status'] = 'closed'
    step.scope('permit_batches')
    step.put('permit_batches', ident, batch)
    return dict(batch=ident, batch_status='closed')


def authorize_cut(step, units):
    """普通切轨（非异常）在既有钢轨联锁之外，还要过通行单这一关。

    已公布（固定模式或车辆实际占用）的进路受保护；延迟模式只要求切完后整批仍可兑现。
    单据不能改派实际占用，也不能静默改掉已公布的具体进路。
    """
    ident, batch = active_batch(step)
    if batch is None:
        return
    touched = set(units)
    if batch['mode'] == 'fixed' or any(data['state'] == 'occupied'
                                       for data in batch['vehicles'].values()):
        for vehicle, data in batch['vehicles'].items():
            route_id = data['route'] or batch['committed'].get(vehicle)
            if route_id is None:
                continue
            route = step.get('routes', route_id)
            if touched & route_resources(route):
                raise Rejected('cut_reserved_by_permit',
                               dict(batch=ident, vehicle=vehicle, route=route_id))
    assignment = _solve(step, [(v, data['routes']) for v, data in batch['vehicles'].items()],
                        batch['committed'], blocked_units=touched)
    if assignment is None:
        raise Rejected('permit_batch_infeasible',
                       dict(batch=ident, blocked_units=sorted(touched)))
    batch['assignment'] = assignment
    step.put('permit_batches', ident, batch)


REGISTER = {'route': register_route}
EXECUTE = {'sign': sign, 'enter': enter, 'clear': clear, 'close': close}
