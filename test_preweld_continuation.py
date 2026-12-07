"""焊前续办核定（pre-weld continuation certification）合成账验收。

全部工况都用临时 SQLite 账簿，经 storage.apply 报送入口和 storage.query 查询
入口重做，不直接调用业务处理函数。数值端点按仓内 Fraction 精确语义核对。
"""

import json
import subprocess
import sys
import sysconfig
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from track_ledger.storage import apply, audit, connect, initialize, query, versions
from track_ledger.values import Rejected, number

ROOT = Path(__file__).resolve().parent
SOURCE = 'synthetic-acceptance'

ZONE = [20900, 21100]
CAPABILITY = 1100
MAIN_TICKETS = [
    dict(id='fast', gap_from=3, gap_to=0, delta=['2', '2.25']),
    dict(id='slow-a', gap_from=3, gap_to=2, delta=['1', '1.25']),
    dict(id='slow-b', gap_from=2, gap_to=0, delta=['1.75', '2']),
]


def F(value):
    return number(value)


class Book:
    """最小报送信封构造器：每次发送前快照版本，时间/请求键单调延续。"""

    def __init__(self, db):
        self.db = db
        self.time = db.execute('SELECT COALESCE(MAX(time),0) FROM timeline').fetchone()[0]
        self.n = db.execute('SELECT COALESCE(MAX(seq),0) FROM requests').fetchone()[0]

    def send(self, kind, obj, payload, *, mode='execute', fact=None, key=None, time=None):
        self.n += 1
        if time is None:
            self.time += 1
            time = self.time
        else:
            self.time = max(self.time, time)
        request = dict(key=key or f'req-{self.n}', kind=kind, object=obj, payload=payload,
                       expected=versions(self.db), time=time)
        if fact is not None:
            request['fact_id'] = fact
            request['source'] = SOURCE
        return apply(self.db, 'rail', mode, request)

    def certify(self, cert_id, *, cut='cut-1', plan='shift-main', policy=None, key=None):
        payload = dict(cert=cert_id, cut=cut, plan=plan)
        if policy is not None:
            payload['policy'] = policy
        return self.send('certify', 'r', payload, fact=f'fact-{cert_id}',
                         key=key or f'cert-key-{cert_id}')

    def pull(self, *, fact, no, delta, gap, previous, ticket=None, temperature=21000,
             peak=10, capability=100, device='puller', cut='cut-1'):
        payload = dict(cut=cut, previous=previous, no=no,
                       delta=delta if isinstance(delta, str) else str(delta),
                       gap=gap, temperature=temperature, device=device,
                       peak=peak, capability=capability)
        if ticket is not None:
            payload['ticket'] = ticket
        return self.send('pull', 'r', payload, fact=fact)

    def weld(self, *, fact, length, previous, gap=0, completed=True, cut='cut-1'):
        return self.send('weld', 'r', dict(cut=cut, previous=previous, gap=gap,
                                           completed=completed,
                                           length=length if isinstance(length, str) else str(length)),
                         fact=fact)

    def lock(self, *, fact, weld_fact, temperature=21100, capability=CAPABILITY):
        at = self.time + 1
        return self.send('lock', 'r', dict(weld=weld_fact, temperature=dict(
            id=f'temp-{temperature}-{capability}', source='thermometer', device='puller',
            temperature=temperature, capability=capability, time=at)), fact=fact, time=at)


