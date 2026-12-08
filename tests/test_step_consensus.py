"""Standard-library tests for the joint step consensus workflow."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from hgrid import store
from hgrid.audit import audit
from hgrid.contracts import GridError
from hgrid.step_consensus import evaluate_set

JOINT_SEED = dict(mode='joint', limit=8,
                  initial=dict(V=4, A=4, B=4, active='A', L=4, H=0, R=0, T=0))
BASE_COOL2 = dict(i=1, a=0, b=0, drain=0, cross_reset=None, c=2,
                  req=0, power=True, power_reset=None)
BASE_COOL0 = dict(BASE_COOL2, c=0)
THREE_DRAFTS = (
    ('separation', dict(drain=1), dict(low_admit=1)),
    ('electrolysis', dict(i=2), dict(production=2)),
    ('filling', dict(req=1), dict(transferred=1)),
)


class ConsensusTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'grid.db'
        self.store = store.Store(self.path)
        self.store.init()

    def seed(self, scene, base=BASE_COOL2):
        self.store.seed(dict(scene=scene, **JOINT_SEED))
        self.store.consensus(dict(action='open', scene=scene, revision=0, base=base))
        return 1

    def submit(self, scene, revision, name, changes, demands):
        out = self.store.consensus(dict(action='submit', scene=scene, revision=revision,
                                        name=name, changes=changes, demands=demands))
        return out['revision']

    def pool(self, scene, drafts=THREE_DRAFTS, base=BASE_COOL2):
        revision = self.seed(scene, base)
        for name, changes, demands in drafts:
            revision = self.submit(scene, revision, name, changes, demands)
        return revision

    def assert_error(self, reason, fn, *args):
        with self.assertRaises(GridError) as caught:
            fn(*args)
        if reason is not None:
            self.assertEqual(caught.exception.details.get('reason'), reason)
        return caught.exception

    def test_full_batch_merges_but_settles_wet_while_two_pair_proposals_work(self):
        revision = self.pool('joint-one')
        suggestion = self.store.consensus(dict(action='suggest', scene='joint-one', revision=revision))
        # Fields do not intersect, yet the merged batch cannot meet the reading demands.
        self.assertFalse(suggestion['full_batch']['feasible'])
        self.assertEqual(suggestion['full_batch']['reason'], 'DEMAND_UNMET')
        self.assertEqual(suggestion['full_batch']['projection']['rejections'], ['WET_REJECT'])
        self.assertEqual(suggestion['full_batch']['projection']['low_admit'], 0)
        self.assertEqual(suggestion['max_adopted'], 2)
        self.assertEqual([proposal['drafts'] for proposal in suggestion['proposals']],
                         [['filling', 'separation'], ['electrolysis', 'filling']])
        default, alternative = suggestion['proposals']
        # Stable default: no rejection stage and the larger low-bank margin win.
        self.assertEqual(default['projection']['rejections'], [])
        self.assertEqual((default['projection']['low_admit'],
                          default['projection']['transferred'],
                          default['projection']['closing']['L']), (1, 1, 4))
        self.assertEqual(alternative['projection']['rejections'], ['WET_REJECT'])
        self.assertEqual((alternative['projection']['production'],
                          alternative['projection']['closing']['L']), (2, 3))
        self.assertIn('fewest rejection stages', suggestion['default_reason'])
        # Synthesized settings keep base values for untouched fields.
        self.assertEqual(default['settings']['i'], 1)
        self.assertEqual(alternative['settings']['drain'], 0)

    def _report_pair_then_follow_tick(self, scene, picks):
        revision = self.pool(scene)
        receipt = self.store.consensus(dict(
            action='report', scene=scene, revision=revision, event='joint-tick',
            expected_version=0, tick=1, drafts=picks))
        self.assertEqual(len(self.store.show(scene)['history']), 1)
        follow = dict(scene=scene, event='follow', expected_version=1, tick=2,
                      i=0, a=0, b=0, drain=0, cross_reset=None, c=0, req=1,
                      power=True, power_reset=None)
        second = self.store.execute('step', follow)
        return receipt, second

    def test_two_plans_run_in_separate_scenes_with_diverging_followup_transfer(self):
        first_receipt, first_follow = self._report_pair_then_follow_tick(
            'plan-supply', ['separation', 'filling'])
        self.assertEqual((first_receipt['stages']['fill']['admitted'],
                          first_receipt['stages']['fill']['q']), (1, 1))
        self.assertEqual(first_receipt['state']['banks']['L'], 4)
        self.assertEqual(first_follow['stages']['fill']['q'], 1)

        second_receipt, second_follow = self._report_pair_then_follow_tick(
            'plan-current', ['electrolysis', 'filling'])
        self.assertEqual(second_receipt['stages']['source']['n'], 2)
        self.assertEqual(second_receipt['stages']['beds']['wet_gas'], 2)
        self.assertEqual(second_receipt['stages']['fill']['admitted'], 0)
        # The receiver is still fed from pre-existing low-bank inventory.
        self.assertEqual(second_receipt['stages']['fill']['q'], 1)
        self.assertEqual(second_receipt['state']['banks']['L'], 3)
        self.assertEqual(second_follow['stages']['fill']['q'], 0)
        self.assertEqual(second_follow['stages']['fill']['valve'], 'SHUT')
        # show reads back the formal events; audit replays the synthesized step.
        for scene in ('plan-supply', 'plan-current'):
            self.assertEqual([event['event'] for event in self.store.show(scene)['history']],
                             ['joint-tick', 'follow'])
            self.assertEqual(audit(self.path, scene)['status'], 'AUDITED')

    def test_same_report_resends_idempotent_and_conflicts_on_changed_body(self):
        revision = self.pool('idem')
        report = dict(action='report', scene='idem', revision=revision, event='joint-tick',
                      expected_version=0, tick=1, drafts=['separation', 'filling'])
        first = self.store.consensus(report)
        self.assertEqual(self.store.consensus(report), first)
        self.assertEqual(len(self.store.show('idem')['history']), 1)
        # Same event key with a different body is a conflict, not a second event.
        changed = dict(report, drafts=['electrolysis', 'filling'])
        with self.assertRaises(GridError) as caught:
            self.store.consensus(changed)
        self.assertEqual(caught.exception.code, 'CONFLICT')
        self.assertEqual(len(self.store.show('idem')['history']), 1)

    def _paired_pool(self):
        revision = self.pool(
            'paired',
            drafts=(('separation', dict(drain=1), dict(low_admit=1)),
                    ('purify', dict(c=2), dict(low_admit=1))),
            base=BASE_COOL0)
        with self.store.connection() as db:
            pool = db.execute('SELECT * FROM consensus WHERE scene=?', ('paired',)).fetchone()
            base, state, active = self.store._pool_inputs(db, 'paired', pool)
        self.assertFalse(evaluate_set(('separation',), active, base, state)['feasible'])
        self.assertFalse(evaluate_set(('purify',), active, base, state)['feasible'])
        self.assertTrue(evaluate_set(('purify', 'separation'), active, base, state)['feasible'])
        suggestion = self.store.consensus(dict(action='suggest', scene='paired', revision=revision))
        self.assertEqual(suggestion['proposals'][0]['drafts'], ['purify', 'separation'])
        self.assertEqual(suggestion['proposals'][0]['projection']['low_admit'], 1)
        # Confirming the separation draft alone is allowed: a covering pair still exists.
        confirmed = self.store.consensus(dict(action='confirm', scene='paired',
                                              revision=revision, name='separation'))
        self.assertEqual(confirmed['confirmed'], ['separation'])
        return revision

    def test_single_drafts_infeasible_but_joint_combination_admits_gas(self):
        self._paired_pool()

    def test_reopen_then_withdraw_rejected_replace_accepted_and_stale_report_blocked(self):
        revision = self._paired_pool()
        reopened = store.Store(self.path)
        # The purify draft cannot leave: the confirmed separation draft would strand.
        self.assert_error('CONFIRMED_REQUIREMENTS', reopened.consensus, dict(
            action='withdraw', scene='paired', revision=revision, name='purify'))
        view = reopened.show('paired')
        self.assertEqual((view['version'], view['next_tick']), (0, 1))
        self.assertEqual(view['history'], [])
        # Original and confirmed records remain queryable after the rejected withdrawal.
        suggestion = reopened.consensus(dict(action='suggest', scene='paired', revision=revision))
        self.assertEqual([(draft['name'], draft['status'], draft['confirmed'])
                          for draft in suggestion['drafts']],
                         [('separation', 'SUBMITTED', True), ('purify', 'SUBMITTED', False)])
        # Replacing the cooling draft with code 3 is accepted and bumps the revision.
        replaced = reopened.consensus(dict(
            action='replace', scene='paired', revision=revision, name='purify',
            changes=dict(c=3), demands=dict(low_admit=1)))
        self.assertEqual(replaced['status'], 'DRAFT_REPLACED')
        self.assertEqual(replaced['revision'], revision + 1)
        # A report built on the pre-replacement revision must be turned away.
        stale = dict(action='report', scene='paired', revision=revision, event='tick-1',
                     expected_version=0, tick=1, drafts=['separation', 'purify'])
        self.assert_error('STALE_REVISION', reopened.consensus, stale)
        self.assertEqual(reopened.show('paired')['version'], 0)
        fresh = reopened.consensus(dict(action='suggest', scene='paired',
                                        revision=replaced['revision']))
        self.assertEqual(fresh['proposals'][0]['settings']['c'], 3)
        receipt = reopened.consensus(dict(
            action='report', scene='paired', revision=replaced['revision'], event='tick-1',
            expected_version=0, tick=1, drafts=['separation', 'purify']))
        self.assertEqual(receipt['stages']['fill']['admitted'], 1)
        self.assertEqual(receipt['version'], 1)
        # Full history keeps the replaced draft and replays cleanly under audit.
        final = reopened.consensus(dict(action='suggest', scene='paired',
                                        revision=replaced['revision']))
        self.assertEqual([draft['status'] for draft in final['drafts']],
                         ['SUBMITTED', 'REPLACED', 'REPLACEMENT'])
        self.assertEqual(audit(self.path, 'paired')['compared_current'], True)

    def test_isolation_and_over_drain_can_never_settle_a_consensus_report(self):
        revision = self.seed('hard-reject')
        revision = self.submit('hard-reject', revision, 'off', dict(power=False), {})
        self.assert_error('ISOLATED', self.store.consensus, dict(
            action='report', scene='hard-reject', revision=revision, event='e1',
            expected_version=0, tick=1, drafts=['off']))
        revision = self.submit('hard-reject', revision, 'flood', dict(drain=4, i=2), {})
        # An amendment that drains beyond tank stock cannot settle a joint report.
        self.store.seed(dict(scene='over-drain', mode='joint', limit=8,
                             initial=dict(V=0, A=4, B=4, active='A', L=4, H=0, R=0, T=0)))
        self.store.consensus(dict(action='open', scene='over-drain', revision=0, base=BASE_COOL2))
        self.store.consensus(dict(action='submit', scene='over-drain', revision=1,
                                  name='flood', changes=dict(drain=1), demands={}))
        self.assert_error('DRAIN_REJECTED', self.store.consensus, dict(
            action='report', scene='over-drain', revision=2, event='e1',
            expected_version=0, tick=1, drafts=['flood']))
        # Rejected trials never move equipment or write ledger rows.
        self.assertEqual(self.store.show('hard-reject')['history'], [])

    def test_field_clashes_and_non_maximal_selections_are_refused(self):
        revision = self.seed('clash')
        revision = self.submit('clash', revision, 'cool-a', dict(c=3), {})
        revision = self.submit('clash', revision, 'cool-b', dict(c=4), {})
        self.assert_error('FIELD_CONFLICT', self.store.consensus, dict(
            action='report', scene='clash', revision=revision, event='e1',
            expected_version=0, tick=1, drafts=['cool-a', 'cool-b']))
        revision = self.submit('clash', revision, 'cool-c', dict(c=3, req=1), {})
        # Equal values on the same field are compatible and combine together.
        suggestion = self.store.consensus(dict(action='suggest', scene='clash', revision=revision))
        self.assertTrue(any({'cool-a', 'cool-c'} <= set(proposal['drafts'])
                            for proposal in suggestion['proposals']))
        maximum = suggestion['max_adopted']
        self.assert_error('NOT_MAXIMAL', self.store.consensus, dict(
            action='report', scene='clash', revision=revision, event='e2',
            expected_version=0, tick=1, drafts=['cool-a']))
        self.assertGreaterEqual(maximum, 2)

    def test_input_validation_and_revision_guards(self):
        revision = self.seed('guarded')
        for bad in (
            dict(action='submit', revision=revision, name='n', changes={}, demands={}),
            dict(action='submit', revision=revision, name='n', changes=dict(scene='x'), demands={}),
            dict(action='submit', revision=revision, name='n', changes=dict(i=2),
                 demands=dict(production=0)),
            dict(action='submit', revision=revision, name='n', changes=dict(i=99), demands={}),
            dict(action='open', revision=1, base=BASE_COOL2),
            dict(action='report', revision=revision, event='e', expected_version=0,
                 tick=1, drafts=[]),
        ):
            with self.assertRaises(GridError) as caught:
                self.store.consensus(dict(scene='guarded', **bad))
            self.assertEqual(caught.exception.code, 'INPUT_ERROR')
        self.assert_error('STALE_REVISION', self.store.consensus,
                          dict(action='suggest', scene='guarded', revision=99))
        self.assert_error('CONSENSUS_EXISTS', self.store.consensus,
                          dict(action='open', scene='guarded', revision=0, base=BASE_COOL2))

    def test_rollback_leaves_no_trace_when_commit_fails(self):
        revision = self.pool('rollback')

        def fail():
            raise RuntimeError('stop before commit')

        report = dict(action='report', scene='rollback', revision=revision, event='joint-tick',
                      expected_version=0, tick=1, drafts=['separation', 'filling'])
        failing = store.Store(self.path, before_commit=fail)
        with self.assertRaisesRegex(RuntimeError, 'stop before commit'):
            failing.consensus(report)
        snapshot = self.store.show('rollback')
        self.assertEqual(snapshot['history'], [])
        self.assertEqual((snapshot['version'], snapshot['next_tick']), (0, 1))
        self.store.consensus(report)
        self.assertEqual(len(self.store.show('rollback')['history']), 1)

    def test_ordinary_step_events_still_work_alongside_consensus(self):
        self.pool('mixed')
        plain = dict(scene='mixed', event='plain', expected_version=0, tick=1, **BASE_COOL2)
        receipt = self.store.execute('step', plain)
        self.assertEqual(receipt['status'], 'ADVANCED')
        # The consensus pool survives an ordinary tick; suggestions now read the new state.
        suggestion = self.store.consensus(dict(action='suggest', scene='mixed', revision=4))
        self.assertIsInstance(suggestion['proposals'], list)


if __name__ == '__main__':
    unittest.main()
