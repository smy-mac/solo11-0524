import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .scenarios import FIXTURES, demo, fixture
from .storage import apply, audit, connect, initialize, query
from .values import Rejected, dump


def parser():
    root = argparse.ArgumentParser(description='离线铁路工务合成实绩簿')
    root.add_argument('--db', type=Path, required=True, help='SQLite 文件')
    commands = root.add_subparsers(dest='command', required=True)
    commands.add_parser('init', help='初始化数据库')
    commands.add_parser('demo', help='办理三条联办案例')
    commands.add_parser('audit', help='复算数据库')
    commands.add_parser('fixture', help='办理独立合成夹具').add_argument('name', choices=FIXTURES)
    for system in ('bed', 'rail', 'turnout', 'permit'):
        modes = commands.add_parser(system).add_subparsers(dest='mode', required=True)
        for mode in ('register', 'execute'):
            modes.add_parser(mode).add_argument('--input', type=Path, required=True)
        read = modes.add_parser('query')
        read.add_argument('object', nargs='?')
        read.add_argument('--id', dest='ident')
        read.add_argument('--seq')
        read.add_argument('--entity', help='按持久实体表和证据 ID 查询')
        if system == 'rail':
            read.add_argument('--temperature', type=Path)
    return root


def read(path):
    def invalid(token):
        raise ValueError(f'invalid JSON constant {token}')

    def no_duplicates(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError('duplicate JSON member')
        return result
    return json.loads(path.read_text(encoding='utf-8'), parse_constant=invalid, object_pairs_hook=no_duplicates)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == 'audit' or getattr(args, 'mode', None) == 'query':
            db = sqlite3.connect(f'{args.db.resolve().as_uri()}?mode=ro', uri=True, isolation_level=None)
        else:
            db = connect(args.db)
        with closing(db):
            if args.command in ('init', 'demo', 'fixture'):
                initialize(db)
            if args.command == 'init':
                result = dict(status='success', schema=1)
            elif args.command == 'audit':
                result = audit(db)
            elif args.command == 'fixture':
                result = fixture(db, args.name)
            elif args.command == 'demo':
                result = demo(db)
            elif args.mode == 'query':
                temperature = getattr(args, 'temperature', None)
                result = query(db, args.command, args.ident or args.object, args.seq,
                               read(temperature) if temperature else None, args.entity)
            else:
                result = apply(db, args.command, args.mode, read(args.input))
    except Rejected as error:
        result = dict(status='denied', code=error.code, detail=error.detail)
    except (OSError, ValueError, KeyError, TypeError) as error:
        result = dict(status='denied', code='invalid_input', detail=str(error))
    except sqlite3.Error as error:
        result = dict(status='database_error', detail=str(error))
    print(dump(result))
    return {'denied': 2, 'database_error': 3, 'difference': 4}.get(result['status'], 0)


if __name__ == '__main__':
    raise SystemExit(main())
