"""Coordinate work orders, field acceptance, and event settlement."""

from dataclasses import dataclass, replace
from functools import wraps
from threading import RLock

from .temporary import TemporarySupply


WITHDRAWAL = 'withdrawal'
RECOVERY = 'recovery'

RETAINED = 'retained'
UNVERIFIABLE = 'unverifiable'
NO_FLIP = 'no-flip'
NEVER_FLIPPED = 'never-flipped'

CONFIRMED = 'confirmed'
REJECTED = 'rejected'

PAIR_PREFERENCE = 'pair'
WITHDRAWAL_PREFERENCE = 'withdrawal'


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
class RetentionPolicy:
    """Optional cap on complete flip credentials kept per work order.

    ``preference`` selects which complete credentials survive eviction:
    ``pair`` keeps the latest withdrawal together with its matching recovery;
    ``withdrawal`` keeps withdrawal notifications before recovery notifications.
    A segment's most recent withdrawal is never evicted.
    """
    limit: int
    preference: str = PAIR_PREFERENCE

    def __post_init__(self):
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("retention limit must be a positive integer")
        if self.preference not in (PAIR_PREFERENCE, WITHDRAWAL_PREFERENCE):
            raise ValueError("retention preference must be 'pair' or 'withdrawal'")


@dataclass(frozen=True)
class FlipCredential:
    """Complete evidence of one acceptance flip captured on a successful action."""
    order: str
    segment: str
    sequence: int
    action: str
    actor: str
    kind: str
    restored: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class RetentionSummary:
    """Fixed-size per-segment view, independent of the number of observations."""
    order: str
    segment: str
    withdrawals: int
    recoveries: int
    evicted_credentials: int
    retained_credentials: int
    retained_kinds: tuple[str, ...]
    covered_from_sequence: int | None
    covered_through_sequence: int | None
    current_restored: bool
    current_reasons: tuple[str, ...]

    @property
    def gap(self):
        return self.evicted_credentials > 0

    @property
    def never_flipped(self):
        return self.withdrawals == 0 and self.recoveries == 0


@dataclass(frozen=True)
class FlipLookup:
    order: str
    segment: str
    sequence: int | None
    status: str
    kind: str | None = None
    credential: FlipCredential | None = None


