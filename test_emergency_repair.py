"""Local unit tests for the optional emergency isolation workflow.

The exercise network is deliberately small: one source through master valve M
to a tee J (a critical clinic), then two parallel branches B and C into the
dismantling segment inlet X. Only the Python standard library is used.
"""

import unittest

from waterworks.network import Customer, Network, Pipe, Source
from waterworks.operations import (
    Conflict,
    Operations,
    UnconfirmedSupply,
    possible_worlds,
)
from waterworks.temporary import BackupStock


def build_network():
    return Network(
        pipes=[
            Pipe('main', 'plant', 'J', 10, 'M'),
            Pipe('branch-b', 'J', 'X', 5, 'B'),
            Pipe('branch-c', 'J', 'X', 5, 'C'),
            Pipe('target', 'X', 'T', 5),
        ],
        sources=[Source('plant', 'plant', 16), Source('depot', 'depot', 8)],
        customers=[
            Customer('clinic', 'J', 2, frozenset({'plant', 'depot'}), critical=True),
        ],
    )


SCENARIOS = (
    frozenset({('B', True), ('C', False)}),
    frozenset({('B', False), ('C', True)}),
)


def make_ops(backup=2, *, unreadable=('B',), observe_budget=1, close_budget=1):
    network = build_network()
    state = network.state({'M': True, 'B': None, 'C': None})
    stocks = [BackupStock('depot', 10)] if backup else []
    ops = Operations(network, state, stocks)
    emergency = {
        'target': 'target',
        'approved_valves': ['M', 'B', 'C'],
        'observable_valves': ['B'],
        'observe_budget': observe_budget,
        'close_budget': close_budget,
        'scenarios': [{'B': True, 'C': False}, {'B': False, 'C': True}],
        'unreadable': list(unreadable),
    }
    ops.submit('WO', valves=['M', 'B', 'C'], emergency=emergency)
    ops.approve('WO', 'duty officer')
    ops.handoff('WO', 'crew')
    if backup:
        ops.reserve('WO', 'R1', 'clinic', 'depot', backup)
        ops.confirm('R1')
    return ops


def branch(node, reading):
    for candidate in node.branches:
        if candidate.reading is reading:
            return candidate.node
    raise KeyError(reading)


class PossibleWorldTests(unittest.TestCase):
    def setUp(self):
        self.valves = frozenset({'M', 'B', 'C'})
        self.base = {'M': True, 'B': None, 'C': None}

    def test_groups_stand_or_fall_together(self):
        worlds = possible_worlds(self.valves, self.base, SCENARIOS, [], frozenset())
        self.assertEqual(
            set(worlds),
            {frozenset({('M', True), ('B', True), ('C', False)}),
             frozenset({('M', True), ('B', False), ('C', True)})},
        )

    def test_reading_eliminates_incompatible_groups_only(self):
        worlds = possible_worlds(self.valves, self.base, SCENARIOS,
                                 [('B', True)], frozenset())
        self.assertEqual(worlds, (frozenset({('M', True), ('B', True), ('C', False)}),))

    def test_unreadable_reading_keeps_original_possibilities(self):
        before = possible_worlds(self.valves, self.base, SCENARIOS, [], frozenset())
        after = possible_worlds(self.valves, self.base, SCENARIOS,
                                [('B', None)], frozenset())
        self.assertEqual(set(after), set(before))

    def test_closure_overrides_current_position_without_rewriting_initial_group(self):
        # Reading B open selects the "B open / C closed" group; closing B then
        # forces B=False now while C stays anchored closed by the handoff.
        worlds = possible_worlds(self.valves, self.base, SCENARIOS,
                                 [('B', True)], frozenset({'B'}))
        self.assertEqual(worlds, (frozenset({('M', True), ('B', False), ('C', False)}),))

    def test_live_unknown_after_permit_breaks_handoff_anchor(self):
        # Once a single initial group is pinned, a fresh unreadable field
        # observation means the valve's current position is genuinely unknown.
        worlds = possible_worlds(self.valves, self.base, SCENARIOS,
                                 [('B', True), ('C', None)], frozenset({'B'}))
        self.assertEqual(
            set(worlds),
            {frozenset({('M', True), ('B', False), ('C', False)}),
             frozenset({('M', True), ('B', False), ('C', True)})},
        )


