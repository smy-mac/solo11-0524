from .storage import EVIDENCE_TABLES, apply, audit, historical_row, query, versions
from .values import Rejected, load, require

FIXTURES = tuple(f'{system}-{outcome}' for system in ('bed', 'rail', 'turnout')
                 for outcome in ('normal', 'denied', 'recovered'))


class Scenario:
    def __init__(self, db):
        self.db = db
        self.time = db.execute('SELECT COALESCE(MAX(time),0) FROM timeline').fetchone()[0]
        self.count = db.execute('SELECT COALESCE(MAX(seq),0) FROM requests').fetchone()[0]
        self.log = []

    def send(self, system, kind, obj, payload, *, register=False, fact=None, code=None, status='success', duration=1):
        self.count += 1
        self.time += duration
        request = dict(kind=kind, object=obj, payload=payload, key=f'request-{self.count}',
                       time=self.time, expected=versions(self.db))
        if fact:
            request.update(fact_id=fact, source=f'synthetic-{system}')
        mode = 'register' if register else 'execute'
        result = apply(self.db, system, mode, request)
        if result['status'] != ('denied' if code else status) or code and result['code'] != code:
            raise RuntimeError(f'{system}/{kind} {obj}: {result!r}')
        evidence = {}
        if result['status'] in ('success', 'blocked'):
            for ref in result['affected']:
                table, _, ident = ref.partition('/')
                if table in EVIDENCE_TABLES[system]:
                    row = historical_row(self.db, table, ident, result['seq'])
                    if row:
                        evidence[ref] = load(row[1])
        self.log.append(dict(system=system, mode=mode, request=request, receipt=result,
                             evidence=evidence, state=self.state(system, obj, optional=True)))
        return result

    def state(self, system, obj, optional=False):
        try:
            return query(self.db, system, obj)['state']
        except Rejected:
            if not optional:
                raise
            return None

    def setup(self, *, bed=False, rail=False, turnout=False, control=False, balance=10000):
        system = 'bed' if bed else ('rail' if rail else 'turnout')
        units = [dict(id='p', km=0, tracks=['left', 'right'], next='u'),
                 dict(id='u', km=1000, tracks=['left', 'right'], prev='p', next='q'),
                 dict(id='q', km=2000, tracks=['left', 'right'], prev='u')]
        if control:
            units.append(dict(id='x', km=3000, tracks=['left', 'right']))
        rails = {'r': {'u': 1}} if rail else {}
        if control:
            rails['rx'] = {'x': 1}
        turnouts = {'t': {'units': ['u'], 'bases': ['u']}} if turnout else {}
        self.send(system, 'topology', 'line-v1', dict(units=units, rails=rails, turnouts=turnouts), register=True)
        self.send(system, 'rules', 'synthetic-v1', {}, register=True)
        if bed:
            for unit in ['p', 'u', 'q'] + (['x'] if control else []):
                self.open('bed', 'cell', unit, state='ready', heights=[1000, 1002])
            self.open('bed', 'bin', 'bin', state='available', units=['u'], capacity=10000, balance=balance)
        if rail:
            for run in rails:
                self.open('rail', 'run', run, state='continuous_locked', L0=100000, T0=20000,
                          units=['x' if run == 'rx' else 'u'], a=dict(numerator=1, denominator=100000), k=1000, length=100000)
        if turnout:
            self.open('turnout', 'turnout', 't', state='A', units=['u'], travel=[80, 80], baseline_ready=True,
                      baseline_rail=True)

    def open(self, system, kind, obj, **payload):
        self.send(system, kind, obj, dict(payload, topology='line-v1', rules='synthetic-v1',
                  observation=f'opening-observation-{obj}'), register=True, fact=f'opening-{obj}')

    def bed_job(self, target=2):
        self.send('bed', 'job', 'work', dict(unit='u', l=600, w=240, f=dict(numerator=3, denominator=2),
                  target_no=target), register=True)

    def tamp(self, no=1, h=8, **outcome):
        return self.send('bed', 'pass', 'work', dict(bin='bin', no=no, h=h, side='left', force=50),
                         fact=f'pass-{no}', **outcome)

    def survey(self, label, center=(1006, 1003), *, missing=False, status='success'):
        points = [dict(unit=unit, heights=list(height), generation=self.state('bed', unit)['generation'])
                  for unit, height in [('p', (1000, 1002)), ('u', center), ('q', (1000, 1002))]
                  if unit != 'q' or not missing]
        return self.send('bed', 'survey', 'u', dict(points=points), fact=label, status=status)

    def open_cut(self):
        self.send('rail', 'job', 'release', dict(run='r'), register=True)
        self.send('rail', 'cut', 'r', dict(job='release', units=['u'], unit='u', position=1000,
                  cut='cut', gap=5), fact='saw')

    def pull(self, delta, *, peak=10, capability=100, previous='saw', no=1, status='success'):
        return self.send('rail', 'pull', 'r', dict(cut='cut', previous=previous, no=no, delta=delta,
                         gap=1, temperature=20000, peak=peak, capability=capability, device='puller'),
                         fact=f'pull-{no}', status=status)

    def weld(self, length, previous='pull-1'):
        self.send('rail', 'weld', 'r', dict(cut='cut', previous=previous, gap=0, completed=True,
                  length=length), fact='weld')

    def lock(self, capability=8000, **outcome):
        return self.send('rail', 'lock', 'r', dict(weld='weld', temperature=dict(id='thermal-now',
                         source='thermometer', device='puller', temperature=20000, capability=capability,
                         time=self.time)), fact='lock', **outcome)

    def start(self, ident='out', target='B', purpose='normal', **outcome):
        self.send('turnout', 'start', 't', dict(conversion=ident, target=target, purpose=purpose), **outcome)

    def segment(self, ident, before, after, *, thrust=50, no=1, returning=False, status='success'):
        label = f'{ident}-{"return" if returning else "segment"}-{no}'
        self.send('turnout', 'return_segment' if returning else 'segment', 't', dict(conversion=ident,
                  generation=self.state('turnout', 't')['generation'], start=self.time, no=no,
                  **{'from': [before, before], 'to': [after, after]}, power=40, thrust=thrust),
                  fact=label, status=status, duration=2)
        return label

    def return_to_origin(self, ident='out'):
        gen = self.state('turnout', 't')['generation']
        self.send('turnout', 'begin_return', 't', dict(conversion=ident))
        self.segment(ident, 35, 0, returning=True)
        self.send('turnout', 'confirm_return', 't', dict(conversion=ident, generation=gen,
                  positions=[0, 0], observation='return-end'), fact='return-end')

    def witness(self, label, arrival, *, gap=2, direction='B', generation=None, **outcome):
        gen = self.state('turnout', 't')['generation'] if generation is None else generation
        def proof(role, **data):
            return dict(id=f'{label}-{role}', source=role, time=self.time, generation=gen, arrival=arrival, **data)
        self.send('turnout', 'witness', 't', dict(generation=gen, arrival=arrival,
                  gaps=[proof('gauge-a', gap=2), proof('gauge-b', gap=gap)],
                  mechanical=proof('mechanical', direction=direction), contact=proof('contact', direction=direction)),
                  fact=label, **outcome)