@dataclass(frozen=True)
class CycleCheck:
    order: str
    segment: str
    withdrawal_sequence: int
    recovery_sequence: int
    status: str
    credential: FlipCredential | None = None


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
    def __init__(self, network, state, stocks=(), retention=None):
        if retention is not None and not isinstance(retention, RetentionPolicy):
            raise ValueError("retention must be a RetentionPolicy")
        self.network = network
        self._state = network.state(state.valve_positions, state.cut_zones)
        self._orders = {}
        self._acceptances = {}
        self._reviews = []
        self._temporary = TemporarySupply(stocks, network.customers)
        self._lock = RLock()
        self.retention = retention
        self._sequence = 0
        # order -> segment -> [last restored verdict, accepted at least once];
        # a missing key means no verdict has been produced yet. First-time
        # acceptance is not a flip, so it never costs a credential.
        self._last_verdict = {}
        self._ledger = _RetentionLedger(retention) if retention is not None else None

    @property
    @synchronized
    def state(self):
        return self._state

    @property
    @synchronized
    def action_sequence(self):
        """Sequence number of the last successful settlement, shared by all orders."""
        return self._sequence

    @property
    def retention_limited(self):
        return self._ledger is not None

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
        if self._ledger is not None:
            # Limited instances do not retain per-observation review rows;
            # flip history is available through the flip queries below.
            return ()
        return tuple(r for r in self._reviews if r.acceptance.order == order)

    @synchronized
    def flip_credentials(self, order, segment=None):
        """Complete retained flip credentials, ordered by action sequence."""
        self._require_retention(order)
        return self._ledger.credentials(order, segment)

    @synchronized
    def retention_summary(self, order, segment):
        """Fixed-size flip statistics and coverage for one segment."""
        self._require_retention(order)
        self.acceptance(order, segment)
        return self._ledger.summary(order, segment)

    @synchronized
    def lookup_flip(self, order, segment, sequence, kind=None):
        """Check one withdrawal/recovery at a given action sequence.

        Returns RETAINED with the full credential, UNVERIFIABLE when history
        beyond the retained coverage is queried, and NEVER_FLIPPED / NO_FLIP
        when the segment or the requested kind never produced a flip.
        """
        self._require_retention(order)
        current = self.acceptance(order, segment)
        summary = self._ledger.summary(order, segment)
        if summary.never_flipped:
            return FlipLookup(order, segment, sequence, NEVER_FLIPPED, kind)
        for credential in self._ledger.credentials(order, segment):
            if credential.sequence == sequence and (kind is None or credential.kind == kind):
                return FlipLookup(order, segment, sequence, RETAINED, credential.kind, credential)
        # NO_FLIP only when the segment has never produced this kind of flip;
        # a sequence whose credential was evicted (or carried another kind)
        # cannot be proven and stays unverifiable.
        if kind is not None and (kind == WITHDRAWAL and summary.withdrawals == 0
                                 or kind == RECOVERY and summary.recoveries == 0):
            return FlipLookup(order, segment, sequence, NO_FLIP, kind)
        return FlipLookup(order, segment, sequence, UNVERIFIABLE, kind)

    @synchronized
    def same_cycle(self, order, segment, withdrawal_sequence, recovery_sequence):
        """Whether one withdrawal and one recovery belong to the same withdrawal
        to recovery process. Evicted history yields UNVERIFIABLE rather than a guess."""
        self._require_retention(order)
        summary = self._ledger.summary(order, segment)
        if summary.never_flipped:
            return CycleCheck(order, segment, withdrawal_sequence, recovery_sequence, NEVER_FLIPPED)
        retained = {c.sequence: c for c in self._ledger.credentials(order, segment)}
        withdrawal = retained.get(withdrawal_sequence)
        recovery = retained.get(recovery_sequence)
        if withdrawal is None or recovery is None:
            return CycleCheck(order, segment, withdrawal_sequence, recovery_sequence, UNVERIFIABLE)
        if withdrawal.kind != WITHDRAWAL or recovery.kind != RECOVERY:
            return CycleCheck(order, segment, withdrawal_sequence, recovery_sequence, NO_FLIP)
        # Ordinals are reconstructed per segment from lifetime counters and
        # the retained ordering, so an evicted event between the two cannot be
        # mistaken for adjacency.
        segment_events = [c for c in retained.values() if c.segment == segment]
        evicted_withdrawals = summary.withdrawals - sum(
            1 for c in segment_events if c.kind == WITHDRAWAL)
        evicted_recoveries = summary.recoveries - sum(
            1 for c in segment_events if c.kind == RECOVERY)
        w_ordinal = r_ordinal = None
        for credential in sorted(segment_events, key=lambda c: c.sequence):
            if credential.kind == WITHDRAWAL:
                evicted_withdrawals += 1
                if credential.sequence == withdrawal_sequence:
                    w_ordinal = evicted_withdrawals
            else:
                evicted_recoveries += 1
                if credential.sequence == recovery_sequence:
                    r_ordinal = evicted_recoveries
        status = CONFIRMED if w_ordinal == r_ordinal else REJECTED
        return CycleCheck(order, segment, withdrawal_sequence, recovery_sequence, status,
                          recovery if status == CONFIRMED else None)

    def _require_retention(self, order):
        self.order(order)
        if self._ledger is None:
            raise ValueError("this instance keeps full review rows; use reviews()")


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
        """Settle every active order's acceptance after one successful action.

        Runs only after all business validation has passed, so rejected actions
        neither advance the action sequence nor leave successful traces.
        """
        self._sequence += 1
        sequence = self._sequence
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
            if self._ledger is None:
                self._reviews.append(Review(action, actor, updated))
            self._capture_flip(updated, action, actor, sequence)

    def _capture_flip(self, acceptance, action, actor, sequence):
        if self._ledger is None:
            return
        order, segment = acceptance.order, acceptance.segment
        seen = self._last_verdict.setdefault(order, {})
        state = seen.get(segment)
        if state is None:
            state = [acceptance.restored, acceptance.restored]
            seen[segment] = state
        previous, accepted_once = state
        state[0] = acceptance.restored
        state[1] = accepted_once or acceptance.restored
        if not accepted_once or previous is acceptance.restored:
            # Initial acceptance and unchanged repeated observations leave no
            # flip credential; the live verdict stays in the acceptance record.
            self._ledger.touch(order, segment, acceptance)
            return
        kind = WITHDRAWAL if previous and not acceptance.restored else RECOVERY
        credential = FlipCredential(order, segment, sequence, action, actor, kind,
                                    acceptance.restored, acceptance.reasons)
        self._ledger.add(order, segment, acceptance, credential)


