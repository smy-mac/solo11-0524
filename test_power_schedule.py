"""送电排程单（共享便携电源）的离线验收测试。

全部案例使用独立轨道单元上的道岔与临时 SQLite 账簿：甲在 ua、乙在 ub、
对照道岔在 uc，单元之间不建相邻关系，也不登记钢轨/道床，因此互锁与共用
轨道时序不会先于电源规则挡住报送。

覆盖题面全部硬验收：
* 60 W 电源：甲可第 10/11 秒、乙只能第 10 秒，申请先列甲也签出乙 10/甲 11；
  甲也限第 10 秒则整单拒绝且不留任何送电资格。
* 100 W 两种排序：priority_first 签甲 10、峰值 100；peak_first 签甲 12、峰值 60；
  两份安排据实执行，第 12 秒甲锁闭见证的不同交班结果。
* 超本段上限的普通分段整笔拒绝且状态不前进，新请求报正确分段成功；
  未加入电源批次的道岔沿用原流程。
* 异常行程入账（35 mm / 70 J）并停供，重开账簿后原单开动乙仍被挡；
  具名复验引用异常后恢复，乙按原时段开动；原异常重放不重复计能、不重新停供。
"""

import json
import subprocess
import sys
import sysconfig
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from track_ledger.power import (DEFAULT_POLICY, POLICY_PEAK_FIRST, POLICY_PRIORITY_FIRST,
                                solve_order)
from track_ledger.storage import apply, audit, connect, initialize, query, versions
from track_ledger.values import Rejected

ROOT = Path(__file__).resolve().parent


class World:
    """一个临时账簿 + 两条互不相邻的独立轨道单元上的道岔。"""

    def __init__(self, path):
        self.path = Path(path)
        self.db = connect(self.path)
        initialize(self.db)
        self._seq = 0

    def close(self):
        self.db.close()

    def reopen(self):
        self.db.close()
        self.db = connect(self.path)
        return self.db

    def envelope(self, kind, obj, payload, time, *, key=None, fact=None,
                  source='synthetic-power', expected=None):
        self._seq += 1
        request = dict(key=key or f'key-{self._seq}', kind=kind, object=obj,
                       payload=payload, time=time,
                       expected=versions(self.db) if expected is None else expected)
        if fact is not None:
            request.update(fact_id=fact, source=source)
        return request

    def send(self, kind, obj, payload, time, *, system='turnout', mode='execute',
             key=None, fact=None, source='synthetic-power'):
        request = self.envelope(kind, obj, payload, time, key=key, fact=fact, source=source)
        return apply(self.db, system, mode, request)

    def setup_line(self, turnouts=('jia', 'yi')):
        units = [dict(id='ua', km=0, tracks=['left', 'right']),
                 dict(id='ub', km=1000, tracks=['left', 'right']),
                 dict(id='uc', km=2000, tracks=['left', 'right'])]
        relations = {'jia': ('ua',), 'yi': ('ub',), 'free': ('uc',)}
        topo_turnouts = {t: {'units': list(relations[t]), 'bases': list(relations[t])}
                         for t in turnouts}
        self.send('topology', 'line-power', dict(units=units, turnouts=topo_turnouts), 1,
                  system='turnout', mode='register', key='topology')
        self.send('rules', 'power-rules', {}, 2,
                  system='turnout', mode='register', key='rules')
        open_time = {'jia': 3, 'yi': 4, 'free': 5}
        for t in turnouts:
            unit = relations[t][0]
            self.send('turnout', t, dict(topology='line-power', rules='power-rules',
                      observation=f'opening-{t}', units=[unit], state='A',
                      travel=[80, 80], baseline_ready=True, baseline_rail=True),
                      open_time[t], system='turnout', mode='register',
                      key=f'open-{t}', fact=f'opening-{t}')

    def witness_payload(self, arrival, at, *, label, gap_a=2, gap_b=1,
                        direction='B', gen=0):
        def proof(role, **extra):
            data = dict(id=f'{label}-{role}', source=f'source-{role}', time=at,
                        generation=gen, arrival=arrival)
            data.update(extra)
            return data
        return dict(generation=gen, arrival=arrival,
                    gaps=[proof('gauge-a', gap=gap_a), proof('gauge-b', gap=gap_b)],
                    mechanical=proof('mechanical', direction=direction),
                    contact=proof('contact', direction=direction))


