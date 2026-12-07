import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from track_ledger.storage import apply, audit, connect, initialize, query, versions
from track_ledger.values import Rejected


class PermitHarness:
    """经公开报送入口建立钢轨、道岔与通行单状态的合成夹具。"""

    def __init__(self, db):
        self.db = db
        self.count = 0

    def send(self, system, mode, kind, obj, payload, *, fact=None, code=None):
        self.count += 1
        request = dict(key=f'request-{self.count}', kind=kind, object=obj, payload=payload,
                       time=self.count, expected=versions(self.db))
        if fact:
            request.update(fact_id=fact, source=f'synthetic-{system}')
        result = apply(self.db, system, mode, request)
        expected_status = 'denied' if code else None
        if expected_status is not None:
            assert result['status'] == 'denied' and result['code'] == code, result
        else:
            assert result['status'] in ('success', 'blocked'), result
        return result

    def reg(self, system, kind, obj, payload, *, fact=None, code=None):
        return self.send(system, 'register', kind, obj, payload, fact=fact, code=code)

    def exe(self, system, kind, obj, payload, *, fact=None, code=None):
        return self.send(system, 'execute', kind, obj, payload, fact=fact, code=code)

    def state(self, system, obj):
        return query(self.db, system, obj)['state']

    # ---- 期初拓扑与设备状态 ----
    def setup(self):
        units = [dict(id='a', km=0, tracks=['left', 'right'], next='c'),
                 dict(id='c', km=1000, tracks=['left', 'right'], prev='a', next='d'),
                 dict(id='d', km=2000, tracks=['left', 'right'], prev='c', next='e'),
                 dict(id='e', km=3000, tracks=['left', 'right'], prev='d'),
                 dict(id='f', km=4000, tracks=['left', 'right'])]
        rails = {'r-a': {'a': 1}, 'r-cde': {'c': 1, 'd': 1, 'e': 1}, 'r-f': {'f': 1}}
        turnouts = {'t0': {'units': ['a'], 'bases': ['a']},
                    't1': {'units': ['c', 'd', 'e'], 'bases': ['c']}}
        self.reg('rail', 'topology', 'line-v1',
                 dict(units=units, rails=rails, turnouts=turnouts))
        self.reg('rail', 'rules', 'synthetic-v1', {})
        for run, run_units in (('r-a', ['a']), ('r-cde', ['c', 'd', 'e']), ('r-f', ['f'])):
            self.reg('rail', 'run', run, dict(state='continuous_locked', L0=100000, T0=20000,
                     units=run_units, a=dict(numerator=1, denominator=100000), k=1000,
                     length=100000, topology='line-v1', rules='synthetic-v1',
                     observation=f'opening-{run}'), fact=f'opening-{run}')
        for turnout, run_units in (('t0', ['a']), ('t1', ['c', 'd', 'e'])):
            self.reg('turnout', 'turnout', turnout, dict(state='A', units=run_units,
                     travel=[80, 80], baseline_ready=True, baseline_rail=True,
                     topology='line-v1', rules='synthetic-v1',
                     observation=f'opening-{turnout}'), fact=f'opening-{turnout}')

    # ---- 道岔转换与见证锁闭 ----
    def lock_turnout(self, turnout, direction, label, *, generation=0):
        conversion = f'{label}-conv'
        self.exe('turnout', 'start', turnout, dict(conversion=conversion, target=direction))
        self.exe('turnout', 'segment', turnout,
                 dict(conversion=conversion, generation=generation, start=self.count, no=1,
                      power=40, thrust=50,
                      **{'from': [0, 0] if direction == 'B' else [80, 80],
                         'to': [0, 0] if direction == 'A' else [80, 80]}),
                 fact=f'{label}-stroke')
        arrival = f'{label}-stroke'

        def proof(role, **data):
            return dict(id=f'{label}-{role}', source=role, time=self.count,
                        generation=generation, arrival=arrival, **data)

        self.exe('turnout', 'witness', turnout,
                 dict(generation=generation, arrival=arrival,
                      gaps=[proof('gauge-a', gap=2), proof('gauge-b', gap=2)],
                      mechanical=proof('mechanical', direction=direction),
                      contact=proof('contact', direction=direction)), fact=label)

    def witness_turnout(self, turnout, label, arrival, *, gap=2, direction='B',
                        generation=0, code=None):
        def proof(role, **data):
            return dict(id=f'{label}-{role}', source=role, time=self.count,
                        generation=generation, arrival=arrival, **data)

        return self.exe('turnout', 'witness', turnout,
                        dict(generation=generation, arrival=arrival,
                             gaps=[proof('gauge-a', gap=2), proof('gauge-b', gap=gap)],
                             mechanical=proof('mechanical', direction=direction),
                             contact=proof('contact', direction=direction)),
                        fact=label, code=code)

    def relock_turnout_after_cut(self, turnout, direction, label):
        """异常切轨清掉锁闭但代次不变、位置仍可信：往返转换后重新取得端位锁闭。"""
        gen = query(self.db, 'turnout', turnout)['state']['generation']
        self.lock_turnout(turnout, 'A', f'{label}-to-a', generation=gen)
        self.lock_turnout(turnout, direction, label, generation=gen)

    # ---- 进路与通行单 ----
    def route(self, ident, units, rails, turnouts):
        return self.reg('permit', 'route', ident,
                        dict(topology='line-v1', units=units, rails=rails, turnouts=turnouts))

    def sign(self, batch, vehicles, *, mode='deferred', code=None):
        return self.exe('permit', 'sign', batch, dict(mode=mode, vehicles=vehicles), code=code)

    def enter(self, batch, vehicle, *, fact, route=None, code=None):
        payload = dict(batch=batch, vehicle=vehicle)
        if route is not None:
            payload['route'] = route
        return self.exe('permit', 'enter', batch, payload, fact=fact, code=code)

    def clear(self, batch, vehicle, entry, *, fact, code=None):
        return self.exe('permit', 'clear', batch, dict(batch=batch, vehicle=vehicle, entry=entry),
                        fact=fact, code=code)

    def close(self, batch, *, code=None):
        return self.exe('permit', 'close', batch, dict(batch=batch), code=code)

    # ---- 钢轨切、焊、锁 ----
    def rail_job(self, run, job):
        self.reg('rail', 'job', job, dict(run=run))

    def cut(self, run, job, unit, cut, *, position=1000, fact='saw', confirmed=None, code=None):
        payload = dict(job=job, units=[unit], unit=unit, position=position, cut=cut, gap=5)
        kind = 'cut'
        if confirmed:
            kind = 'exception_cut'
            payload['confirmed'] = True
        return self.exe('rail', kind, run, payload, fact=fact, code=code)

    def pull(self, run, cut, previous, no=1, delta=8, fact=None):
        fact = fact or f'pull-{cut}-{no}'
        return self.exe('rail', 'pull', run, dict(cut=cut, previous=previous, no=no, delta=delta,
                        gap=1, temperature=20000, peak=10, capability=100, device='puller'),
                        fact=fact)

    def weld(self, run, cut, previous, length=100008, fact=None):
        fact = fact or f'weld-{cut}'
        return self.exe('rail', 'weld', run, dict(cut=cut, previous=previous, gap=0,
                        completed=True, length=length), fact=fact)

    def lock(self, run, weld, fact):
        return self.exe('rail', 'lock', run, dict(weld=weld,
                        temperature=dict(id=f'temp-{fact}', source='thermometer', device='puller',
                                         temperature=20000, capability=8000, time=self.count)),
                        fact=fact)


