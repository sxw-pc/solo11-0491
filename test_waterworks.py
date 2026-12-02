import unittest

from waterworks.demo import build_demo, run_demo
from waterworks.network import Customer, Network, Pipe, Source
from waterworks.operations import Conflict, Operations, UnconfirmedSupply
from waterworks.temporary import BackupStock, Slip


TWO_SOURCE = dict(
    pipes=[Pipe('east', 'A', '东', 4, 'V1'), Pipe('west', 'B', '西', 6, 'V2')],
    sources=[Source('A', 'A', 4), Source('B', 'B', 6)],
    customers=[
        Customer('甲', '东', 4, frozenset({'A'}), critical=True),
        Customer('乙', '西', 6, frozenset({'B'}), critical=True),
    ],
)


def two_source_ops(stocks):
    network = Network(TWO_SOURCE['pipes'], TWO_SOURCE['sources'], TWO_SOURCE['customers'])
    return network, Operations(network, network.state({'V1': True, 'V2': True}), stocks)


def complete_order(ops, order, valve, segment, reservation, customer, source, amount):
    ops.submit(order, valves=[valve])
    ops.approve(order, 'duty officer')
    ops.handoff(order, 'crew')
    ops.reserve(order, reservation, customer, source, amount)
    ops.confirm(reservation)
    ops.dispatch(reservation, 'crew')
    ops.isolate(order, 'crew')
    ops.reopen_valve(order, valve, 'crew')
    ops.flush(order, segment, 'crew')
    ops.report_lab(order, segment, 'laboratory', True)
    ops.verify_valve(order, segment, 'crew')
    ops.complete(order)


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


class ReceivingReconciliationTests(unittest.TestCase):
    def setUp(self):
        _, self.ops = two_source_ops([BackupStock('A', 4), BackupStock('B', 6)])
        complete_order(self.ops, 'WO-A', 'V1', 'east', 'A-1', '甲', 'A', 4)
        complete_order(self.ops, 'WO-B', 'V2', 'west', 'B-1', '乙', 'B', 6)

    def batch(self, slips, batch='RCV-1'):
        return self.ops.receive_reconciliation(batch, 'crew', ['WO-A', 'WO-B'],
                                               ['A-1', 'B-1'], slips)

    def rows(self, settlement):
        return {(row.order, row.customer): row for row in settlement.water}

    def test_unique_matching_across_customers_and_sources(self):
        slips = [Slip('S-1', 'return', 4, ('A-1', 'B-1'), barrel='barrel-1'),
                 Slip('S-2', 'delivery', 3, ('A-1', 'B-1')),
                 Slip('S-3', 'delivery', 3, ('A-1', 'B-1'))]
        batch = self.batch(slips)
        # Stock is fully reserved, so only the return can add usable water.
        # The barrel cannot go to B: two 3-unit deliveries would not fit B's remainder.
        self.assertEqual(self.ops.backup_available('A'), 4)
        self.assertEqual(self.ops.backup_available('B'), 0)
        self.assertEqual(self.ops.sign_in('RCV-1', 'S-1', 'A-1', 'crew').amount, 4)
        self.assertEqual(self.ops.backup_available('A'), 4)  # idempotent, no double entry
        self.assertRaises(ValueError, self.ops.sign_in, 'RCV-1', 'S-1', 'B-1', 'crew')
        settlement = self.ops.settle_event()
        rows = self.rows(settlement)
        self.assertEqual((rows['WO-A', '甲'].delivered, rows['WO-A', '甲'].returned), (0, 4))
        self.assertEqual(rows['WO-A', '甲'].shortfall, 4)
        self.assertEqual((rows['WO-B', '乙'].delivered, rows['WO-B', '乙'].returned), (6, 0))
        self.assertEqual(rows['WO-B', '乙'].shortfall, 0)
        self.assertTrue(all(r.settled for o in ('WO-A', 'WO-B') for r in self.ops.reservations(o)))
        self.assertEqual(self.ops.settle_event(), settlement)
        # Reconciled reservations refuse the legacy direct entries.
        self.assertRaises(ValueError, self.ops.deliver, 'B-1', 'crew', 1)
        self.assertRaises(ValueError, self.ops.return_water, 'A-1', 'A', 1)

    def test_supplementary_evidence_cannot_contradict(self):
        self.batch([Slip('S-1', 'return', 4, ('A-1', 'B-1'), barrel='barrel-1'),
                    Slip('S-2', 'delivery', 3, ('A-1', 'B-1')),
                    Slip('S-3', 'delivery', 3, ('A-1', 'B-1'))])
        self.assertEqual(self.ops.backup_available('A'), 4)  # barrel signed to A already
        self.assertRaises(ValueError, self.ops.supplementary_evidence,
                          'RCV-1', 'S-1', ['B-1'])
        self.assertEqual(self.ops.backup_available('A'), 4)
        self.assertRaises(ValueError, self.ops.supplementary_evidence,
                          'RCV-1', 'S-2', ['A-1'])
        self.ops.supplementary_evidence('RCV-1', 'S-1', ['A-1'])  # confirms, no extra stock
        self.assertEqual(self.ops.backup_available('A'), 4)
        settlement = self.ops.settle_event()
        rows = self.rows(settlement)
        self.assertEqual(rows['WO-A', '甲'].returned, 4)
        self.assertEqual(rows['WO-B', '乙'].delivered, 6)

    def test_receiving_rejects_impossible_batches_atomically(self):
        _, ops = two_source_ops([BackupStock('A', 4), BackupStock('B', 6)])
        complete_order(ops, 'WO-A', 'V1', 'east', 'A-1', '甲', 'A', 4)
        complete_order(ops, 'WO-B', 'V2', 'west', 'B-1', '乙', 'B', 6)
        # B's 6 units cannot absorb a 4-unit barrel plus two 3-unit deliveries.
        with self.assertRaises(ValueError):
            ops.receive_reconciliation('BAD', 'crew', ['WO-A', 'WO-B'], ['A-1', 'B-1'],
                                       [Slip('T-1', 'return', 4, ('B-1',), barrel='bk'),
                                        Slip('T-2', 'delivery', 3, ('B-1',)),
                                        Slip('T-3', 'delivery', 3, ('B-1',))])
        self.assertEqual(ops.backup_available('A'), 0)
        self.assertEqual(ops.backup_available('B'), 0)
        self.assertFalse(any(r.reconciled for r in ops.reservations('WO-A')))
        self.assertFalse(any(r.reconciled for r in ops.reservations('WO-B')))
        # Legacy entries still work for reservations that were never reconciled.
        ops.deliver('B-1', 'crew', 2)
        ops.return_water('B-1', 'B', 1)


