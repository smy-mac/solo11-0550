"""SQLite application service and transaction boundary."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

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
    def __init__(self, path, *, timeout=0.25, before_commit=None, read_only=False,
                 before_event=None, after_event=None):
        self.path = Path(path).resolve()
        self.timeout = timeout
        self.before_commit = before_commit
        self.read_only = read_only
        self.before_event = before_event
        self.after_event = after_event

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
            db.execute('''CREATE TABLE IF NOT EXISTS equivalences (
                scene TEXT PRIMARY KEY REFERENCES scenes(scene), data TEXT NOT NULL)''')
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
            return self._commit_event(db, entry, request, normalized)

    def _commit_event(self, db, entry, request, normalized=None):
        """Validate and commit one physical event inside an open write transaction."""
        scene, event = request['scene'], request['event']
        if normalized is None:
            normalized = canonical(dict(entry=entry, data=request))
        row = self._scene(db, scene)
        seed = json.loads(row['seed'])
        if seed['mode'] != ('joint' if entry == 'step' else entry):
            raise GridError('entry does not match scene mode')
        if request['expected_version'] != row['version']:
            raise GridError('stale version', 'CONFLICT', version=row['version'])
        tick = row['next_tick']
        if request['tick'] != tick or tick > seed['limit']:
            raise GridError('wrong tick or tick limit reached', next_tick=tick)
        previous = self._state(db, scene, row['version'])
        if self.before_event:
            self.before_event(db, scene, entry, request, previous)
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
        if self.after_event:
            self.after_event(db, scene, entry, request, previous, state, receipt)
        if self.before_commit:
            self.before_commit()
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
