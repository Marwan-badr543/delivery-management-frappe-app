"""Car routes: the pure maths (no database, no network, so it is easy to test).

Ported from showsatallite_v2 (``pickup_planner.py`` and the gap scoring of
``delivery_time_suggestion.py``), with the same numbers and rules. All times are minutes
since midnight; all drive times are minutes.

A car's day is a chain of stops joined by **routes** (gaps). A new stop P is tried inside a
gap A -> B:

    single stop:      A ──▶ P ──▶ B
    load before P:    A ──▶ S (load) ──▶ P ──▶ B        S = a store, or the workshop
    drop after P:     A ──▶ P ──▶ W (unload) ──▶ B      W = the workshop (a ticket pickup)

Units a stop changes (``units`` = what the car carries on a route):

* **delivery** loaded at the main store in the morning: every earlier route and A -> P carry it;
* **pickup** (a goods return, back to the main store): P -> B and every later route carry it;
* a **pair** (load before / drop after): only the leg between the two stops carries it, and
  nothing else may be booked inside that leg.
"""

from __future__ import annotations

from dataclasses import dataclass

STEP_MINUTES = 15  # suggestions are rounded up to 15 minutes


@dataclass(frozen=True)
class Gap:
	"""One free gap A -> B of a car."""

	start: int  # the car leaves A
	end: int  # the car must be at B
	units: int  # units the car carries on A -> B
	travel: int  # drive minutes A -> B (what the car drives anyway)


@dataclass(frozen=True)
class Legs:
	"""Drive minutes of the three new routes through one store (load before P)."""

	to_store: float  # A -> S
	to_order: float  # S -> P
	to_next: float  # P -> B


@dataclass(frozen=True)
class LoadPlan:
	"""How a car fits store S + stop P into a gap. P can be reached anywhere in [earliest, latest]."""

	store: str
	at_store: int  # the car arrives at S (and starts loading)
	leave_store: int  # loading done, the car leaves S
	earliest: int
	latest: int
	cost: float  # extra driving minutes compared with A -> B


@dataclass(frozen=True)
class DropPlan:
	"""How a car fits stop P + the workshop W (unload) into a gap."""

	earliest: int
	latest: int
	cost: float


