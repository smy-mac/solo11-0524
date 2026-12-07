"""焊前续办核定（pre-weld continuation certification）。

交班时登记本班温区闭区间、保证锁定能力和有限张拉伸工法票；从一个仍开着的
切口申请核定，按仓内精确数值（Fraction）枚举沿同一组工法票的可行续办路线，
给出“既拉得到、又能在整个交班温区内通过原有中性温度与力限判断”的长度并集，
并按选定的默认签发办法挑出本次获准执行的路线。

温区只用于焊前核定；焊后锁定仍走 ``rail.lock`` 当时具名测温的原判断。
"""

from fractions import Fraction

from .rail_thermal import (length_covers_zone, length_for_neutral, neutral,
                           zone_lockable_interval, zone_min_margin)
from .values import Rejected, name, number, require

FAST = 'fast'      # 先保最少实遍，同遍数取温区两端最小余量最大
MARGIN = 'margin'  # 先保最大最小余量，再用最少遍数达到
POLICIES = (FAST, MARGIN)


def parse_interval(value, *, code='invalid_pair'):
    require(isinstance(value, list) and len(value) == 2, code)
    lo = number(value[0])
    hi = number(value[1])
    require(lo <= hi, 'invalid_range')
    return lo, hi


def parse_shift(p):
    zone_lo, zone_hi = parse_interval(p['zone'])
    capability = number(p['capability'], 0)
    tickets = parse_tickets(p['tickets'])
    return [zone_lo, zone_hi], capability, tickets


def parse_tickets(raw):
    require(isinstance(raw, list) and raw, 'invalid_input')
    tickets = []
    seen = set()
    for row in raw:
        require(isinstance(row, dict), 'invalid_input')
        tid = name(row.get('id'))
        require(tid not in seen, 'duplicate_relationship', tid)
        seen.add(tid)
        gap_from = number(row['gap_from'], 0)
        gap_to = number(row['gap_to'], 0)
        delta_min, delta_max = parse_interval(row['delta'])
        tickets.append(dict(id=tid, gap_from=gap_from, gap_to=gap_to,
                            delta_min=delta_min, delta_max=delta_max))
    return tickets


def chain_routes(tickets, base_gap):
    """All ordered, ticket-once chains starting at ``base_gap`` and ending at a
    ticket whose completion gap is zero.  Gap transitions must match exactly."""
    by_entry = {}
    for ticket in tickets:
        by_entry.setdefault(ticket['gap_from'], []).append(ticket)
    routes = []

    def walk(gap, used, chain):
        for ticket in by_entry.get(gap, ()):
            if ticket['id'] in used:
                continue
            nxt = chain + [ticket]
            if ticket['gap_to'] == 0:
                routes.append(nxt)
            else:
                walk(ticket['gap_to'], used | {ticket['id']}, nxt)

    walk(base_gap, frozenset(), [])
    return routes


def route_length_interval(base_length, route):
    lo = base_length + sum((t['delta_min'] for t in route), Fraction(0))
    hi = base_length + sum((t['delta_max'] for t in route), Fraction(0))
    return lo, hi


def best_endpoint(run, zone, capability, segment):
    """Point of ``segment`` maximizing the zone-end minimum force margin.

    The margin is a concave tent in neutral temperature peaking at the zone
    midpoint, so the optimum is the projection of that midpoint onto the
    segment's neutral-temperature interval.
    """
    lo, hi = segment
    tn_lo = neutral(run, lo)
    tn_hi = neutral(run, hi)
    ideal_tn = (zone[0] + zone[1]) / 2
    best_tn = min(max(ideal_tn, tn_lo), tn_hi)
    target = length_for_neutral(run, best_tn)
    margin = zone_min_margin(run, zone, capability, target)
    return target, margin


def merge_segments(segments):
    ordered = sorted(segments, key=lambda seg: seg[0])
    merged = []
    for lo, hi in ordered:
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def route_key(route):
    return tuple(t['id'] for t in route)


def select_issuance(evaluations, policy):
    if policy == FAST:
        return min(evaluations, key=lambda e: (e['passes'], -e['margin'],
                                               route_key(e['route']), e['target']))
    return min(evaluations, key=lambda e: (-e['margin'], e['passes'],
                                           route_key(e['route']), e['target']))


def planned_deltas(base_length, target, route):
    """Stable concrete delta allocation shown on the approved route.

    Every step starts at its lower bound; the remaining required increment is
    filled into steps from the last one backwards up to their upper bounds.
    The target lies inside the route's summed interval, so this exhausts the
    remainder exactly.
    """
    deltas = [t['delta_min'] for t in route]
    extra = target - base_length - sum(deltas, Fraction(0))
    for i in range(len(route) - 1, -1, -1):
        room = route[i]['delta_max'] - deltas[i]
        take = min(extra, room)
        deltas[i] += take
        extra -= take
    require(extra == 0, 'continuation_plan_infeasible')
    return deltas


