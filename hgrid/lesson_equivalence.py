"""Lesson-equivalence judging, sign-off and scope extension.

A student may replace the reference first-beat setting with a different one.
Grading only cares about the filling readings of the following beats, so an
equivalence answer is accepted when every reachable prefix under an approved
list of repeatable follow-up settings produces the same fill-side outcome on
both tracks.  Trials never write the ledger; a formal sign-off commits the
student first beat as a real ``step`` and keeps a parallel reference track that
is advanced by every later reported beat.
"""
from copy import deepcopy
import json

from .contracts import GridError, canonical, fields, identifier, integer
from .process import advance
from .store import Store

SETTING_FIELDS = ('i', 'a', 'b', 'drain', 'cross_reset', 'c', 'req', 'power', 'power_reset')
MAX_SETTINGS = 6
MAX_BEATS = 8
DEFAULT_BUDGET = 10000
# Heat gate: packets surviving a full bed are dry, g = n <= 12 and cooling 0..1
# always leaves h = max(0, 2k+2-c) above the READY limit of 2.
SHIELD_MAX_COOLING = 1


# --------------------------------------------------------------------------- #
# Input validation and request construction
# --------------------------------------------------------------------------- #

def validate_setting(setting):
    fields(setting, SETTING_FIELDS)
    for key, maximum in (('i', 12), ('a', 8), ('b', 8), ('drain', 4), ('c', 16), ('req', 4)):
        integer(setting[key], key, 0, maximum)
    if setting['cross_reset'] is not None:
        integer(setting['cross_reset'], 'cross_reset', 1)
    if setting['power_reset'] is not None:
        integer(setting['power_reset'], 'power_reset', 1)
    if not isinstance(setting['power'], bool):
        raise GridError('power must be boolean')


def validate_settings(settings):
    if not isinstance(settings, list) or not 1 <= len(settings) <= MAX_SETTINGS:
        raise GridError(f'expected 1..{MAX_SETTINGS} follow-up settings')
    for setting in settings:
        validate_setting(setting)
    unique = {canonical(setting) for setting in settings}
    if len(unique) != len(settings):
        raise GridError('duplicate follow-up setting')


def build_request(setting, scene, event, expected_version, tick):
    """Turn an approved setting into a full, contract-valid step request."""
    return dict(scene=scene, event=event, expected_version=expected_version,
                tick=tick, **{key: setting[key] for key in SETTING_FIELDS})


def validate_application(data):
    names = {'scene', 'version', 'reference_first', 'student_first',
             'settings', 'beats', 'budget', 'event'}
    if type(data) is not dict or not set(data).issubset(names) or \
            not names.issubset(set(data) | {'event'}):
        raise GridError('expected fields: beats, budget, reference_first, scene, '
                        'settings, student_first, version (event optional)')
    identifier(data['scene'], 'scene')
    integer(data['version'], 'version', 0)
    integer(data['beats'], 'beats', 1, MAX_BEATS)
    integer(data['budget'], 'budget', 1)
    if 'event' in data:
        identifier(data['event'], 'event')
    for key in ('reference_first', 'student_first'):
        validate_setting(data[key])
    validate_settings(data['settings'])
    return data


def install_hooks(store):
    """Attach the sign-off enforcement hooks to a normal application store."""
    before_event, after_event = make_hooks()
    store.before_event = before_event
    store.after_event = after_event
    return store


# --------------------------------------------------------------------------- #
# Readings and trial settlement
# --------------------------------------------------------------------------- #

def fill_signature(receipt, state=None):
    """Comparable filling reading, including refusal / isolation outcomes."""
    if receipt['status'] == 'DRAIN_REJECTED':
        return dict(status='DRAIN_REJECTED')
    fill = receipt['stages']['fill']
    state = receipt['state'] if state is None else state
    return dict(status=receipt['status'], valve=fill['valve'], q=fill['q'],
                L=state['banks']['L'], H=state['banks']['H'],
                R=state['receiver']['R'], T=state['receiver']['T'])


def first_beat_reading(receipt, state):
    """The first-beat contract: advanced tick with identical fill readings."""
    signature = fill_signature(receipt, state)
    if receipt['status'] != 'ADVANCED':
        raise GridError('first beat must advance normally',
                        reference=receipt['status'])
    return signature


