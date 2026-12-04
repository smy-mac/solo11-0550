import json
import re


class GridError(Exception):
    def __init__(self, message, code='INPUT_ERROR', **details):
        super().__init__(message)
        self.code = code
        self.details = details


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GridError(f'duplicate key: {key}')
        result[key] = value
    return result


def read_json(path):
    def invalid_number(value):
        raise GridError(f'invalid number: {value}')

    with open(path, encoding='utf-8') as stream:
        return json.load(stream, object_pairs_hook=unique_pairs,
                         parse_float=invalid_number, parse_constant=invalid_number)


def fields(value, names):
    if type(value) is not dict or value.keys() != set(names):
        raise GridError(f'expected fields: {", ".join(sorted(names))}')


def integer(value, name, minimum, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise GridError(f'invalid integer field: {name}')


def identifier(value, name):
    if type(value) is not str or not re.fullmatch('[A-Za-z0-9_-]{1,64}', value):
        raise GridError(f'invalid identifier: {name}')


INITIAL = {
    'source': {'V': 4},
    'treat': {'A': 4, 'B': 4, 'active': None},
    'fill': {'L': 16, 'H': 16, 'R': 16, 'T': 3},
}
SOURCE = {'i': 12, 'a': 8, 'b': 8, 'drain': 4, 'cross_reset': None}
FILL = {'req': 4, 'power': None, 'power_reset': None}
REQUEST = {
    'source': SOURCE,
    'treat': {'c': 16, 'gas': 12, 'water': 12},
    'fill': FILL | {'add': 12},
    'step': SOURCE | {'c': 16} | FILL,
}


def seed_input(data):
    fields(data, ('scene', 'mode', 'limit', 'initial'))
    identifier(data['scene'], 'scene')
    integer(data['limit'], 'limit', 1, 256)
    mode = data['mode']
    if mode not in ('source', 'treat', 'fill', 'joint'):
        raise GridError('unknown mode')
    spec = INITIAL['source'] | INITIAL['treat'] | INITIAL['fill'] if mode == 'joint' else INITIAL[mode]
    initial = data['initial']
    fields(initial, spec)
    for key, maximum in spec.items():
        if key == 'active':
            if initial[key] not in ('A', 'B'):
                raise GridError('invalid active bed')
        else:
            integer(initial[key], key, 0, maximum)


def event_input(entry, data):
    if entry not in REQUEST:
        raise GridError('unknown entry')
    spec = REQUEST[entry]
    fields(data, ('scene', 'event', 'expected_version', 'tick', *spec))
    for key in ('scene', 'event'):
        identifier(data[key], key)
    integer(data['expected_version'], 'expected_version', 0)
    integer(data['tick'], 'tick', 1)
    for key, maximum in spec.items():
        value = data[key]
        if key == 'power':
            if type(value) is not bool:
                raise GridError('power must be boolean')
        elif key.endswith('_reset'):
            if value is not None:
                integer(value, key, 1)
        else:
            integer(value, key, 0, maximum)
    if entry == 'treat' and data['water'] > data['gas']:
        raise GridError('water exceeds inlet gas')