def assess_continuation(run, rules, plan, base_length, base_gap, used_ticket_ids=()):
    zone = plan['zone']
    capability = plan['capability']
    used = set(used_ticket_ids)
    tickets = [t for t in plan['tickets'] if t['id'] not in used]
    zone_interval = zone_lockable_interval(run, rules, zone, capability)

    evaluations = []
    first_steps = []
    for route in chain_routes(tickets, base_gap):
        reach_lo, reach_hi = route_length_interval(base_length, route)
        if zone_interval is None:
            continue
        seg_lo = max(reach_lo, zone_interval[0])
        seg_hi = min(reach_hi, zone_interval[1])
        if seg_lo > seg_hi:
            continue
        segment = (seg_lo, seg_hi)
        target, margin = best_endpoint(run, zone, capability, segment)
        evaluations.append(dict(route=route, passes=len(route), segment=segment,
                                reachable=(reach_lo, reach_hi), target=target,
                                margin=margin))
        first = route[0]
        first_steps.append(dict(
            ticket=first['id'], gap_from=first['gap_from'], gap_to=first['gap_to'],
            delta_min=first['delta_min'], delta_max=first['delta_max'],
            passes=len(route),
            endpoints=[dict(lo=seg_lo, hi=seg_hi)]))

    union = merge_segments([e['segment'] for e in evaluations])
    return dict(zone_interval=zone_interval, evaluations=evaluations,
                union=union, first_steps=first_steps)


def active_cert_for_cut(step, cutid):
    found = [(cid, cert) for cid, cert in step.rows('continuation_certs')
             if cert.get('cut') == cutid and cert.get('status') == 'active']
    return found[-1] if found else (None, None)


def used_ticket_ids(step, cutid):
    return {receipt.get('ticket') for _, receipt in step.rows('pull_receipts')
            if receipt.get('cut') == cutid and receipt.get('ticket')}


def segment_view(segment):
    return dict(lo=segment[0], hi=segment[1])


def issuance_view(assessment, policy, base_length):
    chosen = select_issuance(assessment['evaluations'], policy)
    deltas = planned_deltas(base_length, chosen['target'], chosen['route'])
    route_view = [dict(id=ticket['id'], gap_from=ticket['gap_from'],
                      gap_to=ticket['gap_to'], delta_min=ticket['delta_min'],
                      delta_max=ticket['delta_max'], planned_delta=delta)
                 for ticket, delta in zip(chosen['route'], deltas)]
    return dict(policy=policy, passes=chosen['passes'], target=chosen['target'],
                min_margin=chosen['margin'], segment=segment_view(chosen['segment']),
                route=route_view)


def register_shift(step, p):
    step.get('topologies', name(p['topology']))
    step.get('rules', name(p['rules']))
    zone, capability, tickets = parse_shift(p)
    observation = name(p.get('observation'))
    plan = dict(topology=p['topology'], rules=p['rules'], observation=observation,
                zone=zone, capability=capability, tickets=tickets)
    step.scope('continuation_shifts')
    step.put('continuation_shifts', step.obj, plan, new=True)
    return dict(shift=step.obj, zone=zone, capability=capability,
                tickets=[t['id'] for t in tickets])


