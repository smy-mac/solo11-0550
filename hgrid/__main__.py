import argparse
import json
import sys

from .audit import audit
from .contracts import GridError, read_json
from .demo import demo
from .store import Store

EXIT = dict(INPUT_ERROR=2, CONFLICT=3, DB_BUSY=4, AUDIT_MISMATCH=5, RUNTIME_ERROR=6, RULE_VERSION=7)


class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        print(json.dumps(dict(status='HELP', help=self.format_help())), file=file)

    def error(self, message):
        raise GridError(message)


def arguments(argv):
    parser = Parser(description='Offline hydrogen-grid teaching model')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('init', 'seed', 'source', 'treat', 'fill', 'step', 'consensus', 'show', 'audit', 'demo'):
        command = commands.add_parser(name)
        command.add_argument('--db', required=True)
        if name in ('seed', 'source', 'treat', 'fill', 'step', 'consensus'):
            command.add_argument('--input', required=True)
        if name in ('show', 'audit'):
            command.add_argument('--scene', required=True)
        if name == 'audit':
            command.add_argument('--version', type=int)
    return parser.parse_args(argv)


def run(argv=None):
    args = arguments(argv)
    store = Store(args.db)
    if args.command == 'init':
        return store.init()
    if args.command == 'show':
        return store.show(args.scene)
    if args.command == 'audit':
        return audit(args.db, args.scene, args.version)
    if args.command == 'demo':
        return demo(store)
    try:
        data = read_json(args.input)
    except (OSError, ValueError) as exc:
        raise GridError(str(exc)) from exc
    if args.command == 'seed':
        return store.seed(data)
    if args.command == 'consensus':
        return store.consensus(data)
    return store.execute(args.command, data)


def main():
    exit_code = 0
    try:
        output = run()
    except GridError as exc:
        output = dict(status='ERROR', code=exc.code, message=str(exc), **exc.details)
        exit_code = EXIT[exc.code]
    except Exception as exc:
        output = dict(status='ERROR', code='RUNTIME_ERROR', message=str(exc))
        exit_code = EXIT['RUNTIME_ERROR']
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
