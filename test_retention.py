import unittest

from waterworks.demo import build_demo, handoff_drill
from waterworks.operations import (
    CONFIRMED,
    NEVER_FLIPPED,
    NO_FLIP,
    PAIR_PREFERENCE,
    REJECTED,
    RETAINED,
    RetentionPolicy,
    UNVERIFIABLE,
    WITHDRAWAL,
    WITHDRAWAL_PREFERENCE,
)


def start_order(ops, order='WO-1', amount=4):
    ops.submit(order, valves=['V1'], segments=['clinic-line'])
    ops.approve(order, 'duty officer')
    ops.handoff(order, 'isolation crew')
    ops.reserve(order, 'R-1', 'clinic', 'reserve', amount)
    ops.confirm('R-1')
    ops.isolate(order, 'isolation crew')


def accept_clinic(ops, order='WO-1', actor='restoration crew'):
    ops.verify_valve(order, 'clinic-line', actor)
    ops.flush(order, 'clinic-line', actor)
    ops.report_lab(order, 'clinic-line', 'laboratory', True)


class RetentionPolicyTests(unittest.TestCase):
    def test_policy_validation(self):
        for bad in (0, -1, 1.5, '2'):
            with self.assertRaises(ValueError):
                RetentionPolicy(bad)
        with self.assertRaises(ValueError):
            RetentionPolicy(2, preference='mystery')
        with self.assertRaises(ValueError):
            build_demo(retention=2)


class FlipCaptureTests(unittest.TestCase):
    def setUp(self):
        self.ops = build_demo(RetentionPolicy(limit=5))
        start_order(self.ops)

    def test_first_acceptance_and_unchanged_reports_create_no_credential(self):
        ops = self.ops
        accept_clinic(ops)
        self.assertTrue(ops.acceptance('WO-1', 'clinic-line').restored)
        self.assertEqual(ops.flip_credentials('WO-1'), ())
        summary = ops.retention_summary('WO-1', 'clinic-line')
        self.assertTrue(summary.never_flipped)
        self.assertFalse(summary.gap)
        before = ops.action_sequence
        for _ in range(20):
            ops.observe_valve('V4', True, 'monitor')
        self.assertEqual(ops.flip_credentials('WO-1'), ())
        self.assertEqual(len(ops.reviews('WO-1')), 0)
        self.assertGreater(ops.action_sequence, before)

    def test_intertie_telemetry_flip_keeps_segment_evidence_unchanged(self):
        ops = self.ops
        accept_clinic(ops)
        evidence = ops.acceptance('WO-1', 'clinic-line')
        self.assertEqual(evidence.revision, 0)
        ops.observe_valve('V4', None, 'monitor')
        withdrawn = ops.acceptance('WO-1', 'clinic-line')
        self.assertFalse(withdrawn.restored)
        self.assertIn('no connected source at segment inlet', withdrawn.reasons)
        # The segment's own valve position and all three evidences are untouched.
        self.assertEqual(withdrawn.revision, evidence.revision)
        self.assertEqual(withdrawn.verified, evidence.verified)
        self.assertEqual(withdrawn.flushed, evidence.flushed)
        self.assertEqual(withdrawn.laboratory, evidence.laboratory)
        credential, = ops.flip_credentials('WO-1')
        self.assertEqual(credential.kind, WITHDRAWAL)
        self.assertEqual(credential.actor, 'monitor')
        self.assertIn('no connected source at segment inlet', credential.reasons)
        ops.observe_valve('V4', True, 'monitor')
        self.assertTrue(ops.acceptance('WO-1', 'clinic-line').restored)
        kinds = [c.kind for c in ops.flip_credentials('WO-1')]
        self.assertEqual(kinds, [WITHDRAWAL, 'recovery'])

    def test_lab_fail_and_pass_flip_inside_one_revision(self):
        ops = self.ops
        accept_clinic(ops)
        revision = ops.acceptance('WO-1', 'clinic-line').revision
        ops.report_lab('WO-1', 'clinic-line', 'lab-b', False)
        self.assertFalse(ops.acceptance('WO-1', 'clinic-line').restored)
        self.assertEqual(ops.acceptance('WO-1', 'clinic-line').revision, revision)
        fail_credential = ops.flip_credentials('WO-1', 'clinic-line')[-1]
        self.assertEqual(fail_credential.kind, WITHDRAWAL)
        self.assertEqual(fail_credential.actor, 'lab-b')
        self.assertEqual(fail_credential.reasons, ('laboratory result failed',))
        ops.report_lab('WO-1', 'clinic-line', 'lab-b', True)
        self.assertTrue(ops.acceptance('WO-1', 'clinic-line').restored)
        self.assertEqual(ops.acceptance('WO-1', 'clinic-line').revision, revision)
        self.assertEqual(
            [c.kind for c in ops.flip_credentials('WO-1', 'clinic-line')],
            [WITHDRAWAL, 'recovery'])

    def test_failed_actions_leave_no_trace_and_do_not_advance_sequence(self):
        ops = self.ops
        accept_clinic(ops)
        before = ops.action_sequence
        retained = ops.flip_credentials('WO-1')
        with self.assertRaises(ValueError):
            ops.observe_valve('V9', None, 'monitor')          # unknown valve
        with self.assertRaises(ValueError):
            ops.observe_valve('V4', None, '')                 # missing actor
        with self.assertRaises(ValueError):
            ops.report_lab('WO-1', 'clinic-line', 'lab-b', 'yes')  # not bool
        with self.assertRaises(ValueError):
            ops.flush('WO-1', 'clinic-line', '')              # missing actor
        self.assertEqual(ops.action_sequence, before)
        self.assertEqual(ops.flip_credentials('WO-1'), retained)
        # A failed lab report does not flip acceptance either.
        self.assertTrue(ops.acceptance('WO-1', 'clinic-line').restored)
        # A succeeding action still takes the very next sequence number.
        ops.observe_valve('V4', None, 'monitor')
        self.assertEqual(ops.action_sequence, before + 1)


