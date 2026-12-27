"""Endpoints of the car routes: the time picker (POS, Support, Return Requests, the Delivery Note
form), the maps, and the Car Routes page.

Access:
* Suggestions, address search, a day on the map: anyone who sells or serves (they only read).
* Car Routes page actions (manual stops, check a time, remove a stop, blocked times, give an
  order a time): System Manager / Delivery Manager.
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.utils import cint, getdate, today

from delivery_management.routes import cars as car_utils
from delivery_management.routes import engine, osrm, stores
from delivery_management.routes import orders as route_orders

# Who may ask for suggested times and see the maps.
READ_ROLES = {"System Manager", "Delivery Manager", "Sales User", "Sales Manager", "Support Team", "TV Driver",
	"AC Tech", "Stock User", "Stock Manager", "Technician", "Maintenance Technician", "Accounts User"}


def _require_reader():
	if frappe.session.user != "Administrator" and not READ_ROLES & set(frappe.get_roles()):
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def _require_manager():
	if not car_utils.is_manager():
		frappe.throw(_("Only a System Manager or Delivery Manager can do this."), frappe.PermissionError)


def _json(value):
	"""A list sent by the page: a JSON string, a list, or nothing ("" or "null" when no filter is set)."""
	if isinstance(value, str):
		value = json.loads(value) if value.strip() else None
	return value or []


# ---------------------------------------------------------------------------
# Time picker
# ---------------------------------------------------------------------------


@frappe.whitelist()
def suggest_delivery(date, latitude, longitude, items=None):
	"""Suggested arrival times for a POS cart's TV / other goods on ``date``."""
	_require_reader()
	return delivery_options(date, latitude, longitude, _json(items))


def delivery_options(date, latitude, longitude, items) -> dict:
	lines = route_orders.delivery_lines(items)
	if not lines:
		return {"options": [], "minutes": 0, "units": 0}
	# No store given: the engine loads at the main store in the morning when it has the goods,
	# or at a store that has them all (a branch: a same-day load, sent out by Branch Send Out).
	need = route_orders.need_for(lines, latitude, longitude)
	return answer(date, need)


@frappe.whitelist()
def suggest_for(reference_doctype, reference_name, date, latitude=None, longitude=None):
	"""Suggested times for a document that needs a car stop (an order note, a ticket, a return)."""
	_require_reader()
	need = need_of(reference_doctype, reference_name, latitude, longitude)
	return answer(date, need)


def need_of(doctype: str, name: str, lat=None, lng=None) -> engine.Need:
	if doctype == route_orders.DN:
		frappe.has_permission(doctype, "read", name, throw=True)
		return route_orders.note_need(frappe.get_doc(doctype, name), lat, lng)
	from delivery_management.routes import trips

	return trips.need_of(doctype, name, lat, lng)


def answer(date, need: engine.Need) -> dict:
	if getdate(date) < getdate(today()):
		return {"options": [], "minutes": need.minutes, "units": need.units}
	options = engine.suggest(date, need)
	for o in options:
		o["window"] = route_orders.arrival_window(o["arrive"])
	reason = None
	biggest = max([car_utils.max_units(c) for c in car_utils.cars()] or [0])
	if not options and need.units > biggest:
		reason = _("No car can carry {0} unit(s): the biggest car takes {1}.").format(need.units, biggest)
	elif not options and need.kind == engine.DELIVERY and need.items and not need.store \
			and not stores.stocked_stores(need.items):
		reason = _("No store has all of these goods in stock, so no car can load them.")
	return {"options": options, "minutes": need.minutes, "units": need.units, "reason": reason}


@frappe.whitelist()
def suggest_manual(date, latitude, longitude, minutes=15, units=0):
	"""Suggested times for a manager's stop that is not an order (a visit, a bank, fuel)."""
	_require_manager()
	return answer(date, _manual_need(latitude, longitude, minutes, units))


def _manual_need(lat, lng, minutes, units) -> engine.Need:
	return engine.Need(kind=engine.DELIVERY, lat=lat, lng=lng, minutes=cint(minutes) or 15, units=cint(units),
		stop_type=engine.TYPE_MANUAL)


@frappe.whitelist()
def find_address(city=None, road_no=None):
	"""Where City + Road No is (Nominatim, Bahrain): the time picker pins the first answer."""
	_require_reader()
	city, road = (city or "").strip(), (road_no or "").strip()
	if not city:
		return []
	found = osrm.search_address(f"Road {road}, {city}, Bahrain", 5) if road else []
	# Nominatim guesses: keep only answers inside the typed city, else the city's centre.
	found = [f for f in found if city.lower() in (f.get("label") or "").lower()]
	return found or osrm.search_address(f"{city}, Bahrain", 1)


@frappe.whitelist()
def search_address(text):
	_require_reader()
	text = (text or "").strip()
	if len(text) < 3:
		return []
	return osrm.search_address(text)


