"""Coordinate work orders, field acceptance, and event settlement."""

from collections import Counter
from dataclasses import dataclass, replace
from functools import wraps
from threading import RLock

from .network import quantity
from .temporary import TemporarySupply

CLEAR_WATER = 'clear'
PLAN_FEASIBLE = 'feasible'
PLAN_NO_ROUTE = 'no open drainage route'
PLAN_INSUFFICIENT = 'allowance insufficient'


class MeteredFlushRejected(ValueError):
    """A metered flushing operation failed validation before anything was recorded."""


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
    flush_ref: str | None = None
    lab_ref: str | None = None


@dataclass(frozen=True)
class FlushRoute:
    """An approved flushing route: a simple directed path ending at a drain."""
    id: str
    source: str
    segments: tuple[str, ...]
    drain: str
    max_injection: int


@dataclass(frozen=True)
class MeteredOperation:
    """One recorded metered flushing injection on an approved route."""
    evidence: str
    route: str
    source: str
    drain: str
    amount: int
    sequence: int


@dataclass(frozen=True)
class SegmentWater:
    segment: str
    volume: int
    residual_by_origin: tuple[tuple[str, int], ...]
    clean: int

    @property
    def residual(self):
        return sum(amount for _, amount in self.residual_by_origin)

    @property
    def clear_of_target_water(self):
        return self.residual == 0


@dataclass(frozen=True)
class MeteredStatus:
    order: str
    segments: tuple[str, ...]
    targets: frozenset[str]
    water: tuple[SegmentWater, ...]
    discharged_by_origin: tuple[tuple[str, int], ...]
    total_discharged: int
    total_injected: int
    water_budget: int
    water_remaining: int
    operation_limit: int
    operations_used: int
    operations_remaining: int
    routes: tuple[FlushRoute, ...]


@dataclass(frozen=True)
class FlushPlan:
    """A recommended sequence of metered injections, or why none is available."""
    status: str
    route: FlushRoute | None
    steps: tuple[int, ...]
    injection_required: int
    operations_required: int
    reason: str = ''