class RepairPlanTests(unittest.TestCase):
    # Default route selection, with the duty-officer rationale:
    #
    # The plan hands the duty officer "check B first" as the default rather
    # than "close M immediately". Both routes are guaranteed and share the
    # same all-worlds permit rule and the same field budget (one check, one
    # closure). Checking first costs one extra round only when the reading
    # fails; when B reads, the crew closes the actually-open branch and the
    # clinic keeps its network supply (shortage 0, no temporary water drawn).
    # Closing M at once permits one round earlier but always severs the
    # clinic's network feed and consumes the full 2 confirmed units for a
    # shortage that the reading route avoids in the two readable outcomes.
    # Because the 2-unit reservation already covers the unreadable fallback,
    # the check-first route never loses the guaranteed early-permit option:
    # the plan keeps "close M now" as an explicit alternative and falls back
    # to it on no reading.

    def test_default_plan_checks_first_and_offers_immediate_closure_alternative(self):
        ops = make_ops(backup=2)
        plan = ops.repair_plan('WO')
        self.assertTrue(plan.guaranteed)
        self.assertEqual(plan.observes_left, 1)
        self.assertEqual(plan.closes_left, 1)
        root = plan.root
        self.assertEqual(root.kind, 'observe')
        self.assertEqual(root.valve, 'B')
        self.assertEqual({b.reading for b in root.branches}, {True, False, None})
        self.assertEqual(branch(root, True).kind, 'close')
        self.assertEqual(branch(root, True).valve, 'B')
        self.assertEqual(branch(root, False).valve, 'C')
        none_node = branch(root, None)
        self.assertEqual(none_node.kind, 'close')
        self.assertEqual(none_node.valve, 'M')
        for node in (branch(root, True), branch(root, False), none_node):
            self.assertEqual(node.child.kind, 'permit')
        # The plan is read-only: nothing was activated or spent.
        self.assertEqual(ops.order('WO').status, 'assigned')
        self.assertEqual(ops.repair_status('WO').observes_left, 1)
        # The alternative spends the confirmed quota for an earlier permit.
        self.assertEqual(plan.alternatives,
                         ('close M now and enter without a valve check',))

    def test_plan_is_read_only_against_live_state(self):
        ops = make_ops(backup=2)
        before = ops.state
        ops.repair_plan('WO')
        ops.repair_plan('WO')
        self.assertEqual(ops.state, before)
        self.assertEqual(ops.order('WO').status, 'assigned')

    def test_replan_after_partial_execution_uses_latest_record_and_budgets(self):
        ops = make_ops(backup=2)
        ops.repair_observe('WO', 'B', 'crew')
        ops.observe_valve('B', True, 'crew')
        plan = ops.repair_plan('WO')
        self.assertEqual(plan.observes_left, 0)
        self.assertEqual(plan.closes_left, 1)
        self.assertEqual(plan.root.kind, 'close')
        self.assertEqual(plan.root.valve, 'B')
        self.assertEqual(plan.root.child.kind, 'permit')
        self.assertEqual(len(plan.worlds), 1)  # one handoff group survives the reading

    def test_both_routes_share_one_permit_rule_and_field_budget(self):
        # Route A: close M immediately.
        route_a = make_ops(backup=2)
        status_a = route_a.close_valve('WO', 'M', 'crew', True)
        # Route B: read B open, then close the open branch.
        route_b = make_ops(backup=2)
        route_b.repair_observe('WO', 'B', 'crew')
        route_b.observe_valve('B', True, 'crew')
        status_b = route_b.close_valve('WO', 'B', 'crew', True)
        # Both permits apply the same all-worlds-inlet-isolation rule.
        self.assertTrue(status_a.entry.granted)
        self.assertTrue(status_b.entry.granted)
        self.assertEqual(status_a.entry.granted, status_b.entry.granted)
        # Each route spent exactly one closure on a single selected valve.
        self.assertEqual(route_a.repair_status('WO').closed, ('M',))
        self.assertEqual(route_b.repair_status('WO').closed, ('B',))
        self.assertEqual(route_a.repair_status('WO').closes_left, 0)
        self.assertEqual(route_b.repair_status('WO').closes_left, 0)

    def test_zero_backup_guaranteed_reading_still_finds_a_route(self):
        ops = make_ops(backup=0, unreadable=())
        plan = ops.repair_plan('WO')
        self.assertTrue(plan.guaranteed)
        root = plan.root
        self.assertEqual(root.kind, 'observe')
        self.assertEqual({b.reading for b in root.branches}, {True, False})
        self.assertEqual(branch(root, True).valve, 'B')
        self.assertEqual(branch(root, False).valve, 'C')
        # Closing M directly cannot pass the temporary-supply gate.
        with self.assertRaises(UnconfirmedSupply) as failure:
            ops.close_valve('WO', 'M', 'crew', True)
        self.assertEqual(failure.exception.missing, {'clinic': 2})
        self.assertEqual(ops.order('WO').status, 'assigned')

    def test_zero_backup_with_unreadable_outcome_has_no_guaranteed_plan(self):
        ops = make_ops(backup=0, unreadable=('B',))
        plan = ops.repair_plan('WO')
        self.assertFalse(plan.guaranteed)
        self.assertEqual(plan.root.kind, 'blocked')
        blockers = ' '.join(plan.root.blockers)
        # The no-reading branch can only be escaped by closing M, whose
        # critical shortage has no confirmed temporary-supply coverage.
        self.assertIn('missing temporary supply', blockers)
        self.assertIn('clinic', blockers)