def fixture(db, name):
    require(name in FIXTURES, 'unknown_fixture', name)
    require(not versions(db), 'fixture_requires_empty_database')
    system, outcome = name.split('-')
    s = Scenario(db)
    s.setup(**{system: True})
    if system == 'bed':
        s.bed_job()
        if outcome == 'normal':
            s.tamp()
            s.survey('good-survey')
        else:
            s.tamp(h=9, code='lift_limit')
            s.tamp()
            s.survey('bad-survey', center=(1008, 1002), status='blocked')
            if outcome == 'recovered':
                s.survey('missing-survey', missing=True, status='blocked')
                s.survey('good-survey')
    elif system == 'rail':
        s.open_cut()
        if outcome == 'recovered':
            s.pull(8, peak=101, status='blocked')
            s.send('rail', 'remeasure', 'r', dict(cut='cut', previous='pull-1', length=100008,
                   gap=1, observation='fresh-gap'), fact='fresh-gap')
            s.pull(0, previous='fresh-gap', no=2)
            s.weld(100008, 'pull-2')
            s.lock(7999, code='thermal_force_limit')
            s.lock()
        elif outcome == 'denied':
            s.pull(15)
            s.weld(100015)
            s.lock(code='neutral_limit')
        else:
            s.pull(8)
            s.weld(100008)
            s.lock()
    else:
        s.start()
        if outcome == 'normal':
            arrival = s.segment('out', 0, 80)
            s.witness('lock-out', arrival)
        else:
            s.segment('out', 0, 35, thrust=101, status='blocked')
            s.send('turnout', 'cancel', 't', dict(conversion='out'))
            s.start('premature', code='not_at_origin')
            if outcome == 'recovered':
                s.return_to_origin()
                s.start('retry')
                arrival = s.segment('retry', 0, 80)
                s.witness('bad-lock', arrival, gap=3, status='blocked')
                s.witness('good-lock', arrival)
    return dict(status='success', fixture=name, steps=s.log, audit=audit(db))


