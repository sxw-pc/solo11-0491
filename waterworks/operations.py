"""Coordinate work orders, field acceptance, and event settlement."""

from dataclasses import dataclass, replace
from functools import wraps
from threading import RLock

from .temporary import TemporarySupply


class Conflict(ValueError):
    def __init__(self, orders):
        self.orders = tuple(sorted(orders))
        super().__init__(f"conflicting active orders: {', '.join(self.orders)}")


class UnconfirmedSupply(ValueError):
    def __init__(self, missing):
        self.missing = missing
        super().__init__(f"temporary supply requires confirmation: {missing}")


def synchronized(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return run


@dataclass(frozen=True)
class WorkOrder:
    id: str
    valves: frozenset[str]
    zones: frozenset[str]
    segments: frozenset[str]
    affected: frozenset[str]
    status: str = 'draft'
    approver: str | None = None
    crew: str | None = None
    temporary_needs: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Acceptance:
    order: str
    segment: str
    revision: int = 0
    verified: str | None = None
    flushed: str | None = None
    laboratory: tuple[str, bool] | None = None
    restored: bool = False
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Review:
    action: str
    actor: str
    acceptance: Acceptance


@dataclass(frozen=True)
class Reconciliation:
    order: str
    customer: str
    required: int
    delivered: int
    returned: int
    outstanding: int
    pending: bool = False

    @property
    def shortfall(self):
        if self.pending:
            return 0
        return max(0, self.required - self.delivered)


@dataclass(frozen=True)
class Followup:
    order: str
    customers: frozenset[str]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Settlement:
    water: tuple[Reconciliation, ...]
    followups: tuple[Followup, ...]


class Operations:
    def __init__(self, network, state, stocks=()):
        self.network = network
        self._state = network.state(state.valve_positions, state.cut_zones)
        self._orders = {}
        self._acceptances = {}
        self._reviews = []
        self._temporary = TemporarySupply(stocks, network.customers)
        self._lock = RLock()

    @property
    @synchronized
    def state(self):
        return self._state

    @synchronized
    def supply(self):
        return self.network.assess(self._state)

    @synchronized
    def order(self, order):
        return self._orders[order]

    @synchronized
    def acceptance(self, order, segment):
        return self._acceptances[order, segment]

    @synchronized
    def reviews(self, order):
        self.order(order)
        return tuple(r for r in self._reviews if r.acceptance.order == order)

    @synchronized
    def submit(self, order, *, valves=(), zones=(), segments=()):
        if not order or order in self._orders:
            raise ValueError("missing or duplicate order identifier")
        valves, zones, segments = map(frozenset, (valves, zones, segments))
        if valves - self.network.valves or zones - self.network.zones:
            raise ValueError("unknown isolation control")
        if segments - self.network.pipes.keys() or not (valves or zones):
            raise ValueError("unknown segment or missing isolation control")
        controlled = frozenset(p.id for p in self.network.pipes.values()
                               if p.valve in valves or p.zone in zones)
        segments |= controlled
        downstream = self.network.reachable(
            (self.network.pipes[s].outlet for s in segments), self.network.pipes.values())
        affected = frozenset(c.id for c in self.network.customers.values() if c.node in downstream)
        record = WorkOrder(order, valves, zones, segments, affected)
        self._orders[order] = record
        return record

    @synchronized
    def approve(self, order, approver):
        record = self._require(order, 'draft')
        self._actor(approver)
        self._check_conflicts(record)
        return self._save(record, status='approved', approver=approver)

    @synchronized
    def handoff(self, order, crew):
        record = self._require(order, 'approved')
        self._actor(crew)
        self._check_conflicts(record)
        return self._save(record, status='assigned', crew=crew)

    @synchronized
    def isolate(self, order, crew):
        record = self._require(order, 'assigned')
        if crew != record.crew:
            raise ValueError("construction crew does not hold this order")
        self._check_conflicts(record)
        projected = self._isolated_state(record.valves, record.zones)
        needs = self._check_temporary(record, projected)
        self._state = projected
        record = self._save(record, status='active', temporary_needs=tuple(sorted(needs.items())))
        for segment in sorted(record.segments):
            self._acceptances[order, segment] = Acceptance(order, segment)
        self._review('isolation', crew)
        return record

    @synchronized
    def observe_valve(self, valve, position, actor):
        """Record a field observation, including loss of valve telemetry (None)."""
        self._actor(actor)
        positions = dict(self._state.valve_positions)
        if valve not in positions:
            raise ValueError("unknown valve")
        changed = positions[valve] is not position
        positions[valve] = position
        self._state = self.network.state(positions, self._state.cut_zones)
        if changed:
            self._clear_valve_verification(valve)
        self._review(f'valve observed: {valve}={position}', actor)

    @synchronized
    def reopen_valve(self, order, valve, actor):
        record = self._require(order, 'active')
        if valve not in record.valves:
            raise ValueError("valve is outside this order")
        self.observe_valve(valve, True, actor)

    @synchronized
    def reconnect_zone(self, order, zone, actor):
        record = self._require(order, 'active')
        self._actor(actor)
        if zone not in record.zones:
            raise ValueError("zone is outside this order")
        self._state = self.network.state(self._state.valve_positions, self._state.cut_zones - {zone})
        self._review(f'zone reconnected: {zone}', actor)

    @synchronized
    def verify_valve(self, order, segment, actor):
        record = self._segment(order, segment, actor)
        pipe = self.network.pipes[segment]
        if pipe.valve is not None and dict(self._state.valve_positions)[pipe.valve] is not True:
            raise ValueError("segment valve has no confirmed open position")
        return self._evidence(record, 'valve verification', actor, verified=actor)

    @synchronized
    def flush(self, order, segment, actor):
        record = self._segment(order, segment, actor)
        if not self._connected(self.network.pipes[segment], *self._connectivity()):
            raise ValueError("flushing requires a connected water source")
        return self._evidence(record, 'flushing', actor, flushed=actor, laboratory=None)

    @synchronized
    def report_lab(self, order, segment, actor, passed):
        record = self._segment(order, segment, actor)
        if type(passed) is not bool:
            raise ValueError("laboratory result must be pass or fail")
        if record.flushed is None:
            raise ValueError("laboratory sample requires current flushing evidence")
        return self._evidence(record, 'laboratory result', actor, laboratory=(actor, passed))

    @synchronized
    def invalidate(self, order, segment, actor, reason):
        record = self._segment(order, segment, actor)
        if not reason:
            raise ValueError("invalidation requires a reason")
        return self._invalidate(record, actor, reason)

    @synchronized
    def rework(self, order, segment, crew, reason):
        record = self._segment(order, segment, crew)
        job = self.order(order)
        if job.crew != crew or not reason:
            raise ValueError("rework requires the assigned crew and a reason")
        pipe = self.network.pipes[segment]
        if pipe.valve in job.valves:
            valves, zones = {pipe.valve}, set()
        elif pipe.zone in job.zones:
            valves, zones = set(), {pipe.zone}
        else:
            raise ValueError("segment has no local isolation control in this order")
        projected = self._isolated_state(valves, zones)
        needs = self._check_temporary(job, projected)
        self._state = projected
        self._save(job, temporary_needs=tuple(sorted(needs.items())))
        for candidate in sorted(job.segments):
            other = self.network.pipes[candidate]
            if candidate == segment or other.valve in valves or other.zone in zones:
                self._acceptances[order, candidate] = self._reset(self._acceptances[order, candidate])
        self._review(f'rework {record.segment}: {reason}', crew)
        return self.acceptance(order, segment)

    @synchronized
    def reserve(self, order, reservation, customer, source, amount):
        record = self._require(order, 'approved', 'assigned', 'active')
        if customer not in record.affected:
            raise ValueError("customer is outside this order's impact scope")
        return self._temporary.reserve(order, reservation, customer, source, amount)

    @synchronized
    def receive_reconciliation(self, batch, crew, orders, reservations, slips):
        """Accept a receiving reconciliation batch for completed orders."""
        orders = tuple(orders)
        for order in orders:
            if self.order(order).status != 'completed':
                raise ValueError(f"order {order} is not completed")
        reservations = tuple(reservations)
        known = {r.id: r for r in self._temporary.reservations()}
        for reservation in reservations:
            if reservation not in known:
                raise ValueError(f"unknown reservation {reservation}")
            if known[reservation].order not in orders:
                raise ValueError("reservation belongs to another work order")
        return self._temporary.receive(batch, crew, orders, reservations, slips)

    @synchronized
    def supplementary_evidence(self, batch, slip, candidates):
        record = self._temporary.batch(batch)
        for order in record.orders:
            if self.order(order).status != 'completed':
                raise ValueError(f"order {order} is not completed")
        return self._temporary.narrow(batch, slip, candidates)

    @synchronized
    def reconciliation_batch(self, batch):
        return self._temporary.batch(batch)

    @synchronized
    def reconciliation_slip(self, slip):
        return self._temporary.slip(slip)

    @synchronized
    def signed_in(self, batch=None):
        return self._temporary.signed(batch)

    @synchronized
    def sign_in(self, batch, slip, reservation, crew):
        """Sign a return barrel into stock once its original work order is known."""
        record = self._temporary.batch(batch)
        for order in record.orders:
            if self.order(order).status != 'completed':
                raise ValueError(f"order {order} is not completed")
        return self._temporary.sign_in(batch, slip, reservation, crew)

    @synchronized
    def assign_slip(self, batch, slip, reservation):
        """Record supplementary evidence naming one reservation for a slip."""
        record = self._temporary.batch(batch)
        for order in record.orders:
            if self.order(order).status != 'completed':
                raise ValueError(f"order {order} is not completed")
        return self._temporary.assign(batch, slip, reservation)

    @synchronized
    def lot(self, order, reservation):
        self.order(order)
        return self._temporary.lot(order, reservation)

    @synchronized
    def confirm(self, reservation):
        return self._temporary.confirm(reservation)

    @synchronized
    def dispatch(self, reservation, crew):
        return self._temporary.handoff(reservation, crew)

    @synchronized
    def deliver(self, reservation, crew, amount):
        return self._temporary.deliver(reservation, crew, amount)

    @synchronized
    def return_water(self, reservation, source, amount):
        return self._temporary.return_water(reservation, source, amount)

    @synchronized
    def backup_available(self, source):
        return self._temporary.available(source)

    @synchronized
    def reservations(self, order):
        self.order(order)
        return self._temporary.for_order(order)

    @synchronized
    def complete(self, order):
        record = self._require(order, 'active')
        if any(not self.acceptance(order, segment).restored for segment in record.segments):
            raise ValueError("all segments require acceptance")
        return self._save(record, status='completed')

    @synchronized
    def cancel(self, order):
        return self._save(self._require(order, 'draft', 'approved', 'assigned'), status='cancelled')

    @synchronized
    def settle_event(self):
        water, followups = [], []
        for job in self._orders.values():
            records = self.reservations(job.id)
            needs = dict(job.temporary_needs)
            reasons = []
            terminal = job.status in {'completed', 'cancelled'}
            if not terminal:
                reasons.append(f'work order status: {job.status}')
            for customer in sorted(needs.keys() | {r.customer for r in records}):
                lots = [r for r in records if r.customer == customer]
                delivered, returned, outstanding, pending = self._temporary.account(
                    job.id, customer)
                required = needs.get(customer, 0)
                row = Reconciliation(job.id, customer, required, delivered, returned,
                                     outstanding, pending)
                water.append(row)
                if pending:
                    reasons.append(f'{customer}: reconciliation pending supplementary evidence')
                if row.shortfall:
                    reasons.append(f'{customer}: delivery shortfall {row.shortfall}')
                if row.outstanding:
                    reasons.append(f'{customer}: account for {row.outstanding} of backup water')
                if terminal:
                    for r in lots:
                        if self._temporary.can_settle(job.id, r.id):
                            self._temporary.settle(r.id)
            if reasons:
                followups.append(Followup(job.id, job.affected, tuple(reasons)))
        return Settlement(tuple(water), tuple(followups))

    def _check_conflicts(self, job):
        conflicts = [other.id for other in self._orders.values()
                     if other.id != job.id and other.status == 'active'
                     and (job.segments & other.segments or job.affected & other.affected
                          or job.valves & other.valves or job.zones & other.zones)]
        if conflicts:
            raise Conflict(conflicts)

    def _check_temporary(self, job, projected):
        current = self.supply()
        needs = dict(job.temporary_needs)
        missing = {}
        for customer, supply in self.network.assess(projected).items():
            if not self.network.customers[customer].critical or supply.shortage <= current[customer].shortage:
                continue
            additional = supply.shortage if job.status == 'assigned' else (
                supply.shortage - current[customer].shortage
            )
            amount = needs.get(customer, 0) + additional
            needs[customer] = amount
            covered = sum(r.reserved - r.returned for r in self.reservations(job.id)
                          if r.customer == customer and r.confirmed and not r.settled)
            if covered < amount:
                missing[customer] = amount - covered
        if missing:
            raise UnconfirmedSupply(missing)
        return needs

    def _isolated_state(self, valves, zones):
        positions = dict(self._state.valve_positions)
        positions.update(dict.fromkeys(valves, False))
        return self.network.state(positions, self._state.cut_zones | zones)

    def _require(self, order, *statuses):
        record = self.order(order)
        if record.status not in statuses:
            raise ValueError(f'order {order} has status {record.status}, expected {statuses}')
        return record

    def _save(self, record, **changes):
        updated = replace(record, **changes)
        self._orders[record.id] = updated
        return updated

    @staticmethod
    def _actor(actor):
        if not actor:
            raise ValueError('actor is required')

    def _segment(self, order, segment, actor):
        self._require(order, 'active')
        self._actor(actor)
        return self.acceptance(order, segment)

    def _evidence(self, record, action, actor, **updates):
        self._acceptances[record.order, record.segment] = replace(record, **updates)
        self._review(action, actor)
        return self.acceptance(record.order, record.segment)

    @staticmethod
    def _reset(record):
        return replace(record, revision=record.revision + 1, verified=None, flushed=None, laboratory=None)

    def _invalidate(self, record, actor, reason):
        self._acceptances[record.order, record.segment] = self._reset(record)
        self._review(f'invalidation {record.segment}: {reason}', actor)
        return self.acceptance(record.order, record.segment)

    def _clear_valve_verification(self, valve):
        for key, record in self._acceptances.items():
            if self.order(record.order).status == 'active' and self.network.pipes[record.segment].valve == valve:
                self._acceptances[key] = replace(record, verified=None)

    def _connectivity(self):
        pipes = self.network.open_pipes(self._state)
        reached = self.network.reachable((s.node for s in self.network.sources.values()), pipes)
        return {p.id for p in pipes}, reached

    @staticmethod
    def _connected(pipe, open_segments, reached):
        return pipe.id in open_segments and pipe.inlet in reached

    def _review(self, action, actor):
        connectivity = self._connectivity()
        positions = dict(self._state.valve_positions)
        for key, record in self._acceptances.items():
            if self.order(record.order).status != 'active':
                continue
            pipe = self.network.pipes[record.segment]
            reasons = []
            if pipe.zone in self._state.cut_zones:
                reasons.append('pressure zone isolated')
            if pipe.valve is not None:
                if positions[pipe.valve] is None:
                    reasons.append('valve position unknown')
                elif positions[pipe.valve] is False:
                    reasons.append('valve closed')
            if pipe.inlet not in connectivity[1]:
                reasons.append('no connected source at segment inlet')
            if record.verified is None:
                reasons.append('valve verification missing')
            if record.flushed is None:
                reasons.append('flushing evidence missing')
            if record.laboratory is None:
                reasons.append('laboratory result missing')
            elif not record.laboratory[1]:
                reasons.append('laboratory result failed')
            updated = replace(record, restored=not reasons, reasons=tuple(reasons) or ('accepted',))
            self._acceptances[key] = updated
            self._reviews.append(Review(action, actor, updated))
