"""Car routes engine: suggest a time, book a stop, release it (a port of showsatallite_v2).

A car's day is a chain of **stops** (Car Stop) joined by **routes** (Car Route, a gap). The day
starts with the main store at the shift start and ends with it at the shift end. Booking stop P
in gap A -> B replaces that route by new ones (see ``planner`` for the shapes and the units).

What a stop needs (:class:`Need`):

* ``DELIVERY``: goods to the customer. Loaded at the main store in the morning, or, when the
  car is already out today (or full from the main store), at a store on the way (a Store
  Pickup stop before it). An order whose goods are reserved at a branch goes only on a car
  that is out and loads there.
* ``PICKUP``: goods from the customer back to the main store (a goods return).
* ``WORKSHOP_DROP``: a ticket pickup: the item goes from the customer to the workshop (a
  Workshop stop right after it).
* ``WORKSHOP_LOAD``: a ticket return: the item is loaded at the workshop (a Workshop stop right
  before it).

Consistency
-----------
* Suggestions only read: nothing is written, nothing is locked (``ensure_day`` runs only when
  booking).
* Booking is two steps. :func:`prepare` reads the gap and asks OSRM for the drive times
  *before* any lock; :func:`commit` locks the car (``SELECT ... FOR UPDATE`` on Delivery Car),
  reads its routes, stops and blocks again with locking reads (REPEATABLE READ would otherwise
  show the rows as they were when the request started), checks that the gap is still the one
  OSRM measured and every rule again, then writes. Two bookings of the same car wait for each
  other; the second sees the first and gets "no longer available".
* Lock order: an AC day (slots engine) first, then the car.
* The engine never commits: the document and its stop succeed or fail together.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime

from delivery_management.routes import cars as car_utils
from delivery_management.routes import osrm, stores
from delivery_management.routes import planner as pp
from delivery_management.slots.settings import get_settings

STOP = "Car Stop"
ROUTE = "Car Route"
BLOCK = "Car Blocked Time"

DELIVERY, PICKUP, WORKSHOP_DROP, WORKSHOP_LOAD = "delivery", "pickup", "workshop_drop", "workshop_load"
KINDS = (DELIVERY, PICKUP, WORKSHOP_DROP, WORKSHOP_LOAD)
TYPE_DEPOT, TYPE_DELIVERY, TYPE_PICKUP, TYPE_STORE, TYPE_WORKSHOP, TYPE_MANUAL = (
	"Depot", "Delivery", "Pickup", "Store Pickup", "Workshop", "Manual")
PLANNED, DONE, MISSED = "Planned", "Done", "Missed"
WORKSHOP_KEY = "__workshop__"  # the workshop in a legs table (not a Delivery Store)
VIRTUAL = "__new__"  # the store -> store gap of a car with no stop yet that day

LOAD_MAIN, LOAD_STORE = "main", "store"


class TimeUnavailable(frappe.ValidationError):
	pass


def _fail(reason: str):
	frappe.throw(_("This time is no longer available: {0}. Choose another time.").format(reason),
		TimeUnavailable, title=_("Time not available"))


@dataclass
class Need:
	"""What a new stop needs."""

	kind: str
	lat: float
	lng: float
	minutes: int  # at the customer
	units: int  # TV + AC units the car carries for it
	stop_type: str = TYPE_DELIVERY  # Delivery / Pickup / Manual
	items: list = field(default_factory=list)  # stock lines, to find the stores that have them
	store: str | None = None  # the store its goods are reserved at (fixed), or a manager's pick

	def __post_init__(self):
		if self.kind not in KINDS:
			frappe.throw(_("Unknown stop kind {0}").format(self.kind))
		self.lat, self.lng = stores.check_point(self.lat, self.lng, _("the customer"))
		self.minutes = max(cint(self.minutes), 0)
		self.units = max(cint(self.units), 0)


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def _now(now=None) -> datetime.datetime:
	return get_datetime(now) if now else now_datetime()


def _now_on(day, now=None) -> int:
	"""Now in minutes when ``day`` is today; 0 for another day (all its gaps are still ahead)."""
	now = _now(now)
	return pp.minutes(now.time()) if getdate(day) == now.date() else 0


def not_before(day, now=None) -> int:
	"""Earliest arrival: now + lead time today, 0 on a later day; a past day: never."""
	now = _now(now)
	day = getdate(day)
	if day > now.date():
		return 0
	if day < now.date():
		return 24 * 60
	return pp.minutes(now.time()) + round(flt(get_settings().slot_lead_time_hours) * 60)


# ---------------------------------------------------------------------------
# Reading a day
# ---------------------------------------------------------------------------

_ROUTE_COLS = "name, car, from_stop, to_stop, start_time, end_time, minutes_available, travel_minutes, units, is_pair_leg"
_STOP_COLS = ("name, car, stop_date, start_time, end_time, stop_type, state, reference_doctype, reference_name, "
	"purpose, units, minutes, latitude, longitude, store, serves_stop, title, address, note")


def _routes(day, car: str | None = None, lock: bool = False) -> list[frappe._dict]:
	sql = f"select {_ROUTE_COLS} from `tabCar Route` where route_date = %(d)s"
	if car:
		sql += " and car = %(c)s"
	sql += " order by car, start_time" + (" for update" if lock else "")
	rows = frappe.db.sql(sql, {"d": getdate(day), "c": car}, as_dict=True)
	for r in rows:
		r.start, r.end = pp.minutes(r.start_time), pp.minutes(r.end_time)
	return rows


def _stops_by_name(names, lock: bool = False) -> dict[str, frappe._dict]:
	names = [n for n in set(names) if n]
	if not names:
		return {}
	rows = frappe.db.sql(f"select {_STOP_COLS} from `tabCar Stop` where name in %(n)s"
		+ (" for update" if lock else ""), {"n": tuple(names)}, as_dict=True)
	return {r.name: r for r in rows}


def _blocks(day, car: str | None = None, lock: bool = False) -> dict[str, list[tuple[int, int]]]:
	sql = "select car, from_time, to_time from `tabCar Blocked Time` where block_date = %(d)s"
	if car:
		sql += " and car = %(c)s"
	sql += " order by from_time" + (" lock in share mode" if lock else "")
	out: dict[str, list] = {}
	for r in frappe.db.sql(sql, {"d": getdate(day), "c": car}, as_dict=True):
		out.setdefault(r.car, []).append((pp.minutes(r.from_time), pp.minutes(r.to_time)))
	return out


def _virtual_gap(car, day) -> frappe._dict:
	start, end = pp.minutes(car.shift_start), pp.minutes(car.shift_end)
	return frappe._dict(name=VIRTUAL, car=car.name, from_stop=VIRTUAL, to_stop=VIRTUAL, start=start, end=end,
		units=0, travel_minutes=0, is_pair_leg=0, minutes_available=end - start)


def _gap(r) -> pp.Gap:
	return pp.Gap(start=r.start, end=r.end, units=cint(r.units), travel=cint(r.travel_minutes))


def _point(stop, depot) -> tuple[float, float]:
	return (flt(stop.latitude), flt(stop.longitude)) if stop else (flt(depot.latitude), flt(depot.longitude))


def _earlier(routes, gap) -> list:
	return [r for r in routes if r.car == gap.car and r.name != gap.name and r.end <= gap.start]


def _later(routes, gap) -> list:
	return [r for r in routes if r.car == gap.car and r.name != gap.name and r.start >= gap.end]


def _cars_out(car_rows, routes_by_car, day, now=None) -> set[str]:
	now = _now(now)
	today = getdate(day) == now.date()
	minute = pp.minutes(now.time())
	return {c.name for c in car_rows
		if pp.is_car_out(today, minute, pp.minutes(c.shift_start), has_stops=len(routes_by_car.get(c.name, [])) > 1)}


def _how_it_loads(need: Need, gap, routes, car, out: bool, main_name: str, now_m: int,
		main_stocked: bool = True) -> str | None:
	"""DELIVERY only: where the car loads it (the v2 rule), or None when it can't take it.
	``main_stocked``: the main store can sell the goods (else they load at a store that can)."""
	limit = car_utils.max_units(car)
	if need.stop_type == TYPE_MANUAL:  # what it carries leaves the main store in the morning
		earlier = [cint(r.units) for r in _earlier(routes, gap)] + [cint(gap.units)]
		return LOAD_MAIN if not need.units or pp.has_room_all(earlier, need.units, limit) else None
	ahead = pp.from_now(_gap(gap), now_m)
	store_fits = ahead is not None and pp.has_room(ahead, need.units, limit)
	if out or not main_stocked or (need.store and need.store != main_name):
		# Case 1: out today, it loads on the way. Goods reserved at a branch are loaded there.
		return LOAD_STORE if store_fits else None
	if pp.has_room_all([cint(r.units) for r in _earlier(routes, gap)] + [cint(gap.units)], need.units, limit):
		return LOAD_MAIN  # Case 2: from the main store in the morning
	return LOAD_STORE if store_fits else None  # Case 2, full from the main store


def _fits_kind(need: Need, gap, routes, car, now_m: int) -> bool:
	limit = car_utils.max_units(car)
	if need.kind == PICKUP:
		return pp.has_room_all([cint(gap.units)] + [cint(r.units) for r in _later(routes, gap)], need.units, limit)
	ahead = pp.from_now(_gap(gap), now_m)
	return ahead is not None and pp.has_room(ahead, need.units, limit)


# ---------------------------------------------------------------------------
# Suggest (read only)
# ---------------------------------------------------------------------------


def suggest(day, need: Need, now=None, car: str | None = None) -> list[dict]:
	"""The best arrival times for ``need`` on ``day`` over every active car (or one car)."""
	day = getdate(day)
	settings = get_settings()
	depot = stores.main_store()
	car_rows = [c for c in car_utils.cars() if not car or c.name == car]
	all_routes = _routes(day)
	by_car: dict[str, list] = {}
	for r in all_routes:
		by_car.setdefault(r.car, []).append(r)
	out = _cars_out(car_rows, by_car, day, now)
	now_m = _now_on(day, now)
	earliest_ok = not_before(day, now)

	# The stores that can sell the goods (read once). Goods not chosen in a store yet (a new sale)
	# load in the morning at the main store only if it has them all.
	stocked = None
	if need.kind == DELIVERY and need.stop_type != TYPE_MANUAL and need.items:
		stocked = stores.stocked_stores(need.items, only=need.store)
	main_stocked = stocked is None or bool(need.store) or any(s.is_main for s in stocked)

	# Step 1: the gaps that can take it, and how each loads
	usable = []
	for c in car_rows:
		gaps = by_car.get(c.name) or [_virtual_gap(c, day)]
		for g in gaps:
			if cint(g.is_pair_leg) or g.end - g.start < need.minutes or g.end <= earliest_ok:
				continue
			if need.kind == DELIVERY:
				load = _how_it_loads(need, g, gaps, c, c.name in out, depot.name, now_m, main_stocked)
			else:
				load = need.kind if _fits_kind(need, g, gaps, c, now_m) else None
			if load:
				usable.append((c, g, gaps, load))
	if not usable:
		return []

	# Step 2: drive minutes between the new stop, every gap end and the stores (ONE OSRM call)
	load_places = _load_places(need, usable, depot, stocked)
	stop_rows = _stops_by_name([s for _c, g, _gs, _l in usable for s in (g.from_stop, g.to_stop) if s != VIRTUAL])
	points, index = _points(need, usable, stop_rows, depot, load_places)
	matrix = osrm.table(points)

	# Step 3: score every gap
	blocks = _blocks(day)
	options = []
	for c, g, gaps, load in usable:
		option = _score(need, c, g, gaps, load, matrix, index, stop_rows, load_places, blocks.get(c.name, []),
			earliest_ok, now_m, settings, depot)
		if option:
			options.append(option)

	# Step 4: cheapest first, then earliest; the same time may appear for another car or store
	options.sort(key=lambda o: (o["added_minutes"], o["arrive"]))
	best = options[: settings.suggestions_count]
	names = {s.name: s.store_name for s in stores.active_stores()}
	for o in best:
		if o["load_at"] == WORKSHOP_KEY:
			o["load_at_name"] = _("Workshop")
		elif o["load_at"]:  # a load on the way, the same day
			o["load_at_name"] = _("{0} (on the way)").format(names.get(o["load_at"]) or o["load_at"])
		elif need.kind == DELIVERY and need.units:  # with the morning load
			o["load_at_name"] = _("{0} (in the morning)").format(depot.store_name)
		else:
			o["load_at_name"] = None
		o["drop_at_name"] = _("Workshop") if o.get("drop_at") else None
	return best


def _load_places(need: Need, usable, depot, stocked=None) -> dict[str, tuple[float, float]]:
	"""Where a pair loads / unloads: the stores that have the goods (``stocked``: already read),
	or the workshop."""
	if need.kind in (WORKSHOP_DROP, WORKSHOP_LOAD):
		return {WORKSHOP_KEY: stores.workshop_point()}
	if need.kind == DELIVERY and any(load == LOAD_STORE for *_x, load in usable):
		if stocked is not None:
			rows = stocked
		else:
			rows = stores.stocked_stores(need.items, only=need.store) if need.items or need.store else stores.active_stores()
		return {s.name: (flt(s.latitude), flt(s.longitude)) for s in rows}
	return {}


def _points(need, usable, stop_rows, depot, load_places):
	points = [(need.lat, need.lng)]
	index = {"P": 0}
	for _c, g, _gs, _l in usable:
		for key in (g.from_stop, g.to_stop):
			if key not in index:
				index[key] = len(points)
				points.append(_point(stop_rows.get(key), depot))
	for key, point in load_places.items():
		index["L:" + key] = len(points)
		points.append(point)
	return points, index


def _score(need, car, g, gaps, load, m, index, stop_rows, load_places, blocked, earliest_ok, now_m, settings,
		depot) -> dict | None:
	a, b, p = index[g.from_stop], index[g.to_stop], index["P"]
	base = {"car": car.name, "car_name": car.car_name, "color": car.color, "from_stop": g.from_stop,
		"to_stop": g.to_stop, "kind": need.kind, "load_at": None, "drop_at": None}
	loading = settings.store_loading_minutes
	if load in (LOAD_MAIN, PICKUP):
		result = pp.evaluate_single(_gap(g), m[a][p], m[p][b], need.minutes, earliest_ok, settings.far_order_minutes,
			blocked, empty_car=len(gaps) == 1)
		if not result:
			return None
		arrive, cost = result
		return {**base, "arrive": pp.hhmm(arrive), "added_minutes": round(cost),
			"travel_to": round(m[a][p]), "travel_from": round(m[p][b])}
	ahead = pp.from_now(_gap(g), now_m)
	if ahead is None:
		return None
	if load in (LOAD_STORE, WORKSHOP_LOAD):
		legs = {key: pp.Legs(m[a][index["L:" + key]], m[index["L:" + key]][p], m[p][b]) for key in load_places}
		result = pp.evaluate_load(ahead, legs, loading, need.minutes, earliest_ok, blocked, main_store=depot.name)
		if not result:
			return None
		plan, arrive = result
		chosen = legs[plan.store]
		return {**base, "arrive": pp.hhmm(arrive), "added_minutes": round(plan.cost), "load_at": plan.store,
			"travel_to": round(chosen.to_store + chosen.to_order), "travel_from": round(chosen.to_next)}
	# WORKSHOP_DROP
	w = index["L:" + WORKSHOP_KEY]
	result = pp.evaluate_drop(ahead, m[a][p], m[p][w], m[w][b], loading, need.minutes, earliest_ok, blocked)
	if not result:
		return None
	plan, arrive = result
	return {**base, "arrive": pp.hhmm(arrive), "added_minutes": round(plan.cost), "drop_at": WORKSHOP_KEY,
		"travel_to": round(m[a][p]), "travel_from": round(m[p][w] + m[w][b])}


# ---------------------------------------------------------------------------
# Book: prepare (OSRM, no lock) then commit (locked, checked again, written)
# ---------------------------------------------------------------------------


@dataclass
class Prepared:
	car: str
	day: datetime.date
	arrive: int
	need: Need
	from_stop: str
	to_stop: str
	matrix: list
	index: dict
	load_places: dict
	load_at: str | None = None  # a store name or WORKSHOP_KEY (pairs that load before)


def find_gap(routes, arrive: int, car_row) -> frappe._dict:
	"""The car's gap that contains ``arrive`` (or its virtual store -> store gap)."""
	if not routes:
		gap = _virtual_gap(car_row, None)
		if gap.start <= arrive < gap.end:
			return gap
	for r in routes:
		if r.start <= arrive < r.end:
			return r
	_fail(_("the car has no free time at {0} (busy or outside its shift)").format(pp.hhmm(arrive)))


