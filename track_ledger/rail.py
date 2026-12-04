from .rail_thermal import assessment, neutral
from .scope import cut_opened
from .service import opening
from .values import name, number, require, unique


def register(step, p):
    if step.request['kind'] == 'spare':
        return spare(step, p)
    top = step.get('topologies', name(p['topology']))
    coeffs = top['rails'].get(step.obj)
    require(coeffs, 'invalid_relationship')
    units = list(coeffs)
    state = opening(step, p, units)
    continuity = p['state']
    require(continuity in ('continuous_locked', 'continuous', 'unknown'), 'invalid_opening')
    run = dict(state, units=units, coefficients=coeffs, L0=number(p['L0'], positive=True),
               T0=number(p['T0']), a=number(p['a'], positive=True, ratio=True),
               k=number(p['k'], positive=True), length=number(p['length'], positive=True),
               generation=0, continuity='unknown' if continuity == 'unknown' else 'continuous',
               open_cuts=[], locking=None, last_neutral=None, last_locking=None, weld=None, active=None)
    require(set(unique(p['units'])) == set(units), 'invalid_relationship')
    step.scope('rail_runs', units)
    if continuity == 'continuous_locked':
        run.update(locking=step.fact, last_locking=step.fact, last_neutral=neutral(run))
        step.put('lockings', step.fact, step.evidence(run=step.obj, opening=state['opening'],
                 generation=0, length=run['length'], neutral=run['last_neutral']), new=True)
    step.put('rail_runs', step.obj, run, new=True)


def plan(step, p):
    ident = name(p['run'])
    run = step.get('rail_runs', ident)
    require(run['active'] is None, 'active_job')
    step.scope('rail_jobs', run['units'])
    step.put('rail_jobs', step.obj, dict(run=ident, status='planned', cuts=[]), new=True)
    run['active'] = step.obj
    step.put('rail_runs', ident, run)


def cancel(step, _):
    job = step.get('rail_jobs', step.obj)
    require(job['status'] in ('planned', 'cut'), 'terminal_job')
    run = step.get('rail_runs', job['run'])
    step.scope('rail_jobs', run['units'])
    if job['cuts']:
        job['plan_cancelled'] = True
    else:
        job['status'] = 'cancelled'
        run['active'] = None
        step.put('rail_runs', job['run'], run)
    step.put('rail_jobs', step.obj, job)


def cut(step, p):
    run = step.get('rail_runs', step.obj)
    abnormal = step.request['kind'] == 'exception_cut'
    jobid = name(p['job'])
    job = step.get('rail_jobs', jobid)
    require(job['run'] == step.obj and run['active'] == jobid and job['status'] in ('planned', 'cut'),
            'invalid_relationship')
    if abnormal:
        require(p.get('confirmed') is True, 'unconfirmed_fact')
    else:
        require(run['active'] == jobid and not run['open_cuts'] and not job.get('plan_cancelled') and
                job['status'] in ('planned', 'cut'), 'cut_interlock')
    units = unique(p['units'])
    require(units and set(units) <= set(run['units']), 'invalid_relationship')
    unit = name(p['unit'])
    point = number(p['position'])
    cutid = name(p['cut'])
    require(unit in units, 'invalid_relationship')
    require(not any(c['open'] and c['run'] == step.obj and c['unit'] == unit and c['position'] == point
                    for _, c in step.rows('cuts')), 'physical_identity_conflict')
    run['open_cuts'].append(cutid)
    run.update(continuity='open', locking=None, weld=None)
    job['cuts'].append(cutid)
    job['status'] = 'cut'
    replacement = p.get('replacement') is True
    step.scope('rail_runs', units)
    step.put('cuts', cutid, step.evidence(run=step.obj, job=jobid, units=units, unit=unit, position=point,
             gap=number(p['gap'], positive=True), open=True, candidate=run['length'], last=step.fact,
             pulls=[], needs_remeasure=False, needs_good_pull=False, weld=None, generation=run['generation'],
             replacement=replacement, replacement_done=False), new=True)
    step.put('rail_jobs', jobid, job)
    step.put('rail_runs', step.obj, run)
    cut_opened(step, units)
    return dict(reasons=['exception_cut'] if abnormal else [], cut=cutid)


