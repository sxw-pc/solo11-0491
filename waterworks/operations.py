"""Coordinate work orders, field acceptance, and event settlement."""

from collections import defaultdict, deque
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


@dataclass(frozen=True)
class EmergencyRepair:
    """Optional emergency-isolation profile attached to a work order.

    ``scenarios`` are complete mutually compatible valve-position groups
    supported by the handoff record; a group stands or falls as a whole.
    ``observable`` limits which valves the duty officer may spend a check on;
    ``unreadable`` lists those checks that may return no reading. The approved
    valves are the upper bound for closures in the field.
    """
    target: str
    approved: frozenset[str]
    observe_budget: int
    close_budget: int
    scenarios: tuple[frozenset[tuple[str, bool]], ...]
    observable: frozenset[str] = frozenset()
    unreadable: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PlanNode:
    """One read-only step of a contingent isolation plan."""
    kind: str  # 'permit' | 'observe' | 'close' | 'blocked'
    worlds: tuple[frozenset[tuple[str, bool]], ...]
    observes_left: int
    closes_left: int
    summary: str
    valve: str | None = None
    branches: tuple['PlanBranch', ...] = ()
    child: 'PlanNode | None' = None
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class PlanBranch:
    reading: bool | None  # None is the "no reading" outcome
    node: PlanNode


@dataclass(frozen=True)
class RepairPlan:
    order: str
    guaranteed: bool
    root: PlanNode
    worlds: tuple[frozenset[tuple[str, bool]], ...]
    observes_left: int
    closes_left: int
    alternatives: tuple[str, ...] = ()


@dataclass(frozen=True)
class EntryPermit:
    order: str
    granted: bool
    worlds: tuple[frozenset[tuple[str, bool]], ...]
    reasons: tuple[str, ...] = ()
    open_paths: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class RepairStatus:
    order: str
    target: str
    approved: frozenset[str]
    observes_left: int
    closes_left: int
    observed: tuple[tuple[str, bool | None], ...]
    closed: tuple[str, ...]
    worlds: tuple[frozenset[tuple[str, bool]], ...]
    entry: EntryPermit | None


def possible_worlds(valves, base_positions, scenarios, observed, closed):
    """Enumerate current valve-position groups still compatible with the record.

    Handoff scenarios describe the joint *initial* state and stand or fall as
    wholes. Only field readings decide which initial groups survive: a
    concrete reading eliminates groups incompatible with it, while an
    unreadable observation (``None``) eliminates nothing. A field-confirmed
    closure is a fact about the *current* position, not the initial state, so
    it never retroactively filters an initial group; it forces that valve to
    ``False`` in every current world. Untouched valves keep their surviving
    group's initial position. Valves absent from every group fall back to the
    current record, or stay open as independent unknowns.
    """
    base = {v: base_positions.get(v) for v in valves}
    readings = {v: p for v, p in observed if p is not None}
    unreadable = {v for v, p in observed if p is None}
    worlds = set()

    def product(valves_left, positions, options):
        if not valves_left:
            worlds.add(frozenset(positions.items()))
            return
        valve, tail = valves_left[0], valves_left[1:]
        for position in options[valve]:
            next_positions = dict(positions)
            next_positions[valve] = position
            product(tail, next_positions, options)

    surviving = [group for group in scenarios
                 if all(readings[valve] == position
                        for valve, position in group if valve in readings)]
    if not surviving:
        surviving = [frozenset()]
    unique_group = len(surviving) == 1
    ordered = sorted(valves)
    for group in surviving:
        group_map = dict(group)
        options = {}
        for valve in ordered:
            if valve in closed:
                options[valve] = (False,)  # current confirmed closure
            elif valve in readings:
                options[valve] = (readings[valve],)  # current field reading
            elif valve in unreadable and unique_group:
                # A single initial group is left, yet this valve's current
                # position cannot be confirmed: the handoff record describes
                # the pre-work state, so the valve may have moved and both
                # positions stay live. With several groups alive, a failed
                # reading keeps each group's joint anchor instead of mixing
                # positions across groups.
                options[valve] = (True, False)
            elif valve in unreadable:
                options[valve] = (group_map[valve],) if valve in group_map else (True, False)
            elif valve in group_map:
                options[valve] = (group_map[valve],)  # untouched handoff anchor
            elif base.get(valve) is not None:
                options[valve] = (base[valve],)
            else:
                options[valve] = (True, False)  # independent live unknown
        product(ordered, {}, options)
    return tuple(sorted(worlds, key=lambda w: tuple(sorted(w))))