def prepare(car: str, day, arrive, need: Need, load_at: str | None = None) -> Prepared:
	"""Read the gap that holds ``arrive`` and ask OSRM for its drive times. No lock is taken."""
	day = getdate(day)
	arrive = pp.minutes(arrive)
	car_row = frappe.db.get_value(car_utils.CAR, car, car_utils.CAR_FIELDS, as_dict=True)
	if not car_row or not cint(car_row.is_active):
		_fail(_("the car {0} is not active").format(car))
	routes = _routes(day, car)
	gap = find_gap(routes, arrive, car_row)
	depot = stores.main_store()
	usable = [(car_row, gap, routes or [gap], LOAD_STORE if need.kind == DELIVERY else need.kind)]
	if need.kind == DELIVERY and load_at:
		# The store the customer picked: its stock is the caller's (reserved there before booking).
		places = {load_at: _store_point(load_at)}
	elif need.kind == DELIVERY and need.stop_type == TYPE_MANUAL:
		places = {}
	else:
		places = _load_places(need, usable, depot) if need.kind != PICKUP else {}
	stop_rows = _stops_by_name([s for s in (gap.from_stop, gap.to_stop) if s != VIRTUAL])
	points, index = _points(need, usable, stop_rows, depot, places)
	return Prepared(car, day, arrive, need, gap.from_stop, gap.to_stop, osrm.table(points), index, places, load_at)