def settle(state, setting, scene='trial'):
    """Advance one in-memory state; a drain refusal keeps the prior state."""
    request = build_request(setting, scene, 'trial', 0, 1)
    new_state, receipt, ledger, _ = advance('step', request, deepcopy(state))
    if receipt['status'] == 'DRAIN_REJECTED':
        # advance() returns the original state object on a drain refusal.
        new_state = deepcopy(state)
    return new_state, receipt, ledger is None


def setting_key(setting):
    return canonical({key: setting[key] for key in SETTING_FIELDS})


# --------------------------------------------------------------------------- #
# Coverage certificate: a rule-level invariant that closes a whole subtree
# without consuming the concrete-pair budget.
# --------------------------------------------------------------------------- #

def zero_intake_shield(ref_state, stu_state, settings, remaining):
    """Return a certificate when upstream differences cannot reach filling.

    Conditions, each re-checkable from the two states and every allowed
    successor, and each inherited by later ticks:

    * every allowed drain is affordable on both tracks for all remaining
      ticks (tank water is never removed otherwise, so the minimum is now);
    * power and cross-gas latches start identical and only depend on shared
      request fields, hence stay identical (isolation outcomes included);
    * both beds already hold 4 W on both tracks.  Bed fronts only rise, so
      every later wet packet is a WET_REJECT and dry packets reach the
      compressor with beds unchanged;
    * every allowed cooling code is 0 or 1, so even a dry packet of at most
      12 G stays above the heat gate (h >= 3) and is HOT_REJECTed;
    * fill-facing state (banks, receiver, valve) already matches, so with
      zero intake every later transfer solves identically.
    """
    checks = []

    def check(name, passed, **detail):
        checks.append(dict(check=name, passed=bool(passed), **detail))
        return passed

    power_equal = ref_state['power_latch'] == stu_state['power_latch']
    check('power_latch_equal', power_equal,
          reference=ref_state['power_latch'], student=stu_state['power_latch'])
    cross_equal = ref_state['cross_latch'] == stu_state['cross_latch']
    check('cross_latch_equal', cross_equal,
          reference=ref_state['cross_latch'], student=stu_state['cross_latch'])
    beds_full = all(bed['front'] == 4 for bed in ref_state['beds'].values()) and \
        all(bed['front'] == 4 for bed in stu_state['beds'].values())
    check('both_beds_full_on_both_tracks', beds_full,
          reference_beds=ref_state['beds'], student_beds=stu_state['beds'])
    cooling_ok = all(setting['c'] <= SHIELD_MAX_COOLING for setting in settings)
    check('cooling_keeps_dry_packets_hot', cooling_ok,
          max_cooling=max(setting['c'] for setting in settings),
          heat_gate_limit=SHIELD_MAX_COOLING)
    max_drain = max(setting['drain'] for setting in settings)
    if max_drain == 0:
        # No setting removes tank water, so a drain refusal is impossible on
        # either track regardless of the divergent tank inventories.
        drain_ok = True
        drain_detail = dict(max_drain_per_tick=0, remaining_ticks=remaining,
                            reference_tank=ref_state['tank']['V'],
                            student_tank=stu_state['tank']['V'])
    else:
        # Drain affordability depends on tank water, which the two tracks may
        # hold differently; the bound is only symmetric while the inventories
        # already match (and identical drains then keep them matched, since
        # capture differences only accumulate on zero-drain ticks).
        tank_equal = ref_state['tank'] == stu_state['tank']
        drain_ok = tank_equal and max_drain * remaining <= ref_state['tank']['V']
        drain_detail = dict(max_drain_per_tick=max_drain, remaining_ticks=remaining,
                            reference_tank=ref_state['tank']['V'],
                            student_tank=stu_state['tank']['V'],
                            tank_inventories_equal=tank_equal)
    check('drain_always_affordable', drain_ok, **drain_detail)
    fill_equal = (ref_state['banks'] == stu_state['banks'] and
                  ref_state['receiver'] == stu_state['receiver'] and
                  ref_state['valve'] == stu_state['valve'])
    check('fill_facing_state_equal', fill_equal,
          reference=dict(banks=ref_state['banks'], receiver=ref_state['receiver'],
                         valve=ref_state['valve']),
          student=dict(banks=stu_state['banks'], receiver=stu_state['receiver'],
                       valve=stu_state['valve']))
    if all(item['passed'] for item in checks):
        return dict(kind='ZERO_INTAKE_FILL_SHIELD', remaining_ticks=remaining,
                    covered_settings=[setting_key(setting) for setting in settings],
                    rationale='latches evolve identically; full beds reject every wet '
                              'packet; cooling 0..1 keeps dry packets above the heat gate; '
                              'fill-side state starts equal and always receives zero intake',
                    checks=checks)
    return None


