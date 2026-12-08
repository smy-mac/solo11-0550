"""Replay committed evidence in a disposable database."""
from pathlib import Path
from tempfile import TemporaryDirectory

from .contracts import GridError, integer
from .store import Store


def difference(expected, actual, path):
    if type(expected) is not type(actual):
        return path
    if isinstance(expected, dict):
        for key in sorted(expected.keys() | actual.keys()):
            field = f'{path}.{key}'
            if key not in expected or key not in actual:
                return field
            mismatch = difference(expected[key], actual[key], field)
            if mismatch is not None:
                return mismatch
        return None
    if isinstance(expected, list):
        for index, (left, right) in enumerate(zip(expected, actual)):
            mismatch = difference(left, right, f'{path}[{index}]')
            if mismatch is not None:
                return mismatch
        return path if len(expected) != len(actual) else None
    return path if expected != actual else None


def compare(expected, actual, field, version):
    mismatch = difference(expected, actual, field)
    if mismatch is not None:
        raise GridError('replayed value differs', 'AUDIT_MISMATCH', version=version, field=mismatch)


def audit(path, scene, version=None):
    if version is not None:
        integer(version, 'version', 0)
    original = Store(path, read_only=True).show(scene, through=version)
    head = original['version']
    target = head if version is None else version
    if target > head:
        raise GridError('audit version exceeds head')
    with TemporaryDirectory(prefix='hgrid-audit-') as root:
        replay = Store(Path(root) / 'replay.db')
        replay.init()
        try:
            creation = replay.seed(original['seed'])
        except GridError as exc:
            raise GridError(str(exc), 'AUDIT_MISMATCH', version=0, field='seed') from exc
        compare(creation, original['creation'], 'creation', 0)
        for index, recorded in enumerate(original['history'], 1):
            if index > target:
                raise GridError('event past declared head', 'AUDIT_MISMATCH', version=index, field='history.length')
            compare(index, recorded['version'], 'event.version', index)
            request = recorded['request']
            try:
                if request['entry'] == 'consensus':
                    replay.execute('step', request['step'])
                else:
                    replay.execute(request['entry'], request['data'])
            except (GridError, KeyError, TypeError) as exc:
                raise GridError(str(exc), 'AUDIT_MISMATCH', version=index, field='request') from exc
            rebuilt = replay.show(scene, after=index - 1)
            expected_event = dict(recorded)
            if 'receipt' in expected_event:
                expected_event['receipt'] = {key: value for key, value in recorded['receipt'].items()
                                             if key != 'consensus_revision'}
            if request['entry'] == 'consensus':
                expected_event['request'] = dict(entry='step', data=request['step'])
            compare(rebuilt['history'][0], expected_event, 'event', index)
        rebuilt = replay.show(scene, after=target)
        compare(target, rebuilt['version'], 'history.length', rebuilt['version'] + 1)
        if target == head:
            compare(rebuilt['next_tick'], original['next_tick'], 'next_tick', head)
            compare(rebuilt['state'], original['state'], 'state', head)
    return dict(status='AUDITED', scene=scene, version=target, compared_current=target == head)
