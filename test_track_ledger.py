import json
import sqlite3
import subprocess
import sys
import sysconfig
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from track_ledger import bed, geometry, rail, rail_thermal, scope, storage, turnout, witnesses
from track_ledger.rail_thermal import neutral
from track_ledger.scenarios import FIXTURES, Scenario, demo, fixture
from track_ledger.storage import apply, audit, connect, initialize, query, versions
from track_ledger.values import Rejected, dump, number


class LedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parent
        for module in (bed, geometry, rail, rail_thermal, scope, storage, turnout, witnesses):
            path = Path(module.__file__).resolve()
            print(path, flush=True)
            if not path.is_relative_to(root / 'track_ledger'):
                raise AssertionError(path)

    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / 'ledger.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def request(self, key, kind, obj, payload, *, fact=None, time=None):
        request = dict(key=key, kind=kind, object=obj, payload=payload, expected=versions(self.db),
                       time=time if time is not None else self.db.execute('SELECT MAX(time)+1 FROM timeline').fetchone()[0])
        if fact:
            request.update(fact_id=fact, source='synthetic-test')
        return request

    def test_fixtures_and_reopening(self):
        for i, name in enumerate(FIXTURES):
            with self.subTest(name=name):
                path = Path(self.directory) / f'fixture-{i}.sqlite'
                with closing(connect(path)) as db:
                    initialize(db)
                    result = fixture(db, name)
                    self.assertEqual(result['audit']['status'], 'verified')
                    self.assertTrue(all(step['receipt']['status'] == 'success' for step in result['steps'])
                                    if name.endswith('-normal') else
                                    any(step['receipt']['status'] == 'denied' for step in result['steps']))
                system, state = name.split('-')
                ident = {'bed': 'u', 'rail': 'r', 'turnout': 't'}[system]
                with closing(connect(path)) as db:
                    row = query(db, system, ident)['state']
                    if system == 'bed':
                        self.assertEqual(query(db, 'bed', 'bin')['state']['balance'], 8272)
                        self.assertEqual(row['geometry']['status'], 'fail' if state == 'denied' else 'pass')
                    else:
                        self.assertEqual(bool(row['locking']), state != 'denied')
                    self.assertEqual(audit(db)['status'], 'verified')

    def test_demo_paths_and_history(self):
        result = demo(self.db)
        self.assertEqual(result['audit']['status'], 'verified')
        self.assertEqual(len(result['cases']), 3)
        first, second, third = [case['steps'] for case in result['cases']]
        raised = next(s for s in first if s['request']['kind'] == 'pass')
        cut = next(s for s in first if s['request']['kind'] == 'cut')
        self.assertEqual(raised['receipt']['debit'], 1728)
        self.assertEqual(raised['receipt']['heights'], [1008, 1002])
        state = query(self.db, 'rail', '1/r', raised['receipt']['seq'])
        self.assertEqual(state['candidate']['neutral'], 28000)
        self.assertIsNone(state['current_lock_assessment']['force'])
        self.assertEqual(query(self.db, 'rail', '1/r', cut['receipt']['seq'])['state']['continuity'], 'open')
        self.assertEqual(query(self.db, 'rail', '1/r')['state']['locking'], '1/lock')
        block = next(s for s in second if 'thrust_limit' in s['receipt'].get('reasons', []))
        self.assertEqual(block['receipt']['positions'], [35, 35])
        self.assertEqual(block['receipt']['energy'], 80)
        self.assertEqual(second[-2]['receipt']['reasons'], ['gap_limit'])
        self.assertEqual(second[-1]['receipt']['locking'], '2/end-lock')
        self.assertEqual(third[-1]['receipt']['status'], 'blocked')
        self.assertEqual(query(self.db, 'bed', '3/bin')['state']['balance'], 6112)
        self.assertEqual(query(self.db, 'bed', '3/work')['state']['passes'],
                         ['3/pass-1', '3/pass-2', '3/actual-over-limit'])

    def test_precise_numeric_domain_and_slope_change(self):
        for value in (True, 2.2, '1e2', 'NaN', '0.1234567890', '1000000000001'):
            with self.subTest(value=value), self.assertRaises(Rejected):
                number(value)
        self.assertEqual(number('-0.000000001'), Fraction(-1, 10**9))
        self.assertEqual(number({'numerator': '6', 'denominator': 4}, ratio=True), Fraction(3, 2))
        with self.assertRaises(Rejected):
            number({'numerator': 1, 'denominator': 0}, ratio=True)
        s = Scenario(self.db)
        s.setup(bed=True)
        result = s.survey('slope-break', center=(1011, 1013), status='blocked')
        self.assertEqual({item['code'] for item in result['geometry']['reasons']}, {'slope_change'})
        self.assertEqual(result['geometry']['reasons'][0]['value'], Fraction(22, 1000))

    def test_replays_and_reconciliation(self):
        s = Scenario(self.db)
        s.setup(bed=True, balance=2000)
        s.bed_job()
        request = self.request('actual', 'exception_pass', 'work', dict(bin='bin', unit='u', no=1, h=10,
                               force=2, height=1010, side='left', amount=2160, verified_amount=2000,
                               confirmed=True), fact='bad-pass')
        first = apply(self.db, 'bed', 'execute', request)
        self.assertEqual(first['status'], 'blocked')
        normalized = dict(request, payload=dict(request['payload'], h='+10.000'))
        self.assertEqual(apply(self.db, 'bed', 'execute', normalized), first)
        different_key = dict(normalized, key='second-key', expected={})
        self.assertEqual(apply(self.db, 'bed', 'execute', different_key), first)
        altered = dict(different_key, payload=dict(request['payload'], h=11))
        with self.assertRaisesRegex(Rejected, 'request_conflict'):
            apply(self.db, 'bed', 'execute', altered)
        self.assertEqual(apply(self.db, 'bed', 'execute', dict(altered, key='third-key'))['code'], 'fact_conflict')
        self.assertEqual(s.state('bed', 'bin')['pending'], {'bad-pass': 160})
        resume = self.request('resume-denied', 'resume', 'work', {})
        denied = apply(self.db, 'bed', 'execute', resume)
        self.assertEqual(denied['code'], 'unreconciled_ballast')
        credit = self.request('credit', 'reconcile', 'bin', dict(method='replenishment', observation='delivery',
                              amount=500, pending='bad-pass'), fact='delivery')
        self.assertEqual(apply(self.db, 'bed', 'execute', credit)['status'], 'success')
        self.assertEqual(apply(self.db, 'bed', 'execute', resume), denied)
        s = Scenario(self.db)
        s.survey('fresh')
        s.send('bed', 'resume', 'work', dict(review='review-of-remaining-pass'))
        s.tamp(2, h=1)
        self.assertEqual(s.state('bed', 'bin')['balance'], 124)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ballast_entries WHERE id='bad-pass'").fetchone()[0], 1)
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_half_open_same_second_and_old_generation(self):
        s = Scenario(self.db)
        s.setup(turnout=True)
        s.start()
        s.segment('out', 0, 35)
        end = s.time
        old = self.request('old-segment', 'segment', 't', dict(conversion='out', generation=0, start=end-1,
                           no=2, power=10, thrust=10, **{'from': [35, 35], 'to': [80, 80]}), fact='overlap', time=end+1)
        self.assertEqual(apply(self.db, 'turnout', 'execute', old)['code'], 'time_conflict')
        observation = self.request('same-second', 'observe', 't', dict(generation=0, positions=[35, 35],
                                   observation='same-second'), fact='same-second', time=end)
        measured = apply(self.db, 'turnout', 'execute', observation)
        self.assertEqual(measured['status'], 'success')
        last = s.segment('out', 35, 80, no=2)
        s.witness('lock', last)
        self.assertEqual(query(self.db, 'turnout', 't', measured['seq'])['state']['positions'], [35, 35])
        s.send('turnout', 'rectify', 't', dict(generation=0, method='rod_replacement', affects_bed=False), fact='rod')
        s.witness('obsolete', last, generation=0, code='old_generation')
        self.assertFalse(s.state('turnout', 't')['position_trusted'])

    def test_audit_detects_projection_and_receipt_tampering(self):
        fixture(self.db, 'bed-normal')
        self.db.execute("UPDATE ballast_bins SET data=json_set(data,'$.balance.numerator',9999) WHERE id='bin'")
        result = audit(self.db)
        self.assertEqual((result['status'], result['table'], result['evidence_id']), ('difference', 'ballast_bins', 'bin'))
        self.db.execute("UPDATE requests SET result='{}' WHERE seq=1")
        self.assertEqual(audit(self.db)['seq'], 1)

    def test_sqlite_rollback_and_original_request_retry(self):
        s = Scenario(self.db)
        s.setup(bed=True, rail=True, turnout=True)
        s.bed_job()
        request = self.request('retry-key', 'pass', 'work', dict(bin='bin', no=1, h=8, side='left', force=50), fact='actual')
        prior = versions(self.db)
        self.db.executescript('''CREATE TRIGGER simulated_write_failure BEFORE UPDATE ON rail_runs
                                BEGIN SELECT RAISE(ABORT,'simulated write failure'); END;''')
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'simulated write failure'):
            apply(self.db, 'bed', 'execute', request)
        self.db.close()
        with closing(connect(self.path)) as reopened:
            self.assertEqual(versions(reopened), prior)
            self.assertEqual(reopened.execute("SELECT COUNT(*) FROM requests WHERE key='retry-key'").fetchone()[0], 0)
            self.assertEqual(query(reopened, 'bed', 'bin')['state']['balance'], 10000)
            self.assertEqual(audit(reopened)['status'], 'verified')
            reopened.execute('DROP TRIGGER simulated_write_failure')
            success = apply(reopened, 'bed', 'execute', request)
            self.assertEqual(success['status'], 'success')
            self.assertEqual(query(reopened, 'bed', 'bin')['state']['balance'], 8272)
            self.assertEqual(query(reopened, 'rail', 'r')['state']['generation'], 1)
            self.assertEqual(query(reopened, 'turnout', 't')['version'], prior['turnouts/t']+1)
            self.assertEqual(apply(reopened, 'bed', 'execute', request), success)
            self.assertEqual(audit(reopened)['status'], 'verified')

    def test_two_sqlite_writers_compete_for_last_ballast(self):
        s = Scenario(self.db)
        s.setup(bed=True, balance=1728)
        s.open('bed', 'bin', 'shared', state='available', units=['u', 'q'], capacity=1728, balance=1728)
        s.bed_job()
        s.send('bed', 'job', 'peer', dict(unit='q', l=600, w=240, f='1.5', target_no=1), register=True)
        payload = dict(bin='shared', no=1, h=8, side='left', force=50)
        first = self.request('first', 'pass', 'work', payload, fact='first')
        second = self.request('second', 'pass', 'peer', payload, fact='second')
        lock_held, begin_sent, release = Event(), Event(), Event()
        self.db.execute('CREATE TRIGGER hold_write BEFORE UPDATE ON ballast_bins BEGIN SELECT checkpoint(); END')

        def writer(request, owner):
            def checkpoint():
                lock_held.set()
                if not release.wait(5):
                    raise RuntimeError('test synchronization timeout')
            with closing(connect(self.path)) as db:
                db.create_function('checkpoint', 0, checkpoint if owner else lambda: None)
                if not owner:
                    db.set_trace_callback(lambda sql: begin_sent.set() if sql == 'BEGIN IMMEDIATE' else None)
                return apply(db, 'bed', 'execute', request)

        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                owner = pool.submit(writer, first, True)
                self.assertTrue(lock_held.wait(5))
                waiter = pool.submit(writer, second, False)
                self.assertTrue(begin_sent.wait(5))
                self.assertFalse(waiter.done())
                self.assertEqual(query(self.db, 'bed', 'shared')['state']['balance'], 1728)
            finally:
                release.set()
            self.assertEqual(owner.result(5)['status'], 'success')
            self.assertEqual(waiter.result(5)['code'], 'insufficient_ballast')
        self.assertEqual(query(self.db, 'bed', 'shared')['state']['balance'], 0)
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_additional_open_cut_and_exception_weld(self):
        s = Scenario(self.db)
        s.setup(rail=True)
        s.open_cut()
        s.send('rail', 'exception_cut', 'r', dict(job='release', units=['u'], unit='u', position=1001,
               cut='extra-cut', gap=2, confirmed=True), fact='extra-saw', status='blocked')
        s.pull(8)
        s.weld(100008)
        s.lock(code='open_cut')
        s.send('rail', 'pull', 'r', dict(cut='extra-cut', previous='extra-saw', no=1, delta=8, gap=1,
               temperature=20000, peak=10, capability=100, device='puller'), fact='extra-pull')
        s.send('rail', 'exception_weld', 'r', dict(cut='extra-cut', previous='extra-pull', length=100008,
               gap=0, completed=True, confirmed=True), fact='extra-weld', status='blocked')
        self.assertEqual(s.state('rail', 'r')['continuity'], 'continuous')
        self.assertIsNone(s.state('rail', 'r')['locking'])
        s.send('rail', 'review_weld', 'r', dict(cut='extra-cut', previous='extra-weld', length=100008,
               gap=0, completed=True, observation='independent-joint-inspection'), fact='reviewed-weld')
        before = s.log[-1]['receipt']['seq']
        observation = dict(id='current-temperature', source='thermometer', device='puller', temperature=20000,
                           capability=8000, time=s.time+1)
        s.send('rail', 'lock', 'r', dict(weld='reviewed-weld', temperature=observation), fact='new-lock')
        with self.assertRaisesRegex(Rejected, 'future_observation'):
            query(self.db, 'rail', 'r', before, observation)
        self.assertEqual(query(self.db, 'rail', 'r', temperature=observation)['current_lock_assessment']['force'], 8000)
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_turnout_interlock_exception_and_stale_versions(self):
        s = Scenario(self.db)
        s.setup(rail=True, turnout=True)
        s.start()
        s.open_cut()
        move = dict(conversion='out', generation=0, no=1, start=s.time, power=40, thrust=50,
                    **{'from': [0, 0], 'to': [20, 35]})
        s.send('turnout', 'segment', 't', move, fact='ordinary', code='conversion_state')
        s.send('turnout', 'exception_stroke', 't', dict(move, confirmed=True), fact='observed-stroke', status='blocked')
        result = query(self.db, 'turnout', 'observed-stroke', entity='stroke_receipts')['state']
        self.assertEqual(result['after'], [20, 35])
        self.assertIn('open_cut', result['reasons'])
        earlier = self.request('stale', 'observe', 't', dict(generation=0, positions=[20, 35],
                               observation='same-blades'), fact='same-blades', time=s.time)
        earlier['expected']['turnouts/t'] -= 1
        self.assertEqual(apply(self.db, 'turnout', 'execute', earlier)['code'], 'stale_version')
        self.assertEqual(query(self.db, 'turnout', 't')['state']['positions'], [20, 35])
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_replacement_gate_good_pull_and_replay(self):
        s = Scenario(self.db)
        s.setup(rail=True)
        self._spare(s, 'spare', length=201)
        s.send('rail', 'job', 'release', dict(run='r'), register=True)
        s.send('rail', 'cut', 'r', dict(job='release', units=['u'], unit='u', position=1000,
               cut='cut', gap=5, replacement=True), fact='saw')
        s.pull(8)
        # 已开口的换料切口、合格拉伸已报但未报装入实绩：普通焊接不得办成。
        s.send('rail', 'weld', 'r', dict(cut='cut', previous='pull-1', gap=0, completed=True,
               length=100008), fact='early-weld', code='replacement_required')
        receipt = self._replace(s, 'cut', 'spare', start=0, end=101, removed=100,
                                remnants=[('rem-101', 101, 201)], fact='install-1', previous='pull-1')
        self.assertEqual(receipt['material_status'], 'remnant_issued')
        self.assertEqual(receipt['remnants'], [dict(id='rem-101', start=101, end=201, parent='spare')])
        self.assertEqual(s.state('rail', 'r')['L0'], 100000 - 100 + 101)
        # 安装前那笔拉伸仍可查。
        self.assertEqual(query(self.db, 'rail', 'pull-1', entity='pull_receipts')['state']['length'], 100008)
        # 必须用安装后的实位重新取得合格拉伸，才能焊接。
        s.send('rail', 'weld', 'r', dict(cut='cut', previous='install-1', gap=0, completed=True,
               length=100008), fact='stale-weld', code='good_pull_required')
        s.pull(0, previous='install-1', no=2)
        s.weld(100008, 'pull-2')
        s.lock()
        # 重送同一安装报送：同文回放原回执，不再占料、不再调整参考长度。
        replay = self._replay_request(self.db, s, 'r', 'install-1', 'replay-install')
        self.assertEqual(apply(self.db, 'rail', 'execute', replay), receipt)
        self.assertEqual(s.state('rail', 'r')['L0'], 100000 - 100 + 101)
        spare = query(self.db, 'rail', 'spare', entity='spare_rails')['state']
        self.assertEqual([(p['id'], p['status']) for p in spare['pieces']],
                         [('spare', 'superseded'), ('rem-101', 'available'), ('install-1', 'installed')])
        # 已结清的余段再报独立入库，不得生成第二份可用料。
        s.send('rail', 'stockin', 'spare', dict(spare='spare', start=101, end=201),
               fact='dup-stockin', code='spare_interval_unavailable')
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_remnant_overlap_blocks_other_cut(self):
        s = Scenario(self.db)
        s.setup(rail=True, control=True)
        self._spare(s, 'spare', length=201)
        # 第一处切口装入 [0,101)，余段 rem-101 当班发出。
        self._open_replacement(s, run='r', cut='cut-1', job='job-1')
        first = self._replace(s, 'cut-1', 'spare', start=0, end=101, removed=100,
                              remnants=[('rem-101', 101, 201)], fact='install-1', previous='saw-1')
        self.assertEqual(first['material_status'], 'remnant_issued')
        # 第二处切口：另一根钢轨段上的独立开口。
        self._open_replacement(s, run='rx', cut='cut-2', job='job-2', unit='x')
        before_rx = versions(self.db)['rail_runs/rx']
        before_cut = versions(self.db)['cuts/cut-2']
        # 把 [100,200) 换个余段编号报给第二处：重叠 1 个单位必须挡住。
        s.send('rail', 'replace', 'rx', dict(cut='cut-2', previous='saw-2', spare='spare',
               start=100, end=200, removed=100, length=100, remnants=[('fake-rem', 100, 200)]),
               fact='install-bad', code='spare_interval_unavailable')
        # 拒绝后另一个切口的候选长度和用料状态保持原样。
        self.assertEqual(versions(self.db)['rail_runs/rx'], before_rx)
        self.assertEqual(versions(self.db)['cuts/cut-2'], before_cut)
        cut2 = query(self.db, 'rail', 'cut-2', entity='cuts')['state']
        self.assertFalse(cut2['replacement_done'])
        self.assertEqual(cut2['candidate'], query(self.db, 'rail', 'rx')['state']['length'])
        spare = query(self.db, 'rail', 'spare', entity='spare_rails')['state']
        self.assertEqual([p['id'] for p in spare['pieces']], ['spare', 'rem-101', 'install-1'])
        # 用同一报送顺序：余段 [101,201) 凭同一次锯切记录与原轨坐标当班发给第二处。
        second = self._replace(s, 'cut-2', 'spare', start=101, end=201,
                               removed=100, remnants=[], fact='install-2', run='rx', previous='saw-2')
        self.assertEqual(second['material_status'], 'remnant_issued')
        self.assertEqual(second['installed'], 100)
        self.assertEqual(query(self.db, 'rail', 'install-2', entity='replacements')['state']['spare'], 'spare')
        self.assertEqual(audit(self.db)['status'], 'verified')
        # 关库重开：装入段与余料去向都还在，第二处的回执同样写明已发料。
        self.db.close()
        with closing(connect(self.path)) as reopened:
            s.db = reopened
            request = self._replay_request(reopened, s, 'rx', 'install-2', 'reopen-replay')
            self.assertEqual(apply(reopened, 'rail', 'execute', request)['material_status'],
                             second['material_status'])
            spare = query(reopened, 'rail', 'spare', entity='spare_rails')['state']
            self.assertEqual([(p['id'], p['status'], p['start'], p['end']) for p in spare['pieces']],
                             [('spare', 'superseded', 0, 201), ('rem-101', 'superseded', 101, 201),
                              ('install-1', 'installed', 0, 101), ('install-2', 'installed', 101, 201)])
            self.assertEqual(query(reopened, 'rail', 'install-1', entity='replacements')['state']['spare'], 'spare')
            self.assertEqual(audit(reopened)['status'], 'verified')
        self.db = self.enterContext(closing(connect(self.path)))

    def test_replacement_reference_length_blocks_lock(self):
        s = Scenario(self.db)
        # 只建拓扑与规则，钢轨段使用本题给定的参考参数单独登记。
        s.send('rail', 'topology', 'line-v1',
               dict(units=[dict(id='u', km=1000, tracks=['left', 'right'])],
                    rails={'r': {'u': 1}}, turnouts={}), register=True)
        # 合成规则中性温度范围 19500 至 20500。
        s.send('rail', 'rules', 'replacement-rules',
               dict(neutral_min=19500, neutral_max=20500), register=True)
        s.send('rail', 'run', 'r', dict(state='continuous_locked', L0=1000, T0=20000,
               units=['u'], a=dict(numerator=1, denominator=1000), k=1000, length=1000,
               topology='line-v1', rules='replacement-rules', observation='opening-r'),
               register=True, fact='opening-r')
        self._spare(s, 'spare', length=201, T0=20000, a=dict(numerator=1, denominator=1000), k=1000)
        self._open_replacement(s, run='r', cut='cut', job='job')
        # 拆下 100、装入 101，余段 [101,201) 当班发出。
        receipt = self._replace(s, 'cut', 'spare', start=0, end=101, removed=100,
                                remnants=[('rem-101', 101, 201)], fact='install', previous='saw-cut')
        self.assertEqual(receipt['reference_length'], 1001)
        s.pull(0, previous='install', no=1)
        # 焊后实测长度仍为 1000。
        s.weld(1000, 'pull-1')
        run = s.state('rail', 'r')
        self.assertEqual(run['continuity'], 'continuous')
        self.assertEqual(run['length'], 1000)
        self.assertEqual(run['L0'], 1001)
        observation = dict(id='thermal-now', source='thermometer', device='puller', temperature=20000,
                           capability=10**9, time=s.time)
        # 新参考长度 1001 的中性温度低于 19500，锁定拒绝。
        denied = s.send('rail', 'lock', 'r', dict(weld='weld', temperature=observation),
                        fact='lock', code='neutral_limit')
        tn = denied['detail']['neutral']
        self.assertEqual(tn, Fraction(19020000, 1001))
        self.assertLess(tn, 19500)
        self.assertIsNone(s.state('rail', 'r')['locking'])
        # 保留同一份旧长度 1000 重算得到 20000，恰好会把这处焊缝放过去。
        old = dict(run, L0=1000)
        self.assertEqual(neutral(old, length=1000), 20000)
        self.assertTrue(19500 <= neutral(old, length=1000) <= 20500)
        self.assertEqual(audit(self.db)['status'], 'verified')
        # 关库重开：已焊实绩、装入段和余料去向都在，当前锁定仍为空。
        self.db.close()
        with closing(connect(self.path)) as reopened:
            run = query(reopened, 'rail', 'r')['state']
            self.assertEqual((run['L0'], run['length'], run['locking']), (1001, 1000, None))
            self.assertEqual(query(reopened, 'rail', 'weld', entity='weld_receipts')['state']['length'], 1000)
            spare = query(reopened, 'rail', 'spare', entity='spare_rails')['state']
            self.assertEqual([(p['id'], p['status']) for p in spare['pieces']],
                             [('spare', 'superseded'), ('rem-101', 'available'), ('install', 'installed')])
            self.assertEqual(audit(reopened)['status'], 'verified')
        self.db = self.enterContext(closing(connect(self.path)))

    def test_spare_piece_splits_stockin_and_material_gate(self):
        s = Scenario(self.db)
        s.setup(rail=True)
        self._spare(s, 'spare', length=201)
        # 不同膨胀系数的备轨不得装入。
        self._spare(s, 'other', length=201, a=dict(numerator=1, denominator=50000))
        self._open_replacement(s, run='r', cut='cut', job='job')
        s.send('rail', 'replace', 'r', dict(cut='cut', previous='saw-cut', spare='other',
               start=0, end=101, removed=100, length=101,
               remnants=[dict(id='x', start=101, end=201)]), fact='bad-material',
               code='invalid_relationship')
        # 区间落在料段中间：左右各生成一份余段，均追溯到原备轨坐标。
        receipt = self._replace(s, 'cut', 'spare', start=50, end=150, removed=100,
                                remnants=[('left', 0, 50), ('right', 150, 201)],
                                fact='install', previous='saw-cut')
        self.assertEqual([(p['id'], p['start'], p['end'], p['parent']) for p in receipt['remnants']],
                         [('left', 0, 50, 'spare'), ('right', 150, 201, 'spare')])
        spare = query(self.db, 'rail', 'spare', entity='spare_rails')['state']
        self.assertEqual([(p['id'], p['status']) for p in spare['pieces']],
                         [('spare', 'superseded'), ('left', 'available'),
                          ('right', 'available'), ('install', 'installed')])
        # 余段边界已结清，再报独立入库必须挡住。
        s.send('rail', 'stockin', 'spare', dict(spare='spare', start=150, end=201),
               fact='dup', code='spare_interval_unavailable')
        # 与所有既有区间都不相交的坐标可以独立入库。
        s.send('rail', 'stockin', 'spare', dict(spare='spare', start=300, end=320),
               fact='fresh-stock')
        spare = query(self.db, 'rail', 'spare', entity='spare_rails')['state']
        newest = spare['pieces'][-1]
        self.assertEqual((newest['id'], newest['start'], newest['end'], newest['status']),
                         ('fresh-stock', 300, 320, 'available'))
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_replacement_input_guards(self):
        s = Scenario(self.db)
        s.setup(rail=True, control=True)
        self._spare(s, 'spare', length=201)
        # 未声明换料的普通切口不得办装入。
        s.open_cut()
        payload = dict(cut='cut', previous='saw', spare='spare', start=0, end=101,
                       removed=100, length=101, remnants=[dict(id='rem', start=101, end=201)])
        s.send('rail', 'replace', 'r', payload, fact='install', code='replacement_not_planned')
        # 第二根钢轨段上的换料切口用于区间与余段边界校验。
        self._open_replacement(s, run='rx', cut='cut-2', job='job-2', unit='x')
        # 区间长度必须等于报送的参考自由长度。
        s.send('rail', 'replace', 'rx', dict(payload, cut='cut-2', previous='saw-2', length=100),
               fact='install-bad', code='weld_length_mismatch')
        # 余段编号与实际劈开边界不符必须拒绝。
        s.send('rail', 'replace', 'rx', dict(payload, cut='cut-2', previous='saw-2',
               remnants=[dict(id='rem', start=102, end=201)]),
               fact='install-bad-2', code='invalid_relationship')
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_plain_cut_without_replacement_unchanged(self):
        s = Scenario(self.db)
        s.setup(rail=True)
        s.open_cut()
        s.pull(8)
        s.weld(100008)
        s.lock()
        self.assertIsNotNone(s.state('rail', 'r')['locking'])
        self.assertEqual(audit(self.db)['status'], 'verified')

    # --- 换料离线验收辅助报送 -------------------------------------------------

    def _spare(self, s, ident, *, length, T0=20000, a=dict(numerator=1, denominator=100000), k=1000):
        return s.send('rail', 'spare', ident, dict(length=length, T0=T0, a=a, k=k,
                      observation=f'opening-{ident}'), register=True, fact=f'opening-{ident}')

    def _open_replacement(self, s, *, run, cut, job, unit='u'):
        s.send('rail', 'job', job, dict(run=run), register=True)
        s.send('rail', 'cut', run, dict(job=job, units=[unit], unit=unit, position=1000,
               cut=cut, gap=5, replacement=True), fact=f'saw-{cut.split("-")[-1]}')

    def _replace_payload(self, cut, spare, *, start, end, removed, remnants, run='r', previous=None):
        return dict(cut=cut, previous=previous or f'saw-{cut.split("-")[-1]}', spare=spare,
                    start=start, end=end, removed=removed, length=end - start,
                    remnants=[dict(id=i, start=left, end=right) for i, left, right in remnants])

    def _replay_request(self, db, s, obj, fact_id, new_key):
        from track_ledger.values import load
        raw = db.execute('''SELECT requests.input FROM facts JOIN requests USING(seq)
                            WHERE facts.id=?''', (fact_id,)).fetchone()[0]
        original = load(raw)
        original.pop('system', None)
        original.pop('mode', None)
        original['key'] = new_key
        original['expected'] = versions(db)
        return original

    def _replace_request(self, s, cut, spare, *, start, end, removed, remnants, key, fact,
                         run='r', previous=None):
        s.count += 1
        s.time += 1
        return dict(kind='replace', object=run, key=key, time=s.time, expected=versions(s.db),
                    fact_id=fact, source='synthetic-rail',
                    payload=self._replace_payload(cut, spare, start=start, end=end, removed=removed,
                                                  remnants=remnants, run=run, previous=previous))

    def _replace(self, s, cut, spare, *, start, end, removed, remnants, fact, run='r', previous=None):
        return s.send('rail', 'replace', run,
                      self._replace_payload(cut, spare, start=start, end=end, removed=removed,
                                            remnants=remnants, run=run, previous=previous),
                      fact=fact)

    def test_cli_query_and_exit_codes(self):
        root = Path(__file__).resolve().parent
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')

        def run(*args):
            return subprocess.run([python, '-B', '-m', 'track_ledger', '--db', str(self.path), *args],
                                  cwd=root, text=True, capture_output=True, check=False)
        self.assertEqual(run('init').returncode, 0)
        self.assertEqual(run('bed', 'query', 'absent').returncode, 2)
        self.assertEqual(run('fixture', 'rail-normal').returncode, 0)
        candidate = run('rail', 'query', '--id', 'r')
        self.assertEqual(candidate.returncode, 0)
        self.assertEqual(json.loads(candidate.stdout)['candidate']['neutral'], dict(numerator=28000, denominator=1))
        request = Path(self.directory) / 'invalid.json'
        request.write_text(dump(self.request('bad-dispatch', 'invalid', 'r', {})), encoding='utf-8')
        self.assertEqual(run('rail', 'execute', '--input', str(request)).returncode, 2)
        self.assertEqual(run('audit').returncode, 0)