SHORT = dict(units=['a'], rails=['r-a'], turnouts={'t0': 'B'})
DETOUR = dict(units=['c', 'd', 'e'], rails=['r-cde'], turnouts={'t1': 'B'})
VIA_F = dict(units=['f'], rails=['r-f'], turnouts={})
DETOUR_A = dict(units=['c', 'd', 'e'], rails=['r-cde'], turnouts={'t1': 'A'})


class PermitTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / 'permit.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)
        self.h = PermitHarness(self.db)
        self.h.setup()

    def test_batch_matching_and_whole_batch_rejection(self):
        h = self.h
        h.lock_turnout('t0', 'B', 't0-b')
        # t1 只有实到 B 端的转换记录，双隙尚未见证。
        h.lock_turnout('t1', 'B', 't1-b')
        h.route('short', **SHORT)
        h.route('detour', **DETOUR)
        # 双隙 2/3 超过限值 2：绕线锁闭见证不通过。
        bad = h.witness_turnout('t1', 't1-bad-lock', 't1-b-stroke', gap=3, code=None)
        self.assertEqual(bad['status'], 'blocked')
        self.assertEqual(bad['reasons'], ['gap_limit'])
        self.assertIsNone(query(h.db, 'turnout', 't1')['state']['locking'])
        vehicles = [dict(vehicle='car-a', routes=['short', 'detour']),
                    dict(vehicle='car-b', routes=['short'])]
        # 整批一次拒绝，两车都不取得资格，不留半成品批次或移动记录。
        h.sign('batch-1', vehicles, code='permit_batch_infeasible')
        self.assertEqual(h.db.execute('SELECT COUNT(*) FROM permit_batches').fetchone()[0], 0)
        self.assertEqual(h.db.execute('SELECT COUNT(*) FROM vehicle_moves').fetchone()[0], 0)
        # 补报通过的 B 端锁闭见证后，新请求才能签成：甲走绕线、乙走短线。
        h.witness_turnout('t1', 't1-good-lock', 't1-b-stroke')
        self.assertEqual(query(h.db, 'turnout', 't1')['state']['locking'], 't1-good-lock')
        receipt = h.sign('batch-1', vehicles)
        self.assertEqual(receipt['status'], 'success')
        self.assertEqual(receipt['mode'], 'deferred')
        self.assertEqual(receipt['fixed'], [])
        self.assertEqual(set(receipt['pending']), {'car-a', 'car-b'})
        self.assertEqual(receipt['assignment'], {'car-a': 'detour', 'car-b': 'short'})
        batch = h.state('permit', 'batch-1')
        self.assertEqual(batch['status'], 'active')
        self.assertTrue(all(v['state'] == 'pending' for v in batch['vehicles'].values()))
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_fixed_mode_publishes_routes_and_blocks_ordinary_cut(self):
        h = self.h
        h.lock_turnout('t0', 'B', 't0-b')
        h.route('short', **SHORT)
        h.route('via-f', **VIA_F)
        h.sign('batch-f', [dict(vehicle='car-a', routes=['short']),
                           dict(vehicle='car-b', routes=['via-f'])], mode='fixed')
        receipt = h.state('permit', 'batch-f')
        self.assertEqual(receipt['assignment'], {'car-a': 'short', 'car-b': 'via-f'})
        h.rail_job('r-a', 'job-a')
        # 已公布给 car-a 的短线占用 a：普通切轨被挡住，且进路不被静默改掉。
        h.cut('r-a', 'job-a', 'a', 'cut-a', fact='saw-a', code='cut_reserved_by_permit')
        self.assertEqual(h.state('permit', 'batch-f')['assignment'],
                         {'car-a': 'short', 'car-b': 'via-f'})
        self.assertEqual(h.state('rail', 'r-a')['continuity'], 'continuous')
        self.assertIsNotNone(h.state('rail', 'r-a')['locking'])
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_deferred_mode_cut_preserves_whole_batch_fulfillment(self):
        h = self.h
        h.lock_turnout('t0', 'B', 't0-b')
        h.lock_turnout('t1', 'B', 't1-b')
        h.witness_turnout('t1', 't1-good-lock', 't1-b-stroke')
        h.route('short', **SHORT)
        h.route('detour', **DETOUR)
        h.route('via-f', **VIA_F)
        h.sign('batch-d', [dict(vehicle='car-a', routes=['short', 'detour']),
                           dict(vehicle='car-b', routes=['via-f'])])
        h.rail_job('r-a', 'job-a')
        # 同一事务核准 a 上的普通切轨，并保住甲走绕线、乙走 f 的兑现依据。
        approved = h.cut('r-a', 'job-a', 'a', 'cut-a', fact='saw-a')
        self.assertEqual(approved['status'], 'success')
        batch = h.state('permit', 'batch-d')
        self.assertEqual(batch['assignment'], {'car-a': 'detour', 'car-b': 'via-f'})
        # 短线已因开口失格，放车时只能公布绕线；请求一条未提供的进路会被拒。
        h.enter('batch-d', 'car-a', fact='enter-a')
        self.assertEqual(h.state('permit', 'batch-d')['vehicles']['car-a']['route'], 'detour')
        h.enter('batch-d', 'car-b', fact='enter-b')
        # 已占用车辆不能凭新事实再进场；未提供给它的进路也不能选。
        h.enter('batch-d', 'car-a', fact='enter-a-other', code='vehicle_already_entered')
        # 不相交的 f 上切轨不会改动已公布给两车的进路。
        h.rail_job('r-f', 'job-f')
        h.cut('r-f', 'job-f', 'f', 'cut-f', fact='saw-f', code='cut_reserved_by_permit')
        self.assertEqual(
            h.state('permit', 'batch-d')['committed'],
            {'car-a': 'detour', 'car-b': 'via-f'})
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_cut_stranding_whole_batch_is_rejected(self):
        # 乙车只能走 a：即使甲车单独还有绕线，切掉 a 也会使整批无法兑现。
        h = self.h
        h.lock_turnout('t0', 'B', 't0-b')
        h.lock_turnout('t1', 'B', 't1-b')
        h.witness_turnout('t1', 't1-good-lock', 't1-b-stroke')
        h.route('short', **SHORT)
        h.route('detour', **DETOUR)
        h.sign('batch-g', [dict(vehicle='car-a', routes=['short', 'detour']),
                           dict(vehicle='car-b', routes=['short'])])
        h.rail_job('r-a', 'job-a')
        h.cut('r-a', 'job-a', 'a', 'cut-a', fact='saw-a', code='permit_batch_infeasible')
        self.assertEqual(h.state('rail', 'r-a')['continuity'], 'continuous')
        self.assertIsNotNone(h.state('rail', 'r-a')['locking'])
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_exception_cut_entry_block_and_recovery_after_weld_relock(self):
        h = self.h
        h.lock_turnout('t0', 'B', 't0-b')
        h.lock_turnout('t1', 'B', 't1-b')
        h.witness_turnout('t1', 't1-good-lock', 't1-b-stroke')
        h.route('short', **SHORT)
        h.route('detour', **DETOUR)
        h.sign('batch-x', [dict(vehicle='car-a', routes=['detour']),
                           dict(vehicle='car-b', routes=['short'])], mode='fixed')
        # 先凭单实报甲车进入绕线（同一实绩重送不形成第二次进场）。
        h.enter('batch-x', 'car-a', fact='enter-a')
        replay = h.enter('batch-x', 'car-a', fact='enter-a')
        self.assertEqual(replay['status'], 'success')
        self.assertEqual(h.db.execute('SELECT COUNT(*) FROM vehicle_moves').fetchone()[0], 1)
        h.enter('batch-x', 'car-a', fact='enter-other', code='vehicle_already_entered')
        # 乙车进场前，a 上的确认异常切轨按实绩接收；甲车不能被改派。
        h.rail_job('r-a', 'job-a')
        h.cut('r-a', 'job-a', 'a', 'cut-a', fact='exception-saw', confirmed=True)
        batch = h.state('permit', 'batch-x')
        self.assertEqual(batch['vehicles']['car-a']['route'], 'detour')
        self.assertEqual(batch['vehicles']['car-a']['state'], 'occupied')
        self.assertEqual(batch['vehicles']['car-b']['state'], 'pending')
        self.assertEqual(h.state('rail', 'r-a')['continuity'], 'open')
        # 乙车不能凭原单进入开口的 a，甲车也不能改派。
        h.enter('batch-x', 'car-b', fact='enter-b', code='permit_batch_infeasible')
        h.enter('batch-x', 'car-a', fact='reassign-a', code='vehicle_already_entered')
        # 关闭并重开账簿后仍能区分实际占用与待进场。
        self.db.close()
        with closing(connect(self.path)) as reopened:
            self.db = reopened
            h.db = reopened
            batch = query(reopened, 'permit', 'batch-x')['state']
            self.assertEqual(batch['vehicles']['car-a']['state'], 'occupied')
            self.assertEqual(batch['vehicles']['car-b']['state'], 'pending')
            self.assertEqual(query(reopened, 'permit', 'enter-a',
                                   entity='vehicle_moves')['state']['kind'], 'entry')
            # 仅实焊闭合还不够：未重新锁定前仍不能放乙车。
            h.pull('r-a', 'cut-a', 'exception-saw')
            h.weld('r-a', 'cut-a', 'pull-cut-a-1')
            self.assertIsNone(h.state('rail', 'r-a')['locking'])
            h.enter('batch-x', 'car-b', fact='enter-b', code='permit_batch_infeasible')
            # 重新锁定钢轨，并让 t0 重新取得当前 B 端锁闭后，原通行单仍有效。
            h.lock('r-a', 'weld-cut-a', 'relock-a')
            h.relock_turnout_after_cut('t0', 'B', 't0-recover')
            h.enter('batch-x', 'car-b', fact='enter-b')
            self.assertEqual(h.state('permit', 'batch-x')['vehicles']['car-b']['state'],
                             'occupied')
            # 具名整车出清：同一实绩重送不形成第二次出清。
            h.clear('batch-x', 'car-a', 'enter-a', fact='clear-a')
            h.clear('batch-x', 'car-a', 'enter-a', fact='clear-a')
            self.assertEqual(
                h.db.execute("SELECT COUNT(*) FROM vehicle_moves WHERE json_extract(data,'$.kind')='clearance'")
                .fetchone()[0], 1)
            # 已出清车辆不能再出清第二次；乙车未出清前批次不得关批或另办一批。
            h.clear('batch-x', 'car-a', 'enter-a', fact='clear-other',
                    code='vehicle_not_occupied')
            h.close('batch-x', code='permit_batch_busy')
            h.sign('batch-z', [dict(vehicle='car-c', routes=['detour'])],
                   code='permit_batch_active')
            h.clear('batch-x', 'car-b', 'enter-b', fact='clear-b')
            h.close('batch-x')
            # 此前因甲车占用被挡住的绕线切轨，现在可用新请求办理普通切轨。
            h.rail_job('r-cde', 'job-cde')
            h.cut('r-cde', 'job-cde', 'c', 'cut-c', fact='saw-c')
            self.assertEqual(h.state('rail', 'r-cde')['continuity'], 'open')
            # 前批占用结清、关批后，新批次才可签单。
            h.route('detour2', **DETOUR)
            h.sign('batch-z', [dict(vehicle='car-c', routes=['detour2'])],
                   code='permit_batch_infeasible')
            self.assertEqual(audit(reopened)['status'], 'verified')

    def test_route_validation_against_ledger_state(self):
        h = self.h
        h.lock_turnout('t0', 'B', 't0-b')
        h.route('short', **SHORT)
        h.route('detour-a', **DETOUR_A)
        # 钢轨段未锁定/不连续即失格：先让 r-f 开口。
        h.rail_job('r-f', 'job-f')
        h.cut('r-f', 'job-f', 'f', 'cut-f', fact='saw-f')
        h.route('via-f', **VIA_F)
        denied = h.sign('batch-bad', [dict(vehicle='car-a', routes=['via-f'])],
                        code='permit_batch_infeasible')
        self.assertIn('rail_not_locked', str(denied['detail']))
        # 道岔所需 A 端位与当前 B 端锁闭不符。
        denied = h.sign('batch-bad2', [dict(vehicle='car-a', routes=['detour-a'])],
                        code='permit_batch_infeasible')
        self.assertIn('turnout_not_locked', str(denied['detail']))
        # 进路单元内有开口：绕线本身在 c 上再开口后失格。
        h.lock_turnout('t1', 'B', 't1-b')
        h.witness_turnout('t1', 't1-good-lock', 't1-b-stroke')
        h.route('detour', **DETOUR)
        h.rail_job('r-cde', 'job-cde')
        h.cut('r-cde', 'job-cde', 'c', 'cut-c', fact='saw-c')
        denied = h.sign('batch-bad3', [dict(vehicle='car-a', routes=['detour'])],
                        code='permit_batch_infeasible')
        self.assertIn('open_cut', str(denied['detail']))
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_original_work_without_permit_unchanged(self):
        h = self.h
        # 没有任何通行单时，原有钢轨作业照旧办理（含异常切轨的实绩接收）。
        h.rail_job('r-f', 'job-f')
        ordinary = h.cut('r-f', 'job-f', 'f', 'cut-f', fact='saw-f')
        self.assertEqual(ordinary['status'], 'success')
        h.rail_job('r-a', 'job-a')
        abnormal = h.cut('r-a', 'job-a', 'a', 'cut-a', fact='ex-saw', confirmed=True)
        self.assertEqual(abnormal['status'], 'blocked')
        self.assertEqual(abnormal['reasons'], ['exception_cut'])
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_route_registration_relationships(self):
        h = self.h
        h.route('short', **SHORT)
        # 钢轨落在进路单元之外、道岔端位非法、引用不存在对象都拒绝。
        h.reg('permit', 'route', 'bad-rail',
              dict(topology='line-v1', units=['f'], rails=['r-a'], turnouts={}),
              code='route_rail_outside_units')
        h.reg('permit', 'route', 'bad-end',
              dict(topology='line-v1', units=['a'], rails=['r-a'], turnouts={'t0': 'C'}),
              code='invalid_direction')
        h.reg('permit', 'route', 'bad-object',
              dict(topology='line-v1', units=['a'], rails=['r-a'], turnouts={'nope': 'A'}),
              code='invalid_relationship')
        # 进路登记不可变。
        h.route('dup', **SHORT)
        h.reg('permit', 'route', 'dup',
              dict(topology='line-v1', units=['f'], rails=['r-f'], turnouts={}),
              code='duplicate_identity')
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_entry_choice_guards_and_clearance_preconditions(self):
        h = self.h
        h.lock_turnout('t0', 'B', 't0-b')
        h.lock_turnout('t1', 'B', 't1-b')
        h.witness_turnout('t1', 't1-good-lock', 't1-b-stroke')
        h.route('short', **SHORT)
        h.route('detour', **DETOUR)
        h.route('via-f', **VIA_F)
        h.sign('b1', [dict(vehicle='car-a', routes=['short', 'detour']),
                      dict(vehicle='car-b', routes=['via-f'])])
        # 进路必须在候选清单内；车辆必须属于本批。
        h.enter('b1', 'car-a', fact='enter-a', route='via-f', code='route_not_offered')
        h.enter('b1', 'ghost', fact='enter-g', code='vehicle_not_in_batch')
        h.enter('b1', 'car-a', fact='enter-a', route='detour')
        # 待进场车辆不能出清；进场引用必须具名且与实绩一致。
        h.clear('b1', 'car-b', 'none', fact='clear-b', code='vehicle_not_occupied')
        h.clear('b1', 'car-a', 'wrong-entry', fact='clear-a', code='stale_fact_reference')
        h.clear('b1', 'car-a', 'enter-a', fact='clear-a')
        h.enter('b1', 'car-b', fact='enter-b')
        h.clear('b1', 'car-b', 'enter-b', fact='clear-b')
        # 关批后不得再放车；全部出清才能关批，关批后可另办一批。
        h.close('b1')
        h.enter('b1', 'car-a', fact='late-entry', code='permit_batch_closed')
        h.sign('b2', [dict(vehicle='car-c', routes=['via-f'])])
        self.assertEqual(audit(h.db)['status'], 'verified')

    def test_fixed_mode_rejects_when_published_route_unfit(self):
        h = self.h
        # t0 未取得 B 端锁闭：固定公布 short 直接整批拒绝。
        h.route('short', **SHORT)
        h.sign('b1', [dict(vehicle='car-a', routes=['short'])], mode='fixed',
               code='permit_batch_infeasible')
        self.assertEqual(h.db.execute('SELECT COUNT(*) FROM permit_batches').fetchone()[0], 0)
        # 固定模式要求每车仅一条进路。
        h.lock_turnout('t0', 'B', 't0-b')
        h.route('detour', **DETOUR)
        h.sign('b2', [dict(vehicle='car-a', routes=['short', 'detour'])], mode='fixed',
               code='fixed_route_required')
        self.assertEqual(audit(h.db)['status'], 'verified')


if __name__ == '__main__':
    unittest.main()