def minutes(t) -> int:
	"""A ``datetime.time`` / ``timedelta`` / "HH:MM[:SS]" as minutes since midnight."""
	if t is None:
		return 0
	if hasattr(t, "total_seconds"):
		return int(t.total_seconds() // 60)
	if hasattr(t, "hour"):
		return t.hour * 60 + t.minute
	h, m = str(t).split(":")[:2]
	return int(h) * 60 + int(m)


def hhmm(m: float) -> str:
	m = int(m)
	return f"{m // 60:02d}:{m % 60:02d}"


def round_up(m: float) -> int:
	"""Round UP to 15 minutes, so we never promise earlier than the car can arrive."""
	return -(-int(m) // STEP_MINUTES) * STEP_MINUTES


# ---------------------------------------------------------------------------
# Is the car out? Which part of a gap is still ahead?
# ---------------------------------------------------------------------------


def is_car_out(is_today: bool, now: int, shift_start: int, has_stops: bool) -> bool:
	"""Out of the main store: only today, once its shift started AND it has stops. An empty car
	stays at the main store even after its shift started."""
	return is_today and now >= shift_start and has_stops


def from_now(gap: Gap, now: int) -> Gap | None:
	"""The part of the gap still ahead: None when it is over, the gap itself when it starts
	later, else from now until the car must be at B."""
	if gap.end <= now:
		return None
	if gap.start >= now:
		return gap
	return Gap(start=now, end=gap.end, units=gap.units, travel=gap.travel)


# ---------------------------------------------------------------------------
# Room in the car
# ---------------------------------------------------------------------------


def has_room(gap: Gap, units: int, max_units: int) -> bool:
	"""A pair carries the goods only inside the gap: only this gap's load matters."""
	return gap.units + units <= max_units


def has_room_all(loads: list[int], units: int, max_units: int) -> bool:
	"""Every route the new goods ride (a main-store load: this gap and every earlier one; a
	pickup: this gap and every later one) stays within the car's limit."""
	return all(load + units <= max_units for load in loads)


# ---------------------------------------------------------------------------
# Blocked periods
# ---------------------------------------------------------------------------


def skip_blocked(arrive: float, service: int, latest: float, blocked: list[tuple[int, int]]) -> float | None:
	"""Move the visit past every blocked period it overlaps (sorted by start); None if it no
	longer fits."""
	for start, end in blocked:
		if arrive < end and arrive + service > start:
			arrive = end
	return arrive if arrive <= latest else None


def overlaps_blocked(arrive: int, service: int, blocked: list[tuple[int, int]]) -> bool:
	return any(arrive < end and arrive + service > start for start, end in blocked)


def _finish(arrive: float, service: int, latest: float, blocked) -> int | None:
	"""After any blocked period, rounded UP to 15 minutes, still in time."""
	arrive = skip_blocked(arrive, service, latest, blocked)
	if arrive is None:
		return None
	arrive = round_up(arrive)
	return arrive if arrive <= latest else None


# ---------------------------------------------------------------------------
# Single stop: A -> P -> B
# ---------------------------------------------------------------------------


def evaluate_single(gap: Gap, to_p: float, from_p: float, service: int, not_before: int, far: int,
		blocked, empty_car: bool) -> tuple[int, float] | None:
	"""(arrival, cost) of P inside A -> B, or None if it does not fit (v2 ``_evaluate_route``)."""
	if to_p + service + from_p > gap.end - gap.start:
		return None
	earliest = max(gap.start + to_p, not_before)
	latest = gap.end - from_p - service
	if earliest > latest:
		return None
	if empty_car:
		# The whole shift is free: the farther the stop from the store, the closer to the middle of
		# the shift (0 = start, 1 = middle), so the car can serve others on the way out and back.
		ratio = min(to_p / far, 1) if far > 0 else 1
		arrive = earliest + ratio * ((earliest + latest) / 2 - earliest)
		cost = to_p + from_p  # the full round trip
	else:
		arrive = earliest  # as early as possible; cost = the detour only
		cost = to_p + from_p - gap.travel
	arrive = _finish(arrive, service, latest, blocked)
	return None if arrive is None else (arrive, cost)


def single_fits(gap: Gap, arrive: int, service: int, to_p: float, from_p: float) -> str | None:
	"""Why the car cannot be at P at ``arrive`` (None = it can)."""
	if arrive < gap.start + round(to_p):
		return f"the car cannot reach the place by {hhmm(arrive)} ({round(to_p)} min drive from its previous stop)"
	if arrive + service + round(from_p) > gap.end:
		return f"the car cannot reach its next stop by {hhmm(gap.end)} ({service} min here + {round(from_p)} min drive)"
	return None


# ---------------------------------------------------------------------------
# Load before P: A -> S (load) -> P -> B
# ---------------------------------------------------------------------------


def load_plan(gap: Gap, store: str, legs: Legs, loading: int, service: int, not_before: int) -> LoadPlan | None:
	"""leave A ─ drive ▶ S ─ load ─ drive ▶ P ─ service ─ drive ▶ B (on time)."""
	at_store = gap.start + round(legs.to_store)
	leave_store = at_store + loading
	earliest = max(leave_store + round(legs.to_order), not_before)
	latest = gap.end - round(legs.to_next) - service
	if earliest > latest:
		return None
	cost = legs.to_store + legs.to_order + legs.to_next - gap.travel
	return LoadPlan(store, at_store, leave_store, earliest, latest, cost)


def best_load_plan(gap: Gap, legs_by_store: dict[str, Legs], loading: int, service: int, not_before: int,
		main_store: str | None = None, arrive: int | None = None) -> LoadPlan | None:
	"""The cheapest store (least extra driving); on a tie the main store wins. ``arrive`` given:
	only stores that let the car be at P at exactly that time."""
	plans = [p for store, legs in legs_by_store.items()
		if (p := load_plan(gap, store, legs, loading, service, not_before))
		and (arrive is None or p.earliest <= arrive <= p.latest)]
	if not plans:
		return None
	return min(plans, key=lambda p: (p.cost, p.store != main_store))


def evaluate_load(gap: Gap, legs_by_store, loading, service, not_before, blocked, main_store=None):
	"""(plan, arrival) of the best store load, or None (v2 ``_evaluate_pickup_route``)."""
	best = best_load_plan(gap, legs_by_store, loading, service, not_before, main_store)
	if best is None:
		return None
	arrive = _finish(best.earliest, service, best.latest, blocked)
	return None if arrive is None else (best, arrive)


# ---------------------------------------------------------------------------
# Drop after P: A -> P -> W (unload) -> B
# ---------------------------------------------------------------------------


def drop_plan(gap: Gap, to_p: float, to_drop: float, drop_to_next: float, unloading: int, service: int,
		not_before: int) -> DropPlan | None:
	"""leave A ─ drive ▶ P ─ service ─ drive ▶ W ─ unload ─ drive ▶ B (on time)."""
	earliest = max(gap.start + round(to_p), not_before)
	latest = gap.end - round(drop_to_next) - unloading - round(to_drop) - service
	if earliest > latest:
		return None
	return DropPlan(earliest, latest, to_p + to_drop + drop_to_next - gap.travel)


def evaluate_drop(gap: Gap, to_p, to_drop, drop_to_next, unloading, service, not_before, blocked):
	plan = drop_plan(gap, to_p, to_drop, drop_to_next, unloading, service, not_before)
	if plan is None:
		return None
	arrive = _finish(plan.earliest, service, plan.latest, blocked)
	return None if arrive is None else (plan, arrive)