def certify(step, p):
    runid = step.obj
    run = step.get('rail_runs', runid)
    cutid = name(p['cut'])
    cut = step.get('cuts', cutid)
    require(cut['run'] == runid and cut['open'] is True, 'cut_state')
    planid = name(p['plan'])
    plan = step.get('continuation_shifts', planid)
    policy = p.get('policy', FAST)
    require(policy in POLICIES, 'invalid_input')

    # 仅对一个钢轨段只有一个开口的普通作业启用。
    open_cuts = [(cid, state) for cid, state in step.rows('cuts')
                 if state['run'] == runid and state['open']]
    require(len(open_cuts) == 1 and open_cuts[0][0] == cutid,
            'continuation_single_open')
    require(active_cert_for_cut(step, cutid)[0] is None,
            'continuation_already_active')

    rules = step.get('rules', run['rules'])
    assessment = assess_continuation(run, rules, plan, cut['candidate'], cut['gap'],
                                     used_ticket_ids(step, cutid))
    if not assessment['evaluations']:
        raise Rejected('no_issuable_method', dict(
            union=[segment_view(seg) for seg in assessment['union']]))

    issuance = issuance_view(assessment, policy, cut['candidate'])
    # 两种签发取向都在回执中列清；真正获准并约束后续拉/焊的是本次选定的 policy。
    choices = {name: issuance_view(assessment, name, cut['candidate']) for name in POLICIES}
    certid = name(p['cert'])
    cert = dict(run=runid, cut=cutid, plan=planid, policy=policy, status='active',
                generation=run['generation'],
                base=dict(length=cut['candidate'], gap=cut['gap']),
                zone=list(plan['zone']), capability=plan['capability'],
                zone_lockable=segment_view(assessment['zone_interval']),
                union=[segment_view(seg) for seg in assessment['union']],
                first_steps=assessment['first_steps'],
                choices=choices, issuance=issuance,
                steps=[], used_tickets=[])
    step.put('continuation_certs', certid, cert, new=True)
    step.scope('rail_runs', run['units'])
    return dict(certificate=certid, policy=policy,
                base=dict(length=cut['candidate'], gap=cut['gap']),
                zone=list(plan['zone']), capability=plan['capability'],
                reachable_union=[segment_view(seg) for seg in assessment['union']],
                zone_lockable=segment_view(assessment['zone_interval']),
                first_steps=assessment['first_steps'],
                choices=choices, issuance=issuance)


def gate_pull(step, cutid, state, ticket_id, delta, gap):
    """Validate one ordinary pull against the active approved route.

    Returns ``(certid, cert)`` for a certified pull, or ``(None, None)`` for a
    ticket-less pull when no certification is active (original behavior).
    Raises Rejected without mutating anything when the pass is not the one
    the crew may actually perform now.
    """
    certid, cert = active_cert_for_cut(step, cutid)
    if ticket_id is None:
        require(cert is None, 'certified_route_required')
        return None, None
    ticket_id = name(ticket_id)
    require(cert is not None, 'continuation_not_active')
    route = cert['issuance']['route']
    done = len(cert['steps'])
    require(done < len(route), 'continuation_route_complete')
    expected = route[done]
    require(ticket_id == expected['id'], 'continuation_ticket_mismatch',
            dict(step=done + 1, expected_ticket=expected['id'], actual_ticket=ticket_id))
    require(state['gap'] == expected['gap_from'], 'continuation_gap_mismatch',
            dict(current_gap=state['gap'], required_entry_gap=expected['gap_from']))
    require(gap == expected['gap_to'], 'continuation_end_gap_mismatch',
            dict(reported_gap=gap, required_completion_gap=expected['gap_to']))
    require(expected['delta_min'] <= delta <= expected['delta_max'],
            'continuation_delta_out_of_range',
            dict(delta=delta, delta_min=expected['delta_min'], delta_max=expected['delta_max']))
    new_length = state['candidate'] + delta
    remaining = route[done + 1:]
    if remaining:
        sum_lo = sum((t['delta_min'] for t in remaining), Fraction(0))
        sum_hi = sum((t['delta_max'] for t in remaining), Fraction(0))
        reach_lo, reach_hi = new_length + sum_lo, new_length + sum_hi
        zone = cert['zone_lockable']
        require(max(reach_lo, zone['lo']) <= min(reach_hi, zone['hi']),
                'continuation_route_stranded',
                dict(after_this_pass=[reach_lo, reach_hi], zone_lockable=zone))
    else:
        segment = cert['issuance']['segment']
        require(segment['lo'] <= new_length <= segment['hi'],
                'continuation_endpoint_unauthorized',
                dict(length=new_length, authorized=segment))
    return certid, cert


def gate_weld(step, cutid, state, run, length, reasons):
    """Independent weld-entry check: the current actual position must deliver
    the approved weld.  Appends a reason code for ordinary ``weld`` calls;
    returns ``(certid, cert)`` for an active certification (or ``(None, None)``
    on the original uncertified path) so the caller can close it out."""
    if step.request['kind'] != 'weld':
        return None, None
    certid, cert = active_cert_for_cut(step, cutid)
    if cert is None:
        return None, None
    route = cert['issuance']['route']
    if len(cert['steps']) != len(route):
        reasons.append('continuation_route_open')
        return certid, cert
    if state['gap'] != 0:
        reasons.append('continuation_gap_open')
    segment = cert['issuance']['segment']
    if not (segment['lo'] <= length <= segment['hi']):
        reasons.append('continuation_endpoint_unauthorized')
    rules = step.get('rules', run['rules'])
    if not length_covers_zone(run, rules, cert['zone'], cert['capability'], length):
        reasons.append('continuation_zone_failed')
    return certid, cert
