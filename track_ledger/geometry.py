from .values import name, number, pair, require


def survey(step, p):
    cell = step.get('sleeper_cells', step.obj)
    unit = step.get('track_units', cell['unit'])
    needed = [point for point in (unit['prev'], cell['unit'], unit['next']) if point is not None]
    reasons = []
    points = {}
    for row in p['points']:
        point = name(row['unit'])
        track = step.get('track_units', point)
        require(point in needed, 'invalid_relationship', point)
        measured = dict(unit=point, km=track['km'], heights=pair(row['heights']),
                        generation=number(row['generation'], 0, integer=True))
        if point in points and points[point] != measured:
            reasons.append(dict(code='conflicting_point', unit=point))
        points[point] = measured
    for point in needed:
        if point not in points:
            reasons.append(dict(code='missing_point', unit=point))
        else:
            peer = step.get('sleeper_cells', point, optional=True)
            if peer is None or points[point]['generation'] != peer['generation']:
                reasons.append(dict(code='stale_or_unknown_point', unit=point))
    limits = step.get('rules', cell['rules'])
    issues = []
    checks = []

    def compare(code, value, limit, **where):
        item = dict(code=code, value=value, limit=limit, **where)
        checks.append(item)
        if abs(value) > limit:
            issues.append(item)

    if not reasons:
        for point in needed:
            left, right = points[point]['heights']
            compare('cross', abs(left-right), limits['cross'], unit=point)
        for side in range(2):
            slopes = []
            for first, last in zip(needed, needed[1:]):
                a, b = points[first], points[last]
                slope = (b['heights'][side] - a['heights'][side]) / (b['km'] - a['km'])
                compare('slope', slope, limits['slope'], units=[first, last], side=side)
                slopes.append(slope)
            if len(slopes) == 2:
                compare('slope_change', abs(slopes[1]-slopes[0]), limits['slope_change'], units=needed, side=side)
        cell['heights'] = points[cell['unit']]['heights']
    result = dict(status='unknown' if reasons else ('fail' if issues else 'pass'),
                  reasons=reasons + issues, checks=checks, survey=step.fact)
    step.scope('sleeper_cells', needed)
    step.put('level_surveys', step.fact, step.evidence(cell=step.obj, points=list(points.values()),
                                                      raw_points=p['points'], result=result), new=True)
    cell['geometry'] = result
    step.put('sleeper_cells', step.obj, cell)
    if result['status'] != 'pass':
        from .scope import invalidate_turnouts
        invalidate_turnouts(step, [cell['unit']], bases=True)
    return dict(geometry=result, reasons=reasons + issues)


EXECUTE = {'survey': survey}


def invalidate_dependents(step, unit):
    from .scope import invalidate_turnouts

    for ident, cell in step.rows('sleeper_cells'):
        survey_id = cell['geometry'].get('survey')
        if ident == unit or not survey_id or cell['geometry']['status'] == 'unknown':
            continue
        survey = next((state for key, state in step.rows('level_surveys') if key == survey_id), None)
        if survey and any(point['unit'] == unit for point in survey['points']):
            cell['geometry'] = dict(status='unknown', survey=survey_id,
                                    reasons=[dict(code='stale_or_unknown_point', unit=unit)])
            step.scopes.add(f'sleeper_cells/{ident}')
            step.put('sleeper_cells', ident, cell)
            invalidate_turnouts(step, [ident], bases=True)
