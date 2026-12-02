import unittest

from waterworks.demo import build_demo, run_demo
from waterworks.network import Customer, Network, Pipe, Source
from waterworks.operations import (Conflict, FlushRoute, MeteredFlushRejected,
                                   Operations, PLAN_FEASIBLE, PLAN_INSUFFICIENT,
                                   PLAN_NO_ROUTE, UnconfirmedSupply)


def build_tee():
    """Source S -> target A (volume 2) -> tee T -> B (volume 1, valve VB) or D (3)."""
    network = Network(
        [Pipe('A', 'S', 'T', 2), Pipe('B', 'T', 'X', 1, 'VB'),
         Pipe('D', 'T', 'Y', 3)],
        [Source('feed', 'S', 9)], [])
    return Operations(network, network.state({'VB': True}))


VIA_B = FlushRoute('via-b', 'feed', ('A', 'B'), 'X', 2)
VIA_D = FlushRoute('via-d', 'feed', ('A', 'D'), 'Y', 2)
VOLUMES = {'A': 2, 'B': 1, 'D': 3}


class NetworkTests(unittest.TestCase):
    def test_capacity_direction_and_source_permissions(self):
        network = Network(
            [Pipe('a', 'A', 'J', 4, 'a'), Pipe('b', 'A', 'J', 3),
             Pipe('c', 'B', 'J', 4, zone='east'), Pipe('d', 'J', 'C', 6)],
            [Source('A', 'A', 5), Source('B', 'B', 4)],
            [Customer('both', 'C', 6, {'A', 'B'}), Customer('a', 'J', 6, {'A'}),
             Customer('reverse', 'A', 1, {'B'}), Customer('no-license', 'C', 1, set())],
        )
        supplies = network.assess(network.state({'a': True}))
        self.assertTrue(supplies['both'].supplied)
        self.assertEqual(supplies['a'].available, 5)
        self.assertEqual(supplies['reverse'].available, 0)
        self.assertEqual(supplies['no-license'].available, 0)
        supplies = network.assess(network.state({'a': None}, ['east']))
        self.assertEqual(supplies['both'].shortage, 3)
        with self.assertRaises(ValueError):
            network.state({'a': 1})


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.ops = build_demo()

    def assign(self, order, **kwargs):
        self.ops.submit(order, **kwargs)
        self.ops.approve(order, 'duty officer')
        return self.ops.handoff(order, 'construction')

    def reserve(self, order, reservation, amount):
        self.ops.reserve(order, reservation, 'clinic', 'reserve', amount)
        self.ops.confirm(reservation)

    def accept(self, order, segment):
        self.ops.flush(order, segment, 'field crew')
        self.ops.report_lab(order, segment, 'laboratory', True)
        return self.ops.verify_valve(order, segment, 'field crew')

    def test_isolation_gates_and_conflicts_at_activation(self):
        ops = self.ops
        self.assign('first', valves=['V1'])
        self.assign('later', valves=['V2'])
        self.assertIn('clinic', ops.order('first').affected)
        old_state = ops.state
        ops.reserve('first', 'r', 'clinic', 'reserve', 3)
        with self.assertRaises(UnconfirmedSupply) as failure:
            ops.isolate('first', 'construction')
        self.assertEqual(failure.exception.missing, {'clinic': 3})
        self.assertEqual(ops.state, old_state)
        ops.confirm('r')
        with self.assertRaises(ValueError):
            ops.isolate('first', 'other crew')
        ops.isolate('first', 'construction')
        live_state = ops.state
        with self.assertRaises(Conflict) as failure:
            ops.isolate('later', 'construction')
        self.assertEqual(failure.exception.orders, ('first',))
        self.assertEqual(ops.state, live_state)
        ops.submit('third', valves=['V2'])
        with self.assertRaises(Conflict):
            ops.approve('third', 'duty officer')
        self.assertEqual(ops.order('later').status, 'assigned')
        self.assertEqual(ops.supply()['clinic'].available, 2)
        ops.cancel('later')
        self.assertEqual(ops.order('later').status, 'cancelled')

    def test_partial_restore_rework_and_evidence_invalidation(self):
        ops = self.ops
        self.assign('job', valves=['V1', 'V2'])
        self.reserve('job', 'r', 5)
        ops.isolate('job', 'construction')
        ops.reopen_valve('job', 'V1', 'field crew')
        self.assertTrue(self.accept('job', 'north-feed').restored)
        with self.assertRaises(ValueError):
            ops.complete('job')
        ops.reopen_valve('job', 'V2', 'field crew')
        with self.assertRaises(ValueError):
            ops.report_lab('job', 'clinic-line', 'laboratory', True)
        self.assertTrue(self.accept('job', 'clinic-line').restored)
        self.assertFalse(ops.report_lab('job', 'clinic-line', 'laboratory', False).restored)
        self.assertIn('laboratory result failed', ops.acceptance('job', 'clinic-line').reasons)
        ops.report_lab('job', 'clinic-line', 'laboratory', True)
        with self.assertRaises(UnconfirmedSupply):
            ops.rework('job', 'north-feed', 'construction', 'replace fitting')
        self.reserve('job', 'r2', 3)
        self.assertFalse(ops.rework('job', 'north-feed', 'construction', 'replace fitting').restored)
        self.assertTrue(ops.acceptance('job', 'clinic-line').restored)  # Open intertie.
        ops.observe_valve('V4', None, 'field crew')
        self.assertIn('no connected source at segment inlet', ops.acceptance('job', 'clinic-line').reasons)
        ops.reopen_valve('job', 'V1', 'field crew')
        self.assertTrue(ops.acceptance('job', 'clinic-line').restored)
        self.assertFalse(ops.acceptance('job', 'north-feed').restored)
        self.accept('job', 'north-feed')
        invalid = ops.invalidate('job', 'clinic-line', 'laboratory', 'sample identifier revoked')
        self.assertFalse(invalid.restored)
        self.assertEqual(invalid.revision, 1)
        self.assertTrue(any('sample identifier revoked' in entry.action for entry in ops.reviews('job')))
        self.accept('job', 'clinic-line')
        self.assertEqual(ops.complete('job').status, 'completed')

    def test_zone_operations_and_followup(self):
        ops = self.ops
        self.assign('north', zones=['north'])
        self.reserve('north', 'r', 5)
        ops.isolate('north', 'construction')
        self.assertEqual(ops.supply()['clinic'].shortage, 5)
        self.assertEqual(ops.supply()['south-homes'].shortage, 0)
        self.assertIn('pressure zone isolated', ops.acceptance('north', 'north-feed').reasons)
        ops.reconnect_zone('north', 'north', 'field crew')
        self.assertEqual(ops.supply()['clinic'].shortage, 0)
        report = ops.settle_event()
        self.assertEqual(report.water[0].outstanding, 5)
        self.assertEqual(report.followups[0].customers, frozenset({'clinic', 'north-homes'}))
        self.assertIn('work order status: active', report.followups[0].reasons)

    def test_delivery_returns_and_settlement(self):
        ops = self.ops
        self.assign('job', valves=['V1'])
        with self.assertRaises(ValueError):
            ops.reserve('job', 'bad', 'north-homes', 'reserve', 1)
        ops.reserve('job', 'r', 'clinic', 'reserve', 4)
        with self.assertRaises(ValueError):
            ops.dispatch('r', 'delivery')
        ops.confirm('r')
        ops.isolate('job', 'construction')
        ops.dispatch('r', 'delivery')
        with self.assertRaises(ValueError):
            ops.deliver('r', 'wrong crew', 1)
        ops.deliver('r', 'delivery', 2)
        with self.assertRaises(ValueError):
            ops.return_water('r', 'plant', 1)
        ops.return_water('r', 'reserve', 2)
        self.assertEqual(ops.backup_available('reserve'), 10)
        ops.reopen_valve('job', 'V1', 'field crew')
        self.accept('job', 'north-feed')
        ops.complete('job')
        settlement = ops.settle_event()
        row, = settlement.water
        self.assertEqual((row.order, row.customer, row.shortfall, row.returned), ('job', 'clinic', 1, 2))
        self.assertTrue(ops.reservations('job')[0].settled)
        self.assertEqual(ops.settle_event(), settlement)
        self.assertEqual(run_demo().water[0].shortfall, 1)


