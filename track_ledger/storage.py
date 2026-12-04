import sqlite3
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path

from .values import Rejected, dump, load, name, number, require

TABLES = ('track_units', 'topologies', 'rules', 'sleeper_cells', 'ballast_bins',
          'bed_jobs', 'tamping_passes', 'level_surveys', 'ballast_entries',
          'rail_runs', 'rail_jobs', 'cuts', 'pull_receipts', 'weld_receipts',
          'lockings', 'turnouts', 'blade_positions', 'conversions', 'stroke_receipts',
          'lock_witnesses', 'rectifications', 'observations',
          'power_supplies', 'power_orders', 'power_grants',
          'power_incidents', 'power_reinspections')
ROOTS = {'bed': ('sleeper_cells', 'ballast_bins', 'bed_jobs', 'level_surveys', 'track_units'),
         'rail': ('rail_runs', 'rail_jobs', 'cuts'),
         'turnout': ('turnouts', 'conversions'),
         'power': ('power_orders', 'power_supplies')}


# Scalar relationships also live in SQLite, independently of action validation.
REFERENCES = {
    'sleeper_cells': {'unit': 'track_units', 'rules': 'rules', 'topology': 'topologies'},
    'ballast_bins': {'rules': 'rules', 'topology': 'topologies'},
    'bed_jobs': {'unit': 'sleeper_cells'},
    'tamping_passes': {'job': 'bed_jobs', 'unit': 'sleeper_cells', 'bin': 'ballast_bins'},
    'level_surveys': {'cell': 'sleeper_cells'},
    'ballast_entries': {'bin': 'ballast_bins', 'job': 'bed_jobs'},
    'rail_runs': {'rules': 'rules', 'topology': 'topologies'},
    'rail_jobs': {'run': 'rail_runs'},
    'cuts': {'job': 'rail_jobs', 'run': 'rail_runs', 'unit': 'track_units'},
    'pull_receipts': {'cut': 'cuts'},
    'weld_receipts': {'cut': 'cuts'},
    'lockings': {'run': 'rail_runs', 'weld': 'weld_receipts'},
    'turnouts': {'rules': 'rules', 'topology': 'topologies'},
    'blade_positions': {'id': 'turnouts'},
    'stroke_receipts': {'conversion': 'conversions'},
    'conversions': {'turnout': 'turnouts'},
    'lock_witnesses': {'turnout': 'turnouts'},
    'rectifications': {'turnout': 'turnouts'},
    'power_orders': {'supply': 'power_supplies'},
    'power_grants': {'order': 'power_orders', 'supply': 'power_supplies', 'turnout': 'turnouts'},
    'power_incidents': {'supply': 'power_supplies', 'turnout': 'turnouts',
                        'conversion': 'conversions'},
    'power_reinspections': {'supply': 'power_supplies', 'anomaly': 'power_incidents'},
}

STATES = {
    'bed_jobs': ('active', 'paused', 'blocked', 'cancelled', 'complete'),
    'rail_jobs': ('planned', 'cut', 'cancelled', 'complete'),
    'conversions': ('moving', 'returning', 'suspended', 'blocked', 'cancelled', 'arrived',
                    'return_arrived', 'returned', 'validation_leg_complete', 'complete'),
    'rectifications': ('pending', 'validating', 'awaiting_witnesses', 'complete'),
    'power_supplies': ('qualified', 'stopped'),
}


def entity_schema():
    statements = []
    for table in TABLES:
        columns = ['id TEXT PRIMARY KEY NOT NULL', 'version INTEGER NOT NULL CHECK(version > 0)',
                   'seq INTEGER NOT NULL REFERENCES requests(seq)',
                   'data TEXT NOT NULL CHECK(json_valid(data))']
        for field, target in REFERENCES.get(table, {}).items():
            expression = 'id' if field == 'id' else f"json_extract(data,'$.{field}')"
            columns.append(f'ref_{field} TEXT GENERATED ALWAYS AS ({expression}) REFERENCES {target}(id) '
                           'DEFERRABLE INITIALLY DEFERRED')
        if table in STATES:
            options = ','.join(f"'{state}'" for state in STATES[table])
            columns.append(f"CHECK(COALESCE(json_extract(data,'$.status') IN ({options}),0))")
        statements.append(f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(columns)});")
    for table, parent in [('tamping_passes', 'job'), ('pull_receipts', 'cut')]:
        statements.append(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_sequence ON {table} "
                          f"(ref_{parent},json_extract(data,'$.no'));")
    statements.append("CREATE UNIQUE INDEX IF NOT EXISTS stroke_sequence ON stroke_receipts "
                      "(ref_conversion,json_extract(data,'$.returning'),json_extract(data,'$.no'));")
    statements.append("CREATE UNIQUE INDEX IF NOT EXISTS cut_location ON cuts "
                      "(ref_run,ref_unit,json_extract(data,'$.position.numerator'),"
                      "json_extract(data,'$.position.denominator')) WHERE json_extract(data,'$.open')=1;")
    return '\n'.join(statements)


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.execute('PRAGMA foreign_keys=ON')
    return db


