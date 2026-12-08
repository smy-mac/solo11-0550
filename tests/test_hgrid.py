import hashlib
import json
from pathlib import Path
import sqlite3
from contextlib import closing, redirect_stdout
from io import StringIO
import sys
from tempfile import TemporaryDirectory
from threading import Event
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

from hgrid import fill, source, store, treat
from hgrid.audit import audit
from hgrid.__main__ import main
from hgrid.contracts import GridError, read_json
from hgrid.demo import demo

ROOT = Path(__file__).resolve().parents[1]
CASES = {item['seed']['scene']: item for item in read_json(ROOT / 'fixtures' / 'demo.json')}
JOINT = dict(i=8, a=2, b=0, drain=0, cross_reset=None, c=8, req=4, power=True, power_reset=None)


class GridTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'grid.db'
        self.store = store.Store(self.path)
        self.store.init()

    def case(self, name):
        fixture = CASES[f'demo-{name}']
        self.store.seed(fixture['seed'])
        mode = fixture['seed']['mode']
        return ('step' if mode == 'joint' else mode), fixture['requests']

    def run_case(self, name):
        entry, requests = self.case(name)
        return [self.store.execute(entry, request) for request in requests]

    def event(self, scene, version=0, tick=1, **fields):
        return dict(scene=scene, event=f'event-{version}', expected_version=version, tick=tick, **fields)

    def joint(self, name, **initial):
        defaults = dict(V=0, A=0, B=0, active='A', L=2, H=0, R=0, T=0)
        self.store.seed(dict(scene=name, mode='joint', initial=defaults | initial, limit=8))

    def assert_error(self, code, fn, *args):
        with self.assertRaises(GridError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def assert_bottles(self, receipt, quantities, temp, pressure):
        state = receipt['state']
        self.assertEqual((state['banks']['L'], state['banks']['H'], state['receiver']['R']), quantities)
        self.assertEqual(state['receiver']['T'], temp)
        self.assertEqual(receipt['stages']['fill']['pressures']['R'], pressure)

    def assert_ledger(self, scene):
        for event in self.store.show(scene)['history']:
            ledger = event['ledger']
            if ledger is None:
                self.assertEqual(event['receipt']['status'], 'DRAIN_REJECTED')
                self.assertEqual(event['evidence'], {})
                continue
            self.assertEqual(ledger['balance'], dict(gas=0, water=0))
            self.assertEqual(ledger['state_end'], event['snapshot'])
            self.assertEqual(ledger['source_event']['event'], event['event'])
            start, end, intake, sinks = (ledger[key] for key in ('opening', 'closing', 'intake', 'sinks'))
            self.assertEqual(start['gas'] + intake['production'] + intake['boundary_gas'],
                             end['gas'] + sum(sinks[k] for k in ('cross_gas', 'wet_gas', 'recirculation',
                                                                 'heat_reject', 'bank_full', 'boundary_gas')))
            self.assertEqual(start['water'] + intake['moisture'] + intake['boundary_water'],
                             end['water'] + sum(sinks[k] for k in ('drain', 'cross_water', 'wet_water', 'boundary_water')))

    def test_cross_boundary_and_recovery(self):
        normal, = self.run_case('cross-normal')
        locked, restored = self.run_case('cross-recover')
        st = normal['stages']
        self.assertEqual(tuple(st['source'][k] for k in ('i', 'e', 'n', 'captured')), (8, 2, 6, 4))
        self.assertEqual(st['beds']['adsorbed'], 2)
        self.assertEqual(tuple(st['compressor'][k] for k in ('recirculation', 'heat', 'admitted')), (2, 2, 4))
        self.assertEqual((st['fill']['q'], st['fill']['pressures']['L']), (2, 4))
        self.assert_bottles(normal, (4, 0, 2), 2, 3)
        self.assert_bottles(locked, (2, 0, 0), 0, 0)
        self.assertEqual(locked['stages']['fill']['q'], 0)
        self.assertEqual(locked['state']['beds']['A']['front'], 0)
        self.assertEqual((locked['stages']['source']['cross_gas'], locked['stages']['source']['cross_water']), (6, 6))
        self.assert_bottles(restored, (4, 0, 2), 2, 3)
        self.assertEqual((restored['stages']['fill']['admitted'], restored['stages']['fill']['q']), (4, 2))
        self.assert_ledger('demo-cross-recover')

    def test_cross_lock_uses_existing_inventory_and_overrides_matching_reset(self):
        self.joint('inventory', L=8)
        execute = self.store.execute
        locked = execute('step', self.event('inventory', **(JOINT | dict(a=3))))
        self.assertEqual((locked['stages']['source']['cross_gas'], locked['stages']['fill']['q']), (6, 2))
        repeated = execute('step', self.event('inventory', 1, 2, **(JOINT | dict(a=3, cross_reset=1))))
        self.assertEqual(repeated['state']['cross_latch'], dict(state='LOCKED', generation=1))
        self.assertEqual(repeated['stages']['source']['reason'], 'DIFFERENCE_HIGH')
        self.assert_ledger('inventory')

    def test_source_panel_latches_drain_and_zero_current(self):
        first, opened, again, stale, drained, drain_failed, refused, recovered = self.run_case('source')
        self.assertEqual(first['state']['cross_latch'], dict(state='LOCKED', generation=1))
        self.assertEqual(again['state']['cross_latch'], dict(state='LOCKED', generation=2))
        self.assertEqual(stale['stages']['source']['reason'], 'RESET_GENERATION_MISMATCH')
        self.assertEqual(drained['stages']['source']['drain'], 4)
        self.assertEqual(drain_failed['state'], drained['state'])
        self.assertEqual((refused['version'], refused['next_tick']), (7, 6))
        self.assertEqual(recovered['state']['cross_latch']['state'], 'OPEN')
        self.assertEqual(opened['state']['tank']['V'], 4)
        entry = dict(i=0, a=2, b=0, drain=4, cross_reset=2)
        zero = self.store.execute('source', self.event('demo-source', 8, 7, **entry))
        self.assertEqual(zero['stages']['source']['reason'], 'RESET_NOT_APPLICABLE')
        self.assertEqual((zero['state']['tank']['V'], zero['stages']['source']['n']), (0, 0))
        self.assert_ledger('demo-source')

    def test_cooling_and_standby_across_modes(self):
        for suffix in ('ready', 'hot', 'wet'):
            with self.subTest(suffix=suffix):
                joint, = self.run_case(f'cooling-{suffix}')
                bench, = self.run_case(f'treat-{suffix}')
                self.assertEqual(joint['stages']['beds'], bench['stages']['beds'])
                compressor = joint['stages']['compressor']
                if suffix == 'wet':
                    self.assertEqual(joint['state']['beds'], {'A': dict(front=4, active=True), 'B': dict(front=4, active=False)})
                    self.assertEqual((joint['stages']['beds']['wet_gas'], joint['stages']['beds']['wet_water']), (6, 1))
                    self.assertEqual((compressor['state'], compressor['heat'], compressor['recirculation']), ('WET_REJECT', None, 0))
                else:
                    self.assertTrue(joint['stages']['beds']['switched'])
                    self.assertEqual(joint['state']['beds']['B']['front'], 2)
                    self.assertEqual(compressor['recirculation'], 2)
                    self.assertEqual(compressor['heat'], 2 if suffix == 'ready' else 3)
                    self.assertEqual(compressor['heat_reject'], 4 if suffix == 'hot' else 0)
                if suffix == 'ready':
                    self.assert_bottles(joint, (9, 12, 3), 3, '21/4')
                    self.assertEqual((compressor['admitted'], joint['stages']['fill']['q']), (4, 3))
                else:
                    self.assert_bottles(joint, (6, 12, 2), 2, 3)
                    self.assertEqual((compressor['admitted'], joint['stages']['fill']['q']), (0, 2))
                self.assert_ledger(joint['scene'])
                self.assert_ledger(bench['scene'])

    def test_cooling_recovery_and_cross_recovery_rollback(self):
        cross_entry, (cross_off, cross_reset) = self.case('cross-recover')
        self.store.execute(cross_entry, cross_off)
        hot, = self.run_case('cooling-hot')
        cooling_retry = self.event(hot['scene'], 1, 2, **(JOINT | dict(drain=4)))

        def fail():
            raise RuntimeError('stop after evidence')

        for request in (cross_reset, cooling_retry):
            scene = request['scene']
            snapshot = self.store.show(scene)
            with self.assertRaisesRegex(RuntimeError, 'stop after evidence'):
                store.Store(self.path, before_commit=fail).execute('step', request)
            self.assertEqual(store.Store(self.path).show(scene), snapshot)
            result = self.store.execute('step', request)
            self.assertEqual(result['stages']['compressor']['heat'], 2)
            self.assertEqual(result['stages']['fill']['admitted'], 4)
            self.assertEqual(result['stages']['fill']['q'], 2)
            self.assert_ledger(scene)
            self.assertEqual(audit(self.path, scene)['version'], 2)
        self.assert_bottles(result, (8, 12, 4), 3, 7)

    def test_power_interruption_reopen_and_same_event(self):
        reference, = self.run_case('power-normal')
        entry, (off, restart) = self.case('power-recover')
        isolated = self.store.execute(entry, off)
        self.assert_bottles(isolated, (3, 12, 2), 0, 2)
        self.assertEqual(isolated['state']['power_latch'], dict(state='ISOLATED', generation=1))
        before = self.store.show(off['scene'])
        self.assertEqual((before['version'], before['next_tick']), (1, 2))

        def fail():
            raise RuntimeError('interrupted before commit')

        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            store.Store(self.path, before_commit=fail).execute(entry, restart)
        reopened = store.Store(self.path)
        self.assertEqual(reopened.show(off['scene']), before)
        resumed = reopened.execute(entry, restart)
        self.assertEqual(resumed, reopened.execute(entry, restart))
        self.assert_bottles(reference, (3, 9, 5), 3, '35/4')
        self.assert_bottles(resumed, (3, 9, 5), 3, '35/4')
        self.assertEqual((resumed['stages']['fill']['valve'], resumed['stages']['fill']['q']), ('HIGH', 3))
        self.assertEqual((resumed['version'], resumed['next_tick']), (2, 3))
        self.assert_ledger(off['scene'])
        self.assertEqual(audit(self.path, off['scene'])['version'], 2)
        bench, = self.run_case('fill-normal')
        self.assert_bottles(bench, (3, 9, 5), 3, '35/4')
        power_off, missing, recovered = self.run_case('fill-power')
        self.assertEqual(power_off['state'], missing['state'])
        self.assertEqual(missing['stages']['power']['reason'], 'RESET_REQUIRED')
        self.assert_bottles(recovered, (3, 9, 5), 3, '35/4')
        self.assert_ledger('demo-fill-power')

    def test_refused_restart_and_frozen_drain_priority(self):
        self.joint('restore', V=0, T=3)
        run = self.store.execute
        off = run('step', self.event('restore', **(JOINT | dict(power=False, drain=4))))
        refused = run('step', self.event('restore', 1, 2, **(JOINT | dict(power_reset=1, drain=4))))
        self.assertEqual(off['status'], 'ISOLATED')
        self.assertEqual(refused['status'], 'DRAIN_REJECTED')
        self.assertEqual(refused['state'], off['state'])
        self.assertEqual((refused['version'], refused['next_tick']), (2, 2))
        resumed = run('step', self.event('restore', 2, 2, **(JOINT | dict(power_reset=1))))
        self.assertEqual(resumed['state']['power_latch']['state'], 'ON')
        self.assert_ledger('restore')

    def test_fill_full_zero_demand_and_exact_boundaries(self):
        for name, supply, receiver, temp, add, demand, amount in (
            ('equal', 6, 3, 0, 0, 1, 1), ('below', 5, 3, 0, 0, 1, 0),
            ('thermal', 16, 0, 3, 1, 4, 1), ('zero', 12, 2, 3, 4, 0, 0),
        ):
            self.store.seed(dict(scene=name, mode='fill', limit=1, initial=dict(L=supply, H=0, R=receiver, T=temp)))
            receipt = self.store.execute('fill', self.event(name, req=demand, add=add, power=True, power_reset=None))
            result = receipt['stages']['fill']
            self.assertEqual((result['q'], result['shortfall']), (amount, demand - amount))
            self.assert_ledger(name)
            if name == 'equal':
                self.assertEqual((result['candidates'][0]['attempts'][0]['left'], result['pressures']['R']), (20, 5))
            if name == 'below':
                self.assertFalse(result['candidates'][0]['attempts'][0]['pressure_ok'])
                self.assertEqual(result['reason'], 'NO_SOLUTION')
            if name == 'thermal':
                self.assertEqual((result['bank_full'], result['admission']), (1, 'BANK_FULL'))
                self.assertFalse(result['candidates'][0]['attempts'][-2]['thermal_ok'])
            if name == 'zero':
                self.assertEqual((result['reason'], receipt['state']['receiver']['T']), ('ZERO_DEMAND', 2))

    def test_bed_exact_capacity_idle_and_dry_full_bed(self):
        self.store.seed(dict(scene='bed', mode='treat', limit=3, initial=dict(A=2, B=0, active='A')))
        for version, (gas, water, expected) in enumerate(((6, 2, 'READY'), (0, 0, 'IDLE'), (6, 0, 'READY'))):
            receipt = self.store.execute('treat', self.event('bed', version, version + 1, gas=gas, water=water, c=8))
            self.assertEqual(receipt['state']['beds']['A'], dict(front=4, active=True))
            self.assertEqual(receipt['state']['compressor']['state'], expected)
        self.assert_ledger('bed')

    def test_validation_limit_idempotency_and_conflicts(self):
        seed = dict(scene='test', mode='fill', limit=1, initial=dict(L=10, H=0, R=0, T=0))
        created = self.store.seed(seed)
        request = self.event('test', add=0, req=1, power=True, power_reset=None)
        for edit in (dict(add=True), dict(add=1.0), dict(power=1), dict(power_reset=0), dict(tick=2), dict(extra=0)):
            self.assert_error('INPUT_ERROR', self.store.execute, 'fill', request | edit)
        self.assert_error('INPUT_ERROR', self.store.execute, 'fill', {key: val for key, val in request.items() if key != 'add'})
        self.assert_error('INPUT_ERROR', self.store.execute, 'treat', self.event('test', c=0, gas=0, water=0))
        self.assertEqual(self.store.show('test')['history'], [])
        first = self.store.execute('fill', request)
        self.store.init()
        self.assertEqual(self.store.seed(seed), created)
        self.assert_error('CONFLICT', self.store.seed, seed | dict(limit=2))
        self.assertEqual(self.store.execute('fill', dict(reversed(list(request.items())))), first)
        self.assert_error('CONFLICT', self.store.execute, 'fill', request | dict(add=1))
        self.assert_error('CONFLICT', self.store.execute, 'fill', request | dict(event='stale'))
        self.assert_error('INPUT_ERROR', self.store.execute, 'fill', request | dict(event='limit', expected_version=1, tick=2))
        self.assertEqual(len(self.store.show('test')['history']), 1)

    def test_audit_read_only_historical_and_tampered_evidence(self):
        self.run_case('cross-recover')
        scene = 'demo-cross-recover'
        self.assertTrue(audit(self.path, scene)['compared_current'])
        with closing(sqlite3.connect(self.path)) as db, db:
            original = db.execute("SELECT data FROM evidence WHERE scene=? AND event='e2' AND stage='source'", (scene,)).fetchone()[0]
            db.execute("UPDATE evidence SET data=? WHERE scene=? AND event='e2' AND stage='source'",
                       (json.dumps(json.loads(original) | dict(captured=3)), scene))
        digest = hashlib.sha256(self.path.read_bytes()).digest()
        self.assertFalse(audit(self.path, scene, 1)['compared_current'])
        self.assertEqual(audit(self.path, scene, 0)['version'], 0)
        error = self.assert_error('AUDIT_MISMATCH', audit, self.path, scene)
        self.assertEqual(error.details, dict(version=2, field='event.evidence.source.captured'))
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), digest)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE evidence SET data=? WHERE scene=? AND event='e2' AND stage='source'", (original, scene))
            db.execute('UPDATE tank SET data=? WHERE scene=?', ('{"V":0}', scene))
        error = self.assert_error('AUDIT_MISMATCH', audit, self.path, scene)
        self.assertEqual(error.details['field'], 'state.tank.V')

    def test_concurrent_connections_busy_then_version_conflict(self):
        self.joint('race')
        entered, release = Event(), Event()

        def hold():
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test synchronization timed out')

        first = self.event('race', **JOINT)
        second = first | dict(event='second')
        with ThreadPoolExecutor(max_workers=1) as pool:
            winning = pool.submit(store.Store(self.path, before_commit=hold).execute, 'step', first)
            try:
                self.assertTrue(entered.wait(5))
                self.assert_error('DB_BUSY', store.Store(self.path, timeout=0).execute, 'step', second)
            finally:
                release.set()
            self.assertEqual(winning.result(timeout=5)['version'], 1)
        self.assert_error('CONFLICT', self.store.execute, 'step', second)
        view = self.store.show('race')
        self.assertEqual(len(view['history']), 1)
        self.assertEqual(view['state']['banks']['L'], 4)

    def test_demo_idempotent_and_ledger_replay(self):
        first = demo(self.store)
        self.assertEqual(demo(self.store), first)
        for name, results in first['cases'].items():
            self.assertEqual(audit(self.path, name)['version'], len(results))
            self.assert_ledger(name)

    def test_cli_json_and_repository_imports(self):
        for module in (source, treat, fill, store):
            actual = Path(module.__file__).resolve()
            self.assertEqual(actual.parent, ROOT / 'hgrid')
            print(f'{module.__name__}.__file__={actual}', flush=True)

        def invoke(*args):
            output = StringIO()
            argv = ['hgrid', args[0], '--db', str(self.path), *args[1:]]
            with patch.object(sys, 'argv', argv), redirect_stdout(output):
                code = main()
            return code, json.loads(output.getvalue())

        self.assertEqual(invoke('init')[0], 0)
        for entry in ('source', 'treat', 'fill', 'step'):
            self.assertEqual(invoke('seed', '--input', f'fixtures/{entry}-seed.json')[0], 0)
            self.assertEqual(invoke(entry, '--input', f'fixtures/{entry}-request.json')[0], 0)
        self.assertEqual(invoke('audit', '--scene', 'demo-fill-normal', '--version', '0')[0], 0)
        self.assertEqual(invoke('show', '--scene', 'demo-treat-ready')[1]['version'], 1)
        consensus_seed = Path(self.path.parent) / 'consensus-seed.json'
        consensus_seed.write_text(json.dumps(dict(
            scene='cli-consensus', mode='joint', limit=4,
            initial=dict(V=4, A=4, B=4, active='A', L=4, H=0, R=0, T=0))))
        self.assertEqual(invoke('seed', '--input', str(consensus_seed))[0], 0)
        base = dict(i=1, a=0, b=0, drain=0, cross_reset=None, c=2,
                    req=0, power=True, power_reset=None)

        def consensus_input(name, payload):
            path = Path(self.path.parent) / name
            path.write_text(json.dumps(payload))
            return invoke('consensus', '--input', str(path))

        code, opened = consensus_input('open.json', dict(
            action='open', scene='cli-consensus', revision=0, base=base))
        self.assertEqual((code, opened['status']), (0, 'CONSENSUS_OPENED'))
        for revision, (name, changes, demands) in enumerate((
                ('separation', dict(drain=1), dict(low_admit=1)),
                ('filling', dict(req=1), dict(transferred=1))), start=1):
            code, submitted = consensus_input(f'{name}.json', dict(
                action='submit', scene='cli-consensus', revision=revision,
                name=name, changes=changes, demands=demands))
            self.assertEqual(code, 0)
            self.assertEqual(submitted['status'], 'DRAFT_SUBMITTED')
        code, suggestion = consensus_input('suggest.json', dict(
            action='suggest', scene='cli-consensus', revision=3))
        self.assertEqual((code, suggestion['max_adopted']), (0, 2))
        code, reported = consensus_input('report.json', dict(
            action='report', scene='cli-consensus', revision=3, event='tick-1',
            expected_version=0, tick=1, drafts=['filling', 'separation']))
        self.assertEqual((code, reported['status'], reported['stages']['fill']['q']),
                         (0, 'ADVANCED', 1))
        self.assertEqual(invoke('audit', '--scene', 'cli-consensus')[0], 0)
        bad = self.path.parent / 'duplicate.json'
        bad.write_text('{"scene":"x","scene":"y"}')
        self.assertEqual(invoke('seed', '--input', str(bad))[1]['code'], 'INPUT_ERROR')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('PRAGMA user_version=88')
        self.assertEqual(invoke('init')[1]['code'], 'RULE_VERSION')