# --------------------------------------------------------------------------- #
# Bounded trial search
# --------------------------------------------------------------------------- #

def judge(ref_state, stu_state, settings, beats, budget):
    """Depth-first bounded trial.  Never mutates the passed-in states."""
    integer(budget, 'budget', 1)
    settings = deepcopy(settings)
    root_ref, root_stu = deepcopy(ref_state), deepcopy(stu_state)
    spent = 0
    certificates = []
    cache = {}

    def expand_pair(ref, stu, setting):
        # One pair of states under one setting always settles identically,
        # regardless of depth; the depth limit is handled by the caller.
        nonlocal spent
        key = (canonical(ref), canonical(stu), setting_key(setting))
        if key in cache:
            return cache[key]
        spent += 1
        ref_next, ref_receipt, ref_refused = settle(ref, setting)
        stu_next, stu_receipt, stu_refused = settle(stu, setting)
        cache[key] = (ref_next, ref_receipt, ref_refused, stu_next, stu_receipt, stu_refused)
        return cache[key]

    def search(ref, stu, depth, path):
        if depth == beats:
            return True, None
        certificate = zero_intake_shield(ref, stu, settings, beats - depth)
        if certificate is not None:
            certificate = deepcopy(certificate)
            certificate['at_depth'] = depth
            certificate['path'] = list(path)
            certificates.append(certificate)
            return True, None
        if spent >= budget:
            return False, None
        for setting in settings:
            outcome = expand_pair(ref, stu, setting)
            ref_next, ref_receipt, ref_refused, stu_next, stu_receipt, stu_refused = outcome
            ref_sig = fill_signature(ref_receipt, ref_next)
            stu_sig = fill_signature(stu_receipt, stu_next)
            step_path = path + [setting_key(setting)]
            if ref_sig != stu_sig:
                return False, dict(path=step_path,
                                   reference_reading=ref_sig, student_reading=stu_sig)
            if ref_refused and stu_refused:
                # Both branches end at this shared drain refusal.
                continue
            closed, difference = search(ref_next, stu_next, depth + 1, step_path)
            if difference is not None:
                return False, difference
            if not closed:
                return False, None
        return True, None

    closed, difference = search(root_ref, root_stu, 0, [])
    if difference is not None:
        return dict(verdict='DIFFERENCE_FOUND', budget=budget, pairs_settled=spent,
                    sequence=difference['path'], first_difference=dict(
                        reference_reading=difference['reference_reading'],
                        student_reading=difference['student_reading']))
    if closed:
        return dict(verdict='APPROVABLE', budget=budget, pairs_settled=spent,
                    coverage_certificates=certificates)
    return dict(verdict='INSUFFICIENT_EVIDENCE', budget=budget, pairs_settled=spent,
                open_frontier=dict(note='budget exhausted before every branch was closed'),
                coverage_certificates=certificates)


def trial(store, application):
    """Read-only trial from the current committed state and version."""
    validate_application(application)
    scene = application['scene']
    with store.connection() as db:
        row = Store._scene(db, scene)
        if row['version'] != application['version']:
            raise GridError('application version does not match the ledger', 'CONFLICT',
                            version=row['version'])
        state = store._state(db, scene, row['version'])
    budget = application['budget']
    ref_state, ref_receipt, _ = settle(state, application['reference_first'], scene)
    stu_state, stu_receipt, _ = settle(state, application['student_first'], scene)
    ref_reading = first_beat_reading(ref_receipt, ref_state)
    stu_reading = first_beat_reading(stu_receipt, stu_state)
    if ref_reading != stu_reading:
        return dict(verdict='DIFFERENCE_FOUND', budget=budget, pairs_settled=0,
                    sequence=[], first_difference=dict(reference_reading=ref_reading,
                                                       student_reading=stu_reading,
                                                       stage='first_beat'))
    result = judge(ref_state, stu_state, application['settings'], application['beats'], budget)
    result.update(scene=scene, version=application['version'])
    return result