@dataclass
class _SegmentSummary:
    withdrawals: int = 0
    recoveries: int = 0
    evicted: int = 0
    current_restored: bool = False
    current_reasons: tuple[str, ...] = ()


class _RetentionLedger:
    """Per-order bounded storage of complete flip credentials.

    The only retained structures are bounded credential lists (capped by the
    order's limit) plus one fixed-size summary per flipped segment. Evicted
    credentials exist nowhere else: no replayable action log is kept.
    """

    def __init__(self, policy):
        self.policy = policy
        self._credentials = {}
        self._summaries = {}

    def _box(self, order):
        return self._credentials.setdefault(order, [])

    def _summary(self, order, segment):
        return self._summaries.setdefault((order, segment), _SegmentSummary())

    def touch(self, order, segment, acceptance):
        summary = self._summary(order, segment)
        summary.current_restored = acceptance.restored
        summary.current_reasons = acceptance.reasons

    def add(self, order, segment, acceptance, credential):
        box = self._box(order)
        summary = self._summary(order, segment)
        box.append(credential)
        if credential.kind == WITHDRAWAL:
            summary.withdrawals += 1
        else:
            summary.recoveries += 1
        summary.current_restored = acceptance.restored
        summary.current_reasons = acceptance.reasons
        self._enforce(order)

    def _enforce(self, order):
        box = self._box(order)
        while len(box) > self.policy.limit:
            victim = self._victim(box)
            box.remove(victim)
            self._summaries[(victim.order, victim.segment)].evicted += 1

    def _victim(self, box):
        latest_withdrawal = {}
        for credential in box:
            if credential.kind == WITHDRAWAL:
                latest_withdrawal[credential.segment] = max(
                    latest_withdrawal.get(credential.segment, -1), credential.sequence)

        def protected(credential):
            # Every segment keeps its most recent withdrawal as far as the
            # order-wide limit permits.
            return (credential.kind == WITHDRAWAL
                    and credential.sequence == latest_withdrawal.get(credential.segment))

        candidates = [c for c in box if not protected(c)]
        if not candidates:
            candidates = list(box)
        if self.policy.preference == WITHDRAWAL_PREFERENCE:
            recoveries = [c for c in candidates if c.kind == RECOVERY]
            pool = recoveries or candidates
            return min(pool, key=lambda c: c.sequence)
        return min(candidates, key=lambda c: c.sequence)

    def credentials(self, order, segment=None):
        box = self._credentials.get(order, ())
        if segment is not None:
            box = (c for c in box if c.segment == segment)
        return tuple(sorted(box, key=lambda c: c.sequence))

    def summary(self, order, segment):
        raw = self._summaries.get((order, segment))
        retained = self.credentials(order, segment)
        if raw is None:
            current = None
            withdrawals = recoveries = evicted = 0
        else:
            current = raw
            withdrawals, recoveries, evicted = raw.withdrawals, raw.recoveries, raw.evicted
        segment_credentials = tuple(c for c in retained if c.segment == segment)
        if current is None:
            restored, reasons = False, ()
        else:
            restored, reasons = current.current_restored, current.current_reasons
        return RetentionSummary(
            order, segment, withdrawals, recoveries, evicted, len(segment_credentials),
            tuple(c.kind for c in segment_credentials),
            segment_credentials[0].sequence if segment_credentials else None,
            segment_credentials[-1].sequence if segment_credentials else None,
            restored, reasons)