def initialize(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == 1:
        return
    if version != 0:
        raise sqlite3.DatabaseError('unsupported schema version')
    db.executescript('''BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS requests (
            seq INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE,
            input TEXT NOT NULL CHECK(json_valid(input)),
            result TEXT CHECK(result IS NULL OR json_valid(result)));
        CREATE TABLE IF NOT EXISTS facts (
            id TEXT PRIMARY KEY NOT NULL, content TEXT NOT NULL CHECK(json_valid(content)),
            seq INTEGER NOT NULL UNIQUE REFERENCES requests(seq));
        CREATE TABLE IF NOT EXISTS history (
            entity TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
            seq INTEGER NOT NULL REFERENCES requests(seq), data TEXT NOT NULL CHECK(json_valid(data)),
            PRIMARY KEY(entity,id,seq), UNIQUE(entity,id,version));
        CREATE TABLE IF NOT EXISTS timeline (
            scope TEXT PRIMARY KEY NOT NULL, time INTEGER NOT NULL CHECK(time >= 0),
            seq INTEGER NOT NULL REFERENCES requests(seq));
    ''' + entity_schema() + '\nPRAGMA user_version=1; COMMIT;')


class Step:
    def __init__(self, db, seq, request, fact_required):
        self.db = db
        self.seq = seq
        self.request = request
        self.obj = name(request['object'])
        self.time = number(request['time'], 0, integer=True)
        self.start = self.time
        self.payload = request['payload']
        require(isinstance(self.payload, dict), 'invalid_input')
        self.fact = request.get('fact_id')
        self.source = request.get('source')
        if fact_required or self.fact is not None:
            name(self.fact)
            name(self.source)
        self.before = {}
        self.changed = {}
        self.dependencies = {}
        self.scopes = set()

    def get(self, table, ident, optional=False):
        row = self.db.execute(f'SELECT version,data FROM {table} WHERE id=?', (ident,)).fetchone()
        if row is None:
            require(optional, 'unknown_object', f'{table}/{ident}')
            return None
        key = f'{table}/{ident}'
        self.dependencies.setdefault(key, self.before.get(key, row[0]))
        return load(row[1])

    def rows(self, table):
        return [(ident, load(data)) for ident, data in
                self.db.execute(f'SELECT id,data FROM {table} ORDER BY id')]

    def put(self, table, ident, data, *, new=False):
        name(ident)
        key = f'{table}/{ident}'
        if key not in self.before:
            row = self.db.execute(f'SELECT version FROM {table} WHERE id=?', (ident,)).fetchone()
            self.before[key] = row[0] if row else 0
        require(not new or self.before[key] == 0 and key not in self.changed, 'duplicate_identity', key)
        version = self.before[key] + 1
        encoded = dump(data)
        self.db.execute(f'''INSERT INTO {table}(id,version,seq,data) VALUES(?,?,?,?) ON CONFLICT(id)
            DO UPDATE SET version=excluded.version,seq=excluded.seq,data=excluded.data''',
                        (ident, version, self.seq, encoded))
        self.db.execute('INSERT OR REPLACE INTO history VALUES(?,?,?,?,?)',
                        (table, ident, version, self.seq, encoded))
        self.changed[key] = version

    def evidence(self, **data):
        return dict(data, source=self.source, time=self.time, fact_id=self.fact)

    def scope(self, table, units=()):
        self.scopes.add(f'{table}/{self.obj}')
        self.scopes.update(f'track_units/{unit}' for unit in units)

    def validate(self):
        expected = self.request['expected']
        require(isinstance(expected, dict), 'invalid_versions')
        required = {**self.dependencies, **self.before}
        # New evidence IDs are immutable and checked by their unique keys.
        for key, old in required.items():
            if old and key.split('/')[0] not in ('rules', 'topologies', 'track_units'):
                require(key in expected, 'missing_version', key)
        for key, version in expected.items():
            require(type(version) is int and version >= 0, 'invalid_versions')
            table, separator, ident = key.partition('/')
            require(separator and table in TABLES and ident, 'invalid_versions')
            if key in required:
                actual = required[key]
            else:
                row = self.db.execute(f'SELECT version FROM {table} WHERE id=?', (ident,)).fetchone()
                actual = row[0] if row else 0
            require(actual == version, 'stale_version', dict(object=key, actual=actual))
        for scope in sorted(self.scopes):
            row = self.db.execute('SELECT time FROM timeline WHERE scope=?', (scope,)).fetchone()
            require(row is None or self.start >= row[0], 'time_conflict', scope)
            self.db.execute('INSERT OR REPLACE INTO timeline VALUES(?,?,?)', (scope, self.time, self.seq))


def versions(db):
    return {f'{table}/{ident}': version for table in TABLES for ident, version in
            db.execute(f'SELECT id,version FROM {table}')}


def canonical(value):
    if isinstance(value, dict):
        if set(value) == {'numerator', 'denominator'}:
            try:
                return number(value, ratio=True)
            except Rejected:
                pass
        return {k: canonical(v) for k, v in value.items()}
    if type(value) is int or isinstance(value, str):
        try:
            return number(value)
        except Rejected:
            pass
    return value


def request_content(request):
    result = dict(request)
    if isinstance(result.get('payload'), dict):
        from .service import normalize_payload
        result['payload'] = normalize_payload(result['payload'])
    if 'time' in result:
        result['time'] = canonical(result['time'])
    return dump(result)


def apply(db, system, mode, request):
    from .service import handler
    require(isinstance(request, dict), 'invalid_input')
    key = name(request.get('key'))
    content = request_content(dict(request, system=system, mode=mode))
    raw = dump(dict(request, system=system, mode=mode))
    physical = request_content({k: v for k, v in dict(request, system=system).items()
                                if k not in ('key', 'expected')})
    db.execute('BEGIN IMMEDIATE')
    try:
        row = db.execute('SELECT input,result FROM requests WHERE key=?', (key,)).fetchone()
        if row:
            require(request_content(load_input(row[0])) == content, 'request_conflict')
            db.commit()
            return load(row[1])
        seq = db.execute('INSERT INTO requests(key,input) VALUES(?,?)', (key, raw)).lastrowid
        db.execute('SAVEPOINT effects')
        step = None
        try:
            fact = request.get('fact_id')
            prior = None
            if isinstance(fact, str):
                prior = db.execute('''SELECT facts.content,requests.result FROM facts
                    JOIN requests USING(seq) WHERE facts.id=?''', (fact,)).fetchone()
            if prior:
                require(prior[0] == physical, 'fact_conflict', fact)
                result = load(prior[1])
            else:
                action, needs_fact = handler(system, mode, name(request.get('kind')))
                step = Step(db, seq, request, needs_fact)
                outcome = action(step, step.payload) or {}
                step.validate()
                if step.fact is not None:
                    db.execute('INSERT INTO facts VALUES(?,?,?)', (step.fact, physical, seq))
                result = dict(seq=seq, status='blocked' if outcome.get('reasons') else 'success',
                              evidence_id=step.fact or key, versions={**step.dependencies, **step.changed},
                              affected=sorted(set(step.changed) | step.scopes), **outcome)
        except (KeyError, TypeError, ValueError, Rejected) as error:
            db.execute('ROLLBACK TO effects')
            code = error.code if isinstance(error, Rejected) else 'invalid_input'
            detail = error.detail if isinstance(error, Rejected) else str(error)
            result = dict(seq=seq, status='denied', code=code, detail=detail,
                          evidence_id=key, versions=step.dependencies if step else {}, affected=[])
        db.execute('RELEASE effects')
        db.execute('UPDATE requests SET result=? WHERE seq=?', (dump(result), seq))
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def load_input(text):
    import json
    return json.loads(text)


EVIDENCE_TABLES = {
    'bed': ('tamping_passes', 'ballast_entries', 'level_surveys'),
    'rail': ('cuts', 'pull_receipts', 'weld_receipts', 'lockings', 'observations'),
    'turnout': ('blade_positions', 'stroke_receipts', 'lock_witnesses', 'rectifications', 'observations'),
    'power': ('power_grants', 'power_incidents', 'power_reinspections'),
}


def historical_row(db, table, ident, seq):
    return db.execute('''SELECT version,data FROM history WHERE entity=? AND id=? AND seq<=?
                         ORDER BY seq DESC LIMIT 1''', (table, ident, seq)).fetchone()


def query(db, system, ident, seq=None, temperature=None, entity=None):
    from .rail_thermal import assessment, current_assessment

    historical = seq is not None
    if not historical:
        seq = db.execute('SELECT COALESCE(MAX(seq),0) FROM requests').fetchone()[0]
    seq = number(seq, 0, integer=True)
    name(ident)
    tables = ROOTS[system]
    if entity:
        require(entity in (*tables, *EVIDENCE_TABLES[system]), 'unknown_entity', entity)
        tables = (entity,)
    for table in tables:
        row = historical_row(db, table, ident, seq)
        if row is None:
            continue
        state = load(row[1])
        result = dict(status='query', seq=seq, entity=table, id=ident, version=row[0], state=state)
        if table == 'rail_runs':
            limits = load(historical_row(db, 'rules', state['rules'], seq)[1])
            if historical and temperature is not None:
                boundary = max((number(load_input(raw)['time'], 0, integer=True) for raw, in db.execute(
                    "SELECT input FROM requests WHERE seq<=? AND json_extract(result,'$.status') IN ('success','blocked')",
                    (seq,))), default=0)
                at = number(temperature['time'], 0, integer=True)
                require(at <= boundary, 'future_observation')
                later = db.execute("SELECT 1 FROM history WHERE entity='observations' AND id=? AND seq>?",
                                   (temperature['id'], seq)).fetchone()
                require(later is None, 'future_observation')
            result['candidate'] = assessment(state, limits, temperature)
            result['current_lock_assessment'] = current_assessment(state, result['candidate'])
            result['open_candidates'] = {}
            for cut_id in state['open_cuts']:
                cut = load(historical_row(db, 'cuts', cut_id, seq)[1])
                candidate = assessment(state, limits, temperature, cut['candidate'])
                candidate.update(basis='open_cut', previous=cut['last'],
                                 needs_remeasure=cut['needs_remeasure'] or cut['generation'] != state['generation'])
                result['open_candidates'][cut_id] = candidate
        return result
    raise Rejected('unknown_object', ident)


def audit(db):
    with TemporaryDirectory() as directory, closing(connect(Path(directory) / 'replay.sqlite')) as replay:
        initialize(replay)
        db.execute('BEGIN')
        try:
            for seq, raw, saved in db.execute('SELECT seq,input,result FROM requests ORDER BY seq'):
                request = load_input(raw)
                try:
                    system, mode = request.pop('system'), request.pop('mode')
                    result = apply(replay, system, mode, request)
                except (Rejected, sqlite3.Error, KeyError, TypeError, ValueError):
                    return dict(status='difference', table='requests', seq=seq, evidence_id=request.get('key'))
                if dump(result) != saved:
                    return dict(status='difference', table='requests', seq=seq, evidence_id=result['evidence_id'])
            for table in (*TABLES, 'history', 'timeline', 'facts', 'requests'):
                left = db.execute(f'SELECT * FROM {table} ORDER BY 1,2,3').fetchall()
                right = replay.execute(f'SELECT * FROM {table} ORDER BY 1,2,3').fetchall()
                if left != right:
                    diff = next((row for row in left if row not in right), None)
                    if diff is None:
                        diff = next(row for row in right if row not in left)
                    return dict(status='difference', table=table, evidence_id=diff[1] if table == 'history' else diff[0])
            return dict(status='verified', requests=db.execute('SELECT COUNT(*) FROM requests').fetchone()[0])
        finally:
            db.rollback()