class SolverTests(unittest.TestCase):
    def test_60w_swaps_start_despite_application_order(self):
        items = [
            {'turnout': 'jia', 'target': 'B', 'choices': [10, 11],
             'segments': [{'duration': 1, 'power': 40}]},
            {'turnout': 'yi', 'target': 'B', 'choices': [10],
             'segments': [{'duration': 1, 'power': 40}]},
        ]
        plan = solve_order(60, items)
        self.assertIsNotNone(plan)
        starts = {item['turnout']: item['start'] for item in plan['items']}
        self.assertEqual(starts, {'jia': 11, 'yi': 10})
        self.assertEqual(plan['peak'], 40)
        yi = next(i for i in plan['items'] if i['turnout'] == 'yi')
        jia = next(i for i in plan['items'] if i['turnout'] == 'jia')
        self.assertEqual(yi['segments'][0]['seconds'], [10])
        self.assertEqual(jia['segments'][0]['seconds'], [11])

    def test_60w_all_locked_side_rejects_whole_batch(self):
        items = [
            {'turnout': 'jia', 'choices': [10], 'segments': [{'duration': 1, 'power': 40}]},
            {'turnout': 'yi', 'choices': [10], 'segments': [{'duration': 1, 'power': 40}]},
        ]
        self.assertIsNone(solve_order(60, items))

    def test_policy_ordering_on_100w_order(self):
        items = [
            {'turnout': 'yi', 'target': 'B', 'choices': [10],
             'segments': [{'duration': 2, 'power': 60}]},
            {'turnout': 'jia', 'target': 'B', 'start_range': [10, 12],
             'segments': [{'duration': 2, 'power': 40}]},
        ]
        first = solve_order(100, items, policy=POLICY_PRIORITY_FIRST, priority='jia')
        second = solve_order(100, items, policy=POLICY_PEAK_FIRST, priority='jia')
        self.assertEqual({i['turnout']: i['start'] for i in first['items']},
                         {'yi': 10, 'jia': 10})
        self.assertEqual(first['peak'], 100)
        jia_first = next(i for i in first['items'] if i['turnout'] == 'jia')
        self.assertEqual((jia_first['start'], jia_first['finish']), (10, 12))
        self.assertEqual({i['turnout']: i['start'] for i in second['items']},
                         {'yi': 10, 'jia': 12})
        self.assertEqual(second['peak'], 60)
        jia_second = next(i for i in second['items'] if i['turnout'] == 'jia')
        self.assertEqual((jia_second['start'], jia_second['finish']), (12, 14))
        # 默认排序就是交班时刻优先。
        self.assertEqual(DEFAULT_POLICY, POLICY_PRIORITY_FIRST)
        default = solve_order(100, items, priority='jia')
        self.assertEqual(default['policy'], POLICY_PRIORITY_FIRST)
        self.assertEqual(default['items'][1]['start'], 10)

    def test_half_open_boundary_and_exact_decimals(self):
        plan = solve_order(40, [{'turnout': 'j', 'choices': [10], 'segments': [
            {'duration': 1, 'power': 40}, {'duration': 1, 'power': 40}]}])
        self.assertEqual(plan['peak'], 40)
        self.assertEqual([s['begin'] for s in plan['items'][0]['segments']], [10, 11])
        # 前段结束的那一秒归下一段：相邻两台在边界相接也不重叠。
        adjacent = solve_order(40, [
            {'turnout': 'a', 'choices': [10], 'segments': [{'duration': 1, 'power': 40}]},
            {'turnout': 'b', 'choices': [11], 'segments': [{'duration': 1, 'power': 40}]}])
        self.assertEqual(adjacent['peak'], 40)
        decimal = solve_order('0.5', [{'turnout': 'd', 'choices': [0],
                                        'segments': [{'duration': 1, 'power': '0.25'}]}])
        self.assertEqual(decimal['peak'], Fraction(1, 4))

    def test_batch_size_and_distinct_turnouts(self):
        with self.assertRaises(Rejected):
            solve_order(1000, [{'turnout': f't{i}', 'choices': [0],
                                'segments': [{'duration': 1, 'power': 1}]} for i in range(7)])
        with self.assertRaises(Rejected):
            solve_order(1000, [{'turnout': 'same', 'choices': [0],
                                'segments': [{'duration': 1, 'power': 1}]},
                               {'turnout': 'same', 'choices': [0],
                                'segments': [{'duration': 1, 'power': 1}]}])


class PowerScheduleAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.world = World(Path(self.directory) / 'main.sqlite')
        self.addCleanup(self.world.close)

    def sign_60(self, world, order='order-60', supply='ps-60', *, jia_choices=(10, 11),
                yi_choices=(10,), policy=None, priority=None, capacity=60):
        items = [
            {'turnout': 'jia', 'target': 'B', 'choices': list(jia_choices),
             'segments': [{'duration': 1, 'power': 40}]},
            {'turnout': 'yi', 'target': 'B', 'choices': list(yi_choices),
             'segments': [{'duration': 1, 'power': 40}]},
        ]
        payload = dict(supply=supply, capacity=capacity, items=items)
        if policy is not None:
            payload['policy'] = policy
        if priority is not None:
            payload['priority'] = priority
        return world.send('sign', order, payload, 5, system='power', mode='register',
                          key=f'sign-{order}')

    def test_60w_receipt_swap_and_whole_order_rejection_leaves_no_qualification(self):
        self.world.setup_line(('jia', 'yi'))
        result = self.sign_60(self.world)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(result['default_policy'], DEFAULT_POLICY)
        starts = {item['turnout']: item['start'] for item in result['items']}
        self.assertEqual(starts, {'jia': 11, 'yi': 10})
        self.assertEqual(result['peak'], 40)
        # 排程回执可从原账查询：订单与每项资格各有持久行。
        order_state = query(self.world.db, 'power', 'order-60')['state']
        self.assertEqual({i['turnout']: i['start'] for i in order_state['items']},
                         {'jia': 11, 'yi': 10})
        grant_jia = query(self.world.db, 'power', 'order-60@jia',
                          entity='power_grants')['state']
        self.assertEqual((grant_jia['start'], grant_jia['target']), (11, 'B'))
        self.assertEqual(grant_jia['segments'][0]['seconds'], [11])
        self.assertEqual(audit(self.world.db)['status'], 'verified')

        # 甲也只能第 10 秒：另起一本干净账簿办同一单，必须整单拒绝且零资格行。
        bad = World(Path(self.directory) / 'bad.sqlite')
        self.addCleanup(bad.close)
        bad.setup_line(('jia', 'yi'))
        denied = self.sign_60(bad, order='order-bad', supply='ps-bad',
                              jia_choices=(10,), yi_choices=(10,))
        self.assertEqual(denied['status'], 'denied')
        self.assertEqual(denied['code'], 'power_schedule_infeasible')
        for table in ('power_supplies', 'power_orders', 'power_grants',
                      'power_incidents', 'power_reinspections'):
            self.assertEqual(bad.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0,
                             table)
        with self.assertRaises(Rejected):
            query(bad.db, 'power', 'order-bad')
        self.assertEqual(audit(bad.db)['status'], 'verified')

    def test_two_policies_executed_and_handover_at_second_12(self):
        # ---- 排序一：指定甲尽早完工（默认），同等完工压低峰值 -> 甲 10，峰值 100 ----
        a = World(Path(self.directory) / 'policy-a.sqlite')
        self.addCleanup(a.close)
        a.setup_line(('jia', 'yi'))
        order_payload = dict(
            supply='ps-100', capacity=100, policy=POLICY_PRIORITY_FIRST, priority='jia',
            items=[
                {'turnout': 'yi', 'target': 'B', 'choices': [10],
                 'segments': [{'duration': 2, 'power': 60}]},
                {'turnout': 'jia', 'target': 'B', 'start_range': [10, 12],
                 'segments': [{'duration': 2, 'power': 40}]},
            ])
        signed_a = a.send('sign', 'order-prio', order_payload, 5, system='power',
                          mode='register', key='sign-prio')
        self.assertEqual(signed_a['status'], 'success')
        starts_a = {i['turnout']: i['start'] for i in signed_a['items']}
        self.assertEqual(starts_a, {'yi': 10, 'jia': 10})
        self.assertEqual(signed_a['peak'], 100)

        a.send('start', 'yi', dict(conversion='yi-conv', target='B'), 10, key='yi-start-a')
        a.send('start', 'jia', dict(conversion='jia-conv', target='B'), 10, key='jia-start-a')
        yi_seg_a = a.send('segment', 'yi', dict(
            conversion='yi-conv', generation=0, no=1, start=10,
            **{'from': [0, 0], 'to': [80, 80]}, power=60, thrust=50), 12,
            key='yi-seg-a-key', fact='yi-seg-1')
        jia_seg_a = a.send('segment', 'jia', dict(
            conversion='jia-conv', generation=0, no=1, start=10,
            **{'from': [0, 0], 'to': [80, 80]}, power=40, thrust=50), 12,
            key='jia-seg-a-key', fact='jia-arrival')
        self.assertEqual((yi_seg_a['status'], yi_seg_a['energy']), ('success', 120))
        self.assertEqual((jia_seg_a['status'], jia_seg_a['energy']), ('success', 80))

        # 用行程回执对功率：两笔实报分段在第 10、11 秒叠加恰为铭牌 100 W。
        yi_receipt = query(a.db, 'turnout', 'yi-seg-1', entity='stroke_receipts')['state']
        jia_receipt = query(a.db, 'turnout', 'jia-arrival', entity='stroke_receipts')['state']
        overlay = {}
        for receipt in (yi_receipt, jia_receipt):
            for second in range(receipt['start'], receipt['end']):
                overlay[second] = overlay.get(second, 0) + receipt['power']
        self.assertEqual(overlay, {10: Fraction(100, 1), 11: Fraction(100, 1)})
        self.assertLessEqual(max(overlay.values()), 100)
        self.assertEqual(jia_receipt['start'], 10)
        self.assertEqual(jia_receipt['end'], 12)

        # 第 12 秒经正常 witness 入口报甲锁闭：B 端实到回执已在，双隙合格、来源独立。
        witness_a = a.send('witness', 'jia',
                           a.witness_payload('jia-arrival', 12, label='jia-lock-a'),
                           12, key='jia-witness-a-key', fact='jia-lock-a')
        self.assertEqual(witness_a['status'], 'success')
        self.assertEqual(witness_a['locking'], 'jia-lock-a')
        jia_state_a = query(a.db, 'turnout', 'jia')['state']
        self.assertEqual(jia_state_a['locking'], 'jia-lock-a')
        self.assertEqual(jia_state_a['arrival']['direction'], 'B')
        self.assertEqual(audit(a.db)['status'], 'verified')

        # ---- 排序二：整批峰值最低优先，再尽早完成甲 -> 甲 12，峰值 60 ----
        b = World(Path(self.directory) / 'policy-b.sqlite')
        self.addCleanup(b.close)
        b.setup_line(('jia', 'yi'))
        order_payload_b = dict(order_payload, policy=POLICY_PEAK_FIRST, priority='jia')
        signed_b = b.send('sign', 'order-peak', order_payload_b, 5, system='power',
                          mode='register', key='sign-peak')
        self.assertEqual(signed_b['status'], 'success')
        starts_b = {i['turnout']: i['start'] for i in signed_b['items']}
        self.assertEqual(starts_b, {'yi': 10, 'jia': 12})
        self.assertEqual(signed_b['peak'], 60)

        b.send('start', 'yi', dict(conversion='yi-conv', target='B'), 10, key='yi-start-b')
        b.send('segment', 'yi', dict(
            conversion='yi-conv', generation=0, no=1, start=10,
            **{'from': [0, 0], 'to': [80, 80]}, power=60, thrust=50), 12,
            key='yi-seg-b-key', fact='yi-seg-1')
        b.send('start', 'jia', dict(conversion='jia-conv', target='B'), 12, key='jia-start-b')

        # 第 12 秒报甲锁闭见证：这次试车的 B 端实到回执尚不存在，正常入口拒绝。
        early_witness = b.send('witness', 'jia',
                               b.witness_payload('jia-arrival', 12, label='jia-witness-early'),
                               12, key='jia-witness-early-key', fact='jia-witness-early')
        self.assertEqual(early_witness['status'], 'denied')
        self.assertEqual(early_witness['code'], 'arrival_required')
        jia_state_b = query(b.db, 'turnout', 'jia')['state']
        self.assertIsNone(jia_state_b['arrival'])
        self.assertIsNone(jia_state_b['locking'])
        with self.assertRaises(Rejected):
            query(b.db, 'turnout', 'jia-witness-early', entity='lock_witnesses')

        # 第 14 秒甲走完 [12,14) 才实到；凭合格见证交验成功。
        jia_seg_b = b.send('segment', 'jia', dict(
            conversion='jia-conv', generation=0, no=1, start=12,
            **{'from': [0, 0], 'to': [80, 80]}, power=40, thrust=50), 14,
            key='jia-seg-b-key', fact='jia-arrival')
        self.assertEqual(jia_seg_b['status'], 'success')
        self.assertEqual(jia_seg_b['energy'], 80)
        arrival_b = query(b.db, 'turnout', 'jia')['state']['arrival']
        self.assertEqual((arrival_b['fact_id'], arrival_b['time']), ('jia-arrival', 14))
        witness_b = b.send('witness', 'jia',
                           b.witness_payload('jia-arrival', 14, label='jia-lock-b'),
                           14, key='jia-witness-b-key', fact='jia-lock-b')
        self.assertEqual(witness_b['status'], 'success')
        self.assertEqual(witness_b['locking'], 'jia-lock-b')
        self.assertEqual(audit(b.db)['status'], 'verified')

    def test_over_cap_segment_rejected_atomically_then_correct_and_free_turnout(self):
        w = self.world
        w.setup_line(('jia', 'free'))
        # 单台甲的排程单（乙不在本批）。
        sign = w.send('sign', 'order-cap', dict(
            supply='ps-cap', capacity=60,
            items=[{'turnout': 'jia', 'target': 'B', 'choices': [10],
                    'segments': [{'duration': 1, 'power': 40}]}]),
            6, system='power', mode='register', key='sign-cap')
        self.assertEqual(sign['status'], 'success')
        w.send('start', 'jia', dict(conversion='jia-conv', target='B'), 10, key='jia-start-cap')

        bad = w.send('segment', 'jia', dict(
            conversion='jia-conv', generation=0, no=1, start=10,
            **{'from': [0, 0], 'to': [80, 80]}, power=70, thrust=50), 11,
            key='bad-cap-key', fact='bad-cap-fact')
        self.assertEqual(bad['status'], 'denied')
        self.assertEqual(bad['code'], 'power_cap_exceeded')
        self.assertEqual(bad['detail']['limit'], 40)
        self.assertEqual(bad['detail']['actual'], 70)

        # 拒绝是整笔事务回滚：实位、累计能量、下一段序号都保持原值。
        blade = query(w.db, 'turnout', 'jia', entity='blade_positions')['state']
        self.assertEqual(blade['positions'], [0, 0])
        self.assertTrue(blade['trusted'])
        conversion = query(w.db, 'turnout', 'jia-conv')['state']
        self.assertEqual((conversion['status'], conversion['energy'],
                          conversion['last_end'], conversion['segments']),
                         ('moving', 0, 10, []))
        with self.assertRaises(Rejected):
            query(w.db, 'turnout', 'bad-cap-fact', entity='stroke_receipts')

        # 用新请求报正确分段：同口径 [10,11)、40 W，成功并实到 B。
        good = w.send('segment', 'jia', dict(
            conversion='jia-conv', generation=0, no=1, start=10,
            **{'from': [0, 0], 'to': [80, 80]}, power=40, thrust=50), 11,
            key='good-cap-key', fact='good-cap-seg')
        self.assertEqual(good['status'], 'success')
        self.assertEqual(good['positions'], [80, 80])
        self.assertEqual(good['energy'], 40)
        self.assertEqual(query(w.db, 'turnout', 'jia-conv')['state']['energy'], 40)

        # 未加入电源试车的 free 道岔沿用原报送流程，不受电源闸口影响。
        w.send('start', 'free', dict(conversion='free-conv', target='B'), 10, key='free-start')
        free_seg = w.send('segment', 'free', dict(
            conversion='free-conv', generation=0, no=1, start=10,
            **{'from': [0, 0], 'to': [80, 80]}, power=40, thrust=50), 11,
            key='free-seg-key', fact='free-seg')
        self.assertEqual(free_seg['status'], 'success')
        self.assertIsNone(query(w.db, 'turnout', 'free-conv')['state']['power'])
        self.assertEqual(audit(w.db)['status'], 'verified')

    def test_anomaly_stops_supply_survives_reopen_reinspect_restores(self):
        w = self.world
        w.setup_line(('jia', 'yi'))
        signed = w.send('sign', 'order-anom', dict(
            supply='ps-anom', capacity=60,
            items=[
                {'turnout': 'jia', 'target': 'B', 'choices': [10],
                 'segments': [{'duration': 1, 'power': 40}]},
                {'turnout': 'yi', 'target': 'B', 'choices': [12],
                 'segments': [{'duration': 1, 'power': 40}]},
            ]), 5, system='power', mode='register', key='sign-anom')
        self.assertEqual(signed['status'], 'success')

        w.send('start', 'jia', dict(conversion='jia-conv', target='B'), 10, key='jia-start-anom')
        exc_request = w.envelope('exception_stroke', 'jia', dict(
            conversion='jia-conv', generation=0, no=1, start=10, confirmed=True,
            **{'from': [0, 0], 'to': [35, 35]}, power=70, thrust=50), 11,
            key='jia-exc-key', fact='jia-exception-70', source='field-confirmation')
        exc = apply(w.db, 'turnout', 'execute', exc_request)
        self.assertEqual(exc['status'], 'blocked')
        self.assertIn('exception_stroke', exc['reasons'])
        self.assertIn('power_supply_stopped', exc['reasons'])
        self.assertIn('power_segment_cap_exceeded', exc['reasons'])
        self.assertEqual((exc['positions'], exc['energy'], exc['accumulated']),
                         ([35, 35], 70, 70))
        self.assertEqual(query(w.db, 'turnout', 'jia')['state']['positions'], [35, 35])
        incident = query(w.db, 'power', 'jia-exception-70', entity='power_incidents')['state']
        self.assertEqual((incident['power'], incident['cap'], incident['positions'],
                          incident['energy']), (70, 40, [35, 35], 70))
        supply = query(w.db, 'power', 'ps-anom')['state']
        self.assertEqual(supply['status'], 'stopped')
        self.assertEqual(supply['stop']['incident'], 'jia-exception-70')

        # 重开 SQLite 账簿：停供状态与原单都在。
        db2 = w.reopen()
        self.assertEqual(query(db2, 'power', 'ps-anom')['state']['status'], 'stopped')
        self.assertEqual(query(db2, 'power', 'order-anom')['state']['items'][1]['start'], 12)

        # 凭原单在第 12 秒开动乙，即使乙时段本身容量足额，仍被电源资格挡住。
        blocked = w.send('start', 'yi', dict(conversion='yi-conv', target='B'), 12,
                         key='yi-start-blocked')
        self.assertEqual(blocked['status'], 'denied')
        self.assertEqual(blocked['code'], 'power_supply_stopped')
        self.assertEqual(query(db2, 'turnout', 'yi')['state']['active'], None)
        with self.assertRaises(Rejected):
            query(db2, 'turnout', 'yi-conv')

        # 该秒提交引用这次异常的具名电源复验回执。
        review = w.send('reinspect', 'ps-anom', dict(
            anomaly='jia-exception-70',
            observation='named-power-reinspection-after-confirmed-overload'),
            12, system='power', mode='execute', key='recheck-1',
            fact='power-recheck-1', source='named-power-review-team')
        self.assertEqual(review['status'], 'success')
        self.assertTrue(review['restored'])
        supply_after = query(db2, 'power', 'ps-anom')['state']
        self.assertEqual(supply_after['status'], 'qualified')
        review_row = query(db2, 'power', 'power-recheck-1',
                           entity='power_reinspections')['state']
        self.assertEqual((review_row['anomaly'], review_row['result']),
                         ('jia-exception-70', 'restored'))

        # 再用新请求按原时段开动乙，并正常接一段。
        yi_start = w.send('start', 'yi', dict(conversion='yi-conv', target='B'), 12,
                          key='yi-start-ok')
        self.assertEqual(yi_start['status'], 'success')
        yi_seg = w.send('segment', 'yi', dict(
            conversion='yi-conv', generation=0, no=1, start=12,
            **{'from': [0, 0], 'to': [80, 80]}, power=40, thrust=50), 13,
            key='yi-seg-ok-key', fact='yi-seg-1')
        self.assertEqual(yi_seg['status'], 'success')
        self.assertEqual(yi_seg['energy'], 40)

        # 原异常分段同键重放：返回原回执，不重复计能、不产生第二起停供。
        replayed = apply(db2, 'turnout', 'execute', dict(exc_request))
        self.assertEqual(replayed, exc)
        # 换键但同一事实身份与同一物理内容，仍返回首次回执。
        replayed_fact = apply(db2, 'turnout', 'execute',
                              dict(exc_request, key='jia-exc-replay-key'))
        self.assertEqual(replayed_fact, exc)
        self.assertEqual(query(db2, 'turnout', 'jia-conv')['state']['energy'], 70)
        self.assertEqual(query(db2, 'turnout', 'jia', entity='blade_positions')['state']['positions'],
                         [35, 35])
        self.assertEqual(db2.execute('SELECT COUNT(*) FROM power_incidents').fetchone()[0], 1)
        self.assertEqual(db2.execute(
            "SELECT COUNT(*) FROM stroke_receipts WHERE ref_conversion='jia-conv'").fetchone()[0], 1)
        self.assertEqual(query(db2, 'power', 'ps-anom')['state']['status'], 'qualified')
        self.assertEqual(audit(db2)['status'], 'verified')

    def test_cli_sign_and_query_power_order(self):
        cli = World(Path(self.directory) / 'cli.sqlite')
        self.addCleanup(cli.close)
        cli.setup_line(('jia', 'yi'))
        envelope = cli.envelope('sign', 'order-cli', dict(
            supply='ps-cli', capacity=60,
            items=[
                {'turnout': 'jia', 'choices': [10, 11],
                 'segments': [{'duration': 1, 'power': 40}]},
                {'turnout': 'yi', 'choices': [10],
                 'segments': [{'duration': 1, 'power': 40}]},
            ]), 5, key='cli-sign')
        sign_path = Path(self.directory) / 'sign-cli.json'
        sign_path.write_text(json.dumps(envelope), encoding='utf-8')
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')

        def run_cli(*args):
            return subprocess.run([python, '-B', '-m', 'track_ledger', '--db', str(cli.path),
                                  *args], cwd=ROOT, text=True, capture_output=True, check=False)

        done = run_cli('power', 'register', '--input', str(sign_path))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual(receipt['status'], 'success')
        starts = {item['turnout']: item['start'] for item in receipt['items']}
        self.assertEqual(starts, {'jia': 11, 'yi': 10})

        queried = run_cli('power', 'query', 'order-cli')
        self.assertEqual(queried.returncode, 0, queried.stdout + queried.stderr)
        state = json.loads(queried.stdout)['state']
        self.assertEqual({i['turnout']: i['start'] for i in state['items']},
                         {'jia': 11, 'yi': 10})

        bad_envelope = cli.envelope('sign', 'order-cli-bad', dict(
            supply='ps-cli-bad', capacity=60,
            items=[{'turnout': 'jia', 'choices': [10],
                    'segments': [{'duration': 1, 'power': 40}]},
                   {'turnout': 'yi', 'choices': [10],
                    'segments': [{'duration': 1, 'power': 40}]}]), 6, key='cli-sign-bad')
        bad_path = Path(self.directory) / 'sign-cli-bad.json'
        bad_path.write_text(json.dumps(bad_envelope), encoding='utf-8')
        rejected = run_cli('power', 'register', '--input', str(bad_path))
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(json.loads(rejected.stdout)['code'], 'power_schedule_infeasible')


if __name__ == '__main__':
    unittest.main()