class FieldExecutionTests(unittest.TestCase):
    def test_route_a_close_master_immediately_permits_with_two_units_need(self):
        ops = make_ops(backup=2)
        status = ops.close_valve('WO', 'M', 'crew', True)
        self.assertEqual(ops.order('WO').status, 'active')
        self.assertTrue(status.entry.granted)
        self.assertEqual(ops.order('WO').temporary_needs, (('clinic', 2),))
        self.assertEqual(ops.supply()['clinic'].shortage, 2)
        self.assertEqual(ops.repair_entry('WO').granted, True)

    def test_route_b_reading_open_then_branch_closure_keeps_network_supply(self):
        ops = make_ops(backup=2)
        ops.repair_observe('WO', 'B', 'crew')  # B unknown in record -> unreadable
        # Field actually reads B open; record it through the public entry.
        ops.observe_valve('B', True, 'crew')
        status = ops.repair_status('WO')
        self.assertEqual(len(status.worlds), 1)
        status = ops.close_valve('WO', 'B', 'crew', True)
        self.assertTrue(status.entry.granted)
        self.assertEqual(ops.order('WO').temporary_needs, ())
        self.assertEqual(ops.supply()['clinic'].shortage, 0)
        self.assertEqual(ops.repair_status('WO').closes_left, 0)

    def test_unreadable_branch_falls_back_to_master_closure(self):
        ops = make_ops(backup=2)
        ops.repair_observe('WO', 'B', 'crew')  # no reading available
        status = ops.repair_status('WO')
        self.assertEqual(len(status.worlds), 2)  # original possibilities retained
        status = ops.close_valve('WO', 'M', 'crew', True)
        self.assertTrue(status.entry.granted)
        self.assertEqual(ops.order('WO').temporary_needs, (('clinic', 2),))

    def test_unconfirmed_closure_records_nothing(self):
        ops = make_ops(backup=2)
        positions = ops.state
        with self.assertRaises(ValueError):
            ops.close_valve('WO', 'M', 'crew', False)
        self.assertEqual(ops.state, positions)
        self.assertEqual(ops.order('WO').status, 'assigned')
        self.assertEqual(ops.repair_status('WO').closes_left, 1)
        with self.assertRaises(ValueError):
            ops.repair_entry('WO')  # not active yet

    def test_gate_failure_leaves_state_and_budget_untouched(self):
        ops = make_ops(backup=0, unreadable=())
        positions = ops.state
        with self.assertRaises(UnconfirmedSupply):
            ops.close_valve('WO', 'M', 'crew', True)
        self.assertEqual(ops.state, positions)
        self.assertEqual(ops.repair_status('WO').closes_left, 1)
        self.assertEqual(ops.order('WO').status, 'assigned')

    def test_permit_invalidates_when_live_observation_loses_a_valve(self):
        ops = make_ops(backup=2)
        ops.observe_valve('B', True, 'crew')   # selects B-open / C-closed group
        ops.close_valve('WO', 'B', 'crew', True)
        permit = ops.repair_entry('WO')
        self.assertTrue(permit.granted)
        # Fresh field observation: C's current position can no longer be
        # confirmed. The handoff record only describes the pre-work state.
        ops.observe_valve('C', None, 'field crew')
        permit = ops.repair_entry('WO')
        self.assertFalse(permit.granted)
        self.assertEqual(permit.open_paths, (('main', 'branch-c'),))
        self.assertIn('branch-c', ' '.join(permit.reasons))
        # The confirmed B closure and the active order survive.
        self.assertEqual(dict(ops.state.valve_positions)['B'], False)
        self.assertEqual(ops.order('WO').status, 'active')
        # Re-measuring C closed restores the permit after re-checking.
        ops.observe_valve('C', False, 'field crew')
        self.assertTrue(ops.repair_entry('WO').granted)

    def test_budgets_are_enforced(self):
        ops = make_ops(backup=2)
        ops.repair_observe('WO', 'B', 'crew')
        with self.assertRaises(ValueError):
            ops.repair_observe('WO', 'B', 'crew')
        ops.close_valve('WO', 'M', 'crew', True)
        with self.assertRaises(ValueError):
            ops.close_valve('WO', 'C', 'crew', True)

    def test_field_must_stay_within_approved_and_observable_ranges(self):
        ops = make_ops(backup=2)
        with self.assertRaises(ValueError):
            ops.repair_observe('WO', 'C', 'crew')  # not checkable on this plan
        # A valve outside the approved range cannot be closed.
        ops.submit('OTHER', valves=['M'],
                   emergency={'target': 'main', 'approved_valves': ['M'],
                              'observable_valves': ['M'], 'observe_budget': 0,
                              'close_budget': 1, 'scenarios': []})
        with self.assertRaises(ValueError):
            ops.close_valve('OTHER', 'B', 'crew', True)