def _store_point(store: str) -> tuple[float, float]:
	row = frappe.db.get_value(stores.STORE, {"name": store, "is_active": 1}, ["latitude", "longitude"], as_dict=True)
	if not row:
		_fail(_("the store {0} is not available for loading").format(store))
	return flt(row.latitude), flt(row.longitude)


def commit(prep: Prepared, reference: tuple[str, str] | None = None, info: dict | None = None,
		purpose: str | None = None, now=None) -> str:
	"""Lock the car, check everything again on fresh rows and write the stop. Returns the stop name."""
	need, day, arrive = prep.need, prep.day, prep.arrive
	car = frappe.db.sql(f"select {', '.join(car_utils.CAR_FIELDS)} from `tabDelivery Car` where name = %s for update",
		prep.car, as_dict=True)
	if not car or not cint(car[0].is_active):
		_fail(_("the car {0} is not active").format(prep.car))
	car = car[0]
	if reference:
		existing = planned_stop(*reference, purpose=purpose, lock=True)
		if existing:  # a retried request: the stop is already there
			return existing
	routes = _routes(day, car.name, lock=True)
	if prep.from_stop == VIRTUAL and routes:
		_fail(_("the car's day changed meanwhile"))
	gap = find_gap(routes, arrive, car)
	if (gap.from_stop, gap.to_stop) != (prep.from_stop, prep.to_stop):
		_fail(_("another stop was booked in this gap a moment ago"))
	if cint(gap.is_pair_leg):
		_fail(_("the car is taking another order from a store or the workshop to its customer at this time"))
	if arrive < not_before(day, now):
		_fail(_("{0} is too soon").format(pp.hhmm(arrive)))
	if arrive + need.minutes > gap.end:
		_fail(_("{0} + {1} min does not fit before the car's next stop").format(pp.hhmm(arrive), need.minutes))
	blocked = _blocks(day, car.name, lock=True).get(car.name, [])
	if pp.overlaps_blocked(arrive, need.minutes, blocked):
		_fail(_("{0} overlaps a blocked time of the car").format(pp.hhmm(arrive)))
	if gap.name == VIRTUAL:
		gap = ensure_day(car, day)
		routes = [gap]

	m, i = prep.matrix, prep.index
	a, b, p = i[prep.from_stop], i[prep.to_stop], i["P"]  # a new day: both are the main store (VIRTUAL)
	limit = car_utils.max_units(car)
	settings = get_settings()
	loading = settings.store_loading_minutes
	stop = _stop_values(car.name, day, arrive, need, reference, info, purpose)

	if need.kind == PICKUP or (need.kind == DELIVERY and prep.load_at is None and _main_fits(need, gap, routes, car,
			_cars_out([car], {car.name: routes}, day, now))):
		# Single stop: A -> P -> B
		reason = pp.single_fits(_gap(gap), arrive, need.minutes, m[a][p], m[p][b])
		if reason:
			_fail(reason)
		if need.kind == PICKUP:
			later = _later(routes, gap)
			if not pp.has_room_all([cint(gap.units)] + [cint(r.units) for r in later], need.units, limit):
				_fail(_("the car has no room after this stop (+{0} units, max {1})").format(need.units, limit))
			first_units, second_units, others = cint(gap.units), cint(gap.units) + need.units, later
		else:
			earlier = _earlier(routes, gap)
			first_units, second_units, others = cint(gap.units) + need.units, cint(gap.units), earlier
		name = _insert_stop(stop)
		_replace(gap, day, [(gap.from_stop, name, gap.start, arrive, first_units, m[a][p], 0),
			(name, gap.to_stop, arrive + need.minutes, gap.end, second_units, m[p][b], 0)])
		_add_units([r.name for r in others], need.units)
		return name

	ahead = pp.from_now(_gap(gap), _now_on(day, now))
	if ahead is None:
		_fail(_("this part of the day is already over"))
	if not pp.has_room(ahead, need.units, limit):
		_fail(_("the car has no room (+{0} units, max {1})").format(need.units, limit))

	if need.kind == WORKSHOP_DROP:
		w = i["L:" + WORKSHOP_KEY]
		plan = pp.drop_plan(ahead, m[a][p], m[p][w], m[w][b], loading, need.minutes, not_before(day, now))
		if not plan or not plan.earliest <= arrive <= plan.latest:
			_fail(_("the car cannot reach the customer by {0} and then the workshop and its next stop in time").format(
				pp.hhmm(arrive)))
		at_w = arrive + need.minutes + round(m[p][w])
		lat, lng = stores.workshop_point()
		name = _insert_stop(stop)
		drop = _insert_stop({**_partner(stop, TYPE_WORKSHOP, at_w, at_w + loading, lat, lng, name),
			"purpose": _("Unload at the workshop")})
		_replace(gap, day, [(gap.from_stop, name, gap.start, arrive, cint(gap.units), m[a][p], 0),
			(name, drop, arrive + need.minutes, at_w, cint(gap.units) + need.units, m[p][w], 1),
			(drop, gap.to_stop, at_w + loading, gap.end, cint(gap.units), m[w][b], 0)])
		return name

	# Load before P: a store (DELIVERY) or the workshop (WORKSHOP_LOAD)
	legs = {key: pp.Legs(m[a][i["L:" + key]], m[i["L:" + key]][p], m[p][b]) for key in prep.load_places}
	if prep.load_at:
		legs = {k: v for k, v in legs.items() if k == prep.load_at}
	if not legs:
		_fail(_("no store has these items in stock") if need.kind == DELIVERY else _("the workshop is not set"))
	main_name = frappe.db.get_value(stores.STORE, {"is_main": 1, "is_active": 1}, "name")
	plan = pp.best_load_plan(ahead, legs, loading, need.minutes, not_before(day, now), main_name, arrive=arrive)
	if plan is None:
		_fail(_("the car cannot load and reach the customer by {0}, then its next stop by {1}").format(
			pp.hhmm(arrive), pp.hhmm(gap.end)))
	if plan.store == WORKSHOP_KEY:
		lat, lng = stores.workshop_point()
		load_type, label, store = TYPE_WORKSHOP, _("Load at the workshop"), None
	else:
		lat, lng = _store_point(plan.store)
		load_type, label, store = TYPE_STORE, _("Load at {0}").format(plan.store), plan.store
	chosen = legs[plan.store]
	name = _insert_stop({**stop, "store": store})
	loader = _insert_stop({**_partner(stop, load_type, plan.at_store, plan.leave_store, lat, lng, name),
		"purpose": label, "store": store})
	_replace(gap, day, [(gap.from_stop, loader, gap.start, plan.at_store, cint(gap.units), chosen.to_store, 0),
		(loader, name, plan.leave_store, arrive, cint(gap.units) + need.units, chosen.to_order, 1),
		(name, gap.to_stop, arrive + need.minutes, gap.end, cint(gap.units), chosen.to_next, 0)])
	return name