def demo_case(db, case):
    s = Scenario(db)
    s.setup(bed=True, rail=True, turnout=True, control=True)
    control = (query(db, 'bed', 'x'), query(db, 'rail', 'rx'))
    if case == 1:
        s.bed_job()
        require(s.tamp()['debit'] == 1728, 'demo_mismatch')
        require(query(db, 'rail', 'r')['candidate']['neutral'] == 28000, 'demo_mismatch')
        s.start(code='rail_unlocked')
        s.survey('bad-survey', center=(1008, 1002), status='blocked')
        s.survey('good-survey')
        s.open_cut()
        s.pull(0)
        s.weld(100008)
        s.lock(7999, code='thermal_force_limit')
        s.lock()
        s.start()
        s.witness('end-lock', s.segment('out', 0, 80))
    elif case == 2:
        s.start('initial')
        s.witness('initial-lock', s.segment('initial', 0, 80))
        s.start('initial-back', target='A')
        s.witness('initial-lock-a', s.segment('initial-back', 80, 0), direction='A')
        s.start()
        s.segment('out', 0, 35, thrust=101, status='blocked')
        s.start('premature', code='not_at_origin')
        s.send('turnout', 'rectify', 't', dict(generation=0, method='base_move', affects_bed=True), fact='base-move')
        s.witness('old-witness', 'initial-back-segment-1', generation=0, direction='A', code='old_generation')
        s.survey('missing-back-point', missing=True, status='blocked')
        s.send('turnout', 'begin_return', 't', dict(conversion='out'), code='base_not_ready')
        s.survey('complete-round')
        s.send('turnout', 'observe', 't', dict(generation=1, positions=[35, 35], observation='both-blades'), fact='position-35')
        s.return_to_origin()
        s.start('validation-out', purpose='validation')
        s.segment('validation-out', 0, 80)
        s.start('validation-back', target='A', purpose='validation')
        arrival = s.segment('validation-back', 80, 0)
        s.witness('bad-lock', arrival, gap=3, direction='A', status='blocked')
        s.witness('end-lock', arrival, direction='A')
    else:
        s.bed_job(target=3)
        s.tamp()
        s.survey('first-round')
        s.send('bed', 'pause', 'work', {})
        s.open_cut()
        s.tamp(2, 1, code='open_cut')
        s.send('rail', 'cancel', 'release', {})
        s.send('bed', 'resume', 'work', {}, code='open_cut')
        s.pull(0)
        s.weld(100008)
        s.lock()
        s.send('bed', 'resume', 'work', {})
        s.tamp(2, 1)
        s.survey('second-round')
        require(s.state('bed', 'bin')['balance'] == 8056, 'demo_mismatch')
        s.send('bed', 'exception_pass', 'work', dict(bin='bin', no=3, h=9, force=50, side='left',
               confirmed=True, unit='u', height=1015, amount=1944, verified_amount=1944),
               fact='actual-over-limit', status='blocked')
    require([item['state'] for item in control] == [s.state('bed', 'x'), s.state('rail', 'rx')], 'demo_control_changed')
    require(audit(db)['status'] == 'verified', 'demo_audit_failed')
    return dict(case=case, steps=s.log)


def demo(db):
    from contextlib import closing
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from .storage import connect, initialize

    require(not versions(db), 'fixture_requires_empty_database')
    # Compose the three isolated case streams into a single fixed topology.
    sources = []
    with TemporaryDirectory() as directory:
        for case in (1, 2, 3):
            with closing(connect(Path(directory) / f'{case}.db')) as isolated:
                initialize(isolated)
                sources.append(demo_case(isolated, case))

    def prefix(case, value):
        return f'{case}/{value}'

    units, rails, turnouts = [], {}, {}
    for source in sources:
        case = source['case']
        top = source['steps'][0]['request']['payload']
        for unit in top['units']:
            units.append(dict(unit, id=prefix(case, unit['id']), km=unit['km']+case*10000,
                              prev=prefix(case, unit['prev']) if unit.get('prev') else None,
                              next=prefix(case, unit['next']) if unit.get('next') else None))
        for run, coeffs in top['rails'].items():
            rails[prefix(case, run)] = {prefix(case, unit): c for unit, c in coeffs.items()}
        for turnout, mapping in top['turnouts'].items():
            turnouts[prefix(case, turnout)] = {field: [prefix(case, unit) for unit in ids]
                                               for field, ids in mapping.items()}
    target = Scenario(db)
    target.send('bed', 'topology', 'line-v1', dict(units=units, rails=rails, turnouts=turnouts), register=True)
    target.send('bed', 'rules', 'synthetic-v1', {}, register=True)
    start = len(target.log)
    cases = []
    id_fields = {'unit', 'cut', 'job', 'run', 'bin', 'previous', 'weld', 'conversion', 'arrival', 'id'}

    for source in sources:
        case = source['case']
        offset = target.time

        def rename(payload):
            output = {}
            for key, value in payload.items():
                if key in id_fields:
                    output[key] = prefix(case, value)
                elif key == 'units':
                    output[key] = [prefix(case, unit) for unit in value]
                elif key in ('start', 'time'):
                    output[key] = offset + value
                elif isinstance(value, dict) and key != 'a' and key != 'f':
                    output[key] = rename(value)
                elif isinstance(value, list):
                    output[key] = [rename(item) if isinstance(item, dict) else item for item in value]
                else:
                    output[key] = value
            return output

        for step in source['steps'][2:]:
            req, result = step['request'], step['receipt']
            target.send(step['system'], req['kind'], prefix(case, req['object']), rename(req['payload']),
                        register=step['mode'] == 'register',
                        fact=prefix(case, req['fact_id']) if 'fact_id' in req else None,
                        code=result.get('code'), status=result['status'],
                        duration=offset + req['time'] - target.time)
        cases.append(dict(case=case, steps=target.log[start:]))
        start = len(target.log)
    check = audit(db)
    require(check['status'] == 'verified', 'demo_audit_failed', check)
    return dict(status='success', setup=target.log[:2], cases=cases, audit=check)