class OrderLifecycleTests(unittest.TestCase):
    def test_legacy_orders_keep_original_full_isolation_flow(self):
        ops = make_ops(backup=2)
        ops.submit('LEGACY', valves=['M'])
        ops.approve('LEGACY', 'duty officer')
        ops.handoff('LEGACY', 'crew')
        with self.assertRaises(ValueError):
            ops.close_valve('LEGACY', 'M', 'crew', True)  # no emergency profile
        with self.assertRaises(ValueError):
            ops.repair_plan('LEGACY')

    def test_emergency_order_rejects_full_isolation_and_zones(self):
        network = Network(
            pipes=[Pipe('z-main', 'plant', 'J', 10, 'M', 'zone-a'),
                   Pipe('z-target', 'J', 'T', 5, 'B')],
            sources=[Source('plant', 'plant', 16)],
            customers=[Customer('clinic', 'J', 1, frozenset({'plant'}), critical=True)],
        )
        state = network.state({'M': True, 'B': None})
        ops = Operations(network, state, [BackupStock('depot', 10)])
        with self.assertRaises(ValueError):
            ops.submit('Z', valves=['M'], zones=['zone-a'],
                       emergency={'target': 'z-main', 'approved_valves': ['M'],
                                  'observe_budget': 0, 'close_budget': 1,
                                  'scenarios': []})
        ops.submit('E', valves=['M', 'B'],
                   emergency={'target': 'z-target', 'approved_valves': ['M', 'B'],
                              'observable_valves': ['B'], 'observe_budget': 1,
                              'close_budget': 1,
                              'scenarios': [{'B': True}, {'B': False}],
                              'unreadable': ['B']})
        ops.approve('E', 'duty officer')
        ops.handoff('E', 'crew')
        with self.assertRaises(ValueError):
            ops.isolate('E', 'crew')

    def test_conflict_check_still_runs_on_emergency_closure(self):
        ops = make_ops(backup=2)
        ops.close_valve('WO', 'M', 'crew', True)
        ops.submit('SECOND', valves=['M'])
        with self.assertRaises(Conflict):
            ops.approve('SECOND', 'duty officer')

    def test_temporary_need_tracks_only_confirmed_valid_reservations(self):
        ops = make_ops(backup=2)
        # An unconfirmed reservation cannot cover the master-closure shortage.
        ops.reserve('WO', 'R2', 'clinic', 'depot', 2)
        # R1 already confirms 2 units, so the gate passes; the extra draft R2
        # must not be counted as coverage.
        status = ops.close_valve('WO', 'M', 'crew', True)
        self.assertTrue(status.entry.granted)
        self.assertEqual(ops.order('WO').temporary_needs, (('clinic', 2),))


if __name__ == '__main__':
    unittest.main()