def _main_fits(need, gap, routes, car, out: set) -> bool:
	"""DELIVERY: a single stop, loaded at the main store in the morning (not out, room on every
	earlier route). A manual stop is always a single stop: its units must fit from the morning."""
	limit = car_utils.max_units(car)
	if need.stop_type == TYPE_MANUAL:
		if need.units and not pp.has_room_all([cint(r.units) for r in _earlier(routes, gap)] + [cint(gap.units)],
				need.units, limit):
			_fail(_("the car has no room for {0} unit(s) (max {1})").format(need.units, limit))
		return True
	main_name = frappe.db.get_value(stores.STORE, {"is_main": 1, "is_active": 1}, "name")
	if car.name in out or (need.store and need.store != main_name):
		return False
	return pp.has_room_all([cint(r.units) for r in _earlier(routes, gap)] + [cint(gap.units)], need.units, limit)


def book(car: str, day, arrive, need: Need, reference=None, info=None, purpose=None, load_at=None, now=None) -> str:
	"""prepare + commit in one call (when nothing else happens in between)."""
	return commit(prepare(car, day, arrive, need, load_at), reference, info, purpose, now)


def check(car: str, day, arrive, need: Need, now=None) -> dict:
	"""Can this car take the stop at this time? Every booking check, nothing is written."""
	frappe.db.savepoint("dm_route_check")
	try:
		book(car, day, arrive, need, now=now)
	except TimeUnavailable as e:
		return {"ok": False, "reason": str(e)}
	finally:
		frappe.db.rollback(save_point="dm_route_check")
	return {"ok": True}


