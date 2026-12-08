"""Joint step consensus: named amendments, reading demands and maximal proposals.

A consensus pool belongs to one joint scene. It keeps a legal full ``step``
base setting and up to ten named amendments. Every amendment is accepted or
shelved as a whole, changes at least one operation field and may carry reading
demands (minimum produced gas, low-bank admission or transferred gas for the
tick). The formal report still owns scene, event, version and tick; amendment
payloads never carry them.

The selection logic in this module is pure: the storage layer passes in the
live tick-opening state and gets back synthesized settings, trial projections
and feasibility verdicts without performing any write itself.
"""
from itertools import combinations

from .contracts import GridError, fields, identifier, integer
from .process import advance

STEP_FIELDS = ('i', 'a', 'b', 'drain', 'cross_reset', 'c', 'req', 'power', 'power_reset')
INT_BOUNDS = {'i': (0, 12), 'a': (0, 8), 'b': (0, 8), 'drain': (0, 4),
              'c': (0, 16), 'req': (0, 4)}
RESET_FIELDS = ('cross_reset', 'power_reset')
METRICS = ('production', 'low_admit', 'transferred')
MAX_DRAFTS = 10
ACTIONS = ('open', 'submit', 'confirm', 'withdraw', 'replace', 'suggest', 'report')


def validate_setting(key, value):
    if key in INT_BOUNDS:
        minimum, maximum = INT_BOUNDS[key]
        integer(value, key, minimum, maximum)
    elif key in RESET_FIELDS:
        if value is not None:
            integer(value, key, 1)
    elif key == 'power':
        if type(value) is not bool:
            raise GridError('power must be boolean')
    else:
        raise GridError(f'unknown operation field: {key}')


def validate_base(base):
    fields(base, STEP_FIELDS)
    for key, value in base.items():
        validate_setting(key, value)
    return dict(base)


def validate_changes(changes):
    if type(changes) is not dict or not changes:
        raise GridError('changes must be a non-empty object')
    for key in changes:
        if key not in STEP_FIELDS:
            raise GridError(f'unknown operation field: {key}')
        validate_setting(key, changes[key])
    return dict(changes)


def validate_demands(demands):
    if type(demands) is not dict:
        raise GridError('demands must be an object')
    for key, value in demands.items():
        if key not in METRICS:
            raise GridError(f'unknown reading metric: {key}')
        integer(value, key, 1, 16)
    return dict(demands)


def validate_envelope(payload):
    if type(payload) is not dict:
        raise GridError('consensus payload must be an object')
    action = payload.get('action')
    if action not in ACTIONS:
        raise GridError('unknown consensus action')
    identifier(payload.get('scene', ''), 'scene')
    integer(payload.get('revision'), 'revision', 0)
    common = {'scene', 'action', 'revision'}
    if action == 'open':
        fields(payload, common | {'base'})
        if payload['revision'] != 0:
            raise GridError('opening revision must be zero')
        validate_base(payload['base'])
    elif action in ('submit', 'replace'):
        fields(payload, common | {'name', 'changes', 'demands'})
        identifier(payload['name'], 'name')
        validate_changes(payload['changes'])
        validate_demands(payload['demands'])
    elif action in ('confirm', 'withdraw'):
        fields(payload, common | {'name'})
        identifier(payload['name'], 'name')
    elif action == 'suggest':
        fields(payload, common)
    else:  # report
        fields(payload, common | {'event', 'expected_version', 'tick', 'drafts'})
        identifier(payload['event'], 'event')
        integer(payload['expected_version'], 'expected_version', 0)
        integer(payload['tick'], 'tick', 1)
        names = payload['drafts']
        if type(names) is not list or not names or len(names) > MAX_DRAFTS:
            raise GridError('drafts must list one to ten amendment names')
        if any(type(name) is not str for name in names) or len(set(names)) != len(names):
            raise GridError('draft names must be unique identifiers')
        for name in names:
            identifier(name, 'name')
    return action


def synthesize(base, drafts):
    """Merge base settings with amendments; reject same-field value clashes."""
    settings = dict(base)
    origins = {}
    for draft in sorted(drafts, key=lambda item: item['name']):
        for key, value in draft['changes'].items():
            if key in origins and origins[key] != value:
                raise GridError(f'field conflict on {key}', 'CONFLICT',
                                reason='FIELD_CONFLICT', field=key,
                                values=[origins[key], value])
            settings[key] = value
            origins[key] = value
    return settings