def build_account(book, *, tickets=MAIN_TICKETS, run_length=998, cut_gap=3,
                  zone=ZONE, capability=CAPABILITY, shift_id='shift-main',
                  cut_id='cut-1', run_id='r', position=1000):
    result = book.send('topology', 'line-v1', dict(
        units=[dict(id='u', km=1000, tracks=['left', 'right'])],
        rails={run_id: {'u': 1}}, turnouts={}), mode='register')
    assert result['status'] == 'success', result
    result = book.send('rules', 'synthetic-v1',
                       dict(neutral_min=19000, neutral_max=23000), mode='register')
    assert result['status'] == 'success', result
    result = book.send('run', run_id, dict(
        topology='line-v1', rules='synthetic-v1', observation='opening-run', state='continuous',
        units=['u'], L0=1000, T0=20000, a={'numerator': 1, 'denominator': 1000},
        k=1000, length=run_length), mode='register', fact='fact-opening-run')
    assert result['status'] == 'success', result
    result = book.send('job', 'release', dict(run=run_id), mode='register')
    assert result['status'] == 'success', result
    result = book.send('cut', run_id, dict(job='release', units=['u'], unit='u',
                                           position=position, cut=cut_id, gap=cut_gap),
                       fact='fact-saw')
    assert result['status'] == 'success', result
    result = book.send('shift', shift_id, dict(
        topology='line-v1', rules='synthetic-v1', observation='shift-handover',
        zone=zone, capability=capability, tickets=tickets), mode='register',
        fact=f'fact-{shift_id}')
    assert result['status'] == 'success', result
    return book


class PreweldCertificationTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / 'ledger.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)
        self.book = Book(self.db)

    def reopen(self):
        self.db.close()
        db = connect(self.path)
        initialize(db)
        self.addCleanup(db.close)
        self.db = db
        return Book(db)

    def state(self, entity, ident):
        return query(self.db, 'rail', ident, entity=entity)['state']

    def test_union_segments_and_default_fast_issuance(self):
        build_account(self.book)
        result = self.book.certify('cert-main')  # 不传 policy，取默认签发办法
        self.assertEqual(result['status'], 'success', result)

        union = [(seg['lo'], seg['hi']) for seg in result['reachable_union']]
        self.assertEqual(union, [(F('1000'), F('1000.25')),
                                 (F('1000.75'), F('1001.25'))])
        for point in ('1000', '1000.25', '1000.75', '1001.25'):
            self.assertTrue(any(lo <= F(point) <= hi for lo, hi in union), point)
        # 两个端点段之间的 1000.5 根本不可达，不得计入并集。
        self.assertFalse(any(lo <= F('1000.5') <= hi for lo, hi in union))
        self.assertEqual(result['zone_lockable'], {'lo': F(1000), 'hi': F(1002)})

        # 默认办法：最少实遍优先 → 快票一遍、目标 1000.25、最小余量 250。
        self.assertEqual(result['policy'], 'fast')
        issuance = result['issuance']
        self.assertEqual(issuance['passes'], 1)
        self.assertEqual(issuance['target'], F('1000.25'))
        self.assertEqual(issuance['min_margin'], F(250))
        self.assertEqual([step['id'] for step in issuance['route']], ['fast'])
        self.assertEqual(issuance['route'][0]['planned_delta'], F('2.25'))
        self.assertEqual(issuance['segment'], {'lo': F(1000), 'hi': F('1000.25')})

        # 当前可签发的首步票及增量范围：快票与慢路线首票都在，慢票 C 不是首步。
        first = {step['ticket']: step for step in result['first_steps']}
        self.assertEqual(set(first), {'fast', 'slow-a'})
        self.assertEqual((first['fast']['delta_min'], first['fast']['delta_max']),
                         (F(2), F('2.25')))
        self.assertEqual((first['slow-a']['delta_min'], first['slow-a']['delta_max']),
                         (F(1), F('1.25')))

        # 同一次核定的回执同时列清两种签发取向；默认获准的是 fast。
        choices = result['choices']
        self.assertEqual([s['id'] for s in choices['fast']['route']], ['fast'])
        self.assertEqual((choices['fast']['passes'], choices['fast']['target'],
                          choices['fast']['min_margin']), (1, F('1000.25'), F(250)))
        self.assertEqual([s['id'] for s in choices['margin']['route']], ['slow-a', 'slow-b'])
        self.assertEqual((choices['margin']['passes'], choices['margin']['target'],
                          choices['margin']['min_margin']), (2, F(1001), F(1000)))
        # 持久化证书同样保留双方案，而拉/焊门槛只认本次选定的 issuance 路线。
        cert = self.state('continuation_certs', 'cert-main')
        self.assertEqual(cert['status'], 'active')
        self.assertEqual(cert['policy'], 'fast')
        self.assertEqual(cert['choices']['margin']['target'], F(1001))
        self.assertEqual(cert['union'][1]['hi'], F('1001.25'))
        cut = self.state('cuts', 'cut-1')
        self.assertEqual((cut['candidate'], cut['gap'], cut['pulls']),
                         (F(998), F(3), []))
        run = query(self.db, 'rail', 'r')['state']
        self.assertEqual(run['length'], F(998))
        self.assertIsNone(run['locking'])
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_margin_policy_selects_two_pass_route_target_1001(self):
        build_account(self.book)
        result = self.book.certify('cert-margin', policy='margin')
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual([(seg['lo'], seg['hi']) for seg in result['reachable_union']],
                         [(F('1000'), F('1000.25')), (F('1000.75'), F('1001.25'))])
        issuance = result['issuance']
        self.assertEqual(issuance['passes'], 2)
        self.assertEqual(issuance['target'], F(1001))
        self.assertEqual(issuance['min_margin'], F(1000))
        self.assertEqual([step['id'] for step in issuance['route']], ['slow-a', 'slow-b'])
        self.assertEqual([step['planned_delta'] for step in issuance['route']],
                         [F(1), F(2)])
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_no_issuable_when_gap_never_reaches_zero(self):
        tickets = [dict(id='hold', gap_from=3, gap_to=3, delta=['1', '1.25'])]
        build_account(self.book, tickets=tickets, shift_id='shift-hold')
        result = self.book.certify('cert-empty', plan='shift-hold')
        self.assertEqual(result['status'], 'denied')
        self.assertEqual(result['code'], 'no_issuable_method')
        # 开口与已记实绩保持原样，核定行不落库。
        cut = self.state('cuts', 'cut-1')
        self.assertEqual((cut['candidate'], cut['gap'], cut['pulls']), (F(998), F(3), []))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM continuation_certs').fetchone()[0], 0)
        with self.assertRaises(Rejected):
            query(self.db, 'rail', 'cert-empty', entity='continuation_certs')
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_no_issuable_when_zero_gap_length_cannot_cover_zone(self):
        tickets = [dict(id='zero-fixed', gap_from=3, gap_to=0, delta=['1', '1'])]
        build_account(self.book, tickets=tickets, shift_id='shift-zero')
        result = self.book.certify('cert-zero', plan='shift-zero')
        self.assertEqual(result['status'], 'denied')
        self.assertEqual(result['code'], 'no_issuable_method')
        cut = self.state('cuts', 'cut-1')
        self.assertEqual((cut['candidate'], cut['gap'], cut['pulls']), (F(998), F(3), []))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM continuation_certs').fetchone()[0], 0)
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_fast_issuance_gates_each_pull_then_weld_and_lock(self):
        build_account(self.book)
        cert = self.book.certify('cert-fast', policy='fast')
        self.assertEqual(cert['status'], 'success', cert)

        # 签快票时，慢路线首票（slow-a, 增量 1）这一遍不准办理。
        wrong_route = self.book.pull(fact='fact-wrong-slow', no=1, delta='1', gap=2,
                                     ticket='slow-a', previous='fact-saw')
        self.assertEqual((wrong_route['status'], wrong_route['code']),
                         ('denied', 'continuation_ticket_mismatch'))
        # 正确票但增量越界 / 结束间隙不符，同样拒绝。
        out_of_range = self.book.pull(fact='fact-wrong-range', no=1, delta='2.5', gap=0,
                                     ticket='fast', previous='fact-saw')
        self.assertEqual(out_of_range['code'], 'continuation_delta_out_of_range')
        wrong_gap = self.book.pull(fact='fact-wrong-gap', no=1, delta='2.25', gap=3,
                                    ticket='fast', previous='fact-saw')
        self.assertEqual(wrong_gap['code'], 'continuation_end_gap_mismatch')

        # 拒绝不得消耗票、不得追加拉伸实绩。
        cut = self.state('cuts', 'cut-1')
        self.assertEqual((cut['candidate'], cut['gap'], cut['last'], cut['pulls']),
                         (F(998), F(3), 'fact-saw', []))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM pull_receipts').fetchone()[0], 0)
        cert_state = self.state('continuation_certs', 'cert-fast')
        self.assertEqual((cert_state['steps'], cert_state['used_tickets']), ([], []))

        # 准许的唯一一遍：快票增量 2.25 → 1000.25、间隙 0。
        pulled = self.book.pull(fact='pull-fast-1', no=1, delta='2.25', gap=0,
                                 ticket='fast', previous='fact-saw', temperature=20900)
        self.assertEqual(pulled['status'], 'success', pulled)
        self.assertEqual(pulled['length'], F('1000.25'))
        self.assertEqual(pulled['reasons'], [])
        self.assertTrue(pulled['route_completed'])
        receipt = self.state('pull_receipts', 'pull-fast-1')
        self.assertEqual((receipt['ticket'], receipt['length'], receipt['gap']),
                         ('fast', F('1000.25'), F(0)))

        welded = self.book.weld(fact='weld-fast', length='1000.25', previous='pull-fast-1')
        self.assertEqual(welded['status'], 'success', welded)
        self.assertEqual(welded['continuity'], 'continuous')
        weld_receipt = self.state('weld_receipts', 'weld-fast')
        self.assertEqual((weld_receipt['quality'], weld_receipt['reasons']), ('trusted', []))

        run = query(self.db, 'rail', 'r')['state']
        self.assertEqual((run['length'], run['weld']), (F('1000.25'), 'weld-fast'))
        self.assertIsNone(run['locking'])
        self.assertEqual(self.state('continuation_certs', 'cert-fast')['status'], 'completed')

        # 焊后凭当时具名温度 21100、能力 1100 走原 lock。
        locked = self.book.lock(fact='lock-fast', weld_fact='weld-fast')
        self.assertEqual(locked['status'], 'success', locked)
        check = locked['assessment']
        self.assertEqual(check['neutral'], F(20250))
        self.assertEqual(check['force'], F(850))
        self.assertTrue(check['neutral_pass'] and check['force_pass'])
        run = query(self.db, 'rail', 'r')['state']
        self.assertEqual((run['length'], run['locking']), (F('1000.25'), 'lock-fast'))
        lock_row = self.state('lockings', 'lock-fast')
        self.assertEqual(lock_row['assessment']['force'], F(850))
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_margin_two_pass_reopen_bogus_weld_then_complete(self):
        build_account(self.book)
        cert = self.book.certify('cert-margin', policy='margin')
        self.assertEqual(cert['status'], 'success', cert)

        # 签两遍路线时，快票那一遍不准办理。
        wrong_fast = self.book.pull(fact='fact-wrong-fast', no=1, delta='2.25', gap=0,
                                    ticket='fast', previous='fact-saw')
        self.assertEqual((wrong_fast['status'], wrong_fast['code']),
                         ('denied', 'continuation_ticket_mismatch'))

        first = self.book.pull(fact='pull-slow-a', no=1, delta='1', gap=2,
                               ticket='slow-a', previous='fact-saw', temperature=20900)
        self.assertEqual(first['status'], 'success', first)
        self.assertEqual(first['length'], F(999))

        # 关库重开：实位 999、间隙仍为 2，受阻/合格实绩与核定都在。
        book = self.reopen()
        cut = self.state('cuts', 'cut-1')
        self.assertEqual((cut['candidate'], cut['gap'], cut['pulls']),
                         (F(999), F(2), ['pull-slow-a']))

        # 拿这笔拉伸作前序直接报长 999、闭口间隙 0 的普通 weld：必须拒绝，
        # 不写焊接实绩，原拉伸与开口保留。
        bogus = book.send('weld', 'r', dict(cut='cut-1', previous='pull-slow-a', gap=0,
                                            completed=True, length='999'), fact='weld-bogus')
        self.assertEqual((bogus['status'], bogus['code']),
                         ('denied', 'continuation_route_open'), bogus)
        with self.assertRaises(Rejected):
            query(self.db, 'rail', 'weld-bogus', entity='weld_receipts')
        cut = self.state('cuts', 'cut-1')
        self.assertEqual((cut['open'], cut['candidate'], cut['gap'], cut['last'], cut['pulls']),
                         (True, F(999), F(2), 'pull-slow-a', ['pull-slow-a']))
        self.assertEqual(self.state('continuation_certs', 'cert-margin')['status'], 'active')
        self.assertEqual(len(self.state('continuation_certs', 'cert-margin')['steps']), 1)

        # 剩余实遍报齐：第二张票 slow-b 增量 2 → 实际终点 1001、间隙 0。
        second = book.pull(fact='pull-slow-b', no=2, delta='2', gap=0,
                           ticket='slow-b', previous='pull-slow-a', temperature=21100)
        self.assertEqual(second['status'], 'success', second)
        self.assertEqual(second['length'], F(1001))
        self.assertTrue(second['route_completed'])

        welded = book.weld(fact='weld-margin', length='1001', previous='pull-slow-b')
        self.assertEqual(welded['status'], 'success', welded)
        locked = book.lock(fact='lock-margin', weld_fact='weld-margin')
        self.assertEqual(locked['status'], 'success', locked)
        self.assertEqual((locked['assessment']['neutral'], locked['assessment']['force']),
                         (F(21000), F(100)))
        run = query(self.db, 'rail', 'r')['state']
        self.assertEqual((run['length'], run['locking']), (F(1001), 'lock-margin'))
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_cert_from_midposition_after_plain_pull_single_finish_ticket(self):
        tickets = [dict(id='finish', gap_from=2, gap_to=0, delta=['1.25', '1.25'])]
        build_account(self.book, tickets=tickets, shift_id='shift-finish')

        # 先按普通流程（无核定）实报到 999、间隙 2。
        plain = self.book.pull(fact='plain-pull-1', no=1, delta='1', gap=2,
                               previous='fact-saw', temperature=20000)
        self.assertEqual(plain['status'], 'success', plain)
        self.assertEqual(plain['length'], F(999))

        # 从这一实位启用核定：唯一一张 2→0、固定增量 1.25 的票。
        cert = self.book.certify('cert-finish', plan='shift-finish')
        self.assertEqual(cert['status'], 'success', cert)
        self.assertEqual([(seg['lo'], seg['hi']) for seg in cert['reachable_union']],
                         [(F('1000.25'), F('1000.25'))])
        issuance = cert['issuance']
        self.assertEqual((issuance['passes'], issuance['target'], issuance['min_margin']),
                         (1, F('1000.25'), F(250)))
        self.assertEqual([step['id'] for step in issuance['route']], ['finish'])

        # 先报 999/间隙0 的焊接应拒（普通流程的那笔拉伸不等于核定完成）。
        early = self.book.weld(fact='weld-early', length='999', previous='plain-pull-1')
        self.assertEqual((early['status'], early['code']),
                         ('denied', 'continuation_route_open'))
        with self.assertRaises(Rejected):
            query(self.db, 'rail', 'weld-early', entity='weld_receipts')

        # 完成这张票（第 2 笔拉伸，前序仍是当前最后实作 plain-pull-1）才可焊。
        finished = self.book.pull(fact='finish-pull-2', no=2, delta='1.25', gap=0,
                                   ticket='finish', previous='plain-pull-1', temperature=20900)
        self.assertEqual(finished['status'], 'success', finished)
        self.assertEqual(finished['length'], F('1000.25'))
        welded = self.book.weld(fact='weld-finish', length='1000.25',
                                previous='finish-pull-2')
        self.assertEqual(welded['status'], 'success', welded)
        locked = self.book.lock(fact='lock-finish', weld_fact='weld-finish')
        self.assertEqual(locked['status'], 'success', locked)
        self.assertEqual(locked['assessment']['force'], F(850))
        run = query(self.db, 'rail', 'r')['state']
        self.assertEqual((run['length'], run['locking']),
                         (F('1000.25'), 'lock-finish'))
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_overpeak_blocked_pull_stops_cert_and_recert_excludes_used_ticket(self):
        tickets = [dict(id='leg-a', gap_from=3, gap_to=2, delta=['1', '1.25']),
                   dict(id='leg-b', gap_from=2, gap_to=0, delta=['1.75', '2'])]
        build_account(self.book, tickets=tickets, shift_id='shift-chain')
        cert = self.book.certify('cert-old', plan='shift-chain', policy='fast')
        self.assertEqual(cert['status'], 'success', cert)
        self.assertEqual([step['id'] for step in cert['issuance']['route']], ['leg-a', 'leg-b'])
        self.assertEqual(cert['issuance']['target'], F(1001))

        # 沿原路线第一遍实报超过拉伸设备自身峰值能力：沿用受阻实绩处理。
        blocked = self.book.pull(fact='blocked-pull-1', no=1, delta='1', gap=2,
                                 ticket='leg-a', previous='fact-saw', peak=2000,
                                 capability=100, temperature=21000)
        self.assertEqual(blocked['status'], 'blocked')
        self.assertEqual(blocked['reasons'], ['peak_force_limit'])

        # 实际长度、间隙和拉伸回执都保留；原核定停止。
        receipt = self.state('pull_receipts', 'blocked-pull-1')
        self.assertEqual((receipt['reasons'], receipt['length'], receipt['gap'], receipt['ticket']),
                         (['peak_force_limit'], F(999), F(2), 'leg-a'))
        cut = self.state('cuts', 'cut-1')
        self.assertTrue(cut['needs_remeasure'] and cut['needs_good_pull'])
        old_cert = self.state('continuation_certs', 'cert-old')
        self.assertEqual(old_cert['status'], 'blocked')
        self.assertEqual(old_cert['blocked_by'], 'blocked-pull-1')
        self.assertEqual(len(old_cert['steps']), 1)

        book = self.reopen()
        # 关库重开后查询仍能看到那笔受阻实绩。
        self.assertEqual(query(self.db, 'rail', 'blocked-pull-1',
                               entity='pull_receipts')['state']['length'], F(999))

        # 用原 remeasure 报妥复尺。
        remeasured = book.send('remeasure', 'r', dict(
            cut='cut-1', previous='blocked-pull-1', length='999', gap=2,
            observation='remeasure-gap-2'), fact='remeasure-1')
        self.assertEqual(remeasured['status'], 'success', remeasured)
        cut = self.state('cuts', 'cut-1')
        self.assertEqual((cut['needs_remeasure'], cut['needs_good_pull'], cut['last']),
                         (False, True, 'remeasure-1'))

        # 原签发不能复活：对已停止的核定再报票拉被拒。
        revive = book.pull(fact='fact-revive', no=2, delta='2', gap=0, ticket='leg-b',
                           previous='remeasure-1')
        self.assertEqual((revive['status'], revive['code']),
                         ('denied', 'continuation_not_active'))
        # 也不能只凭复尺办焊（原有 good_pull_required 门槛仍在）。
        weld_after = book.weld(fact='weld-after-remeasure', length='999',
                               previous='remeasure-1')
        self.assertEqual((weld_after['status'], weld_after['code']),
                         ('denied', 'good_pull_required'))

        # 从新实位申请新核定；已实际用过的 leg-a 不能重新发出。
        new_cert = book.certify('cert-new', plan='shift-chain', policy='fast')
        self.assertEqual(new_cert['status'], 'success', new_cert)
        self.assertEqual([step['ticket'] for step in new_cert['first_steps']], ['leg-b'])
        self.assertEqual([step['id'] for step in new_cert['issuance']['route']], ['leg-b'])
        self.assertEqual((new_cert['issuance']['passes'], new_cert['issuance']['target'],
                          new_cert['issuance']['min_margin']),
                         (1, F(1001), F(1000)))
        self.assertEqual(self.state('continuation_certs', 'cert-old')['status'], 'blocked')

        # 仍须走完新的合格拉伸，然后按实际终点焊合、具名测温锁定。
        good = book.pull(fact='good-pull-2', no=2, delta='2', gap=0, ticket='leg-b',
                         previous='remeasure-1', temperature=21100)
        self.assertEqual(good['status'], 'success', good)
        self.assertEqual(good['length'], F(1001))
        welded = book.weld(fact='weld-recovered', length='1001', previous='good-pull-2')
        self.assertEqual(welded['status'], 'success', welded)
        locked = book.lock(fact='lock-recovered', weld_fact='weld-recovered')
        self.assertEqual(locked['status'], 'success', locked)
        self.assertEqual(locked['assessment']['force'], F(100))

        receipt_ids = {row[0] for row in self.db.execute('SELECT id FROM pull_receipts')}
        self.assertIn('blocked-pull-1', receipt_ids)
        self.assertIn('good-pull-2', receipt_ids)
        run = query(self.db, 'rail', 'r')['state']
        self.assertEqual((run['length'], run['locking']), (F(1001), 'lock-recovered'))
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_uncertified_cut_pull_weld_lock_keeps_original_path(self):
        build_account(self.book)  # 登记了交班条件，但从不申请核定
        pulled = self.book.pull(fact='plain-pull', no=1, delta='2', gap=0,
                                previous='fact-saw', temperature=21100)
        self.assertEqual(pulled['status'], 'success', pulled)
        self.assertEqual(pulled['length'], F(1000))
        welded = self.book.weld(fact='plain-weld', length='1000', previous='plain-pull')
        self.assertEqual(welded['status'], 'success', welded)
        # 温区端点与能力恰好相等的边界：原 lock 口径仍判通过（端点闭区间）。
        locked = self.book.lock(fact='plain-lock', weld_fact='plain-weld',
                                temperature=21100, capability=1100)
        self.assertEqual(locked['status'], 'success', locked)
        self.assertEqual((locked['assessment']['neutral'], locked['assessment']['force']),
                         (F(20000), F(1100)))
        self.assertTrue(locked['assessment']['force_pass'])
        run = query(self.db, 'rail', 'r')['state']
        self.assertEqual((run['length'], run['locking']), (F(1000), 'plain-lock'))
        self.assertEqual(audit(self.db)['status'], 'verified')

    def test_cli_submission_and_query_for_certification(self):
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')
        work = Path(self.directory) / 'cli'
        work.mkdir()
        db_path = work / 'cli.sqlite'

        def run_cli(*args, input_text=None):
            return subprocess.run([python, '-B', '-m', 'track_ledger', '--db', str(db_path), *args],
                                  cwd=ROOT, text=True, capture_output=True, check=False,
                                  input=input_text)

        self.assertEqual(run_cli('init').returncode, 0)
        # 先用进程内入口把合成账建到“已开口 + 已登记班别”，再走 CLI 提交核定。
        with closing(connect(db_path)) as db:
            initialize(db)
            book = Book(db)
            build_account(book)
            cert_request = dict(key='cli-cert-key', kind='certify', object='r',
                                payload=dict(cert='cert-cli', cut='cut-1', plan='shift-main',
                                             policy='fast'),
                                expected=versions(db), time=book.time + 1,
                                fact_id='fact-cert-cli', source=SOURCE)
            request_file = work / 'certify.json'
            request_file.write_text(json.dumps(cert_request), encoding='utf-8')
        completed = run_cli('rail', 'execute', '--input', str(request_file))
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        receipt = json.loads(completed.stdout)
        self.assertEqual(receipt['status'], 'success')
        self.assertEqual(receipt['issuance']['target'], {'numerator': 4001, 'denominator': 4})
        queried = run_cli('rail', 'query', '--id', 'cert-cli', '--entity', 'continuation_certs')
        self.assertEqual(queried.returncode, 0, queried.stderr)
        state = json.loads(queried.stdout)['state']
        self.assertEqual(state['status'], 'active')
        self.assertEqual(state['union'][0]['hi'], {'numerator': 4001, 'denominator': 4})
        self.assertEqual(state['union'][1]['lo'], {'numerator': 4003, 'denominator': 4})
        audited = run_cli('audit')
        self.assertEqual(audited.returncode, 0, audited.stderr + audited.stdout)
        self.assertEqual(json.loads(audited.stdout)['status'], 'verified')


if __name__ == '__main__':
    unittest.main()