class _MeteredCampaign:
    """Mutable bookkeeping for one work order's optional metered flushing job."""

    def __init__(self, volumes, targets, routes, water_budget, operation_limit):
        self.volumes = dict(volumes)
        self.targets = frozenset(targets)
        self.routes = tuple(routes)
        self.water_budget = water_budget
        self.operation_limit = operation_limit
        # Each full segment starts with its own original water; target originals
        # must be pushed out, every other original is treated as clean water.
        self.water = {segment: [segment if segment in self.targets else CLEAR_WATER] * size
                      for segment, size in self.volumes.items()}
        self.discharged = Counter()
        self.injected = 0
        self.operations = 0
        self.history = []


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

    @property
    def shortfall(self):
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
        self._campaigns = {}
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
        campaign = self._campaigns.get(order)
        if campaign is not None and segment in campaign.targets:
            raise ValueError("target segment requires metered flushing evidence")
        if not self._connected(self.network.pipes[segment], *self._connectivity()):
            raise ValueError("flushing requires a connected water source")
        return self._evidence(record, 'flushing', actor,
                              flushed=actor, laboratory=None, lab_ref=None)

    @synchronized
    def report_lab(self, order, segment, actor, passed, evidence=None):
        record = self._segment(order, segment, actor)
        if type(passed) is not bool:
            raise ValueError("laboratory result must be pass or fail")
        campaign = self._campaigns.get(order)
        if campaign is not None and segment in campaign.targets:
            if evidence is None:
                raise ValueError("laboratory sample requires metered flushing evidence")
            operation = self._operation_evidence(order, evidence)
            current = self.acceptance(order, segment)
            if current.flush_ref != evidence:
                raise ValueError("flushing evidence is no longer current")
            if not self._segment_water(campaign, segment).clear_of_target_water:
                raise ValueError("segment still holds target original water")
            updates = {'laboratory': (actor, passed), 'lab_ref': evidence}
            return self._evidence(record, 'laboratory result', actor, **updates)
        if record.flushed is None:
            raise ValueError("laboratory sample requires current flushing evidence")
        return self._evidence(record, 'laboratory result', actor, laboratory=(actor, passed))

    @synchronized
    def start_metered_flushing(self, order, segments, volumes, targets, routes,
                               water_budget, operation_limit):
        """Open the optional metered flushing job for an active work order."""
        record = self._require(order, 'active')
        if order in self._campaigns:
            raise ValueError("metered flushing is already registered for this order")
        segments = tuple(segments)
        if not segments or len(segments) != len(set(segments)):
            raise ValueError("participating segments must be a non-empty list without repeats")
        if frozenset(segments) - record.segments:
            raise ValueError("participating segment is outside this order")
        volumes = dict(volumes)
        if frozenset(volumes) != frozenset(segments):
            raise ValueError("every participating segment needs a positive integer volume")
        for amount in volumes.values():
            quantity(amount, 1)
        targets = frozenset(targets)
        if not targets or not targets <= frozenset(segments):
            raise ValueError("target segments must be a non-empty subset of participants")
        routes = tuple(routes)
        if not routes:
            raise ValueError("at least one approved flushing route is required")
        route_ids = set()
        for route in routes:
            if not route.id or route.id in route_ids:
                raise ValueError("missing or duplicate route identifier")
            route_ids.add(route.id)
            self._validate_route(record, route, frozenset(segments))
            quantity(route.max_injection, 1)
        quantity(water_budget, 1)
        quantity(operation_limit, 1)
        self._campaigns[order] = _MeteredCampaign(
            volumes, targets, routes, water_budget, operation_limit)
        self._review('metered flushing registered', record.crew or 'field crew')
        return self.metered_status(order)

    @synchronized
    def flush_plan(self, order):
        """Plan-only query: how to drain all target originals within the allowance."""
        campaign = self._campaigns[order]
        remaining_water = campaign.water_budget - campaign.injected
        remaining_ops = campaign.operation_limit - campaign.operations
        if self._residual_total(campaign) == 0:
            return FlushPlan(PLAN_FEASIBLE, None, (), 0, 0)
        candidates = [route for route in campaign.routes if self._route_open(route, campaign)]
        if not candidates:
            return FlushPlan(PLAN_NO_ROUTE, None, (), 0, 0,
                             'no currently open approved drainage route')
        choices = []
        for route in candidates:
            required = self._route_requirement(route, campaign)
            if required is None:
                continue
            operations = (required + route.max_injection - 1) // route.max_injection
            choices.append((required, operations, route))
        if not choices:
            route = candidates[0]
            return FlushPlan(PLAN_INSUFFICIENT, route, (), 0, 0,
                             'residual water has no outlet on any open route')
        required, operations, route = min(choices, key=lambda choice: (choice[0], choice[1]))
        if required > remaining_water or operations > remaining_ops:
            return FlushPlan(PLAN_INSUFFICIENT, route, (), required, operations,
                             'open routes exist but the remaining allowance cannot drain the targets')
        steps = self._split_steps(required, route.max_injection)
        return FlushPlan(PLAN_FEASIBLE, route, tuple(steps), required, operations)

    @synchronized
    def metered_flush(self, order, route_id, amount, actor):
        """Record one metered injection on an approved route; may be a short flush."""
        record = self._require(order, 'active')
        self._actor(actor)
        campaign = self._campaigns.get(order)
        if campaign is None:
            raise MeteredFlushRejected("metered flushing is not registered for this order")
        route = next((candidate for candidate in campaign.routes
                      if candidate.id == route_id), None)
        if route is None:
            raise MeteredFlushRejected("unknown or unapproved flushing route")
        quantity(amount, 1)
        if amount > route.max_injection:
            raise MeteredFlushRejected("injection exceeds the route's single-operation limit")
        if amount > campaign.water_budget - campaign.injected:
            raise MeteredFlushRejected("injection exceeds the remaining water allowance")
        if campaign.operations >= campaign.operation_limit:
            raise MeteredFlushRejected("operation count allowance is exhausted")
        # Re-check the whole continuous path against the current valve/zone state.
        if not self._route_open(route, campaign):
            raise MeteredFlushRejected("route is not open under the current network state")
        touched, discharge = self._simulate_injection(campaign, route, amount)
        campaign.injected += amount
        campaign.operations += 1
        evidence = f'{order}-MF{campaign.operations}'
        campaign.history.append(MeteredOperation(
            evidence, route.id, route.source, route.drain, amount, campaign.operations))
        for segment in route.segments:
            previous = self.acceptance(order, segment)
            updates = {'flushed': actor, 'flush_ref': evidence}
            if segment in touched and previous.laboratory is not None:
                # Target water actually entered this segment: the old acceptance
                # is withdrawn even if this same operation flushes it out again.
                updates['laboratory'] = None
                updates['lab_ref'] = None
                updates['revision'] = previous.revision + 1
                self._acceptances[order, segment] = replace(previous, **updates)
                self._review(f'target water entered {segment}; laboratory withdrawn', actor)
            else:
                self._acceptances[order, segment] = replace(previous, **updates)
        self._review(f'metered flushing {evidence} via {route.id}: {amount}', actor)
        return campaign.history[-1]

    @synchronized
    def metered_status(self, order):
        self.order(order)
        campaign = self._campaigns[order]
        water = tuple(self._segment_water(campaign, segment) for segment in campaign.volumes)
        discharged = tuple(sorted(campaign.discharged.items()))
        return MeteredStatus(
            order, tuple(campaign.volumes), campaign.targets, water, discharged,
            sum(campaign.discharged.values()), campaign.injected, campaign.water_budget,
            campaign.water_budget - campaign.injected, campaign.operation_limit,
            campaign.operations, campaign.operation_limit - campaign.operations,
            campaign.routes)

    @synchronized
    def metered_evidence(self, order, evidence):
        campaign = self._campaigns[order]
        return self._operation_evidence(order, evidence)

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
                row = Reconciliation(job.id, customer, needs.get(customer, 0),
                                     sum(r.delivered for r in lots), sum(r.returned for r in lots),
                                     sum(r.reserved - r.delivered - r.returned for r in lots))
                water.append(row)
                if row.shortfall:
                    reasons.append(f'{customer}: delivery shortfall {row.shortfall}')
                if row.outstanding:
                    reasons.append(f'{customer}: account for {row.outstanding} of backup water')
                if terminal:
                    for r in lots:
                        if r.reserved == r.delivered + r.returned:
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
        return replace(record, revision=record.revision + 1, verified=None, flushed=None,
                       laboratory=None, flush_ref=None, lab_ref=None)

    def _operation_evidence(self, order, evidence):
        campaign = self._campaigns[order]
        for operation in campaign.history:
            if operation.evidence == evidence:
                return operation
        raise ValueError("unknown metered flushing evidence")

    def _validate_route(self, record, route, participants):
        if not route.source or route.source not in self.network.sources:
            raise ValueError("route source must be a registered water source")
        if not route.segments:
            raise ValueError("route must list at least one segment")
        if len(route.segments) != len(set(route.segments)):
            raise ValueError("route must not pass through a segment twice")
        if frozenset(route.segments) - participants:
            raise ValueError("route segment is not registered for metered flushing")
        expected_node = self.network.sources[route.source].node
        visited = {expected_node}
        for segment in route.segments:
            pipe = self.network.pipes[segment]
            if pipe.inlet != expected_node:
                raise ValueError("route segments are not connected in flow order")
            if pipe.outlet in visited:
                raise ValueError("route must not revisit a node")
            visited.add(pipe.outlet)
            expected_node = pipe.outlet
        if expected_node != route.drain:
            raise ValueError("route drain must be the last segment outlet")

    def _route_open(self, route, campaign):
        """Adjudicate the whole source-to-drain path against current open pipes."""
        open_pipes = {pipe.id: pipe for pipe in self.network.open_pipes(self._state)}
        if route.segments[0] not in open_pipes:
            return False
        previous_outlet = self.network.sources[route.source].node
        for segment in route.segments:
            pipe = open_pipes.get(segment)
            if pipe is None or pipe.inlet != previous_outlet:
                return False
            previous_outlet = pipe.outlet
        return previous_outlet == route.drain

    @staticmethod
    def _simulate_injection(campaign, route, amount):
        """Push amount units through the route; return touched segments and outlets.

        Each segment queue is ordered inlet -> outlet. Clean water enters the
        head segment inlet; every segment expels the unit nearest its outlet
        and immediately refills its volume; only the tail's outlet leaves.
        """
        water = campaign.water
        before = {segment: sum(1 for unit in water[segment] if unit in campaign.targets)
                  for segment in route.segments}
        discharge = Counter()
        for _ in range(amount):
            tail = route.segments[-1]
            discharge[water[tail].pop()] += 1
            for index in range(len(route.segments) - 1, 0, -1):
                current = route.segments[index]
                upstream = route.segments[index - 1]
                water[current].insert(0, water[upstream].pop())
            water[route.segments[0]].insert(0, CLEAR_WATER)
        for origin, count in discharge.items():
            campaign.discharged[origin] += count
        touched = frozenset(
            segment for segment in route.segments
            if sum(1 for unit in water[segment] if unit in campaign.targets) > before[segment])
        return touched, discharge

    @staticmethod
    def _residual_total(campaign):
        return sum(1 for queue in campaign.water.values()
                   for unit in queue if unit in campaign.targets)

    def _route_requirement(self, route, campaign):
        """Injection needed to clear all target water; None if targets sit off-route."""
        total_capacity = sum(campaign.volumes[segment] for segment in route.segments)
        required = 0
        for segment, queue in campaign.water.items():
            for position, unit in enumerate(queue):
                if unit not in campaign.targets:
                    continue
                if segment not in route.segments:
                    return None
                # Queue index 0 is the inlet; units downstream of this one plus
                # itself must be injected before it leaves the tail outlet.
                route_index = route.segments.index(segment)
                upstream_capacity = sum(
                    campaign.volumes[s] for s in route.segments[:route_index])
                distance = total_capacity - upstream_capacity - position
                required = max(required, distance)
        return required

    @staticmethod
    def _split_steps(required, limit):
        steps = []
        remaining = required
        while remaining > limit:
            steps.append(limit)
            remaining -= limit
        if remaining:
            steps.append(remaining)
        return steps

    def _segment_water(self, campaign, segment):
        origins = Counter(unit for unit in campaign.water[segment]
                          if unit in campaign.targets)
        clean = sum(1 for unit in campaign.water[segment] if unit not in campaign.targets)
        return SegmentWater(segment, campaign.volumes[segment],
                            tuple(sorted(origins.items())), clean)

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
            campaign = self._campaigns.get(record.order)
            if campaign is not None and record.segment in campaign.targets:
                if record.flush_ref is None:
                    reasons.append('metered flushing evidence missing')
                current_water = self._segment_water(campaign, record.segment)
                if not current_water.clear_of_target_water:
                    reasons.append('target original water remains in segment')
                if record.laboratory is not None and (
                        record.lab_ref is None or record.lab_ref != record.flush_ref):
                    reasons.append('laboratory evidence superseded by later flushing')
            if record.flushed is None:
                reasons.append('flushing evidence missing')
            if record.laboratory is None:
                reasons.append('laboratory result missing')
            elif not record.laboratory[1]:
                reasons.append('laboratory result failed')
            updated = replace(record, restored=not reasons, reasons=tuple(reasons) or ('accepted',))
            self._acceptances[key] = updated
            self._reviews.append(Review(action, actor, updated))