def ensure_day(car, day) -> frappe._dict:
	"""The car's first stop that day: store at the shift start -> store at the shift end (under its lock)."""
	depot = stores.main_store()
	start, end = pp.minutes(car.shift_start), pp.minutes(car.shift_end)
	base = {"car": car.name, "stop_date": day, "stop_type": TYPE_DEPOT, "state": PLANNED,
		"latitude": depot.latitude, "longitude": depot.longitude, "title": depot.store_name, "units": 0}
	first = _insert_stop({**base, "start_time": pp.hhmm(start), "end_time": pp.hhmm(start), "purpose": _("Shift start")})
	last = _insert_stop({**base, "start_time": pp.hhmm(end), "end_time": pp.hhmm(end), "purpose": _("Shift end")})
	name = _insert_route(car.name, day, first, last, start, end, 0, 0, 0)
	return frappe._dict(name=name, car=car.name, from_stop=first, to_stop=last, start=start, end=end, units=0,
		travel_minutes=0, is_pair_leg=0)


def _stop_values(car, day, arrive, need: Need, reference, info, purpose) -> dict:
	info = info or {}
	return {"car": car, "stop_date": day, "start_time": pp.hhmm(arrive), "end_time": pp.hhmm(arrive + need.minutes),
		"stop_type": need.stop_type, "state": PLANNED, "reference_doctype": reference[0] if reference else None,
		"reference_name": reference[1] if reference else None, "purpose": purpose, "units": need.units,
		"minutes": need.minutes, "latitude": need.lat, "longitude": need.lng, "title": info.get("title"),
		"address": info.get("address"), "note": info.get("note")}


