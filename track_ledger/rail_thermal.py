from .values import name, number


def neutral(run, length=None):
    if length is None:
        length = run['length']
    return run['T0'] + (length-run['L0']) / run['a'] / run['L0'] * 1000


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
        force = run['k'] * run['L0'] * run['a'] * abs(t-tn) / 1000
        result.update(force=force, force_pass=force <= capability, capability=capability,
                      temperature=dict(id=observation, source=source, device=device, temperature=t))
    return result


def current_assessment(run, candidate):
    if not run['locking']:
        return dict(status=candidate['current_lock'], neutral=None, force=None, force_pass=None)
    return dict(status='trusted', neutral=candidate['neutral'], force=candidate['force'],
                force_pass=candidate['force_pass'])