def _projection(result, state):
    stages = result.get('stages', {})
    source_record = stages.get('source', {})
    beds_record = stages.get('beds', {})
    compressor = stages.get('compressor', {})
    fill_record = stages.get('fill', {})
    rejections = []
    if result['status'] == 'ISOLATED':
        rejections.append('ISOLATED')
    if source_record.get('reason') == 'DIFFERENCE_HIGH' or (
            source_record.get('latch_end', {}).get('state') == 'LOCKED'):
        rejections.append('CROSS_LOCKED')
    if beds_record.get('wet_gas') or compressor.get('state') == 'WET_REJECT':
        rejections.append('WET_REJECT')
    if compressor.get('state') == 'HOT_REJECT':
        rejections.append('HOT_REJECT')
    if fill_record.get('bank_full'):
        rejections.append('BANK_FULL')
    return {
        'status': result['status'],
        'production': source_record.get('n', 0),
        'low_admit': fill_record.get('admitted', 0),
        'transferred': fill_record.get('q', 0),
        'rejections': rejections,
        'closing': {'L': state['banks']['L'], 'H': state['banks']['H'],
                    'R': state['receiver']['R'], 'T': state['receiver']['T']},
    }


def trial(base, drafts, state):
    """Run one joint settlement against a copy of the tick-opening state."""
    settings = synthesize(base, drafts)
    state_after, result, _ledger, _stages = advance('step', settings, state)
    if result['status'] == 'DRAIN_REJECTED':
        return {'feasible': False, 'hard_reject': 'DRAIN_REJECTED',
                'settings': settings, 'projection': None}
    projection = _projection(result, state_after)
    if result['status'] == 'ISOLATED':
        return {'feasible': False, 'hard_reject': 'ISOLATED',
                'settings': settings, 'projection': projection}
    return {'feasible': True, 'hard_reject': None,
            'settings': settings, 'projection': projection}


def unmet_demands(drafts, projection):
    unmet = []
    for draft in drafts:
        for metric, required in draft['demands'].items():
            projected = projection[metric]
            if projected < required:
                unmet.append(dict(name=draft['name'], metric=metric,
                                  required=required, projected=projected))
    return unmet


def evaluate_set(names, active, base, state):
    """Full feasibility verdict for one amendment set, using one settlement."""
    drafts = [active[name] for name in names]
    try:
        outcome = trial(base, drafts, state)
    except GridError as exc:
        return {'feasible': False, 'reason': exc.details.get('reason', 'FIELD_CONFLICT'),
                'settings': None, 'projection': None, 'unmet': []}
    if not outcome['feasible']:
        return {'feasible': False, 'reason': outcome['hard_reject'],
                'settings': outcome['settings'], 'projection': outcome['projection'], 'unmet': []}
    unmet = unmet_demands(drafts, outcome['projection'])
    return {'feasible': not unmet, 'reason': 'DEMAND_UNMET' if unmet else 'OK',
            'settings': outcome['settings'], 'projection': outcome['projection'], 'unmet': unmet}


def _rank_key(verdict, names):
    projection = verdict['projection']
    return (len(projection['rejections']), -projection['closing']['L'], tuple(sorted(names)))


def enumerate_proposals(active, confirmed_names, base, state):
    """Return every maximal feasible set that contains all confirmed drafts.

    Feasibility of the confirmed drafts is judged by the existence of a
    covering combination, not by the confirmed set standing on its own.
    """
    names = sorted(active)
    confirmed = tuple(sorted(confirmed_names))
    if any(name not in active for name in confirmed):
        return [], 0
    feasible = []
    for size in range(len(names), 0, -1):
        layer = []
        for combo in combinations(names, size):
            if any(name not in combo for name in confirmed):
                continue
            verdict = evaluate_set(combo, active, base, state)
            if verdict['feasible']:
                layer.append((combo, verdict))
        if layer:
            feasible = layer
            break
    if not feasible and not confirmed:
        empty = evaluate_set((), active, base, state)
        if empty['feasible']:
            feasible.append(((), empty))
    feasible.sort(key=lambda pair: _rank_key(pair[1], pair[0]))
    proposals = []
    for names_tuple, verdict in feasible:
        proposals.append(dict(drafts=list(names_tuple), settings=verdict['settings'],
                              projection=verdict['projection'],
                              reason='rejections={reject};low_bank={low};names={names}'.format(
                                  reject=len(verdict['projection']['rejections']),
                                  low=verdict['projection']['closing']['L'],
                                  names=','.join(names_tuple))))
    return proposals, (len(feasible[0][0]) if feasible else 0)


DEFAULT_REASON = ('stable default order: fewest rejection stages, then largest '
                  'low-bank margin, then lexicographic draft names')


def full_batch(active, base, state):
    if not active:
        return None
    names = tuple(sorted(active))
    verdict = evaluate_set(names, active, base, state)
    return dict(drafts=list(names), feasible=verdict['feasible'], reason=verdict['reason'],
                settings=verdict['settings'], projection=verdict['projection'],
                unmet=verdict['unmet'])