def cut_context(step, p, *, opened=True):
    cutid = name(p['cut'])
    state = step.get('cuts', cutid)
    require(state['run'] == step.obj and state['open'] == opened, 'cut_state')
    require(name(p['previous']) == state['last'], 'stale_fact_reference')
    run = step.get('rail_runs', step.obj)
    step.scope('rail_runs', state['units'])
    return cutid, state, run


def pull(step, p):
    cutid, state, run = cut_context(step, p)
    require(not state['needs_remeasure'] and state['generation'] == run['generation'], 'remeasure_required')
    no = number(p['no'], integer=True, positive=True)
    require(no == len(state['pulls']) + 1, 'pull_sequence')
    increment = number(p['delta'])
    length = state['candidate'] + increment
    require(length > 0, 'length_nonpositive')
    gap = number(p['gap'], 0)
    peak = number(p['peak'], 0)
    capability = number(p['capability'], 0)
    reasons = ['peak_force_limit'] if peak > capability else []
    state.update(candidate=length, gap=gap, last=step.fact, needs_remeasure=bool(reasons),
                 needs_good_pull=bool(reasons))
    state['pulls'].append(step.fact)
    step.put('pull_receipts', step.fact, step.evidence(cut=cutid, previous=p['previous'], no=no,
             delta=increment, length=length, gap=gap, temperature=number(p['temperature']),
             device=name(p['device']), peak=peak, capability=capability, reasons=reasons), new=True)
    step.put('cuts', cutid, state)
    check = assessment(run, step.get('rules', run['rules']), length=length)
    return dict(reasons=reasons, length=length, candidate=check)


def remeasure(step, p):
    cutid, state, run = cut_context(step, p)
    require(state['needs_remeasure'] or state['generation'] != run['generation'], 'remeasure_not_required')
    state.update(candidate=number(p['length'], positive=True), gap=number(p['gap'], 0),
                 last=step.fact, needs_remeasure=False, needs_good_pull=True, generation=run['generation'])
    step.put('observations', step.fact, step.evidence(cut=cutid, length=state['candidate'], gap=state['gap'],
             previous=p['previous'], observation=name(p['observation'])), new=True)
    step.put('cuts', cutid, state)


def weld(step, p):
    review = step.request['kind'] == 'review_weld'
    abnormal = step.request['kind'] == 'exception_weld'
    cutid, state, run = cut_context(step, p, opened=not review)
    gap = number(p['gap'], 0)
    length = number(p['length'], positive=True)
    require(type(p['completed']) is bool, 'invalid_input')
    closed = p['completed'] and gap == 0
    reasons = []
    if not closed:
        reasons.append('weld_not_closed')
    if (not state['pulls'] or state['needs_good_pull'] or state['needs_remeasure'] or
            not review and state['last'] != state['pulls'][-1]):
        reasons.append('good_pull_required')
    if state['generation'] != run['generation'] or length != state['candidate']:
        reasons.append('weld_length_mismatch')
    if state.get('replacement') and not state.get('replacement_done'):
        reasons.append('replacement_required')
    if review:
        require(state['weld'] and state['weld']['quality'] == 'review' and name(p['observation']), 'review_not_required')
    if abnormal:
        require(p.get('confirmed') is True, 'unconfirmed_fact')
        reasons.append('exception_weld')
    require(abnormal or not reasons, reasons[0] if reasons else 'weld_failed')
    evidence = step.evidence(cut=cutid, previous=p['previous'], length=length, gap=gap,
                             completed=p['completed'], observation=p.get('observation'),
                             generation=run['generation'], quality='review' if reasons else 'trusted', reasons=reasons)
    step.put('weld_receipts', step.fact, evidence, new=True)
    state.update(weld=evidence, last=step.fact, gap=gap, open=not closed)
    step.put('cuts', cutid, state)
    if closed:
        run['open_cuts'] = [c for c in run['open_cuts'] if c != cutid]
        run['continuity'] = 'open' if run['open_cuts'] else 'continuous'
        run['length'] = length
        run['weld'] = step.fact if not reasons and not run['open_cuts'] else None
        step.put('rail_runs', step.obj, run)
    return dict(reasons=reasons, continuity=run['continuity'])