class HandoffDrillTests(unittest.TestCase):
    def assert_live_results_identical(self, limited, unlimited):
        for segment in ('north-feed', 'clinic-line'):
            a = limited.acceptance('WO-1', segment)
            b = unlimited.acceptance('WO-1', segment)
            self.assertEqual((a.restored, a.reasons, a.revision),
                             (b.restored, b.reasons, b.revision))
        self.assertEqual(limited.order('WO-1').status, unlimited.order('WO-1').status)
        self.assertEqual(limited.supply(), unlimited.supply())

    def run_drill(self, preference):
        policy = RetentionPolicy(limit=2, preference=preference)
        result = handoff_drill(policy)
        unlimited = handoff_drill(None)
        self.assert_live_results_identical(result['ops'], unlimited['ops'])
        return result, unlimited

    def test_default_pair_retention_answers_second_cycle_only(self):
        result, unlimited = self.run_drill(PAIR_PREFERENCE)
        ops = result['ops']
        w1, r1, w2, r2 = result['flip_sequences']
        self.assertEqual((w1, r1, w2, r2), (5, 6, 7, 8))
        # Two complete credentials only, despite 200 repeated reports afterwards.
        credentials = ops.flip_credentials('WO-1')
        self.assertEqual(len(credentials), 2)
        self.assertEqual([c.sequence for c in credentials], [w2, r2])
        self.assertEqual(credentials[0].actor, 'lab-b')
        self.assertEqual(credentials[1].actor, 'lab-b')
        # Repeated identical observations never grow history.
        self.assertEqual(len(ops.flip_credentials('WO-1')), 2)
        summary = ops.retention_summary('WO-1', 'clinic-line')
        self.assertEqual((summary.withdrawals, summary.recoveries), (2, 2))
        self.assertEqual(summary.evicted_credentials, 2)
        self.assertEqual((summary.covered_from_sequence, summary.covered_through_sequence),
                         (w2, r2))
        self.assertTrue(summary.gap)
        self.assertTrue(summary.current_restored)
        # The shift handover can prove where the second withdrawal was closed.
        lookup = ops.lookup_flip('WO-1', 'clinic-line', r2, 'recovery')
        self.assertEqual(lookup.status, RETAINED)
        self.assertEqual(lookup.credential.action, 'laboratory result')
        cycle = ops.same_cycle('WO-1', 'clinic-line', w2, r2)
        self.assertEqual(cycle.status, CONFIRMED)
        # The first withdrawal's concrete action cannot be substantiated.
        self.assertEqual(
            ops.lookup_flip('WO-1', 'clinic-line', w1).status, UNVERIFIABLE)
        self.assertEqual(
            ops.lookup_flip('WO-1', 'clinic-line', r1).status, UNVERIFIABLE)
        self.assertEqual(
            ops.same_cycle('WO-1', 'clinic-line', w1, r1).status, UNVERIFIABLE)
        # A segment that never produced a kind of flip is distinguishable from
        # a mere history gap; a covered sequence carrying another kind stays
        # unverifiable for the requested kind.
        never_recovered = build_demo(RetentionPolicy(limit=2))
        start_order(never_recovered)
        accept_clinic(never_recovered)
        never_recovered.observe_valve('V4', None, 'monitor')
        self.assertEqual(
            never_recovered.lookup_flip('WO-1', 'clinic-line', 1, 'recovery').status,
            NO_FLIP)
        self.assertEqual(
            ops.lookup_flip('WO-1', 'clinic-line', w2, 'recovery').status,
            UNVERIFIABLE)
        # A segment that never flipped is distinguishable from a gap.
        north = ops.retention_summary('WO-1', 'north-feed')
        self.assertTrue(north.never_flipped)
        self.assertFalse(north.gap)
        self.assertEqual(
            ops.lookup_flip('WO-1', 'north-feed', w1).status, NEVER_FLIPPED)
        # Final acceptance never backfills missing evidence.
        self.assertTrue(ops.acceptance('WO-1', 'clinic-line').restored)
        self.assertEqual(ops.order('WO-1').status, 'completed')
        self.assertEqual(
            ops.lookup_flip('WO-1', 'clinic-line', w1).status, UNVERIFIABLE)
        self.assertEqual(
            ops.same_cycle('WO-1', 'clinic-line', w1, r1).status, UNVERIFIABLE)
        # Storage counts are stable across the repeated-report burst.
        self.assertEqual(len(ops.flip_credentials('WO-1')), 2)
        self.assertEqual(summary.evicted_credentials, 2)

    def test_withdrawal_preference_keeps_both_withdrawal_notices(self):
        result, unlimited = self.run_drill(WITHDRAWAL_PREFERENCE)
        ops = result['ops']
        w1, r1, w2, r2 = result['flip_sequences']
        credentials = ops.flip_credentials('WO-1')
        self.assertEqual([c.sequence for c in credentials], [w1, w2])
        self.assertTrue(all(c.kind == WITHDRAWAL for c in credentials))
        # The handover can verify why the first placard was pulled and who
        # reported the second withdrawal.
        first = ops.lookup_flip('WO-1', 'clinic-line', w1, WITHDRAWAL)
        self.assertEqual(first.status, RETAINED)
        self.assertIn('no connected source at segment inlet',
                      first.credential.reasons)
        second = ops.lookup_flip('WO-1', 'clinic-line', w2, WITHDRAWAL)
        self.assertEqual(second.status, RETAINED)
        self.assertEqual(second.credential.actor, 'lab-b')
        # But retention cannot prove at which action the second cycle closed.
        self.assertEqual(
            ops.lookup_flip('WO-1', 'clinic-line', r2).status, UNVERIFIABLE)
        self.assertEqual(
            ops.same_cycle('WO-1', 'clinic-line', w2, r2).status, UNVERIFIABLE)
        summary = ops.retention_summary('WO-1', 'clinic-line')
        self.assertEqual((summary.withdrawals, summary.recoveries), (2, 2))
        self.assertEqual(summary.evicted_credentials, 2)
        self.assertEqual(summary.retained_kinds, (WITHDRAWAL, WITHDRAWAL))
        self.assertEqual((summary.covered_from_sequence, summary.covered_through_sequence),
                         (w1, w2))
        self.assertTrue(summary.current_restored)
        self.assertTrue(ops.acceptance('WO-1', 'clinic-line').restored)

    def test_repeated_observations_do_not_evict_credentials(self):
        result, _ = self.run_drill(PAIR_PREFERENCE)
        ops = result['ops']
        retained = ops.flip_credentials('WO-1')
        summary = ops.retention_summary('WO-1', 'clinic-line')
        # The drill already issued 200 repeated V4 reports; counters hold.
        self.assertEqual(len(retained), 2)
        self.assertEqual(summary.evicted_credentials, 2)
        self.assertEqual(summary.retained_credentials, 2)
        self.assertEqual(summary.withdrawals + summary.recoveries, 4)
        self.assertEqual(ops.retention_summary('WO-1', 'clinic-line'), summary)

    def test_retention_does_not_change_live_acceptance_or_completion(self):
        pair = handoff_drill(RetentionPolicy(limit=2, preference=PAIR_PREFERENCE))['ops']
        withdrawals = handoff_drill(
            RetentionPolicy(limit=2, preference=WITHDRAWAL_PREFERENCE))['ops']
        unlimited = handoff_drill(None)['ops']
        for ops in (pair, withdrawals):
            for segment in ('north-feed', 'clinic-line'):
                limited = ops.acceptance('WO-1', segment)
                live = unlimited.acceptance('WO-1', segment)
                self.assertEqual(limited, live)
            self.assertEqual(ops.order('WO-1').status, 'completed')
            self.assertEqual(unlimited.order('WO-1').status, 'completed')
            # complete() gates on live acceptance, not on retained credentials.
            self.assertTrue(all(
                ops.acceptance('WO-1', segment).restored
                for segment in ops.order('WO-1').segments))

    def test_unlimited_instance_still_records_every_review_row(self):
        result = handoff_drill(None)
        ops = result['ops']
        self.assertFalse(ops.retention_limited)
        reviews = ops.reviews('WO-1')
        # Each successful settlement appends one row per active segment;
        # north-feed and clinic-line are both active throughout the drill.
        self.assertEqual(len(reviews), ops.action_sequence * 2)
        self.assertGreater(len(reviews), 200)
        repeated = [r for r in reviews
                    if r.action == 'valve observed: V4=True' and r.acceptance.segment == 'clinic-line']
        # 200 explicit repeat reports plus the later V1 reopening, which also
        # reports V4's unchanged open position.
        self.assertEqual(len(repeated), 201)
        with self.assertRaises(ValueError):
            ops.flip_credentials('WO-1')
        with self.assertRaises(ValueError):
            ops.lookup_flip('WO-1', 'clinic-line', 1)
        # Unlimited behaviour is unchanged from the original review table.
        self.assertTrue(any(r.acceptance.restored for r in reviews))
        self.assertTrue(any(not r.acceptance.restored for r in reviews))