def _partner(stop: dict, stop_type, start, end, lat, lng, serves) -> dict:
	return {"car": stop["car"], "stop_date": stop["stop_date"], "start_time": pp.hhmm(start), "end_time": pp.hhmm(end),
		"stop_type": stop_type, "state": PLANNED, "reference_doctype": stop["reference_doctype"],
		"reference_name": stop["reference_name"], "units": stop["units"], "minutes": end - start,
		"latitude": lat, "longitude": lng, "serves_stop": serves, "title": stop.get("title")}


def _insert_stop(values: dict) -> str:
	doc = frappe.get_doc({"doctype": STOP, **values})
	doc.db_insert()
	return doc.name


def _insert_route(car, day, a, b, start, end, units, travel, pair) -> str:
	doc = frappe.get_doc({"doctype": ROUTE, "car": car, "route_date": day, "from_stop": a, "to_stop": b,
		"start_time": pp.hhmm(start), "end_time": pp.hhmm(end), "minutes_available": end - start,
		"units": max(cint(units), 0), "travel_minutes": round(flt(travel)), "is_pair_leg": pair})
	doc.db_insert()
	return doc.name


def _replace(gap, day, legs: list[tuple]) -> None:
	"""Delete route ``gap`` and insert ``legs`` (from, to, start, end, units, travel, pair)."""
	frappe.db.sql("delete from `tabCar Route` where name = %s", gap.name)
	for a, b, start, end, units, travel, pair in legs:
		_insert_route(gap.car, day, a, b, start, end, units, travel, pair)


def _add_units(route_names: list[str], delta: int) -> None:
	if route_names and delta:
		frappe.db.sql("update `tabCar Route` set units = greatest(units + %s, 0) where name in %s",
			(delta, tuple(route_names)))


# ---------------------------------------------------------------------------
# Stops of a document
# ---------------------------------------------------------------------------


def planned_stop(doctype: str, name: str, purpose: str | None = None, lock: bool = False) -> str | None:
	"""The document's main stop still planned (not a store / workshop partner)."""
	sql = """select name from `tabCar Stop` where reference_doctype = %(dt)s and reference_name = %(dn)s
		and state = 'Planned' and ifnull(serves_stop, '') = ''"""
	if purpose:
		sql += " and purpose = %(p)s"
	sql += " order by stop_date desc, start_time desc limit 1" + (" for update" if lock else "")
	rows = frappe.db.sql(sql, {"dt": doctype, "dn": name, "p": purpose})
	return rows[0][0] if rows else None


def stops_of(doctype: str, name: str) -> list[frappe._dict]:
	return frappe.db.sql(f"""select {_STOP_COLS} from `tabCar Stop` where reference_doctype = %s
		and reference_name = %s and ifnull(serves_stop, '') = '' order by stop_date, start_time""",
		(doctype, name), as_dict=True)


# ---------------------------------------------------------------------------
# Release, done, missed, units
# ---------------------------------------------------------------------------


def lock_cars(names) -> None:
	"""Lock car rows in name order. A move touches two cars (the old one frees, the new one
	books): always locking both in the same order means two moves never wait on each other."""
	names = sorted({n for n in names if n})
	if names:
		frappe.db.sql("select name from `tabDelivery Car` where name in %s order by name for update", (tuple(names),))