# --------------------------------------------------------------------------- #
# Persisted sign-off records and the live reference-track hooks
# --------------------------------------------------------------------------- #

def _load(db, scene):
    row = db.execute('SELECT data FROM equivalences WHERE scene=?', (scene,)).fetchone()
    return None if row is None else json.loads(row['data'])


def _save(db, scene, record):
    db.execute('''INSERT INTO equivalences VALUES (?,?)
                ON CONFLICT(scene) DO UPDATE SET data=excluded.data''',
               (scene, canonical(record)))


def _request_matches(request, setting):
    return all(request[key] == setting[key] for key in SETTING_FIELDS)


def make_hooks():
    """Hooks wired into Store.execute while a sign-off is active."""

    def before_event(db, scene, entry, request, previous):
        if entry != 'step':
            return
        record = _load(db, scene)
        if record is None or record['status'] != 'ACTIVE':
            return
        if request['event'] == record['first_event']:
            return
        if not any(_request_matches(request, setting) for setting in record['settings']):
            raise GridError('reported setting is outside the approved equivalence scope',
                            'CONFLICT')
        if record['remaining'] <= 0:
            raise GridError('approved equivalence has no remaining beats', 'CONFLICT')

    def after_event(db, scene, entry, request, previous, state, receipt):
        if entry != 'step':
            return
        record = _load(db, scene)
        if record is None or record['status'] != 'ACTIVE':
            return
        if request['event'] == record['first_event']:
            # The committed student first beat is part of the sign-off itself,
            # not one of the graded follow-up beats.
            return
        # Replay the same physical action on the private reference track.
        ref_next, ref_receipt, _, _ = advance('step', dict(request),
                                              deepcopy(record['reference_state']))
        if fill_signature(ref_receipt, ref_next) != fill_signature(receipt, state):
            raise RuntimeError('reference track diverged from the approved equivalence')
        record['reference_state'] = ref_next
        if receipt['status'] != 'DRAIN_REJECTED':
            record['remaining'] -= 1
            if record['remaining'] == 0:
                record['status'] = 'COMPLETED'
        _save(db, scene, record)

    return before_event, after_event


def approve(store, application):
    """Formal sign-off: validate, then commit the student first beat for real."""
    validate_application(application)
    scene = application['scene']
    with store.connection(write=True) as db:
        existing = _load(db, scene)
        if existing is not None:
            if existing['application'] == application:
                return dict(status='EQUIVALENCE_APPROVED', scene=scene,
                            event=existing['first_event'],
                            version=Store._scene(db, scene)['version'],
                            next_tick=Store._scene(db, scene)['next_tick'],
                            remaining=existing['remaining'],
                            reference_state=existing['reference_state'],
                            settings=existing['settings'],
                            trial=existing['creation_trial'])
            raise GridError('scene already carries an equivalence sign-off', 'CONFLICT')
        row = Store._scene(db, scene)
        if row['version'] != application['version']:
            raise GridError('application version does not match the ledger', 'CONFLICT',
                            version=row['version'])
        state = store._state(db, scene, row['version'])
        ref_state, ref_receipt, _ = settle(state, application['reference_first'], scene)
        stu_state, stu_receipt, _ = settle(state, application['student_first'], scene)
        ref_reading = first_beat_reading(ref_receipt, ref_state)
        stu_reading = first_beat_reading(stu_receipt, stu_state)
        if ref_reading != stu_reading:
            raise GridError('first-beat filling readings differ',
                            reference_reading=ref_reading, student_reading=stu_reading)
        verdict = judge(ref_state, stu_state, application['settings'],
                        application['beats'], application['budget'])
        if verdict['verdict'] != 'APPROVABLE':
            raise GridError(f"equivalence trial verdict is {verdict['verdict']}",
                            verdict=verdict['verdict'], trial=verdict)
        # The student first beat becomes a genuine physical event.  The
        # installed hooks exempt this event from follow-up scope checks.
        first_event = application.get('event', 'equivalence-first-beat')
        request = build_request(application['student_first'], scene,
                                first_event, row['version'], row['next_tick'])
        record = dict(status='ACTIVE', application=application, first_event=first_event,
                      settings=deepcopy(application['settings']),
                      remaining=application['beats'], reference_state=ref_state,
                      extensions=[], creation_trial=verdict)
        _save(db, scene, record)
        try:
            receipt = store._commit_event(db, 'step', request)
        except Exception:
            db.execute('DELETE FROM equivalences WHERE scene=?', (scene,))
            raise
        record = _load(db, scene)
        return dict(status='EQUIVALENCE_APPROVED', scene=scene,
                    event=receipt['event'], version=receipt['version'],
                    next_tick=receipt['next_tick'], remaining=record['remaining'],
                    reference_state=record['reference_state'],
                    settings=record['settings'], trial=verdict)


