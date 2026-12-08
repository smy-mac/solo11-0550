import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from hgrid.contracts import GridError, read_json
from hgrid import lesson_equivalence as le
from hgrid.lesson_equivalence import install_hooks
from hgrid.store import Store
from hgrid.audit import audit
from hgrid.__main__ import main

SETTING0 = dict(i=0, a=0, b=0, drain=0, cross_reset=None, c=0,
                req=0, power=True, power_reset=None)
SETTING1 = dict(SETTING0, i=1)
SETTING1_C2 = dict(SETTING0, i=1, c=2)
SETTING1_DRAIN2 = dict(SETTING0, i=1, drain=2)


class LessonEquivalenceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'grid.db'
        self.store = Store(self.path)
        self.store.init()
        install_hooks(self.store)
        self.store.seed(dict(scene='lesson', mode='joint', limit=8,
                             initial=dict(V=0, A=4, B=4, active='A',
                                          L=0, H=0, R=0, T=0)))

    def application(self, **overrides):
        data = dict(scene='lesson', version=0, reference_first=SETTING0,
                    student_first=SETTING1, settings=[SETTING0, SETTING1],
                    beats=4, budget=1)
        data.update(overrides)
        return data

    def assert_error(self, code, fn, *args):
        with self.assertRaises(GridError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_small_budget_signs_off_through_coverage_certificate(self):
        # With a single concrete-pair allowance, pair-wise expansion cannot
        # finish; the material-path shield closes the whole tree for free.
        verdict = le.trial(self.store, self.application())
        self.assertEqual(verdict['verdict'], 'APPROVABLE')
        self.assertEqual(verdict['pairs_settled'], 0)
        self.assertEqual(len(verdict['coverage_certificates']), 1)
        certificate = verdict['coverage_certificates'][0]
        self.assertEqual(certificate['kind'], 'ZERO_INTAKE_FILL_SHIELD')
        self.assertTrue(all(check['passed'] for check in certificate['checks']))

        # Forcing pair-wise expansion (cooling 2 breaks the shield) with the
        # same budget can only report insufficient evidence.
        forced = self.application(settings=[SETTING1_C2, dict(SETTING1_C2, i=0)])
        exhausted = le.trial(self.store, forced)
        self.assertEqual(exhausted['verdict'], 'INSUFFICIENT_EVIDENCE')
        self.assertEqual(exhausted['pairs_settled'], 1)

    def test_difference_only_appears_after_four_cooling_beats(self):
        verdict = le.trial(self.store, self.application(
            settings=[SETTING1_C2], budget=1000))
        self.assertEqual(verdict['verdict'], 'DIFFERENCE_FOUND')
        self.assertEqual(len(verdict['sequence']), 4)
        self.assertEqual(verdict['pairs_settled'], 4)
        first = verdict['first_difference']
        self.assertEqual(first['reference_reading']['L'], 4)
        self.assertEqual(first['student_reading']['L'], 3)
        # The first three shared beats were equal, so merging states on the
        # first-beat reading would have hidden this divergence.
        for reading in (first['reference_reading'], first['student_reading']):
            self.assertEqual(reading['H'], 0)
            self.assertEqual(reading['R'], 0)

        # The divergent answer cannot be signed off formally.
        self.assert_error('INPUT_ERROR', le.approve, self.store,
                          self.application(settings=[SETTING1_C2], budget=1000))

    def test_reopen_workflow_rejects_both_scope_extensions(self):
        approval = le.approve(self.store, self.application())
        self.assertEqual(approval['remaining'], 4)
        self.assertEqual(approval['reference_state']['tank']['V'], 0)
        self.assertEqual(self.store.show('lesson')['state']['tank']['V'], 1)

        # Re-sending the already-committed first beat only returns its receipt.
        first_request = le.build_request(SETTING1, 'lesson',
                                         'equivalence-first-beat', 0, 1)
        repeated = self.store.execute('step', first_request)
        self.assertEqual(repeated['event'], 'equivalence-first-beat')
        self.assertEqual(self.store.show('lesson')['version'], 1)

        # One real report: real tank 2 W, reference tank 1 W.
        self.store.execute('step', le.build_request(SETTING1, 'lesson', 'beat-2', 1, 2))
        view = le.equivalence_view(self.store, 'lesson')
        self.assertEqual(view['remaining'], 3)
        self.assertEqual(view['reference_state']['tank']['V'], 1)
        self.assertEqual(self.store.show('lesson')['state']['tank']['V'], 2)

        # Close and reopen the library: a fresh Store must reload the sign-off,
        # the reference track, the remaining count and the scope guard.
        reopened = Store(self.path)
        install_hooks(reopened)
        view = le.equivalence_view(reopened, 'lesson')
        self.assertEqual(view['status'], 'ACTIVE')
        self.assertEqual(view['remaining'], 3)
        self.assertEqual(reopened.show('lesson')['state']['tank']['V'], 2)
        self.assert_error('CONFLICT', reopened.execute, 'step',
                          le.build_request(SETTING1_C2, 'lesson', 'hot', 2, 3))

        # Extension 1: the real track advances, the reference track over-drains.
        first = le.extend_scope(reopened, dict(
            scene='lesson', event='ext-1', setting=SETTING1_DRAIN2, budget=1000))
        self.assertEqual(first['status'], 'EXTENSION_REJECTED')
        self.assertEqual(first['counterexample']['verdict']['verdict'],
                         'DIFFERENCE_FOUND')
        self.assertEqual(first['counterexample']['verdict']['first_difference']
                         ['reference_reading']['status'], 'DRAIN_REJECTED')

        # Extension 2: cooling 2 splits the low bottle after three reports.
        second = le.extend_scope(reopened, dict(
            scene='lesson', event='ext-2', setting=SETTING1_C2, budget=1000))
        self.assertEqual(second['status'], 'EXTENSION_REJECTED')
        self.assertEqual(second['counterexample']['verdict']['verdict'],
                         'DIFFERENCE_FOUND')
        self.assertEqual(len(second['counterexample']['verdict']['sequence']), 3)

        # Neither rejection touched the sign-off, remaining beats or ledger.
        view = le.equivalence_view(reopened, 'lesson')
        self.assertEqual(view['remaining'], 3)
        self.assertEqual(len(view['extensions']), 2)
        self.assertEqual(reopened.show('lesson')['version'], 2)
        self.assertEqual([event['event'] for event in
                          reopened.show('lesson')['history']],
                         ['equivalence-first-beat', 'beat-2'])

        # Finishing on the original scope keeps the low bottle empty.
        for version, tick, name in ((2, 3, 'beat-3'), (3, 4, 'beat-4'),
                                    (4, 5, 'beat-5')):
            reopened.execute('step', le.build_request(
                SETTING1, 'lesson', name, version, tick))
        view = le.equivalence_view(reopened, 'lesson')
        self.assertEqual(view['status'], 'COMPLETED')
        self.assertEqual(view['remaining'], 0)
        self.assertEqual(reopened.show('lesson')['state']['banks']['L'], 0)
        self.assertEqual(audit(str(self.path), 'lesson')['status'], 'AUDITED')

        # A past tick cannot be re-reported.
        stale = le.build_request(SETTING1, 'lesson', 'beat-3', 5, 6)
        self.assert_error('CONFLICT', reopened.execute, 'step', stale)

    def test_reports_outside_scope_are_conflicts_and_approve_is_idempotent(self):
        le.approve(self.store, self.application())
        outside = le.build_request(SETTING1_C2, 'lesson', 'hot', 1, 2)
        self.assert_error('CONFLICT', self.store.execute, 'step', outside)
        # The rejected report wrote nothing.
        self.assertEqual(self.store.show('lesson')['version'], 1)

        # Re-approving with the same application is idempotent; another one fails.
        again = le.approve(self.store, self.application())
        self.assertEqual(again['event'], 'equivalence-first-beat')
        other = self.application(student_first=dict(SETTING0, a=1))
        self.assert_error('CONFLICT', le.approve, self.store, other)

    def test_unsigned_scene_reports_steps_normally(self):
        # No sign-off exists: ordinary step reporting must be untouched.
        request = le.build_request(SETTING1, 'lesson', 'plain', 0, 1)
        receipt = self.store.execute('step', request)
        self.assertEqual(receipt['status'], 'ADVANCED')
        self.assertEqual(receipt['version'], 1)
        self.assertEqual(self.store.show('lesson')['state']['tank']['V'], 1)
        self.assertEqual(le.equivalence_view(self.store, 'lesson')['status'], 'NONE')
        self.assertEqual(audit(str(self.path), 'lesson')['compared_current'], True)

    def test_first_beat_contract_is_enforced(self):
        # An isolated first beat cannot anchor an equivalence answer.
        isolated = self.application(
            student_first=dict(SETTING0, power=False))
        self.assert_error('INPUT_ERROR', le.trial, self.store, isolated)

        # Different first-beat fill readings are reported immediately.
        self.store.seed(dict(scene='filled', mode='joint', limit=8,
                             initial=dict(V=0, A=4, B=4, active='A',
                                          L=4, H=0, R=0, T=0)))
        mismatch = self.application(
            scene='filled', student_first=dict(SETTING0, req=4))
        verdict = le.trial(self.store, mismatch)
        self.assertEqual(verdict['verdict'], 'DIFFERENCE_FOUND')
        self.assertEqual(verdict['pairs_settled'], 0)
        self.assertEqual(verdict['first_difference']['stage'], 'first_beat')

    def test_input_validation_and_stale_version(self):
        bad_settings = self.application(settings=[SETTING0, SETTING0])
        self.assert_error('INPUT_ERROR', le.trial, self.store, bad_settings)
        bad_budget = self.application(budget=0)
        self.assert_error('INPUT_ERROR', le.trial, self.store, bad_budget)
        stale = self.application(version=9)
        self.assert_error('CONFLICT', le.trial, self.store, stale)
        self.assert_error('INPUT_ERROR', le.extend_scope, self.store, dict(
            scene='lesson', event='x', setting=dict(SETTING0, c=99), budget=1))

    def test_shared_drain_refusal_keeps_remaining_beats(self):
        self.store.seed(dict(scene='draining', mode='joint', limit=8,
                             initial=dict(V=2, A=4, B=4, active='A',
                                          L=0, H=0, R=0, T=0)))
        drain1 = dict(SETTING0, drain=1)
        application = dict(
            scene='draining', version=0,
            reference_first=dict(SETTING0, b=1),
            student_first=dict(SETTING0, b=2),
            settings=[SETTING0, drain1], beats=4, budget=1000)
        verdict = le.trial(self.store, application)
        self.assertEqual(verdict['verdict'], 'APPROVABLE')
        le.approve(self.store, application)

        self.store.execute('step', le.build_request(drain1, 'draining', 'd1', 1, 2))
        self.store.execute('step', le.build_request(drain1, 'draining', 'd2', 2, 3))
        view = le.equivalence_view(self.store, 'draining')
        self.assertEqual(view['remaining'], 2)
        self.assertEqual(view['reference_state']['tank']['V'], 0)

        # Both tracks over-drain together: the tick freezes but the graded
        # remaining count is not consumed.
        refusal = self.store.execute('step', le.build_request(
            drain1, 'draining', 'd3', 3, 4))
        self.assertEqual(refusal['status'], 'DRAIN_REJECTED')
        self.assertEqual(refusal['next_tick'], 4)
        view = le.equivalence_view(self.store, 'draining')
        self.assertEqual(view['status'], 'ACTIVE')
        self.assertEqual(view['remaining'], 2)

        self.store.execute('step', le.build_request(SETTING0, 'draining', 'd4', 4, 4))
        self.store.execute('step', le.build_request(SETTING0, 'draining', 'd5', 5, 5))
        view = le.equivalence_view(self.store, 'draining')
        self.assertEqual(view['status'], 'COMPLETED')
        self.assertEqual(audit(str(self.path), 'draining')['status'], 'AUDITED')

    def test_shield_refuses_drain_certificate_when_tanks_diverge(self):
        def state(volume):
            return dict(
                tank={'V': volume}, cross_latch={'state': 'OPEN', 'generation': 0},
                beds={'A': {'front': 4, 'active': True},
                      'B': {'front': 4, 'active': False}},
                compressor={'state': 'IDLE', 'cooling': None, 'recirculation': 0,
                            'candidate': 0, 'stage_heat': None, 'heat': None,
                            'gas_out': 0, 'heat_reject': 0, 'admitted': 0},
                banks={'L': 0, 'H': 0}, receiver={'R': 0, 'T': 0},
                valve={'state': 'SHUT'},
                power_latch={'state': 'ON', 'generation': 0})

        # Divergent tank inventories plus a drain setting: no blanket certificate.
        self.assertIsNone(le.zero_intake_shield(
            state(0), state(1), [SETTING0, dict(SETTING0, drain=1)], 4))
        # Zero-drain settings still certify despite the divergent inventories.
        self.assertIsNotNone(le.zero_intake_shield(state(0), state(1), [SETTING0], 4))
        # The full search then locates the one-sided drain refusal.
        verdict = le.judge(state(0), state(1), [SETTING0, dict(SETTING0, drain=1)],
                           4, 1000)
        self.assertEqual(verdict['verdict'], 'DIFFERENCE_FOUND')
        self.assertEqual(verdict['first_difference']['reference_reading']['status'],
                         'DRAIN_REJECTED')

    def test_equivalent_extension_is_added_and_rejected_one_is_idempotent(self):
        le.approve(self.store, self.application())
        self.store.execute('step', le.build_request(SETTING1, 'lesson', 'beat-2', 1, 2))

        # A genuinely new but equivalent zero-drain, zero-cooling variant
        # extends the scope without consuming a graded beat.
        equivalent = dict(SETTING0, a=1)
        approved_extension = le.extend_scope(self.store, dict(
            scene='lesson', event='ext-ok', setting=equivalent, budget=1))
        self.assertEqual(approved_extension['status'], 'EXTENSION_APPROVED')
        self.assertEqual(len(approved_extension['settings']), 3)
        view = le.equivalence_view(self.store, 'lesson')
        self.assertEqual(len(view['settings']), 3)
        self.assertEqual(view['remaining'], 3)

        # Re-sending the same extension event returns the stored outcome.
        again = le.extend_scope(self.store, dict(
            scene='lesson', event='ext-ok', setting=equivalent, budget=1))
        self.assertEqual(again['status'], 'EXTENSION_APPROVED')
        self.assertEqual(len(le.equivalence_view(self.store, 'lesson')['extensions']), 1)

        # The newly approved setting is now accepted as a real report.
        receipt = self.store.execute('step', le.build_request(
            equivalent, 'lesson', 'beat-3', 2, 3))
        self.assertEqual(receipt['status'], 'ADVANCED')
        self.assertEqual(le.equivalence_view(self.store, 'lesson')['remaining'], 2)

        # With two beats left the cooling-2 gate cannot split the low bottle
        # yet, so this request genuinely approves; the failing case lives in
        # the reopen test where three graded beats remain.
        late = le.extend_scope(self.store, dict(
            scene='lesson', event='ext-hot-late', setting=SETTING1_C2, budget=1000))
        self.assertEqual(late['status'], 'EXTENSION_APPROVED')

    def test_cooling_extension_counterexample_needs_three_remaining_beats(self):
        le.approve(self.store, self.application())
        # One reported beat leaves three graded beats: cooling 2 then differs.
        self.store.execute('step', le.build_request(SETTING1, 'lesson', 'beat-2', 1, 2))
        rejected = le.extend_scope(self.store, dict(
            scene='lesson', event='ext-hot', setting=SETTING1_C2, budget=1000))
        self.assertEqual(rejected['status'], 'EXTENSION_REJECTED')
        self.assertTrue(rejected['scope_unchanged'])
        difference = rejected['counterexample']['verdict']['first_difference']
        # From the post-beat-2 states, three cooling-2 beats accumulate one
        # more dry packet on the reference track than on the real track.
        self.assertEqual(len(rejected['counterexample']['verdict']['sequence']), 3)
        self.assertEqual(difference['reference_reading']['L'], 1)
        self.assertEqual(difference['student_reading']['L'], 0)
        view = le.equivalence_view(self.store, 'lesson')
        self.assertEqual(view['remaining'], 3)
        self.assertEqual(len(view['settings']), 2)
        self.assertEqual(len(view['extensions']), 1)

    def test_cli_exposes_judge_approve_extend_and_view(self):
        def invoke(*args):
            output = StringIO()
            argv = ['hgrid', args[0], '--db', str(self.path), *args[1:]]
            with patch.object(sys, 'argv', argv), redirect_stdout(output):
                code = main()
            return code, json.loads(output.getvalue())

        application = self.application()
        app_path = Path(self.path).parent / 'application.json'
        app_path.write_text(json.dumps(application))
        code, verdict = invoke('judge', '--input', str(app_path))
        self.assertEqual(code, 0)
        self.assertEqual(verdict['verdict'], 'APPROVABLE')
        code, approval = invoke('approve', '--input', str(app_path))
        self.assertEqual(code, 0)
        self.assertEqual(approval['remaining'], 4)

        ext_path = Path(self.path).parent / 'extend.json'
        ext_path.write_text(json.dumps(dict(
            scene='lesson', event='ext-1', setting=SETTING1_DRAIN2, budget=1000)))
        code, rejected = invoke('extend', '--input', str(ext_path))
        self.assertEqual(code, 0)
        self.assertEqual(rejected['status'], 'EXTENSION_REJECTED')

        code, view = invoke('equivalence', '--scene', 'lesson')
        self.assertEqual(code, 0)
        self.assertEqual(view['status'], 'ACTIVE')
        self.assertEqual(len(view['settings']), 2)
        self.assertEqual(len(view['extensions']), 1)

        code, shown = invoke('show', '--scene', 'lesson')
        self.assertEqual(code, 0)
        self.assertEqual(shown['equivalence']['remaining'], 4)
        self.assertEqual(shown['history'][0]['receipt']['event'],
                         'equivalence-first-beat')


if __name__ == '__main__':
    unittest.main()