def lock(step, p):
    run = step.get('rail_runs', step.obj)
    require(not run['open_cuts'], 'open_cut')
    require(run['locking'] is None and run['weld'] and p['weld'] == run['weld'], 'current_weld_required')
    weld = step.get('weld_receipts', run['weld'])
    require(weld['generation'] == run['generation'], 'old_generation')
    # Every still-relevant closure must be resolved before trusting the run.
    cuts = [(ident, c) for ident, c in step.rows('cuts') if c['run'] == step.obj]
    for ident, c in cuts:
        if c['weld'] and c['weld']['quality'] == 'review':
            repaired = any(other['unit'] == c['unit'] and other['position'] == c['position'] and
                           other['weld'] and other['weld']['quality'] == 'trusted' and
                           other['weld']['time'] >= c['weld']['time'] for other_id, other in cuts if other_id != ident)
            require(repaired, 'weld_review_required', ident)
    temp = p['temperature']
    measured = number(temp['time'], 0, integer=True)
    require(weld['time'] <= measured <= step.time, 'temperature_not_current')
    check = assessment(run, step.get('rules', run['rules']), temp)
    require(check['neutral_pass'], 'neutral_limit', check)
    require(check['force_pass'], 'thermal_force_limit', check)
    check['current_lock'] = 'trusted'
    observation = check['temperature']['id']
    step.put('observations', observation, dict(check['temperature'], time=measured, run=step.obj), new=True)
    step.put('lockings', step.fact, step.evidence(run=step.obj, weld=run['weld'], length=run['length'],
             generation=run['generation'], limits=step.get('rules', run['rules']), assessment=check), new=True)
    run.update(locking=step.fact, last_locking=step.fact, last_neutral=check['neutral'])
    if run['active']:
        job = step.get('rail_jobs', run['active'])
        job['status'] = 'complete'
        step.put('rail_jobs', run['active'], job)
        run['active'] = None
    step.scope('rail_runs', run['units'])
    step.put('rail_runs', step.obj, run)
    return dict(assessment=check)


def spare(step, p):
    length = number(p['length'], positive=True)
    state = dict(L0=length, T0=number(p['T0']), a=number(p['a'], positive=True, ratio=True),
                 k=number(p['k'], positive=True), length=length,
                 pieces=[dict(id=step.obj, start=0, end=length, status='available',
                              parent=step.obj, spare=step.obj, installed=None)],
                 observation=step.evidence(observation=name(p['observation'])))
    step.scope('spare_rails')
    step.put('spare_rails', step.obj, state, new=True)


def _declared_remnants(p):
    declared = p.get('remnants', [])
    require(isinstance(declared, list), 'invalid_input')
    result = []
    for item in declared:
        require(isinstance(item, dict), 'invalid_input')
        result.append((name(item['id']), number(item['start']), number(item['end'])))
    return result


