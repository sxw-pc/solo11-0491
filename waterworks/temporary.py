"""Backup stock, dispatch handoffs, and water reconciliation."""

from collections import defaultdict
from dataclasses import dataclass, replace

from .network import quantity

DELIVERY = 'delivery'
RETURN = 'return'

_KINDS = {
    DELIVERY: DELIVERY, '实交': DELIVERY,
    RETURN: RETURN, '退水': RETURN,
}


def _kind(value):
    try:
        return _KINDS[value]
    except (KeyError, TypeError):
        raise ValueError("slip must record a delivery or a return") from None


@dataclass(frozen=True)
class BackupStock:
    source: str
    quantity: int


@dataclass(frozen=True)
class Reservation:
    id: str
    order: str
    customer: str
    source: str
    reserved: int
    confirmed: bool = False
    handed_to: str | None = None
    delivered: int = 0
    returned: int = 0
    settled: bool = False
    reconciled: bool = False


@dataclass(frozen=True)
class Slip:
    """A recovered delivery or return slip and its surviving candidate numbers."""

    id: str
    kind: str
    amount: int
    candidates: tuple[str, ...]
    barrel: str | None = None
    stocked: bool = False


@dataclass(frozen=True)
class Batch:
    """A receiving reconciliation batch; evidence accumulates on its slips."""

    id: str
    crew: str
    orders: tuple[str, ...]
    reservations: tuple[str, ...]
    slips: tuple[Slip, ...]
    accepted: bool = False


def _slip(value):
    """Accept a Slip, a mapping, or an (id, kind, amount, candidates[, barrel]) tuple."""
    try:
        if isinstance(value, Slip):
            fields = (value.id, value.kind, value.amount, value.candidates, value.barrel)
        elif isinstance(value, dict):
            fields = (value['id'], value['kind'], value['amount'], value['candidates'],
                      value.get('barrel'))
        else:
            fields = tuple(value)
            if len(fields) == 4:
                fields += (None,)
            elif len(fields) != 5:
                raise ValueError
        ident, kind, amount, candidates, barrel = fields
    except (KeyError, TypeError):
        raise ValueError("incomplete reconciliation slip") from None
    if isinstance(candidates, str):
        candidates = (candidates,)
    return ident, _kind(kind), amount, tuple(candidates), barrel


def _variants(records, slips):
    """Enumerate every wholly-single-reservation assignment within capacity."""
    capacity = {rid: record.reserved - record.delivered - record.returned
                for rid, record in records.items()}
    found = []

    def walk(index, chosen, used):
        if index == len(slips):
            found.append(tuple(chosen))
            return
        slip = slips[index]
        for rid in slip.candidates:
            if used[rid] + slip.amount > capacity[rid]:
                continue
            used[rid] += slip.amount
            chosen.append(rid)
            walk(index + 1, chosen, used)
            chosen.pop()
            used[rid] -= slip.amount

    walk(0, [], defaultdict(int))
    return found


def _contributions(records, slips, choice, reservation):
    delivered = returned = 0
    for slip, chosen in zip(slips, choice):
        if chosen != reservation:
            continue
        if slip.kind == DELIVERY:
            delivered += slip.amount
        else:
            returned += slip.amount
    return delivered, returned


def _pair(records, slips, choice, order, customer):
    delivered = returned = 0
    for slip, chosen in zip(slips, choice):
        record = records[chosen]
        if record.order != order or record.customer != customer:
            continue
        if slip.kind == DELIVERY:
            delivered += slip.amount
        else:
            returned += slip.amount
    return delivered, returned


def _determined(batch, records, slip):
    """The single reservation every matching assigns to this slip id, if any."""
    chosen = {choice[i] for choice in _variants(records, batch.slips)
              for i, s in enumerate(batch.slips) if s.id == slip}
    return next(iter(chosen)) if len(chosen) == 1 else None