def extend_scope(store, request_data):
    """Re-validate one extra setting from the two already-reported states."""
    fields(request_data, ('scene', 'event', 'setting', 'budget'))
    identifier(request_data['scene'], 'scene')
    identifier(request_data['event'], 'event')
    integer(request_data['budget'], 'budget', 1)
    validate_setting(request_data['setting'])
    scene = request_data['scene']
    setting = request_data['setting']
    with store.connection(write=True) as db:
        record = _load(db, scene)
        if record is None:
            raise GridError('no equivalence sign-off for this scene', 'CONFLICT')
        if record['status'] != 'ACTIVE':
            raise GridError('equivalence sign-off is not active', 'CONFLICT')
        # Re-sending an extension event returns the stored outcome.
        for stored in record['extensions']:
            if stored['event'] == request_data['event']:
                if setting_key(stored['setting']) != setting_key(setting):
                    raise GridError('extension event reused with a different setting',
                                    'CONFLICT')
                return dict(status='EXTENSION_REJECTED' if stored.get('rejected')
                            else 'EXTENSION_APPROVED', scene=scene,
                            remaining=record['remaining'], scope_unchanged=stored.get(
                                'rejected', False), counterexample=stored)
        if any(setting_key(setting) == setting_key(approved)
               for approved in record['settings']):
            raise GridError('setting is already inside the approved scope', 'CONFLICT')
        row = Store._scene(db, scene)
        real_state = store._state(db, scene, row['version'])
        ref_state = deepcopy(record['reference_state'])
        remaining = record['remaining']
        candidate_settings = record['settings'] + [deepcopy(setting)]
        verdict = judge(ref_state, real_state, candidate_settings, remaining,
                        request_data['budget'])
        entry = dict(event=request_data['event'], setting=setting, verdict=verdict)
        if verdict['verdict'] == 'APPROVABLE':
            # The extra setting is genuinely equivalent for every remaining
            # beat, so it joins the approved scope; no graded beat is consumed.
            record['settings'].append(deepcopy(setting))
            entry['rejected'] = False
            record['extensions'].append(entry)
            _save(db, scene, record)
            return dict(status='EXTENSION_APPROVED', scene=scene,
                        remaining=remaining, scope_unchanged=False,
                        settings=record['settings'], trial=verdict)
        # A counterexample is recorded, but the original scope, remaining beat
        # count and ledger are all left untouched.
        entry['rejected'] = True
        record['extensions'].append(entry)
        _save(db, scene, record)
        return dict(status='EXTENSION_REJECTED', scene=scene, remaining=remaining,
                    scope_unchanged=True, counterexample=entry)


def equivalence_view(store, scene):
    """Public read entry: approved scope, remaining beats, extension failures."""
    identifier(scene, 'scene')
    with store.connection() as db:
        record = _load(db, scene)
        if record is None:
            return dict(scene=scene, status='NONE')
        return dict(scene=scene, status=record['status'],
                    settings=record['settings'], remaining=record['remaining'],
                    reference_state=record['reference_state'],
                    extensions=record['extensions'],
                    application=record['application'])