class _EmergencyRun:
    def __init__(self, profile):
        self.profile = profile
        self.observed = []
        self.closed = []
        self.observes_used = 0
        self.closes_used = 0

    @property
    def observes_left(self):
        return self.profile.observe_budget - self.observes_used

    @property
    def closes_left(self):
        return self.profile.close_budget - self.closes_used


class Operations:
    def __init__(self, network, state, stocks=()):
        self.network = network
        self._state = network.state(state.valve_positions, state.cut_zones)
        self._orders = {}
        self._acceptances = {}
        self._reviews = []
        self._temporary = TemporarySupply(stocks, network.customers)
        self._repairs = {}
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
    def submit(self, order, *, valves=(), zones=(), segments=(), emergency=None):
        if not order or order in self._orders:
            raise ValueError("missing or duplicate order identifier")
        valves, zones = frozenset(valves), frozenset(zones)
        if valves - self.network.valves or zones - self.network.zones:
            raise ValueError("unknown isolation control")
        segments = frozenset(segments)
        if segments - self.network.pipes.keys() or not (valves or zones):
            raise ValueError("unknown segment or missing isolation control")
        profile = self._build_emergency(emergency, valves, zones) if emergency is not None else None
        controlled = frozenset(p.id for p in self.network.pipes.values()
                               if p.valve in valves or p.zone in zones)
        segments |= controlled
        if profile is not None and profile.target not in segments:
            segments |= {profile.target}
        downstream = self.network.reachable(
            (self.network.pipes[s].outlet for s in segments), self.network.pipes.values())
        affected = frozenset(c.id for c in self.network.customers.values() if c.node in downstream)
        record = WorkOrder(order, valves, zones, segments, affected)
        self._orders[order] = record
        if profile is not None:
            self._repairs[order] = _EmergencyRun(profile)
        return record

    def _build_emergency(self, profile, valves, zones):
        if zones:
            raise ValueError("emergency isolation uses approved valves, not pressure zones")
        target = profile.get('target')
        if target not in self.network.pipes:
            raise ValueError("emergency repair must name the segment to be dismantled")
        approved = frozenset(profile.get('approved_valves', ()))
        if not approved or not approved <= valves:
            raise ValueError("approved emergency valves must be a non-empty subset of order valves")
        scenarios, seen = [], set()
        for group in profile.get('scenarios', ()):
            if set(group) - self.network.valves or any(type(p) is not bool for p in group.values()):
                raise ValueError("emergency scenarios may only assign known valve booleans")
            normalized = frozenset(group.items())
            if normalized in seen:
                raise ValueError("duplicate emergency scenario group")
            seen.add(normalized)
            scenarios.append(normalized)
        unreadable = frozenset(profile.get('unreadable', ()))
        observable = frozenset(profile.get('observable_valves', ())) or unreadable
        if unreadable - approved or observable - approved:
            raise ValueError("emergency check valves must be within the approved range")
        if unreadable - observable:
            raise ValueError("an unreadable valve must also be observable")
        return EmergencyRepair(target, approved, self._budget(profile, 'observe_budget'),
                               self._budget(profile, 'close_budget'), tuple(scenarios),
                               observable, unreadable)

    @staticmethod
    def _budget(profile, key):
        value = profile.get(key, 0)
        if type(value) is not int or value < 0:
            raise ValueError(f"{key} must be a non-negative integer")
        return value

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
        if order in self._repairs:
            raise ValueError("emergency repair orders use close_valve, not full isolation")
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
    def repair_plan(self, order):
        """Read-only contingent plan built from the current field record."""
        record = self.order(order)
        run = self._require_repair(order)
        worlds = self._repair_worlds(run)
        planner = _RepairPlanner(self, record, run, worlds)
        root, guaranteed, alternatives = planner.solve()
        return RepairPlan(order, guaranteed, root, worlds, run.observes_left,
                          run.closes_left, tuple(alternatives))

    @synchronized
    def repair_status(self, order):
        run = self._require_repair(order)
        record = self.order(order)
        worlds = self._repair_worlds(run)
        entry = self._entry_permit(order, record, run, worlds) if record.status == 'active' else None
        return RepairStatus(order, run.profile.target, run.profile.approved, run.observes_left,
                            run.closes_left, tuple(run.observed), tuple(run.closed), worlds, entry)

    @synchronized
    def repair_observe(self, order, valve, actor):
        """Spend one check budget: read a valve, or record that it cannot be read."""
        record = self._require(order, 'approved', 'assigned', 'active')
        run = self._repairs[order]
        if valve not in run.profile.observable:
            raise ValueError("valve is not checkable under this emergency plan")
        if run.observes_left <= 0:
            raise ValueError("no valve checks remain on this order")
        run.observes_used += 1
        reading = dict(self._state.valve_positions).get(valve)
        if reading is None and valve not in run.profile.unreadable:
            run.observes_used -= 1
            raise ValueError("this valve is expected to give a reading")
        self.observe_valve(valve, reading, actor)
        return self.repair_status(order)

    @synchronized
    def close_valve(self, order, valve, actor, confirmed):
        """Close one approved valve; the action only takes effect when confirmed."""
        record = self._require(order, 'approved', 'assigned', 'active')
        run = self._require_repair(order)
        if type(confirmed) is not bool:
            raise ValueError("closure confirmation must be a boolean")
        if valve not in run.profile.approved:
            raise ValueError("valve is outside the approved emergency range")
        if run.closes_left <= 0:
            raise ValueError("no closure operations remain on this order")
        self._check_conflicts(record)
        projected = self._projected_state(frozenset(run.closed) | {valve})
        needs = self._check_temporary(record, projected)
        if not confirmed:
            raise ValueError("field closure was not confirmed; no isolation recorded")
        run.closes_used += 1
        run.closed.append(valve)
        self._state = projected
        if record.status != 'active':
            record = self._save(record, status='active', crew=record.crew or actor,
                                temporary_needs=tuple(sorted(needs.items())))
            for segment in sorted(record.segments):
                self._acceptances[order, segment] = Acceptance(order, segment)
        else:
            record = self._save(record, temporary_needs=tuple(sorted(needs.items())))
        self._review(f'emergency valve closed: {valve}', actor)
        return self.repair_status(order)

    @synchronized
    def repair_entry(self, order):
        record = self._require(order, 'active')
        run = self._require_repair(order)
        return self._entry_permit(order, record, run, self._repair_worlds(run))

    def _entry_permit(self, order, record, run, worlds):
        inlet = self.network.pipes[run.profile.target].inlet
        unsafe = [w for w in worlds if not self._world_safe(w, inlet)]
        if not unsafe:
            return EntryPermit(order, True, worlds)
        paths = []
        for world in unsafe:
            paths.extend(self._open_paths(world, inlet))
        unique = sorted(set(paths))
        reasons = tuple(f'source may still reach inlet {inlet} via {"->".join(path)}'
                        for path in unique) or (f'inlet {inlet} is not proven isolated',)
        return EntryPermit(order, False, worlds, reasons, tuple(unique))

    def _repair_worlds(self, run):
        return possible_worlds(self.network.valves, dict(self._state.valve_positions),
                               run.profile.scenarios, run.observed, frozenset(run.closed))

    def _world_safe(self, world, inlet):
        state = self.network.state(dict(world), self._state.cut_zones)
        open_pipes = self.network.open_pipes(state)
        reached = self.network.reachable((s.node for s in self.network.sources.values()), open_pipes)
        return inlet not in reached

    def _open_paths(self, world, inlet):
        state = self.network.state(dict(world), self._state.cut_zones)
        open_pipes = self.network.open_pipes(state)
        outgoing = defaultdict(list)
        for pipe in open_pipes:
            outgoing[pipe.inlet].append((pipe.outlet, pipe.id))
        starts = {s.node for s in self.network.sources.values()}
        pending = deque((node, ()) for node in starts)
        seen = set(starts)
        paths = []
        while pending:
            node, path = pending.popleft()
            if node == inlet:
                paths.append(path)
                continue
            for neighbor, pipe_id in outgoing[node]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    pending.append((neighbor, path + (pipe_id,)))
        return paths

    def _require_repair(self, order):
        try:
            return self._repairs[order]
        except KeyError:
            raise ValueError("work order has no emergency repair profile")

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
        for run in self._repairs.values():
            run.observed = [(v, p) for v, p in run.observed if v != valve]
            run.observed.append((valve, position))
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
        return self._temporary_gate(job, projected, job.status, dict(job.temporary_needs))

    def _temporary_gate(self, job, projected, status, base_needs):
        current = self.supply()
        needs = dict(base_needs)
        missing = {}
        for customer, supply in self.network.assess(projected).items():
            if not self.network.customers[customer].critical or supply.shortage <= current[customer].shortage:
                continue
            additional = supply.shortage if status == 'assigned' else (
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

    def _gate_close(self, job, run, valve, simulated_observed, simulated_closed, status):
        closed = simulated_closed | {valve}
        projected = self._projected_state(closed)
        needs = self._temporary_gate(job, projected, status,
                                     dict(job.temporary_needs))
        worlds = possible_worlds(self.network.valves, dict(self._state.valve_positions),
                                 run.profile.scenarios, simulated_observed, closed)
        return projected, needs, worlds

    def _projected_state(self, closed):
        positions = dict(self._state.valve_positions)
        positions.update(dict.fromkeys(closed, False))
        return self.network.state(positions, self._state.cut_zones)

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


class _RepairPlanner:
    """Read-only AND-OR search over valve checks and confirmed closures.

    A single reading may only eliminate worlds incompatible with it; the
    "no reading" outcome keeps every prior world. A closure counts only when
    field confirmation closes the valve. A permit requires the target inlet
    to be unreachable from every source in every surviving world.
    """

    def __init__(self, ops, job, run, worlds):
        self.ops = ops
        self.job = job
        self.run = run
        self.inlet = ops.network.pipes[run.profile.target].inlet
        self.memo = {}
        self.root_worlds = worlds

    def solve(self):
        root = self._node(self.root_worlds, tuple(self.run.observed), frozenset(self.run.closed),
                          self.run.observes_left, self.run.closes_left)
        alternatives = ()
        if root.kind == 'observe':
            immediate = self._guaranteed_close(
                self.root_worlds, tuple(self.run.observed), frozenset(self.run.closed),
                self.run.closes_left)
            if immediate:
                alternatives = (f'close {immediate} now and enter without a valve check',)
        return root, root.kind != 'blocked', alternatives

    def _guaranteed_close(self, worlds, observed, closed, closes_left):
        for valve in sorted(self.run.profile.approved):
            if closes_left <= 0 or all(dict(w).get(valve) is False for w in worlds):
                continue
            after = self._after_close(worlds, valve)
            if not self._safe(after):
                continue
            try:
                self.ops._gate_close(self.job, self.run, valve, observed,
                                     closed, self.job.status)
            except UnconfirmedSupply:
                continue
            return valve
        return None

    def _node(self, worlds, observed, closed, observes_left, closes_left):
        key = (worlds, observed, closed, observes_left, closes_left)
        if key in self.memo:
            return self.memo[key]
        if self._safe(worlds):
            node = PlanNode('permit', worlds, observes_left, closes_left,
                            f'all sources are isolated from inlet {self.inlet}; entry permitted')
            self.memo[key] = node
            return node
        observe_node = self._observe_node(worlds, observed, closed, observes_left, closes_left)
        close_node = self._close_node(worlds, observed, closed, observes_left, closes_left)
        if observe_node is not None:
            node = observe_node
        elif close_node is not None:
            node = close_node
        else:
            node = PlanNode('blocked', worlds, observes_left, closes_left,
                            'no guaranteed route to an entry permit remains',
                            blockers=self._blockers(worlds, observed, closed,
                                                    observes_left, closes_left))
        self.memo[key] = node
        return node

    def _observe_node(self, worlds, observed, closed, observes_left, closes_left):
        if observes_left <= 0:
            return None
        best = None
        for valve in sorted(self.run.profile.observable):
            outcomes = self._outcomes(worlds, valve)
            if len(outcomes) == 1:
                continue  # A check that cannot discriminate any world buys nothing.
            next_observed = tuple((v, p) for v, p in observed if v != valve)
            branches, guaranteed = [], True
            for reading in sorted(outcomes, key=lambda r: (r is not False, r is None, r)):
                child = self._node(outcomes[reading], next_observed + ((valve, reading),),
                                   closed, observes_left - 1, closes_left)
                branches.append(PlanBranch(reading, child))
                if child.kind == 'blocked':
                    guaranteed = False
            if not guaranteed:
                continue
            node = PlanNode('observe', worlds, observes_left, closes_left,
                            f'check valve {valve}', valve=valve, branches=tuple(branches))
            if best is None:
                best = node
        return best

    def _close_node(self, worlds, observed, closed, observes_left, closes_left):
        if closes_left <= 0:
            return None
        best = None
        for valve in sorted(self.run.profile.approved):
            if all(dict(w).get(valve) is False for w in worlds):
                continue  # Already confirmed/necessarily closed in every world.
            after = self._after_close(worlds, valve)
            try:
                projected, _, _ = self.ops._gate_close(self.job, self.run, valve, observed,
                                                        closed, self.job.status)
            except UnconfirmedSupply as failure:
                continue
            child = self._node(after, observed, closed | {valve}, observes_left, closes_left - 1)
            if child.kind == 'blocked':
                continue
            node = PlanNode('close', worlds, observes_left, closes_left,
                            self._close_summary(valve, projected), valve=valve, child=child)
            if best is None:
                best = node
        return best

    def _blockers(self, worlds, observed, closed, observes_left, closes_left):
        reasons = []
        unread = sorted(v for v in self.run.profile.observable
                        if any(dict(w).get(v) is None for w in worlds))
        if observes_left <= 0 and unread:
            reasons.append(f'valve checks exhausted; {", ".join(unread)} remain unconfirmed')
        if closes_left <= 0:
            reasons.append('no confirmed closures remain; an open path can still reach the inlet')
        for valve in sorted(self.run.profile.approved):
            if all(dict(w).get(valve) is False for w in worlds):
                continue
            try:
                self.ops._gate_close(self.job, self.run, valve, observed,
                                     closed, self.job.status)
            except UnconfirmedSupply as failure:
                reasons.append(f'{valve}: missing temporary supply {failure.missing}')
        if not reasons:
            reasons.append('each remaining closure leaves at least one world with a live inlet path')
        return tuple(reasons)

    def _outcomes(self, worlds, valve):
        """Possible readings of one check, including a failed reading.

        A concrete reading keeps only worlds compatible with it. A valve
        declared ``unreadable`` also carries a no-reading branch that keeps
        every prior world; other checkable valves are guaranteed to read.
        """
        outcomes = defaultdict(list)
        for world in worlds:
            position = dict(world).get(valve)
            if position is not None:
                outcomes[position].append(world)
        if valve in self.run.profile.unreadable:
            outcomes[None] = list(worlds)
        return {reading: tuple(group) for reading, group in outcomes.items()}

    @staticmethod
    def _after_close(worlds, valve):
        after = set()
        for world in worlds:
            positions = dict(world)
            positions[valve] = False
            after.add(frozenset(positions.items()))
        return tuple(sorted(after, key=lambda w: tuple(sorted(w))))

    def _safe(self, worlds):
        return all(self.ops._world_safe(world, self.inlet) for world in worlds)

    def _close_summary(self, valve, projected):
        shortages = {c: s.shortage for c, s in self.ops.network.assess(projected).items()
                     if self.ops.network.customers[c].critical and s.shortage}
        impact = ', '.join(f'{c} short {amount}' for c, amount in sorted(shortages.items()))
        return f'close valve {valve} (field confirmation required)' + (f'; {impact}' if impact else '')
