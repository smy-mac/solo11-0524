from .geometry import invalidate_dependents
from .scope import lift, open_cuts
from .service import opening
from .values import name, number, pair, require, unique


def cell(step, p):
    unit = step.obj
    step.get('track_units', unit)
    state = opening(step, p, [unit])
    heights = pair(p['heights']) if p.get('heights') is not None else [None, None]
    baseline = p['state']
    require(baseline in ('ready', 'unknown') and (baseline != 'ready' or None not in heights), 'invalid_opening')
    step.scope('sleeper_cells', [unit])
    step.put('sleeper_cells', unit, dict(state, unit=unit, heights=heights, generation=0, active=None,
                                        geometry={'status': 'pass' if baseline == 'ready' else 'unknown',
                                                  'survey': None}), new=True)


def bin_open(step, p):
    units = unique(p['units'])
    state = opening(step, p, units)
    capacity = number(p['capacity'], 0)
    balance = number(p['balance'], 0)
    require(p['state'] == 'available' and balance <= capacity, 'invalid_opening')
    step.scope('ballast_bins')
    step.put('ballast_bins', step.obj, dict(state, units=units, capacity=capacity,
                                            initial_balance=balance, balance=balance, pending={}), new=True)


def job(step, p):
    unit = name(p['unit'])
    state = step.get('sleeper_cells', unit)
    require(state['active'] is None, 'active_job')
    step.scope('bed_jobs', [unit])
    step.put('bed_jobs', step.obj, dict(unit=unit, l=number(p['l'], positive=True),
                w=number(p['w'], positive=True), f=number(p['f'], positive=True, ratio=True),
                target=number(p['target_no'], integer=True, positive=True), passes=[], status='active',
                recovery=None), new=True)
    state['active'] = step.obj
    step.put('sleeper_cells', unit, state)


def set_status(step, _):
    work = step.get('bed_jobs', step.obj)
    action = step.request['kind']
    require(work['status'] in ('active', 'paused', 'blocked'), 'terminal_job')
    state = step.get('sleeper_cells', work['unit'])
    step.scope('bed_jobs', [work['unit']])
    if action == 'cancel':
        work['status'] = 'cancelled'
        state['active'] = None
        step.put('sleeper_cells', work['unit'], state)
    elif action == 'pause':
        require(work['status'] == 'active', 'job_not_active')
        work['status'] = 'paused'
    else:
        require(work['status'] in ('paused', 'blocked'), 'job_not_paused')
        require(not open_cuts(step, [work['unit']]), 'open_cut')
        if work['recovery']:
            binid = work['recovery']['bin']
            require(not step.get('ballast_bins', binid)['pending'], 'unreconciled_ballast')
            require(state['geometry']['status'] == 'pass' and state['geometry']['survey'], 'base_not_ready')
            name(step.payload['review'])
        if len(work['passes']) == work['target']:
            work['status'] = 'complete'
            state['active'] = None
            step.put('sleeper_cells', work['unit'], state)
        else:
            work['status'] = 'active'
        if work['recovery']:
            work['review'] = step.payload['review']
        work['recovery'] = None
    step.put('bed_jobs', step.obj, work)


def tamp(step, p):
    abnormal = step.request['kind'] == 'exception_pass'
    work = step.get('bed_jobs', step.obj)
    unit = work['unit']
    state = step.get('sleeper_cells', unit)
    limits = step.get('rules', state['rules'])
    binid = name(p['bin'])
    ballast = step.get('ballast_bins', binid)
    require(unit in ballast['units'], 'invalid_relationship')
    require(state['active'] == step.obj and work['status'] in ('active', 'paused', 'blocked'), 'job_not_active')
    no = number(p['no'], integer=True, positive=True)
    require(no == len(work['passes']) + 1 and no <= work['target'], 'pass_sequence')
    h = number(p['h'], 0)
    force = number(p['force'], 0)
    side = p['side']
    require(side in ('left', 'right'), 'invalid_side')
    index = ('left', 'right').index(side)
    volume = work['l'] * work['w'] * h * work['f'] / 1000
    reasons = []
    if open_cuts(step, [unit]):
        reasons.append('open_cut')
    if work['status'] != 'active':
        reasons.append('job_not_active')
    if h > limits['max_lift']:
        reasons.append('lift_limit')
    if ballast['pending']:
        reasons.append('unreconciled_ballast')
    if volume > ballast['balance']:
        reasons.append('insufficient_ballast')
    require(abnormal or not reasons, reasons[0] if reasons else 'precheck')
    if abnormal:
        require(p.get('confirmed') is True and p.get('unit') == unit, 'unconfirmed_fact')
        declared = number(p['amount'], 0)
        verified = number(p['verified_amount'], 0)
        require(verified <= declared and verified <= ballast['balance'] and
                (not ballast['pending'] or verified == 0), 'unverified_ballast')
        height = number(p['height'])
        reasons.append('exception_pass')
    else:
        require(state['heights'][index] is not None, 'height_unknown')
        height = state['heights'][index] + h
        declared = verified = volume
    if not limits['force_min'] <= force <= limits['force_max']:
        reasons.append('force_limit')
    step.scope('bed_jobs', [unit])
    step.scopes.add(f'ballast_bins/{binid}')
    ballast['balance'] -= verified
    if verified < declared:
        ballast['pending'][step.fact] = declared - verified
    step.put('ballast_bins', binid, ballast)
    step.put('ballast_entries', step.fact, step.evidence(bin=binid, job=step.obj, debit=verified,
             pending=declared-verified, balance=ballast['balance']), new=True)
    state['heights'][index] = height
    state['generation'] += 1
    state['geometry'] = dict(status='unknown', reasons=['new_pass'], survey=None)
    work['passes'].append(step.fact)
    if reasons:
        work['status'] = 'blocked'
        work['recovery'] = dict(bin=binid, fact=step.fact)
    elif no == work['target']:
        work['status'] = 'complete'
        state['active'] = None
    step.put('tamping_passes', step.fact, step.evidence(job=step.obj, unit=unit, no=no, side=side,
             h=h, height=height, force=force, bin=binid, calculated=volume, declared=declared,
             debit=verified, reasons=reasons), new=True)
    step.put('bed_jobs', step.obj, work)
    step.put('sleeper_cells', unit, state)
    invalidate_dependents(step, unit)
    lift(step, unit, h)
    return dict(reasons=reasons, debit=verified, balance=ballast['balance'], heights=state['heights'])


def reconcile(step, p):
    ballast = step.get('ballast_bins', step.obj)
    credit = number(p['amount'], 0)
    mode = p['method']
    require(mode in ('replenishment', 'verified_stock'), 'invalid_reconciliation')
    name(p['observation'])
    pending_id = name(p['pending'])
    require(pending_id in ballast['pending'], 'unknown_pending')
    amount = ballast['pending'][pending_id]
    available = ballast['balance'] + credit if mode == 'replenishment' else credit
    require(amount <= available <= ballast['capacity'], 'reconciliation_balance')
    before = ballast['balance']
    ballast['balance'] = available - amount
    del ballast['pending'][pending_id]
    step.scope('ballast_bins')
    step.put('ballast_bins', step.obj, ballast)
    step.put('ballast_entries', step.fact, step.evidence(bin=step.obj, credit=available-before,
             debit=amount, reconciles=pending_id, method=mode, observation=p['observation'],
             balance=ballast['balance']), new=True)


REGISTER = {'cell': cell, 'bin': bin_open, 'job': job}
EXECUTE = {'pass': tamp, 'exception_pass': tamp, 'pause': set_status, 'cancel': set_status,
           'resume': set_status, 'reconcile': reconcile}