def cars_of_stops(doctype: str, name: str) -> list[str]:
	"""The cars of a document's planned stops."""
	return frappe.get_all(STOP, filters={"reference_doctype": doctype, "reference_name": name, "state": PLANNED},
		pluck="car", distinct=True)


def _lock_car_of(stop_name: str) -> tuple[frappe._dict, list]:
	"""Lock the stop's car and return the stop (fresh) and its car's routes of that day."""
	row = frappe.db.get_value(STOP, stop_name, ["car", "stop_date"], as_dict=True)
	if not row:
		frappe.throw(_("Stop {0} was not found.").format(stop_name))
	frappe.db.sql("select name from `tabDelivery Car` where name = %s for update", row.car)
	stop = _stops_by_name([stop_name], lock=True).get(stop_name)
	return stop, _routes(stop.stop_date, stop.car, lock=True)


def _chain(stop, routes) -> tuple[list, frappe._dict | None, str]:
	"""The routes around ``stop`` (and its partner) in order, the partner and the shape."""
	partner = frappe.db.sql(f"select {_STOP_COLS} from `tabCar Stop` where serves_stop = %s for update", stop.name,
		as_dict=True)
	partner = partner[0] if partner else None
	into = {r.to_stop: r for r in routes}
	out_of = {r.from_stop: r for r in routes}
	if partner and partner.start_time <= stop.start_time:  # load before: A -> S -> P -> B
		chain, shape = [into.get(partner.name), out_of.get(partner.name), out_of.get(stop.name)], "load"
		ok = chain[1] is not None and chain[1].to_stop == stop.name
	elif partner:  # drop after: A -> P -> W -> B
		chain, shape = [into.get(stop.name), out_of.get(stop.name), out_of.get(partner.name)], "drop"
		ok = chain[1] is not None and chain[1].to_stop == partner.name
	else:
		chain, shape = [into.get(stop.name), out_of.get(stop.name)], "single"
		ok = True
	if None in chain or not ok:
		frappe.log_error(f"Route chain broken around stop {stop.name}", "Car routes")
		frappe.throw(_("The route around this stop is broken. Ask the admin to check the car's day."))
	return chain, partner, shape


def release(stop_name: str) -> None:
	"""Remove a planned stop (and its store / workshop partner): A -> ... -> B becomes A -> B."""
	stop, routes = _lock_car_of(stop_name)
	if stop.serves_stop:  # asked to remove the partner: remove the stop it serves (with it)
		return release(stop.serves_stop)
	if stop.stop_type == TYPE_DEPOT:
		frappe.throw(_("The start and end of a shift cannot be removed."))
	if stop.state != PLANNED:
		frappe.throw(_("This stop is {0}: it stays as history.").format(_(stop.state)))
	chain, partner, shape = _chain(stop, routes)
	first, last = chain[0], chain[-1]
	if shape == "single":
		q = cint(stop.units)
		if stop.stop_type == TYPE_PICKUP:  # carried from P to the end of the day
			units = cint(first.units)
			others = [r for r in routes if r.name not in {first.name, last.name} and r.start >= last.end]
		else:  # carried from the start of the day to P
			units = cint(last.units)
			others = [r for r in routes if r.name not in {first.name, last.name} and r.end <= first.start]
		_add_units([r.name for r in others], -q)
	else:
		units = cint(first.units)
	travel = _travel(first.from_stop, last.to_stop, sum(cint(r.travel_minutes) for r in chain))
	frappe.db.sql("delete from `tabCar Route` where name in %s", (tuple(r.name for r in chain),))
	frappe.db.sql("delete from `tabCar Stop` where name in %s", (tuple(n for n in (stop.name, partner and partner.name) if n),))
	_insert_route(stop.car, stop.stop_date, first.from_stop, last.to_stop, first.start, last.end, units, travel, 0)


def _travel(a: str, b: str, fallback: int) -> int:
	"""Drive minutes A -> B by OSRM; the old legs added up when OSRM fails (a release always works)."""
	rows = _stops_by_name([a, b])
	if a not in rows or b not in rows:
		return fallback
	try:
		return round(osrm.table([_point(rows[a], None), _point(rows[b], None)])[0][1])
	except Exception:
		return fallback


def release_all(doctype: str, name: str) -> int:
	"""Remove every planned stop of a document (cancelled, deleted, resolved)."""
	count = 0
	for stop in stops_of(doctype, name):
		if stop.state == PLANNED:
			release(stop.name)
			count += 1
	return count


def mark_done(stop_name: str) -> None:
	stop, routes = _lock_car_of(stop_name)
	if stop.state != PLANNED:
		return
	frappe.db.sql("update `tabCar Stop` set state = 'Done' where name = %s or serves_stop = %s", (stop.name, stop.name))


def mark_missed(stop_name: str) -> None:
	"""The customer was not there. A delivery's goods ride back (nothing changes). A pickup took
	nothing: its units are given back on the routes that carried them."""
	stop, routes = _lock_car_of(stop_name)
	if stop.state != PLANNED:
		return
	q = cint(stop.units)
	if q and stop.stop_type == TYPE_PICKUP:
		chain, partner, shape = _chain(stop, routes)
		if shape == "drop":  # customer -> workshop leg
			_add_units([chain[1].name], -q)
		else:
			after = chain[-1]
			_add_units([after.name] + [r.name for r in routes if r.name != after.name and r.start >= after.end], -q)
	frappe.db.sql("update `tabCar Stop` set state = 'Missed' where name = %s or serves_stop = %s", (stop.name, stop.name))


