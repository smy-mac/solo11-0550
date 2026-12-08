"""SQLite application service and transaction boundary."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from . import step_consensus as consensus
from .contracts import GridError, canonical, event_input, identifier, integer, seed_input
from .process import advance

RULE_VERSION = 1
ENTITIES = ('tank', 'cross_latch', 'beds', 'compressor', 'banks', 'receiver', 'valve', 'power_latch')


def initial_state(seed):
    initial = seed['initial']
    state = {}
    if 'V' in initial:
        state.update(tank={'V': initial['V']}, cross_latch=dict(state='OPEN', generation=0))
    if 'A' in initial:
        state['beds'] = {name: dict(front=initial[name], active=name == initial['active']) for name in ('A', 'B')}
        state['compressor'] = dict(state='IDLE', cooling=None, recirculation=0, candidate=0,
                                   stage_heat=None, heat=None, gas_out=0, heat_reject=0, admitted=0)
    if 'L' in initial:
        state.update(banks={key: initial[key] for key in ('L', 'H')},
                     receiver={key: initial[key] for key in ('R', 'T')}, valve={'state': 'SHUT'},
                     power_latch=dict(state='ON', generation=0))
    return state


class Store:
    def __init__(self, path, *, timeout=0.25, before_commit=None, read_only=False):
        self.path = Path(path).resolve()
        self.timeout = timeout
        self.before_commit = before_commit
        self.read_only = read_only

    @contextmanager
    def connection(self, *, initialize=False, write=False):
        mode = 'ro' if self.read_only or not (initialize or write) else ('rwc' if initialize else 'rw')
        db = None
        try:
            db = sqlite3.connect(f'{self.path.as_uri()}?mode={mode}', uri=True,
                                 isolation_level=None, timeout=self.timeout)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version != RULE_VERSION and not (initialize and version == 0):
                raise GridError(f'unsupported database version: {version}', 'RULE_VERSION')
            yield db
            db.commit()
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise GridError('database busy', 'DB_BUSY') from exc
            raise
        finally:
            if db is not None:
                db.close()

    def init(self):
        with self.connection(initialize=True, write=True) as db:
            if db.execute('PRAGMA user_version').fetchone()[0] == 0 and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone():
                raise GridError('unrecognized database schema', 'RULE_VERSION')
            db.execute('''CREATE TABLE IF NOT EXISTS scenes (
                scene TEXT PRIMARY KEY, seed TEXT NOT NULL, rules INTEGER NOT NULL,
                version INTEGER NOT NULL, next_tick INTEGER NOT NULL, creation TEXT NOT NULL)''')
            for entity in ENTITIES:
                db.execute(f'''CREATE TABLE IF NOT EXISTS {entity} (
                    scene TEXT PRIMARY KEY REFERENCES scenes(scene), data TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS events (
                scene TEXT REFERENCES scenes(scene), event TEXT, version INTEGER NOT NULL,
                request TEXT NOT NULL, receipt TEXT NOT NULL, snapshot TEXT NOT NULL,
                PRIMARY KEY(scene,event), UNIQUE(scene,version))''')
            db.execute('''CREATE TABLE IF NOT EXISTS ledgers (
                scene TEXT, event TEXT, data TEXT NOT NULL, PRIMARY KEY(scene,event),
                FOREIGN KEY(scene,event) REFERENCES events(scene,event))''')
            db.execute('''CREATE TABLE IF NOT EXISTS evidence (
                scene TEXT, event TEXT, stage TEXT, data TEXT NOT NULL, PRIMARY KEY(scene,event,stage),
                FOREIGN KEY(scene,event) REFERENCES events(scene,event))''')
            db.execute('''CREATE TABLE IF NOT EXISTS consensus (
                scene TEXT PRIMARY KEY REFERENCES scenes(scene), revision INTEGER NOT NULL,
                base TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS consensus_drafts (
                scene TEXT, seq INTEGER NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL,
                changes TEXT NOT NULL, demands TEXT NOT NULL, active INTEGER NOT NULL,
                confirmed INTEGER NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(scene,seq), FOREIGN KEY(scene) REFERENCES scenes(scene))''')
            db.execute('''CREATE TABLE IF NOT EXISTS consensus_reports (
                scene TEXT, event TEXT, revision INTEGER NOT NULL, drafts TEXT NOT NULL,
                settings TEXT NOT NULL, PRIMARY KEY(scene,event),
                FOREIGN KEY(scene,event) REFERENCES events(scene,event))''')
            db.execute(f'PRAGMA user_version={RULE_VERSION}')
        return dict(status='INITIALIZED', rules=RULE_VERSION)

    @staticmethod
    def _scene(db, scene):
        row = db.execute('SELECT * FROM scenes WHERE scene=?', (scene,)).fetchone()
        if row is None:
            raise GridError('unknown scene')
        if row['rules'] != RULE_VERSION:
            raise GridError('unsupported scene rules', 'RULE_VERSION')
        return row

    def _state(self, db, scene, version):
        state = {}
        for entity in ENTITIES:
            row = db.execute(f'SELECT data FROM {entity} WHERE scene=?', (scene,)).fetchone()
            if row:
                state[entity] = self._decode(row['data'], f'state.{entity}', version)
        return state

    @staticmethod
    def _save_state(db, scene, state):
        for entity, data in state.items():
            db.execute(f'''INSERT INTO {entity} VALUES (?,?)
                        ON CONFLICT(scene) DO UPDATE SET data=excluded.data''', (scene, canonical(data)))

    def seed(self, seed):
        seed_input(seed)
        scene = seed['scene']
        serialized = canonical(seed)
        with self.connection(write=True) as db:
            existing = db.execute('SELECT seed FROM scenes WHERE scene=?', (scene,)).fetchone()
            if existing:
                if existing['seed'] != serialized:
                    raise GridError('scene already seeded with different input', 'CONFLICT')
                return json.loads(self._scene(db, scene)['creation'])
            state = initial_state(seed)
            receipt = dict(status='CREATED', scene=scene, version=0, next_tick=1,
                           rules=RULE_VERSION, state=state)
            db.execute('INSERT INTO scenes VALUES (?,?,?,?,?,?)',
                       (scene, serialized, RULE_VERSION, 0, 1, canonical(receipt)))
            self._save_state(db, scene, state)
        return receipt

    def execute(self, entry, request):
        event_input(entry, request)
        scene, event = request['scene'], request['event']
        normalized = canonical(dict(entry=entry, data=request))
        with self.connection(write=True) as db:
            prior = db.execute('SELECT request,receipt FROM events WHERE scene=? AND event=?',
                               (scene, event)).fetchone()
            if prior:
                if normalized != prior['request']:
                    raise GridError('event reused with different request', 'CONFLICT')
                return json.loads(prior['receipt'])
            row = self._scene(db, scene)
            seed = json.loads(row['seed'])
            if seed['mode'] != ('joint' if entry == 'step' else entry):
                raise GridError('entry does not match scene mode')
            if request['expected_version'] != row['version']:
                raise GridError('stale version', 'CONFLICT', version=row['version'])
            tick = row['next_tick']
            if request['tick'] != tick or tick > seed['limit']:
                raise GridError('wrong tick or tick limit reached', next_tick=tick)
            return self._commit_event(db, entry, request, row, normalized)

    def _commit_event(self, db, entry, request, row, normalized):
        scene, event = request['scene'], request['event']
        tick = row['next_tick']
        previous = self._state(db, scene, row['version'])
        state, result, ledger, evidence = advance(entry, request, previous)
        version = row['version'] + 1
        next_tick = tick + int(ledger is not None)
        receipt = result | dict(scene=scene, event=event, tick=tick, version=version,
                                next_tick=next_tick, state=state)
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?)',
                   (scene, event, version, normalized, canonical(receipt), canonical(state)))
        if ledger is not None:
            locator = dict(scene=scene, event=event, tick=tick, version=version)
            ledger.update(source_event=locator, state_start=previous, state_end=state)
            db.execute('INSERT INTO ledgers VALUES (?,?,?)', (scene, event, canonical(ledger)))
        self._save_state(db, scene, {name: data for name, data in state.items() if data != previous[name]})
        db.execute('UPDATE scenes SET version=?,next_tick=? WHERE scene=?', (version, next_tick, scene))
        db.executemany('INSERT INTO evidence VALUES (?,?,?,?)',
                       ((scene, event, stage, canonical(record)) for stage, record in evidence.items()))
        if self.before_commit:
            self.before_commit()
        return receipt

    # ----- joint step consensus -------------------------------------------------
    def _bump_revision(self, db, scene):
        db.execute('UPDATE consensus SET revision=revision+1 WHERE scene=?', (scene,))
        return db.execute('SELECT revision FROM consensus WHERE scene=?', (scene,)).fetchone()[0]

    def _consensus_row(self, db, scene):
        row = db.execute('SELECT * FROM consensus WHERE scene=?', (scene,)).fetchone()
        if row is None:
            raise GridError('consensus pool not opened', 'CONFLICT', reason='NO_CONSENSUS')
        return row

    def _active_drafts(self, db, scene):
        rows = db.execute('SELECT * FROM consensus_drafts WHERE scene=? AND active=1', (scene,))
        return {row['name']: self._draft_payload(row) for row in rows}

    @staticmethod
    def _draft_payload(row):
        return dict(name=row['name'], revision=row['revision'], changes=json.loads(row['changes']),
                    demands=json.loads(row['demands']), confirmed=bool(row['confirmed']),
                    status=row['status'])

    def _draft_history(self, db, scene):
        rows = db.execute('SELECT * FROM consensus_drafts WHERE scene=? ORDER BY seq', (scene,))
        return [self._draft_payload(row) for row in rows]

    def _require_active(self, db, scene, name):
        row = db.execute('SELECT * FROM consensus_drafts WHERE scene=? AND name=? AND active=1',
                         (scene, name)).fetchone()
        if row is None:
            raise GridError('no active amendment with this name', 'CONFLICT', reason='DRAFT_NOT_ACTIVE')
        return row

    def _confirmed_names(self, active):
        return sorted(name for name, draft in active.items() if draft['confirmed'])

    def _insert_draft(self, db, scene, name, changes, demands, revision, status):
        seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM consensus_drafts WHERE scene=?',
                         (scene,)).fetchone()[0]
        db.execute('INSERT INTO consensus_drafts VALUES (?,?,?,?,?,?,?,?,?)',
                   (scene, seq, name, revision, canonical(changes), canonical(demands), 1, 0, status))

    def consensus(self, payload):
        action = consensus.validate_envelope(payload)
        scene = payload['scene']
        with self.connection(write=action not in ('suggest',)) as db:
            return getattr(self, f'_consensus_{action}')(db, payload)

    def _consensus_open(self, db, payload):
        scene = payload['scene']
        row = self._scene(db, scene)
        if json.loads(row['seed'])['mode'] != 'joint':
            raise GridError('consensus requires a joint scene')
        if db.execute('SELECT 1 FROM consensus WHERE scene=?', (scene,)).fetchone():
            raise GridError('consensus pool already opened', 'CONFLICT', reason='CONSENSUS_EXISTS')
        base = consensus.validate_base(payload['base'])
        db.execute('INSERT INTO consensus VALUES (?,?,?)', (scene, 1, canonical(base)))
        if self.before_commit:
            self.before_commit()
        return dict(status='CONSENSUS_OPENED', scene=scene, revision=1, base=base)

    def _consensus_submit(self, db, payload):
        scene = payload['scene']
        self._check_revision(self._consensus_row(db, scene), payload['revision'])
        if db.execute('SELECT 1 FROM consensus_drafts WHERE scene=? AND name=? AND active=1',
                      (scene, payload['name'])).fetchone():
            raise GridError('amendment name already in use', 'CONFLICT', reason='DRAFT_EXISTS')
        count = db.execute('SELECT COUNT(*) FROM consensus_drafts WHERE scene=? AND active=1',
                           (scene,)).fetchone()[0]
        if count >= consensus.MAX_DRAFTS:
            raise GridError('consensus pool holds at most ten amendments', 'INPUT_ERROR')
        revision = self._bump_revision(db, scene)
        self._insert_draft(db, scene, payload['name'], payload['changes'], payload['demands'],
                           revision, 'SUBMITTED')
        if self.before_commit:
            self.before_commit()
        return dict(status='DRAFT_SUBMITTED', scene=scene, revision=revision,
                    name=payload['name'], changes=payload['changes'], demands=payload['demands'])

    def _consensus_confirm(self, db, payload):
        scene, name = payload['scene'], payload['name']
        pool = self._consensus_row(db, scene)
        self._check_revision(pool, payload['revision'])
        self._require_active(db, scene, name)
        base, state, active = self._pool_inputs(db, scene, pool)
        confirmed = sorted(set(self._confirmed_names(active)) | {name})
        maximum = consensus.enumerate_proposals(active, confirmed, base, state)[1]
        if not maximum:
            raise GridError('confirmed amendments cannot be settled together', 'CONFLICT',
                            reason='CONFIRMED_REQUIREMENTS')
        db.execute('UPDATE consensus_drafts SET confirmed=1 WHERE scene=? AND name=? AND active=1',
                   (scene, name))
        if self.before_commit:
            self.before_commit()
        return dict(status='DRAFT_CONFIRMED', scene=scene, revision=payload['revision'],
                    name=name, confirmed=confirmed)

    def _consensus_withdraw(self, db, payload):
        scene, name = payload['scene'], payload['name']
        pool = self._consensus_row(db, scene)
        self._check_revision(pool, payload['revision'])
        self._require_active(db, scene, name)
        base, state, active = self._pool_inputs(db, scene, pool)
        projected = {other: draft for other, draft in active.items() if other != name}
        remaining = [other for other in self._confirmed_names(projected)]
        if remaining and not consensus.enumerate_proposals(projected, remaining, base, state)[1]:
            raise GridError('withdrawal strands confirmed amendments', 'CONFLICT',
                            reason='CONFIRMED_REQUIREMENTS')
        db.execute('UPDATE consensus_drafts SET active=0,status=? WHERE scene=? AND name=? AND active=1',
                   ('WITHDRAWN', scene, name))
        revision = self._bump_revision(db, scene)
        if self.before_commit:
            self.before_commit()
        return dict(status='DRAFT_WITHDRAWN', scene=scene, revision=revision, name=name)

    def _consensus_replace(self, db, payload):
        scene, name = payload['scene'], payload['name']
        pool = self._consensus_row(db, scene)
        self._check_revision(pool, payload['revision'])
        row = self._require_active(db, scene, name)
        if row['confirmed']:
            raise GridError('a confirmed amendment cannot be replaced', 'CONFLICT',
                            reason='CONFIRMED_DRAFT')
        changes = consensus.validate_changes(payload['changes'])
        demands = consensus.validate_demands(payload['demands'])
        base, state, active = self._pool_inputs(db, scene, pool)
        replacement = dict(name=name, changes=changes, demands=demands, confirmed=False, status='REPLACEMENT')
        trial_active = active | {name: replacement}
        confirmed = self._confirmed_names(trial_active)
        if confirmed and not consensus.enumerate_proposals(trial_active, confirmed, base, state)[1]:
            raise GridError('replacement strands confirmed amendments', 'CONFLICT',
                            reason='CONFIRMED_REQUIREMENTS')
        revision = self._bump_revision(db, scene)
        db.execute('UPDATE consensus_drafts SET active=0,status=? WHERE scene=? AND name=? AND active=1',
                   ('REPLACED', scene, name))
        self._insert_draft(db, scene, name, changes, demands, revision, 'REPLACEMENT')
        if self.before_commit:
            self.before_commit()
        return dict(status='DRAFT_REPLACED', scene=scene, revision=revision,
                    name=name, changes=changes, demands=demands)

    @staticmethod
    def _check_revision(pool, revision):
        if revision != pool['revision']:
            raise GridError('consensus revision is stale', 'CONFLICT',
                            reason='STALE_REVISION', revision=pool['revision'])

    def _pool_inputs(self, db, scene, pool):
        base = json.loads(pool['base'])
        version = db.execute('SELECT version FROM scenes WHERE scene=?', (scene,)).fetchone()[0]
        state = self._state(db, scene, version)
        return base, state, self._active_drafts(db, scene)

    def _suggest_payload(self, db, pool):
        scene = pool['scene']
        base, state, active = self._pool_inputs(db, scene, pool)
        confirmed = self._confirmed_names(active)
        proposals, maximum = consensus.enumerate_proposals(active, confirmed, base, state)
        return dict(status='CONSENSUS_SUGGESTION', scene=scene, revision=pool['revision'],
                    base=base, confirmed=confirmed, max_adopted=maximum,
                    default_reason=consensus.DEFAULT_REASON,
                    proposals=proposals, full_batch=consensus.full_batch(active, base, state),
                    drafts=self._draft_history(db, scene))

    def _consensus_suggest(self, db, payload):
        pool = self._consensus_row(db, payload['scene'])
        self._check_revision(pool, payload['revision'])
        return self._suggest_payload(db, pool)

    def _consensus_report(self, db, payload):
        scene, event = payload['scene'], payload['event']
        pool = self._consensus_row(db, scene)
        self._check_revision(pool, payload['revision'])
        prior = db.execute('SELECT request,receipt FROM events WHERE scene=? AND event=?',
                           (scene, event)).fetchone()
        if prior:
            recorded = json.loads(prior['request'])
            if recorded.get('entry') != 'consensus' or recorded.get('data') != payload:
                raise GridError('event reused with different request', 'CONFLICT')
            return json.loads(prior['receipt'])
        row = self._scene(db, scene)
        seed = json.loads(row['seed'])
        if seed['mode'] != 'joint':
            raise GridError('consensus requires a joint scene')
        if payload['expected_version'] != row['version']:
            raise GridError('stale version', 'CONFLICT', version=row['version'])
        tick = row['next_tick']
        if payload['tick'] != tick or tick > seed['limit']:
            raise GridError('wrong tick or tick limit reached', next_tick=tick)
        base, state, active = self._pool_inputs(db, scene, pool)
        names = payload['drafts']
        unknown = [name for name in names if name not in active]
        if unknown:
            raise GridError('selection names unknown amendments', 'INPUT_ERROR',
                            reason='DRAFT_NOT_ACTIVE', names=unknown)
        confirmed = self._confirmed_names(active)
        if any(name not in names for name in confirmed):
            raise GridError('selection must include every confirmed amendment', 'CONFLICT',
                            reason='CONFIRMED_REQUIREMENTS', confirmed=confirmed)
        verdict = consensus.evaluate_set(tuple(names), active, base, state)
        if not verdict['feasible']:
            raise GridError('selection cannot settle this tick', 'CONFLICT',
                            reason=verdict['reason'], unmet=verdict['unmet'])
        proposals, maximum = consensus.enumerate_proposals(active, confirmed, base, state)
        if len(names) != maximum:
            raise GridError('selection is not a maximal feasible proposal', 'CONFLICT',
                            reason='NOT_MAXIMAL', max_adopted=maximum)
        if not any(proposal['drafts'] == sorted(names) for proposal in proposals):
            raise GridError('selection differs from recomputed proposals', 'CONFLICT',
                            reason='STALE_SELECTION')
        request = dict(scene=scene, event=event, expected_version=row['version'], tick=tick,
                       **verdict['settings'])
        normalized = canonical(dict(entry='consensus', data=payload, step=request))
        receipt = self._commit_event(db, 'step', request, row, normalized)
        receipt['consensus_revision'] = pool['revision']
        db.execute('UPDATE events SET receipt=? WHERE scene=? AND event=?',
                   (canonical(receipt), scene, event))
        db.execute('INSERT INTO consensus_reports VALUES (?,?,?,?,?)',
                   (scene, event, pool['revision'], canonical(names), canonical(verdict['settings'])))
        return receipt

    def _decode(self, raw, field, version):
        try:
            return json.loads(raw)
        except (ValueError, TypeError) as exc:
            if self.read_only:
                raise GridError('unreadable stored JSON', 'AUDIT_MISMATCH',
                                field=field, version=version) from exc
            raise

    def show(self, scene, *, through=None, after=0):
        identifier(scene, 'scene')
        with self.connection() as db:
            row = self._scene(db, scene)
            ceiling = through if through is not None and through < row['version'] else 2**63 - 1
            events = db.execute('''SELECT events.*, ledgers.data AS ledger FROM events
                LEFT JOIN ledgers USING(scene,event) WHERE scene=? AND version>? AND version<=?
                ORDER BY version''', (scene, after, ceiling))
            history = []
            for record in events:
                evidence = db.execute('SELECT stage,data FROM evidence WHERE scene=? AND event=?',
                                      (scene, record['event']))
                version = record['version']
                contents = {name: self._decode(record[name], f'event.{name}', version)
                            for name in ('request', 'receipt', 'snapshot', 'ledger') if record[name] is not None}
                stages = {item['stage']: self._decode(item['data'], f"event.evidence.{item['stage']}", version)
                          for item in evidence}
                history.append(dict(event=record['event'], version=version, ledger=None, evidence=stages) | contents)
            return dict(seed=self._decode(row['seed'], 'seed', 0), rules=row['rules'], version=row['version'],
                        next_tick=row['next_tick'], creation=self._decode(row['creation'], 'creation', 0),
                        state=self._state(db, scene, row['version']) if through is None or through == row['version'] else None,
                        history=history)