class DeferredAttributionTests(unittest.TestCase):
    """A barrel enters stock only when its original work order is determined."""

    def setUp(self):
        network = Network(
            [Pipe('east', 'A', '东', 5, 'V1'), Pipe('west', 'A', '西', 5, 'V2')],
            [Source('A', 'A', 5)],
            [Customer('甲', '东', 5, frozenset({'A'}), critical=True),
             Customer('乙', '西', 5, frozenset({'A'}), critical=True)])
        self.ops = Operations(network, network.state({'V1': True, 'V2': True}),
                              [BackupStock('A', 10)])
        complete_order(self.ops, 'WO-A', 'V1', 'east', 'WO-A-R', '甲', 'A', 5)
        complete_order(self.ops, 'WO-B', 'V2', 'west', 'WO-B-R', '乙', 'A', 5)

    def test_ambiguous_order_blocks_stock_until_evidence(self):
        self.assertEqual(self.ops.backup_available('A'), 0)
        self.ops.receive_reconciliation('RCV-2', 'crew', ['WO-A', 'WO-B'],
                                        ['WO-A-R', 'WO-B-R'],
                                        [Slip('S-1', 'return', 5, ('WO-A-R', 'WO-B-R'), barrel='b1'),
                                         Slip('S-2', 'delivery', 5, ('WO-A-R', 'WO-B-R'))])
        self.assertEqual(self.ops.backup_available('A'), 0)
        with self.assertRaises(ValueError):
            self.ops.sign_in('RCV-2', 'S-1', 'WO-A-R', 'crew')
        rows = {(r.order, r.customer): r for r in self.ops.settle_event().water}
        self.assertTrue(rows['WO-A', '甲'].pending)
        self.assertTrue(rows['WO-B', '乙'].pending)
        self.ops.submit('WO-C', valves=['V1'])
        self.ops.approve('WO-C', 'duty officer')
        self.ops.handoff('WO-C', 'crew')
        with self.assertRaises(ValueError):
            self.ops.reserve('WO-C', 'WO-C-R', '甲', 'A', 5)  # still no stock
        self.ops.assign_slip('RCV-2', 'S-2', 'WO-A-R')
        self.assertEqual(self.ops.backup_available('A'), 5)  # barrel now follows its order
        # The barrel is pinned to 乙's order by the narrowed delivery slip.
        self.assertEqual(self.ops.sign_in('RCV-2', 'S-1', 'WO-B-R', 'crew').amount, 5)
        self.assertEqual(self.ops.backup_available('A'), 5)  # idempotent, no double entry
        self.assertRaises(ValueError, self.ops.sign_in, 'RCV-2', 'S-1', 'WO-A-R', 'crew')
        self.ops.reserve('WO-C', 'WO-C-R', '甲', 'A', 5)
        self.assertEqual(self.ops.backup_available('A'), 0)
        rows = {(r.order, r.customer): r for r in self.ops.settle_event().water}
        self.assertEqual((rows['WO-A', '甲'].delivered, rows['WO-A', '甲'].returned), (5, 0))
        self.assertEqual((rows['WO-B', '乙'].delivered, rows['WO-B', '乙'].returned), (0, 5))
        self.assertEqual(rows['WO-B', '乙'].shortfall, 5)
        with self.assertRaises(ValueError):
            self.ops.assign_slip('RCV-2', 'S-2', 'WO-B-R')
        self.assertEqual(self.ops.backup_available('A'), 0)


if __name__ == '__main__':
    unittest.main()