class TemporarySupply:
    def __init__(self, stocks, customers):
        self._stock = {}
        self._customers = customers
        self._reservations = {}
        self._batches = {}
        self._slips = {}
        self._barrels = set()
        for stock in stocks:
            if not stock.source or stock.source in self._stock:
                raise ValueError("missing or duplicate backup source")
            self._stock[stock.source] = quantity(stock.quantity)

    def available(self, source):
        return self._stock[source]

    def for_order(self, order):
        return tuple(r for r in self._reservations.values() if r.order == order)

    def batch(self, batch):
        return self._batches[batch]

    def batches(self):
        return tuple(self._batches.values())

    def reservations(self):
        return tuple(self._reservations.values())

    def slip(self, slip):
        return self._slips[slip]

    def signed(self, batch=None):
        return tuple(s for s in self._slips.values()
                     if s.stocked and (batch is None or self._owned(batch, s.id)))

    def reserve(self, order, reservation, customer, source, amount):
        quantity(amount, 1)
        if not reservation or reservation in self._reservations:
            raise ValueError("missing or duplicate reservation identifier")
        if source not in self._customers[customer].permitted_sources:
            raise ValueError("backup source is not permitted for this customer")
        if source not in self._stock or self._stock[source] < amount:
            raise ValueError("insufficient backup stock")
        record = Reservation(reservation, order, customer, source, amount)
        self._stock[source] -= amount
        self._reservations[reservation] = record
        return record

    def confirm(self, reservation):
        record = self._reservations[reservation]
        if record.settled or record.returned == record.reserved:
            raise ValueError("reservation no longer holds backup water")
        return self._save(record, confirmed=True)

    def handoff(self, reservation, crew):
        record = self._reservations[reservation]
        if not record.confirmed or record.handed_to is not None or record.settled or record.returned == record.reserved or not crew:
            raise ValueError("handoff requires a confirmed, undispatched reservation and a crew")
        return self._save(record, handed_to=crew)

    def deliver(self, reservation, crew, amount):
        record = self._reservations[reservation]
        quantity(amount, 1)
        if record.reconciled:
            raise ValueError("reservation is under receiving reconciliation")
        if record.settled or not crew or crew != record.handed_to:
            raise ValueError("delivery requires the crew holding the reservation")
        if amount > record.reserved - record.delivered - record.returned:
            raise ValueError("delivery exceeds water remaining with the crew")
        return self._save(record, delivered=record.delivered + amount)

    def return_water(self, reservation, source, amount):
        record = self._reservations[reservation]
        quantity(amount, 1)
        if record.reconciled:
            raise ValueError("reservation is under receiving reconciliation")
        if record.settled or source != record.source:
            raise ValueError("return water to its original permitted stock")
        if amount > record.reserved - record.delivered - record.returned:
            raise ValueError("return exceeds unused water")
        self._stock[source] += amount
        return self._save(record, returned=record.returned + amount)

    def settle(self, reservation):
        record = self._reservations[reservation]
        if not self.can_settle(record.order, reservation):
            raise ValueError("reservation still has water to account for")
        return self._save(record, settled=True)

    def _save(self, record, **changes):
        updated = replace(record, **changes)
        self._reservations[record.id] = updated
        return updated

    # -- receiving reconciliation -------------------------------------------------

    def receive(self, batch, crew, orders, reservations, slips):
        """Accept a batch only if it still admits at least one complete matching."""
        if not batch or batch in self._batches:
            raise ValueError("missing or duplicate reconciliation batch")
        if not crew:
            raise ValueError("receiving reconciliation requires a crew")
        orders = tuple(orders)
        reservations = tuple(reservations)
        if not orders or len(set(orders)) != len(orders):
            raise ValueError("missing or duplicate work order in reconciliation batch")
        if not reservations or len(set(reservations)) != len(reservations):
            raise ValueError("missing or duplicate reservation in reconciliation batch")
        for rid in reservations:
            record = self._reservations.get(rid)
            if record is None:
                raise ValueError(f"unknown reservation {rid}")
            if record.order not in orders:
                raise ValueError("reservation belongs to another work order")
            if record.settled:
                raise ValueError(f"reservation {rid} is already settled")
            if record.reconciled:
                raise ValueError(f"reservation {rid} is already under reconciliation")
            if record.handed_to != crew:
                raise ValueError("reconciliation batch requires the crew holding the reservation")
        batch_slips, seen, barrels = [], set(), set()
        for value in slips:
            try:
                ident, kind, amount, candidates, barrel = _slip(value)
            except ValueError:
                raise ValueError("incomplete reconciliation slip") from None
            quantity(amount, 1)
            if not ident or ident in seen or ident in self._slips:
                raise ValueError("missing or duplicate reconciliation slip identifier")
            if not candidates:
                raise ValueError("slip has no candidate reservation")
            if len(set(candidates)) != len(candidates):
                raise ValueError("duplicate candidate reservation on slip")
            if not set(candidates) <= set(reservations):
                raise ValueError("slip candidate is outside this reconciliation batch")
            if kind == RETURN:
                barrel = barrel or ident
                if not barrel or barrel in barrels or barrel in self._barrels:
                    raise ValueError("return slips require distinct sealed barrels")
                barrels.add(barrel)
            seen.add(ident)
            batch_slips.append(Slip(ident, kind, amount, candidates, barrel))
        if not batch_slips:
            raise ValueError("reconciliation batch has no slips")
        record = Batch(batch, crew, orders, reservations, tuple(batch_slips), accepted=True)
        records = self._records(reservations)
        variants = _variants(records, record.slips)
        if not variants:
            raise ValueError("reconciliation batch has no consistent assignment")
        self._batches[batch] = record
        self._slips.update({slip.id: slip for slip in batch_slips})
        self._barrels.update(barrels)
        for rid in reservations:
            self._reservations[rid] = replace(self._reservations[rid], reconciled=True)
        self._stock_determined(batch, variants)
        return self._batches[batch]

    def sign_in(self, batch, slip, reservation, crew):
        """Explicitly sign a return barrel into stock once its work order is determined.

        Under the chosen receiving policy a barrel enters stock only after the
        batch matching pins it to one original reservation (and therefore one
        work order). This entry re-checks that and is idempotent for the same
        barrel, so a determined attribution cannot add stock twice.
        """
        record = self._batches.get(batch)
        if record is None or not record.accepted:
            raise ValueError(f"unknown reconciliation batch {batch}")
        if not crew or crew != record.crew:
            raise ValueError("sign-in requires the crew that delivered this batch")
        current = self._slips.get(slip)
        if current is None or not self._owned(batch, slip):
            raise ValueError(f"unknown reconciliation slip {slip}")
        if current.kind != RETURN:
            raise ValueError("only a return barrel can be signed in")
        if reservation not in current.candidates:
            raise ValueError("sign-in must stay within the surviving candidates")
        if current.stocked:
            if _determined(record, self._records(record.reservations), slip) == reservation:
                return current
            raise ValueError("barrel is already signed into another reservation")
        variants = _variants(self._records(record.reservations), record.slips)
        chosen = {choice[record.slips.index(current)] for choice in variants}
        if chosen != {reservation}:
            raise ValueError("barrel's original work order is not yet determined")
        self._stock[self._reservations[reservation].source] += current.amount
        stocked = replace(current, stocked=True)
        self._slips[slip] = stocked
        self._batches[batch] = replace(record, slips=tuple(stocked if s.id == slip else s
                                                          for s in record.slips))
        return stocked

    def assign(self, batch, slip, reservation):
        """Narrow a slip to one reservation from supplementary evidence."""
        return self.narrow(batch, slip, (reservation,))

    def lot(self, order, reservation):
        record = self._reservations[reservation]
        if record.order != order:
            raise ValueError("reservation belongs to another work order")
        return Lot(reservation, order, record.customer, record.delivered, record.returned,
                   max(0, record.reserved - record.delivered - record.returned), record.settled)

    def narrow(self, batch, slip, candidates):
        """Record supplementary evidence narrowing one accepted slip's candidates."""
        record = self._batches.get(batch)
        if record is None or not record.accepted:
            raise ValueError(f"unknown reconciliation batch {batch}")
        current = self._slips.get(slip)
        if current is None or current not in record.slips:
            raise ValueError(f"unknown reconciliation slip {slip}")
        if isinstance(candidates, str):
            candidates = (candidates,)
        candidates = tuple(candidates)
        if not candidates:
            raise ValueError("supplementary evidence removes every candidate")
        if len(set(candidates)) != len(candidates):
            raise ValueError("duplicate candidate reservation on slip")
        if not set(candidates) <= set(current.candidates):
            raise ValueError("supplementary evidence widens the candidate range")
        updated = replace(current, candidates=candidates)
        trial = replace(record, slips=tuple(updated if s.id == slip else s for s in record.slips))
        records = self._records(record.reservations)
        variants = _variants(records, trial.slips)
        if not variants:
            raise ValueError("supplementary evidence leaves no consistent assignment")
        for stocked in (s for s in record.slips if s.stocked):
            prior = _determined(record, records, stocked.id)
            if prior is None:
                continue
            index = next(i for i, s in enumerate(trial.slips) if s.id == stocked.id)
            if {choice[index] for choice in variants} != {prior}:
                raise ValueError("supplementary evidence would re-sign a stocked barrel")
        for rid in record.reservations:
            reservation = self._reservations[rid]
            if not reservation.settled:
                continue
            for choice in variants:
                delivered, returned = _contributions(records, trial.slips, choice, rid)
                if reservation.delivered + delivered + reservation.returned + returned != reservation.reserved:
                    raise ValueError("supplementary evidence unsettles a settled reservation")
        self._slips[slip] = updated
        self._batches[batch] = trial
        self._stock_determined(batch, variants)
        return self._slips[slip]

    # -- settlement -------------------------------------------------------------

    def account(self, order, customer):
        """Return (delivered, returned, outstanding, pending) for one order and customer.

        Numbers are only signed when every remaining matching yields the same
        delivery and return totals for that order and customer.
        """
        records = [r for r in self._reservations.values()
                   if r.order == order and r.customer == customer]
        delivered = sum(r.delivered for r in records)
        returned = sum(r.returned for r in records)
        reserved = sum(r.reserved for r in records)
        pending = False
        for batch in self._batches.values():
            if not batch.accepted or order not in batch.orders:
                continue
            state = self._records(batch.reservations)
            variants = _variants(state, batch.slips)
            pairs = {_pair(state, batch.slips, choice, order, customer) for choice in variants}
            if len(pairs) != 1:
                pending = True
                break
            pair = next(iter(pairs))
            delivered += pair[0]
            returned += pair[1]
        if pending:
            return 0, 0, 0, True
        outstanding = max(0, reserved - delivered - returned)
        return delivered, returned, outstanding, False

    def can_settle(self, order, reservation):
        """A reservation may settle only when every matching accounts for it fully."""
        record = self._reservations[reservation]
        if record.settled or record.order != order:
            return False
        if not record.reconciled:
            return record.delivered + record.returned == record.reserved
        batch = next((b for b in self._batches.values()
                      if reservation in b.reservations), None)
        if batch is None:
            return False
        state = self._records(batch.reservations)
        variants = _variants(state, batch.slips)
        return all(record.delivered + _contributions(state, batch.slips, choice, reservation)[0]
                   + record.returned + _contributions(state, batch.slips, choice, reservation)[1]
                   == record.reserved
                   for choice in variants)

    # -- internals --------------------------------------------------------------

    def _records(self, reservations):
        return {rid: self._reservations[rid] for rid in reservations}

    def _owned(self, batch, slip):
        record = self._batches.get(batch)
        return record is not None and any(s.id == slip for s in record.slips)

    def _stock_determined(self, batch, variants):
        """Sign return barrels into their source once every matching agrees on it.

        The chosen receiving policy waits for the original work order: a barrel is
        stocked only when the batch matching pins it to one reservation, so every
        available unit can still be traced back to the order that accounts for it.
        """
        record = self._batches[batch]
        records = self._records(record.reservations)
        for index, slip in enumerate(record.slips):
            if slip.kind != RETURN or slip.stocked:
                continue
            if len({choice[index] for choice in variants}) != 1:
                continue
            reservation = next(iter({choice[index] for choice in variants}))
            self._stock[self._reservations[reservation].source] += slip.amount
            stocked = replace(slip, stocked=True)
            record = replace(record, slips=tuple(stocked if s.id == slip.id else s
                                                 for s in record.slips))
            self._slips[slip.id] = stocked
        self._batches[batch] = record