def change_units(stop_name: str, units: int) -> None:
	"""A delivery's goods changed (lines cancelled or taken off, a split, a desk edit): the routes
	that carry them change by the difference. More units must still fit the car."""
	stop, routes = _lock_car_of(stop_name)
	units = max(cint(units), 0)
	delta = units - cint(stop.units)
	if not delta or stop.state != PLANNED:
		return
	chain, partner, shape = _chain(stop, routes)
	if shape == "single" and stop.stop_type != TYPE_PICKUP:
		carry = [chain[0]] + [r for r in routes if r.name not in {c.name for c in chain} and r.end <= chain[0].start]
	elif shape == "single":
		carry = [chain[1]] + [r for r in routes if r.name not in {c.name for c in chain} and r.start >= chain[1].end]
	else:
		carry = [chain[1]]
	if delta > 0:
		car = frappe.db.get_value(car_utils.CAR, stop.car, car_utils.CAR_FIELDS, as_dict=True)
		limit = car_utils.max_units(car)
		if not pp.has_room_all([cint(r.units) for r in carry], delta, limit):
			frappe.throw(_("The car has no room for {0} more unit(s) (max {1}). Book another time.").format(delta, limit),
				TimeUnavailable)
	_add_units([r.name for r in carry], delta)
	frappe.db.sql("update `tabCar Stop` set units = %s where name = %s or serves_stop = %s", (units, stop.name, stop.name))


# ---------------------------------------------------------------------------
# The day on a map (read only)
# ---------------------------------------------------------------------------


def day_map(day, car_names: list[str] | None = None) -> dict:
	"""Cars, routes and stops of a day for the maps (straight lines; road lines: :func:`road_lines`)."""
	day = getdate(day)
	car_rows = {c.name: c for c in car_utils.cars(active_only=False)}
	routes = [r for r in _routes(day) if not car_names or r.car in car_names]
	stop_rows = frappe.db.sql(f"select {_STOP_COLS} from `tabCar Stop` where stop_date = %s order by car, start_time",
		day, as_dict=True)
	stop_rows = [s for s in stop_rows if not car_names or s.car in car_names]
	used = sorted({r.car for r in routes} | {s.car for s in stop_rows}, key=lambda c: car_rows.get(c, {}).get("car_name") or c)
	settings = get_settings()
	try:
		depot = stores.main_store()
	except frappe.ValidationError:
		depot = None
	return {
		"day": str(day),
		"cars": [{"name": c, "car_name": car_rows[c].car_name, "color": car_rows[c].color,
			"main_driver": car_rows[c].main_driver_name or car_rows[c].main_driver,
			"max_units": car_utils.max_units(car_rows[c])} for c in used if c in car_rows],
		"routes": [{"car": r.car, "from": r.from_stop, "to": r.to_stop, "start": pp.hhmm(r.start), "end": pp.hhmm(r.end),
			"units": cint(r.units), "travel": cint(r.travel_minutes)} for r in routes],
		"stops": [_stop_out(s) for s in stop_rows],
		"stores": [{"name": s.name, "store_name": s.store_name, "lat": flt(s.latitude), "lng": flt(s.longitude),
			"is_main": cint(s.is_main)} for s in stores.active_stores()],
		"workshop": {"lat": settings.workshop_point[0], "lng": settings.workshop_point[1]} if settings.workshop_point else None,
		"depot": {"lat": flt(depot.latitude), "lng": flt(depot.longitude), "name": depot.store_name} if depot else None,
	}


def _stop_out(s) -> dict:
	return {"name": s.name, "car": s.car, "type": s.stop_type, "state": s.state, "start": pp.hhmm(pp.minutes(s.start_time)),
		"end": pp.hhmm(pp.minutes(s.end_time)), "lat": flt(s.latitude), "lng": flt(s.longitude), "units": cint(s.units),
		"reference_doctype": s.reference_doctype, "reference_name": s.reference_name, "purpose": s.purpose,
		"title": s.title, "address": s.address, "note": s.note, "store": s.store, "serves_stop": s.serves_stop}


def road_lines(day, car_names: list[str] | None = None) -> list[dict]:
	"""Road path of every route of the day: ``[{car, from, to, path}]`` (one OSRM call per car)."""
	routes = [r for r in _routes(getdate(day)) if not car_names or r.car in car_names]
	stops = _stops_by_name([n for r in routes for n in (r.from_stop, r.to_stop)])
	out = []
	by_car: dict[str, list] = {}
	for r in routes:
		by_car.setdefault(r.car, []).append(r)
	for car, chain in by_car.items():
		chain = [r for r in chain if r.from_stop in stops and r.to_stop in stops]
		if not chain:
			continue
		points = [_point(stops[chain[0].from_stop], None)] + [_point(stops[r.to_stop], None) for r in chain]
		for r, path in zip(chain, osrm.road_legs(points)):
			out.append({"car": car, "from": r.from_stop, "to": r.to_stop, "path": path})
	return out
