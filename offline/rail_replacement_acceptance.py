"""离线 CLI 验收：换料交接全流程，全部走原有 register/execute/query 入口。

用临时 SQLite 账簿验证：已开口换料切口在装入前禁止普通焊接、安装后须重新取得
合格拉伸、装入实绩一次结清区间并当班发出余段、独立入库不得重复造料、新参考
长度下中性温度越界导致锁定拒绝，以及 audit 重放一致。

用法：python3 offline/rail_replacement_acceptance.py
"""
import json
import subprocess
import sys
import sysconfig
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')

TABLES = ('track_units', 'topologies', 'rules', 'sleeper_cells', 'ballast_bins', 'bed_jobs',
          'tamping_passes', 'level_surveys', 'ballast_entries', 'rail_runs', 'rail_jobs',
          'cuts', 'pull_receipts', 'weld_receipts', 'lockings', 'spare_rails', 'replacements',
          'turnouts', 'blade_positions', 'conversions', 'stroke_receipts', 'lock_witnesses',
          'rectifications', 'observations')


def run_cli(db, *args, input_path=None):
    cmd = [PYTHON, '-B', '-m', 'track_ledger', '--db', str(db)]
    cmd += [*args, '--input', str(input_path)] if input_path is not None else list(args)
    proc = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, check=False)
    assert proc.returncode in (0, 2), proc.stderr
    return json.loads(proc.stdout)


def current_versions(db):
    import sqlite3
    connection = sqlite3.connect(db)
    try:
        return {f'{table}/{ident}': version for table in TABLES
                for ident, version in connection.execute(f'SELECT id,version FROM {table}')}
    finally:
        connection.close()


def main():
    with TemporaryDirectory() as directory:
        work = Path(directory)
        db = work / 'line.sqlite'
        assert run_cli(db, 'init')['status'] == 'success'
        seq = 0

        def post(system, mode, key, kind, obj, payload, *, fact=None):
            nonlocal seq
            seq += 1
            request = dict(kind=kind, object=obj, key=key, time=seq,
                           expected=current_versions(db), payload=payload)
            if fact:
                request.update(fact_id=fact, source='synthetic-rail')
            path = work / f'{key}.json'
            path.write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
            result = run_cli(db, system, mode, input_path=path)
            print(f'{key:14s}', result['status'], result.get('code', ''))
            return result

        post('rail', 'register', 'topo', 'topology', 'line-v1',
             dict(units=[dict(id='u', km=1000, tracks=['left', 'right'])],
                  rails={'r': {'u': 1}}, turnouts={}))
        post('rail', 'register', 'rules', 'rules', 'synthetic-v1',
             dict(neutral_min=19500, neutral_max=20500))
        post('rail', 'register', 'run', 'run', 'r',
             dict(state='continuous_locked', L0=1000, T0=20000, units=['u'],
                  a=dict(numerator=1, denominator=1000), k=1000, length=1000,
                  topology='line-v1', rules='synthetic-v1', observation='opening-r'),
             fact='opening-r')
        post('rail', 'register', 'spare', 'spare', 'spare',
             dict(length=201, T0=20000, a=dict(numerator=1, denominator=1000), k=1000,
                  observation='opening-spare'), fact='opening-spare')

        post('rail', 'register', 'job', 'job', 'release', dict(run='r'))
        post('rail', 'execute', 'cut', 'cut', 'r',
             dict(job='release', units=['u'], unit='u', position=1000, cut='cut',
                  gap=5, replacement=True), fact='saw')
        assert post('rail', 'execute', 'pull-1', 'pull', 'r',
                    dict(cut='cut', previous='saw', no=1, delta=0, gap=1, temperature=20000,
                         peak=10, capability=100, device='puller'), fact='pull-1')['status'] == 'success'
        # 已开口、合格拉伸已报但未报装入实绩：普通焊接不得办成。
        assert post('rail', 'execute', 'early-weld', 'weld', 'r',
                    dict(cut='cut', previous='pull-1', gap=0, completed=True, length=1000),
                    fact='early-weld')['code'] == 'replacement_required'
        # 拆下 100、装入 [0,101)，余段 [101,201) 随安装回执当班发出。
        install = post('rail', 'execute', 'install', 'replace', 'r',
                       dict(cut='cut', previous='pull-1', spare='spare', start=0, end=101,
                            removed=100, length=101,
                            remnants=[dict(id='rem-101', start=101, end=201)]), fact='install')
        assert install['material_status'] == 'remnant_issued'
        assert install['reference_length'] == dict(numerator=1001, denominator=1)
        # 安装前那笔拉伸仍可查，但安装后未重新取得合格拉伸不得焊接。
        assert post('rail', 'execute', 'stale-weld', 'weld', 'r',
                    dict(cut='cut', previous='install', gap=0, completed=True, length=1000),
                    fact='stale-weld')['code'] == 'good_pull_required'
        post('rail', 'execute', 'pull-2', 'pull', 'r',
             dict(cut='cut', previous='install', no=2, delta=0, gap=1, temperature=20000,
                  peak=10, capability=100, device='puller'), fact='pull-2')
        # 焊后实测长度仍为 1000。
        post('rail', 'execute', 'weld', 'weld', 'r',
             dict(cut='cut', previous='pull-2', gap=0, completed=True, length=1000), fact='weld')
        # 余段边界已在安装入账时结清，独立入库不得再生成一份可用料。
        assert post('rail', 'execute', 'dup-stockin', 'stockin', 'spare',
                    dict(spare='spare', start=101, end=201),
                    fact='dup-stockin')['code'] == 'spare_interval_unavailable'
        # 新参考长度 1001 的中性温度低于 19500，锁定拒绝。
        assert post('rail', 'execute', 'lock', 'lock', 'r',
                    dict(weld='weld', temperature=dict(id='thermal-now', source='thermometer',
                         device='puller', temperature=20000, capability=10**9, time=seq + 1)),
                    fact='lock')['code'] == 'neutral_limit'

        run_state = run_cli(db, 'rail', 'query', 'r')['state']
        assert (run_state['L0'], run_state['length'], run_state['locking']) == (
            dict(numerator=1001, denominator=1), dict(numerator=1000, denominator=1), None)
        spare_state = run_cli(db, 'rail', 'query', '--id', 'spare',
                              '--entity', 'spare_rails')['state']
        assert [(p['id'], p['status']) for p in spare_state['pieces']] == [
            ('spare', 'superseded'), ('rem-101', 'available'), ('install', 'installed')]
        audit = run_cli(db, 'audit')
        assert audit['status'] == 'verified', audit
        print('audit:', audit['status'], audit['requests'])
        print('CLI acceptance OK')


if __name__ == '__main__':
    main()