class CycleSemanticsTests(unittest.TestCase):
    def test_complete_still_gates_on_live_acceptance_under_retention(self):
        ops = build_demo(RetentionPolicy(limit=2))
        start_order(ops)
        accept_clinic(ops)
        # north-feed is not accepted while V1 remains closed.
        with self.assertRaises(ValueError):
            ops.complete('WO-1')
        self.assertEqual(ops.order('WO-1').status, 'active')
        ops.reopen_valve('WO-1', 'V1', 'restoration crew')
        ops.verify_valve('WO-1', 'north-feed', 'restoration crew')
        ops.flush('WO-1', 'north-feed', 'restoration crew')
        ops.report_lab('WO-1', 'north-feed', 'laboratory', True)
        self.assertEqual(ops.complete('WO-1').status, 'completed')

    def test_pairing_rejects_credentials_from_different_cycles(self):
        ops = build_demo(RetentionPolicy(limit=8))
        start_order(ops)
        accept_clinic(ops)
        for _ in range(3):
            ops.observe_valve('V4', None, 'monitor')
            ops.observe_valve('V4', True, 'monitor')
        ops.report_lab('WO-1', 'clinic-line', 'lab-b', False)
        w_last = ops.action_sequence
        ops.report_lab('WO-1', 'clinic-line', 'lab-b', True)
        r_last = ops.action_sequence
        credentials = ops.flip_credentials('WO-1', 'clinic-line')
        self.assertEqual(len(credentials), 8)
        withdrawals = [c.sequence for c in credentials if c.kind == WITHDRAWAL]
        recoveries = [c.sequence for c in credentials if c.kind == 'recovery']
        self.assertEqual(
            ops.same_cycle('WO-1', 'clinic-line', withdrawals[0], recoveries[0]).status,
            CONFIRMED)
        self.assertEqual(
            ops.same_cycle('WO-1', 'clinic-line', withdrawals[0], recoveries[1]).status,
            REJECTED)
        self.assertEqual(
            ops.same_cycle('WO-1', 'clinic-line', w_last, r_last).status, CONFIRMED)
        # A sequence that never carried any flip is unverifiable, not a no-flip.
        self.assertEqual(
            ops.lookup_flip('WO-1', 'clinic-line', 1).status, UNVERIFIABLE)

    def test_eviction_protects_latest_withdrawal_per_segment(self):
        # Two segments share one order-wide limit of two credentials.
        ops = build_demo(RetentionPolicy(limit=2, preference=WITHDRAWAL_PREFERENCE))
        start_order(ops)
        # Clinic is accepted through the open intertie while V1 stays closed.
        accept_clinic(ops)
        # Clinic's latest withdrawal: intertie telemetry loss.
        ops.observe_valve('V4', None, 'monitor')
        clinic_withdrawal = ops.action_sequence
        # Reopen V1 so north-feed becomes verifiable, then fail its laboratory.
        ops.reopen_valve('WO-1', 'V1', 'restoration crew')
        ops.verify_valve('WO-1', 'north-feed', 'restoration crew')
        ops.flush('WO-1', 'north-feed', 'restoration crew')
        ops.report_lab('WO-1', 'north-feed', 'laboratory', True)
        ops.report_lab('WO-1', 'north-feed', 'lab-n', False)
        north_withdrawal = ops.action_sequence
        # Both latest withdrawals survive the shared limit.
        retained = ops.flip_credentials('WO-1')
        self.assertEqual(len(retained), 2)
        self.assertEqual(
            {(c.segment, c.sequence) for c in retained},
            {('clinic-line', clinic_withdrawal), ('north-feed', north_withdrawal)})
        clinic_summary = ops.retention_summary('WO-1', 'clinic-line')
        north_summary = ops.retention_summary('WO-1', 'north-feed')
        # The clinic recovery produced by the V1 reopening was evicted to make
        # room; the clinic withdrawal itself is untouched.
        self.assertEqual((clinic_summary.evicted_credentials,
                          clinic_summary.withdrawals), (1, 1))
        self.assertEqual((north_summary.evicted_credentials,
                          north_summary.withdrawals), (0, 1))
        # The stored segment state still reflects the live verdicts.
        self.assertTrue(clinic_summary.current_restored)
        self.assertFalse(north_summary.current_restored)
        self.assertTrue(ops.acceptance('WO-1', 'clinic-line').restored)
        self.assertFalse(ops.acceptance('WO-1', 'north-feed').restored)
        # Further flips on north-feed never dislodge clinic's latest withdrawal.
        for _ in range(3):
            ops.report_lab('WO-1', 'north-feed', 'lab-n', True)
            ops.report_lab('WO-1', 'north-feed', 'lab-n', False)
        retained = ops.flip_credentials('WO-1')
        self.assertIn(('clinic-line', clinic_withdrawal),
                      {(c.segment, c.sequence) for c in retained})
        clinic_latest = ops.lookup_flip('WO-1', 'clinic-line', clinic_withdrawal)
        self.assertEqual(clinic_latest.status, RETAINED)
        self.assertIn('no connected source at segment inlet',
                      clinic_latest.credential.reasons)

    def test_adjacent_review_merging_would_still_keep_distinct_credentials(self):
        # Four genuinely different flips remain four credentials even though
        # repeated identical observations in between add nothing.
        ops = build_demo(RetentionPolicy(limit=4))
        start_order(ops)
        accept_clinic(ops)
        for _ in range(50):
            ops.observe_valve('V4', True, 'monitor')
        ops.observe_valve('V4', None, 'monitor')
        for _ in range(50):
            ops.observe_valve('V4', None, 'monitor')
        ops.observe_valve('V4', True, 'monitor')
        ops.report_lab('WO-1', 'clinic-line', 'lab-b', False)
        ops.report_lab('WO-1', 'clinic-line', 'lab-b', True)
        credentials = ops.flip_credentials('WO-1', 'clinic-line')
        self.assertEqual(len(credentials), 4)
        self.assertEqual([c.kind for c in credentials],
                         [WITHDRAWAL, 'recovery', WITHDRAWAL, 'recovery'])


if __name__ == '__main__':
    unittest.main()
