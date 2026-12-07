from .values import name, number


def neutral(run, length=None):
    if length is None:
        length = run['length']
    return run['T0'] + (length-run['L0']) / run['a'] / run['L0'] * 1000


def force_coefficient(run):
    # force = coefficient * |temperature - neutral|, mirroring assessment().
    return run['k'] * run['L0'] * run['a'] / 1000


def length_for_neutral(run, tn):
    # Inverse of neutral(): neutral is strictly increasing in length.
    return run['L0'] + (tn-run['T0']) * run['a'] * run['L0'] / 1000


def zone_lockable_interval(run, rules, zone, capability):
    """Closed length interval passing the original neutral and force checks at
    every temperature of the closed shift zone [zone[0], zone[1]].

    Returns ``(length_lo, length_hi)`` with exact Fraction endpoints, or
    ``None`` when no length can cover the whole zone with the guaranteed
    capability (including a zone wider than the device radius).
    """
    zone_lo, zone_hi = zone
    radius = capability / force_coefficient(run)
    tn_lo = max(rules['neutral_min'], zone_hi - radius)
    tn_hi = min(rules['neutral_max'], zone_lo + radius)
    if tn_lo > tn_hi:
        return None
    return length_for_neutral(run, tn_lo), length_for_neutral(run, tn_hi)


def zone_min_margin(run, zone, capability, length):
    """Minimum force-limit margin (capability minus peak force) over the zone
    ends; the force is convex in temperature so an endpoint of the zone is
    always the worst case."""
    tn = neutral(run, length)
    peak_force = force_coefficient(run) * max(abs(zone[0]-tn), abs(zone[1]-tn))
    return capability - peak_force


def length_covers_zone(run, rules, zone, capability, length):
    interval = zone_lockable_interval(run, rules, zone, capability)
    return interval is not None and interval[0] <= length <= interval[1]


def assessment(run, rules, temperature=None, length=None):
    tn = neutral(run, length)
    previous = run['last_neutral']
    result = dict(neutral=tn, neutral_pass=rules['neutral_min'] <= tn <= rules['neutral_max'],
                  difference=tn-previous if previous is not None else None,
                  current_lock='trusted' if run['locking'] else ('review' if previous is not None else 'unknown'),
                  force=None, force_pass=None, basis='current_geometry')
    if temperature is not None:
        observation = name(temperature['id'])
        source = name(temperature['source'])
        t = number(temperature['temperature'])
        capability = number(temperature['capability'], 0)
        device = name(temperature['device'])
        force = force_coefficient(run) * abs(t-tn)
        result.update(force=force, force_pass=force <= capability, capability=capability,
                      temperature=dict(id=observation, source=source, device=device, temperature=t))
    return result


def current_assessment(run, candidate):
    if not run['locking']:
        return dict(status=candidate['current_lock'], neutral=None, force=None, force_pass=None)
    return dict(status='trusted', neutral=candidate['neutral'], force=candidate['force'],
                force_pass=candidate['force_pass'])