class MeteredFlushingTests(unittest.TestCase):
    def activate(self, ops, order='WO'):
        ops.submit(order, valves=['VB'], segments=['A', 'D'])
        ops.approve(order, 'duty officer')
        ops.handoff(order, 'construction')
        ops.isolate(order, 'construction')
        ops.reopen_valve(order, 'VB', 'field crew')

    def campaign(self, ops, order='WO', budget=5, limit=3, routes=(VIA_B, VIA_D)):
        return ops.start_metered_flushing(
            order, ['A', 'B', 'D'], VOLUMES, ['A'], routes, budget, limit)

    def water_of(self, ops, order='WO'):
        return {row.segment: row for row in ops.metered_status(order).water}

    def accept_b_before_campaign(self, ops, order='WO'):
        ops.verify_valve(order, 'B', 'field crew')
        ops.flush(order, 'B', 'field crew')
        ops.report_lab(order, 'B', 'laboratory', True)
        self.assertTrue(ops.acceptance(order, 'B').restored)

    def test_recommended_route_saves_water_and_via_b_withdraws_downstream_lab(self):
        ops = build_tee()
        self.activate(ops)
        self.accept_b_before_campaign(ops)
        self.campaign(ops)
        plan = ops.flush_plan('WO')
        # Stable default: the least injection among feasible plans (no policy
        # switch exists), so via-b (3 units, 2 operations) wins over via-d (5/3).
        self.assertEqual(plan.status, PLAN_FEASIBLE)
        self.assertEqual(plan.route.id, 'via-b')
        self.assertEqual(plan.steps, (2, 1))
        self.assertEqual((plan.injection_required, plan.operations_required), (3, 2))

        first = ops.metered_flush('WO', 'via-b', 2, 'field crew')
        self.assertEqual(first.evidence, 'WO-MF1')
        status = ops.metered_status('WO')
        self.assertEqual(status.total_injected, 2)
        self.assertEqual(status.operations_used, 1)
        water = self.water_of(ops)
        self.assertEqual(water['A'].residual_by_origin, ())
        self.assertEqual(water['A'].clean, 2)
        self.assertEqual(water['B'].residual_by_origin, (('A', 1),))
        self.assertEqual(status.discharged_by_origin, (('A', 1), ('clear', 1)))
        # B accepted target water: its laboratory is withdrawn and seen by acceptance.
        b = ops.acceptance('WO', 'B')
        self.assertIsNone(b.laboratory)
        self.assertEqual(b.revision, 1)
        self.assertFalse(b.restored)
        self.assertIn('laboratory result missing', b.reasons)
        # A is already clean at this point; the second A-original sits inside B,
        # so resampling A before that unit leaves the network is not yet meaningful.
        self.assertIn('laboratory result missing', ops.acceptance('WO', 'A').reasons)

        ops.metered_flush('WO', 'via-b', 1, 'field crew')
        status = ops.metered_status('WO')
        self.assertEqual(status.total_discharged, 3)
        self.assertEqual(status.discharged_by_origin, (('A', 2), ('clear', 1)))
        self.assertEqual(status.water_remaining, 2)
        water = self.water_of(ops)
        self.assertTrue(all(row.clear_of_target_water for row in status.water))
        self.assertEqual(water['B'].clean, 1)
        # A resamples against its current metered evidence; B is not a target,
        # so its replacement laboratory follows the legacy evidence workflow.
        a = ops.acceptance('WO', 'A')
        with self.assertRaises(ValueError):
            ops.report_lab('WO', 'A', 'laboratory', True)  # target needs evidence
        ops.report_lab('WO', 'A', 'laboratory', True, evidence=a.flush_ref)
        ops.report_lab('WO', 'B', 'laboratory', True)
        b = ops.acceptance('WO', 'B')
        self.assertIsNone(b.lab_ref)
        ops.verify_valve('WO', 'A', 'field crew')
        ops.verify_valve('WO', 'D', 'field crew')
        self.assertTrue(ops.acceptance('WO', 'A').restored)
        self.assertTrue(ops.acceptance('WO', 'B').restored)
        self.assertFalse(ops.acceptance('WO', 'D').restored)
        with self.assertRaises(ValueError):
            ops.complete('WO')

    def test_manual_route_via_d_preserves_acceptance_and_uses_full_budget(self):
        ops = build_tee()
        self.activate(ops)
        self.accept_b_before_campaign(ops)
        self.campaign(ops)
        lab_before = ops.acceptance('WO', 'B').laboratory
        for amount in (2, 2, 1):
            ops.metered_flush('WO', 'via-d', amount, 'field crew')
        status = ops.metered_status('WO')
        self.assertEqual((status.total_injected, status.operations_used), (5, 3))
        self.assertEqual((status.water_remaining, status.operations_remaining), (0, 0))
        self.assertEqual(status.discharged_by_origin, (('A', 2), ('clear', 3)))
        self.assertTrue(all(row.clear_of_target_water for row in status.water))
        # B never sat on the route: its accepted laboratory stays valid.
        self.assertEqual(ops.acceptance('WO', 'B').laboratory, lab_before)
        self.assertTrue(ops.acceptance('WO', 'B').restored)
        self.assertEqual(ops.flush_plan('WO').status, PLAN_FEASIBLE)
        with self.assertRaises(MeteredFlushRejected):
            ops.metered_flush('WO', 'via-d', 1, 'field crew')

    def test_lost_valve_rejects_whole_operation_and_trapped_water_blocks_planning(self):
        ops = build_tee()
        self.activate(ops)
        self.accept_b_before_campaign(ops)
        self.campaign(ops)
        ops.metered_flush('WO', 'via-b', 2, 'field crew')
        ops.observe_valve('VB', None, 'field crew')
        with self.assertRaises(MeteredFlushRejected):
            ops.metered_flush('WO', 'via-b', 1, 'field crew')
        # Rejection consumes neither water nor an operation.
        status = ops.metered_status('WO')
        self.assertEqual((status.total_injected, status.operations_used), (2, 1))
        self.assertEqual(self.water_of(ops)['B'].residual_by_origin, (('A', 1),))
        # D stays open, but the unit trapped in B has no outlet there.
        plan = ops.flush_plan('WO')
        self.assertEqual(plan.status, PLAN_INSUFFICIENT)
        self.assertEqual(plan.route.id, 'via-d')
        self.assertIn('no outlet', plan.reason)
        # Valve changes never move the water itself.
        ops.observe_valve('VB', True, 'field crew')
        self.assertEqual(self.water_of(ops)['B'].residual_by_origin, (('A', 1),))
        self.assertEqual(ops.flush_plan('WO').steps, (1,))
        ops.metered_flush('WO', 'via-b', 1, 'field crew')
        self.assertTrue(all(row.clear_of_target_water
                            for row in ops.metered_status('WO').water))
        # B cannot reuse its old laboratory; both A and B resample on metered evidence.
        self.assertIsNone(ops.acceptance('WO', 'B').laboratory)
        ops.verify_valve('WO', 'B', 'field crew')  # telemetry loss had cleared it
        for segment in ('A', 'B'):
            record = ops.acceptance('WO', segment)
            ops.report_lab('WO', segment, 'laboratory', True, evidence=record.flush_ref)
        ops.verify_valve('WO', 'A', 'field crew')
        self.assertTrue(ops.acceptance('WO', 'A').restored)
        self.assertTrue(ops.acceptance('WO', 'B').restored)

    def test_plan_distinguishes_no_route_from_insufficient_allowance(self):
        ops = build_tee()
        self.activate(ops)
        self.campaign(ops, routes=(VIA_B,))
        ops.observe_valve('VB', False, 'field crew')
        plan = ops.flush_plan('WO')
        self.assertEqual(plan.status, PLAN_NO_ROUTE)
        self.assertIsNone(plan.route)
        # Planning never mutates field records.
        snapshot = ops.metered_status('WO')
        self.assertEqual(ops.flush_plan('WO'), plan)
        self.assertEqual(ops.metered_status('WO'), snapshot)

        tight = build_tee()
        self.activate(tight)
        self.campaign(tight, budget=1, limit=3, routes=(VIA_B,))
        plan = tight.flush_plan('WO')
        self.assertEqual(plan.status, PLAN_INSUFFICIENT)
        self.assertEqual(plan.route.id, 'via-b')
        self.assertEqual((plan.injection_required, plan.operations_required), (3, 2))

        limited = build_tee()
        self.activate(limited)
        self.campaign(limited, budget=5, limit=1, routes=(VIA_B,))
        limited.metered_flush('WO', 'via-b', 2, 'field crew')
        with self.assertRaises(MeteredFlushRejected):
            limited.metered_flush('WO', 'via-b', 1, 'field crew')
        self.assertEqual(limited.flush_plan('WO').status, PLAN_INSUFFICIENT)

    def test_target_segment_rejects_plain_flush_and_stale_lab_evidence(self):
        ops = build_tee()
        self.activate(ops)
        self.campaign(ops)
        with self.assertRaises(ValueError):
            ops.flush('WO', 'A', 'field crew')
        # Non-target participants keep the legacy workflow.
        ops.flush('WO', 'D', 'field crew')
        self.assertEqual(ops.acceptance('WO', 'D').flushed, 'field crew')

        ops.metered_flush('WO', 'via-b', 2, 'field crew')
        ops.metered_flush('WO', 'via-b', 1, 'field crew')
        with self.assertRaises(ValueError):
            ops.report_lab('WO', 'A', 'laboratory', True, evidence='WO-MF1')
        current = ops.acceptance('WO', 'A')
        ops.report_lab('WO', 'A', 'laboratory', True, evidence=current.flush_ref)
        # A later flushing supersedes the evidence the pass was filed against.
        ops.metered_flush('WO', 'via-b', 1, 'field crew')
        record = ops.acceptance('WO', 'A')
        self.assertIsNotNone(record.laboratory)  # late result remains on file
        self.assertNotEqual(record.lab_ref, record.flush_ref)
        self.assertFalse(record.restored)
        self.assertIn('laboratory evidence superseded by later flushing', record.reasons)
        with self.assertRaises(ValueError):
            ops.complete('WO')

    def test_short_flush_and_route_switch_continue_from_actual_position(self):
        ops = build_tee()
        self.activate(ops)
        self.campaign(ops)
        ops.metered_flush('WO', 'via-b', 1, 'field crew')  # permitted short flush
        water = self.water_of(ops)
        self.assertEqual(water['A'].residual_by_origin, (('A', 1),))
        self.assertEqual(water['B'].residual_by_origin, (('A', 1),))
        # Switching routes resumes from the water actually left behind.
        ops.metered_flush('WO', 'via-d', 2, 'field crew')
        water = self.water_of(ops)
        self.assertTrue(water['A'].clear_of_target_water)
        self.assertEqual(water['D'].residual_by_origin, (('A', 1),))
        self.assertEqual(water['B'].residual_by_origin, (('A', 1),))
        with self.assertRaises(MeteredFlushRejected):
            ops.metered_flush('WO', 'via-d', 3, 'field crew')  # over per-route limit
        self.assertEqual(ops.metered_status('WO').total_injected, 3)

    def test_route_registration_validates_path_volumes_and_limits(self):
        def fresh():
            ops = build_tee()
            self.activate(ops)
            return ops

        with self.assertRaises(ValueError):
            fresh().start_metered_flushing(
                'WO', ['A', 'B', 'D'], VOLUMES, ['A'],
                [FlushRoute('bad', 'feed', ('A', 'D'), 'X', 2)], 5, 3)  # drain mismatch
        with self.assertRaises(ValueError):
            fresh().start_metered_flushing(
                'WO', ['A', 'B', 'D'], VOLUMES, ['A'],
                [VIA_B, FlushRoute('via-b', 'feed', ('A', 'D'), 'Y', 2)], 5, 3)  # duplicate id
        with self.assertRaises(ValueError):
            fresh().start_metered_flushing(
                'WO', ['A', 'B', 'D'], VOLUMES, ['A'],
                [FlushRoute('bad', 'feed', ('A', 'B', 'A'), 'X', 2)], 5, 3)  # repeats node
        with self.assertRaises(ValueError):
            fresh().start_metered_flushing(
                'WO', ['A', 'B'], {'A': 2, 'B': 1}, ['A'],
                [FlushRoute('bad', 'feed', ('A', 'D'), 'Y', 2)], 5, 3)  # D is not a participant
        with self.assertRaises(ValueError):
            fresh().start_metered_flushing(
                'WO', ['A', 'B', 'D'], {'A': 2, 'B': 1}, ['A'], [VIA_B, VIA_D], 5, 3)
        with self.assertRaises(ValueError):
            fresh().start_metered_flushing(
                'WO', ['A', 'B', 'D'], VOLUMES, ['Z'], [VIA_B, VIA_D], 5, 3)
        with self.assertRaises(ValueError):
            fresh().start_metered_flushing(
                'WO', ['A', 'B', 'D'], VOLUMES, ['A'], [VIA_B, VIA_D], 0, 3)
        ops = fresh()
        self.campaign(ops)
        with self.assertRaises(ValueError):
            self.campaign(ops)  # one campaign per order


if __name__ == '__main__':
    unittest.main()