# ---------------------------------------------------------------------------
# Maps
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_day_map(date=None, cars=None):
	"""Cars, stops and straight routes of a day (fast); road lines come from :func:`get_road_lines`."""
	_require_reader()
	data = engine.day_map(date or today(), _json(cars) or None)
	data["can_manage"] = car_utils.is_manager()
	data["my_cars"] = car_utils.cars_of()
	return data


@frappe.whitelist()
def get_road_lines(date=None, cars=None):
	_require_reader()
	return engine.road_lines(date or today(), _json(cars) or None)


@frappe.whitelist()
def get_map_points():
	"""The fixed places drawn on every map: the stores and the workshop."""
	_require_reader()
	data = engine.day_map(today(), ["__none__"])
	return {"stores": data["stores"], "workshop": data["workshop"], "depot": data["depot"]}


# ---------------------------------------------------------------------------
# Car Routes page (managers)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_cars():
	"""Active cars; ``is_mine``: the user is on its staff."""
	_require_reader()
	mine = set(car_utils.cars_of())
	return [{**c, "is_mine": c.name in mine} for c in car_utils.cars()]


@frappe.whitelist(methods=["POST"])
def book_stop(reference_doctype, reference_name, car, date, time, load_at=None, latitude=None, longitude=None):
	"""Give a document a time (Needs a time, the Delivery Note's button)."""
	if reference_doctype == route_orders.DN:
		_require_manager()
		stop = route_orders.book_note(reference_name, car, date, time, load_at or None, latitude, longitude)
	else:
		from delivery_management.routes import trips

		stop = trips.book(reference_doctype, reference_name, car, date, time, load_at or None, latitude, longitude)
	return {"stop": stop}


@frappe.whitelist(methods=["POST"])
def check_time(car, date, time, latitude, longitude, minutes=15, units=0, reference_doctype=None,
		reference_name=None):
	"""Can this car be at this place at this time? Nothing is booked. With a document (a Delivery
	Note, a ticket, a return), its own minutes and units (from its items) are used."""
	_require_manager()
	if reference_doctype and reference_name:
		need = need_of(reference_doctype, reference_name, latitude, longitude)
	else:
		need = _manual_need(latitude, longitude, minutes, units)
	res = engine.check(car, date, time, need)
	res.update({"minutes": need.minutes, "units": need.units})
	return res


@frappe.whitelist(methods=["POST"])
def add_manual_stop(car, date, time, latitude, longitude, minutes, title, note=None, units=0):
	"""A stop that is not an order (a visit, a bank, fuel). An order is booked through its
	Delivery Note instead (:func:`book_stop`): its units come from the note's items."""
	_require_manager()
	if not (title or "").strip():
		frappe.throw(_("Write what the stop is for."))
	need = _manual_need(latitude, longitude, minutes, units)
	stop = engine.book(car, date, time, need, info={"title": title.strip(), "note": note}, purpose=_("Manual"))
	return {"stop": stop}


@frappe.whitelist(methods=["POST"])
def remove_stop(stop):
	"""Remove a planned stop. A document's stop goes back to "Needs a time"."""
	row = frappe.db.get_value(engine.STOP, stop, ["car", "reference_doctype", "reference_name", "serves_stop"],
		as_dict=True)
	if not row:
		frappe.throw(_("This stop was already removed."))
	_require_manager()
	if row.serves_stop:
		stop = row.serves_stop
		row = frappe.db.get_value(engine.STOP, stop, ["car", "reference_doctype", "reference_name"], as_dict=True)
	if row.reference_doctype == route_orders.DN:
		route_orders.unbook_note(row.reference_name)
	elif row.reference_doctype:
		from delivery_management.routes import trips

		trips.unbook(row.reference_doctype, row.reference_name)
	else:
		engine.release(stop)
	return {"ok": True}


@frappe.whitelist()
def needs_a_time():
	_require_manager()
	from delivery_management.routes import trips

	return route_orders.needs_a_time() + trips.needs_a_time()


# ---------------------------------------------------------------------------
# Blocked times
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_blocks(date):
	_require_reader()
	return frappe.get_all(engine.BLOCK, filters={"block_date": getdate(date)},
		fields=["name", "car", "block_date", "from_time", "to_time", "reason"], order_by="car, from_time")


@frappe.whitelist(methods=["POST"])
def add_block(car, date, from_time=None, to_time=None, reason=None, whole_day=0):
	_require_manager()
	if cint(whole_day):
		shift = frappe.db.get_value(car_utils.CAR, car, ["shift_start", "shift_end"], as_dict=True)
		from_time, to_time = shift.shift_start, shift.shift_end
	doc = frappe.get_doc({"doctype": engine.BLOCK, "car": car, "block_date": getdate(date), "from_time": from_time,
		"to_time": to_time, "reason": reason})
	doc.insert(ignore_permissions=True)
	return doc.name


@frappe.whitelist(methods=["POST"])
def remove_block(name):
	_require_manager()
	frappe.delete_doc(engine.BLOCK, name, ignore_permissions=True)
	return {"ok": True}