def replace(step, p):
    cutid, state, run = cut_context(step, p)
    require(state.get('replacement') and not state.get('replacement_done'), 'replacement_not_planned')
    spare_id = name(p['spare'])
    material = step.get('spare_rails', spare_id)
    # 验收用同一参考温度、同一膨胀系数和刚度的合成轨料。
    require((material['T0'], material['a'], material['k']) == (run['T0'], run['a'], run['k']),
            'invalid_relationship')
    start = number(p['start'])
    end = number(p['end'])
    require(0 <= start < end, 'number_out_of_range')
    removed = number(p['removed'], positive=True)
    pieces = material['pieces']
    host = next((piece for piece in pieces if piece['status'] == 'available' and
                 piece['start'] <= start and end <= piece['end']), None)
    # 重叠（含按余段新编号重报原坐标）一律挡住。
    require(host is not None, 'spare_interval_unavailable', dict(spare=spare_id, start=start, end=end))
    planned = [(ident, left, right) for ident, left, right in _declared_remnants(p)
               if not (left == start and right == end)]
    expected_spans = [(left, right)
                      for left, right in ((host['start'], start), (end, host['end'])) if left < right]
    require([(left, right) for _, left, right in planned] == expected_spans, 'invalid_relationship')
    require(len({ident for ident, _, _ in planned}) == len(planned) and
            all(ident not in {piece['id'] for piece in pieces} for ident, _, _ in planned),
            'duplicate_identity')
    installed_length = end - start
    # 区间长度即装入段在参考温度下的自由长度。
    require(installed_length == number(p['length'], positive=True), 'weld_length_mismatch')
    host.update(status='superseded', superseded_by=step.fact)
    remnants = []
    for (new_id, _, _), (span_left, span_right) in zip(planned, expected_spans):
        piece = dict(id=new_id, start=span_left, end=span_right, status='available',
                     parent=material.get('parent', spare_id), spare=spare_id, installed=None)
        pieces.append(piece)
        remnants.append(piece)
    pieces.append(dict(id=step.fact, start=start, end=end, status='installed',
                       parent=material.get('parent', spare_id), spare=spare_id,
                       installed=dict(run=step.obj, cut=cutid, time=step.time)))
    # 重新锁定与后续候选评估的口径：原参考长度 - 拆下长度 + 装入长度。
    reference = run['L0'] - removed + installed_length
    require(reference > 0, 'length_nonpositive')
    run['L0'] = reference
    run.setdefault('replacements', []).append(step.fact)
    state.update(replacement_done=True, replacement=step.fact, last=step.fact, needs_good_pull=True)
    receipt = step.evidence(run=step.obj, cut=cutid, spare=spare_id, previous=p['previous'],
                            start=start, end=end, removed=removed, installed=installed_length,
                            reference_length=reference,
                            remnants=[dict(id=piece['id'], start=piece['start'], end=piece['end'],
                                           parent=piece['parent']) for piece in remnants],
                            # 现场交接采用安装回执当班发出余段的办法。
                            material_status='remnant_issued')
    step.put('replacements', step.fact, receipt, new=True)
    step.put('spare_rails', spare_id, material)
    step.put('cuts', cutid, state)
    step.scope('spare_rails')
    step.put('rail_runs', step.obj, run)
    return dict(reasons=[], start=start, end=end, removed=removed, installed=installed_length,
                reference_length=reference, material_status='remnant_issued',
                remnants=receipt['remnants'])


def stockin(step, p):
    spare_id = name(p['spare'])
    material = step.get('spare_rails', spare_id)
    start = number(p['start'])
    end = number(p['end'])
    require(0 <= start < end, 'number_out_of_range')
    # 安装回执已按原轨坐标结清余段边界，独立入库不得再生成一份可用料。
    require(not any(piece['start'] < end and start < piece['end'] for piece in material['pieces']),
            'spare_interval_unavailable', dict(spare=spare_id, start=start, end=end))
    piece = dict(id=step.fact, start=start, end=end, status='available',
                 parent=material.get('parent', spare_id), spare=spare_id, installed=None)
    material['pieces'].append(piece)
    step.put('spare_rails', spare_id, material)
    step.scope('spare_rails')
    return dict(piece=dict(id=step.fact, start=start, end=end))


REGISTER = {'run': register, 'job': plan, 'spare': spare}
EXECUTE = {'cancel': cancel, 'cut': cut, 'exception_cut': cut, 'pull': pull, 'remeasure': remeasure,
           'weld': weld, 'exception_weld': weld, 'review_weld': weld, 'lock': lock,
           'replace': replace, 'stockin': stockin}
