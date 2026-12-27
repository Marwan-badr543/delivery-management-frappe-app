"""Car routes for support tickets (Issue) and goods returns (Return Request).

* **Ticket pickup**: the car takes the customer's item to the workshop. Two stops, released
  together: the customer (Pickup), then the workshop (unload). Only the leg between them
  carries the item.
* **Ticket return**: the car loads the repaired item at the workshop, then brings it to the
  customer. After a "customer not home" the item waits in the Customer Items Store at the main
  store: then the car loads it there (in the morning, or on its way when it is out).
* **Goods return** (Return Request, goods): one Pickup stop; the goods ride to the end of the
  day, back to the main store. AC returns keep their AC day and AC Tech.

The car's main driver holds the trip (``sm_driver`` / ``driver``); every staff member of the car
can press its buttons. Booking reads the document and asks OSRM first, then locks the document,
checks its step, and books under the car lock (lock order: document, then car).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt, get_fullname, get_time

from delivery_management.routes import cars as car_utils
from delivery_management.routes import engine
from delivery_management.routes import stores
from delivery_management.slots.cart import car_units, install_minutes
from delivery_management.slots.settings import get_settings

ISSUE = "Issue"
RR = "Return Request"
PURPOSE_PICKUP = "Ticket pickup"
PURPOSE_RETURN = "Ticket return"
PURPOSE_GOODS = "Goods return"


def _point(lat, lng, doc_lat, doc_lng, what: str) -> tuple[float, float]:
	lat, lng = (lat, lng) if flt(lat) and flt(lng) else (doc_lat, doc_lng)
	if not (flt(lat) and flt(lng)):
		frappe.throw(_("Put the location of {0} on the map first.").format(what), title=_("Location"))
	return flt(lat), flt(lng)


# ---------------------------------------------------------------------------
# What a trip needs
# ---------------------------------------------------------------------------


def ticket_is_pickup(ticket) -> bool:
	from delivery_management.customer_support import tickets as t

	if ticket.sm_step in (t.STEP_CS, t.STEP_PICKUP):
		return True
	if ticket.sm_step in (t.STEP_READY, t.STEP_RETURN):
		return False
	frappe.throw(_("Ticket {0} is at {1}: it has no trip to book now.").format(ticket.name, _(ticket.sm_step)))


def ticket_need(ticket, lat=None, lng=None) -> engine.Need:
	from delivery_management.customer_support import flow

	lat, lng = _point(lat, lng, ticket.get("sm_latitude"), ticket.get("sm_longitude"), _("the customer"))
	settings = get_settings()
	item = [{"item_code": ticket.sm_item_code, "qty": 1}] if ticket.sm_item_code else []
	units = car_units(item) if item else 0
	if ticket_is_pickup(ticket):
		return engine.Need(kind=engine.WORKSHOP_DROP, lat=lat, lng=lng, minutes=settings.ticket_pickup_minutes,
			units=units, stop_type=engine.TYPE_PICKUP)
	minutes = return_minutes(ticket) or settings.no_install_minutes
	if flow.in_workshop(ticket):
		return engine.Need(kind=engine.WORKSHOP_LOAD, lat=lat, lng=lng, minutes=minutes, units=units)
	# Brought back after "customer not home": it waits at the main store.
	return engine.Need(kind=engine.DELIVERY, lat=lat, lng=lng, minutes=minutes, units=units,
		store=stores.main_store().name)


def return_minutes(ticket) -> int:
	"""As when it was first delivered: wall minutes when its sale had a wall installation."""
	if not ticket.sm_item_code:
		return 0
	lines = [{"item_code": ticket.sm_item_code, "qty": 1}]
	walls = list(get_settings().wall_installation_items)
	if walls and ticket.get("sm_sales_invoice"):
		wall = frappe.db.get_value("Sales Invoice Item", {"parent": ticket.sm_sales_invoice,
			"item_code": ["in", walls]}, "item_code")
		if wall:
			lines.append({"item_code": wall, "qty": 1})
	return install_minutes(lines)


def return_need(req, lat=None, lng=None) -> engine.Need:
	if req.kind != "Goods":
		frappe.throw(_("AC returns keep their AC day and AC Tech."))
	lat, lng = _point(lat, lng, req.get("latitude"), req.get("longitude"), _("the customer"))
	units = car_units([{"item_code": r.item_code, "qty": r.qty} for r in req.items])
	return engine.Need(kind=engine.PICKUP, lat=lat, lng=lng, minutes=get_settings().goods_return_minutes,
		units=units, stop_type=engine.TYPE_PICKUP)


def need_of(doctype: str, name: str, lat=None, lng=None) -> engine.Need:
	if doctype == ISSUE:
		from delivery_management.customer_support import tickets as t

		ticket = t.get_ticket(name)
		t.require_view(ticket)
		return ticket_need(ticket, lat, lng)
	if doctype == RR:
		return return_need(frappe.get_doc(RR, name), lat, lng)
	frappe.throw(_("{0} has no car trips.").format(doctype))


# ---------------------------------------------------------------------------
# Book / unbook
# ---------------------------------------------------------------------------


def prepare_ticket(name: str, car, day, arrive, lat=None, lng=None) -> engine.Prepared:
	"""OSRM before any lock (the ticket is read, not locked)."""
	from delivery_management.customer_support import tickets as t

	return engine.prepare(car, day, arrive, ticket_need(t.get_ticket(name), lat, lng))


def attach_ticket(ticket, prep: engine.Prepared) -> str:
	"""Book under the car lock; the caller holds the ticket lock and saves the ticket."""
	pickup = ticket_is_pickup(ticket)
	info = {"title": ticket.customer_name or ticket.customer, "address": ticket.get("sm_address"),
		"note": ticket.get("sm_customer_phone")}
	stop = engine.commit(prep, reference=(ISSUE, ticket.name), info=info,
		purpose=PURPOSE_PICKUP if pickup else PURPOSE_RETURN)
	_stamp(ticket, stop, ("sm_car", "sm_stop", "sm_driver", "sm_trip_date", "sm_trip_time", "sm_latitude",
		"sm_longitude"))
	if pickup:
		ticket.sm_technician = ticket.sm_driver
	return stop


def prepare_return(name: str, car, day, arrive, lat=None, lng=None) -> engine.Prepared:
	return engine.prepare(car, day, arrive, return_need(frappe.get_doc(RR, name), lat, lng))


def attach_return(req, prep: engine.Prepared) -> str:
	info = {"title": req.customer_name or req.customer, "address": req.get("address"), "note": req.get("phone")}
	stop = engine.commit(prep, reference=(RR, req.name), info=info, purpose=PURPOSE_GOODS)
	_stamp(req, stop, ("car", "stop", "driver", "delivery_date", "delivery_time", "latitude", "longitude"))
	req.driver_name = get_fullname(req.driver) if req.driver else None
	return stop


def _stamp(doc, stop: str, fields) -> None:
	row = frappe.db.get_value(engine.STOP, stop, ["car", "stop_date", "start_time", "latitude", "longitude"],
		as_dict=True)
	car_f, stop_f, driver_f, date_f, time_f, lat_f, lng_f = fields
	doc.set(car_f, row.car)
	doc.set(stop_f, stop)
	doc.set(driver_f, car_utils.main_driver(row.car))
	doc.set(date_f, row.stop_date)
	doc.set(time_f, get_time(row.start_time))
	doc.set(lat_f, row.latitude)
	doc.set(lng_f, row.longitude)


def lock_cars(names) -> None:
	engine.lock_cars(names)


def cars_of(doctype: str, name: str) -> list[str]:
	return engine.cars_of_stops(doctype, name)


def release(doctype: str, name: str) -> None:
	"""Free the document's planned stops (moved, cancelled, resolved)."""
	engine.release_all(doctype, name)


def done(doctype: str, name: str, carried: int | None = None) -> None:
	"""The car made the trip. ``carried``: the units it really took away (a pickup that took
	nothing gives its room back), else as booked."""
	stop = engine.planned_stop(doctype, name)
	if stop:
		if carried is not None:
			engine.change_units(stop, carried)  # while still Planned
		engine.mark_done(stop)


def missed(doctype: str, name: str) -> None:
	stop = engine.planned_stop(doctype, name)
	if stop:
		engine.mark_missed(stop)


def book(doctype: str, name: str, car, day, arrive, load_at=None, lat=None, lng=None) -> str:
	"""Car Routes "Needs a time" / the Support and Return Requests screens."""
	if doctype == ISSUE:
		from delivery_management.customer_support import flow

		return flow.book_trip_stop(name, car, day, arrive, lat, lng)
	if doctype == RR:
		from delivery_management.returns import pickup

		return pickup.book_stop(name, car, day, arrive, lat, lng)
	frappe.throw(_("{0} has no car trips.").format(doctype))


def unbook(doctype: str, name: str) -> None:
	if not car_utils.is_manager():
		frappe.throw(_("Only a System Manager or Delivery Manager can do this."), frappe.PermissionError)
	frappe.db.sql(f"select name from `tab{doctype}` where name = %s for update", name)
	release(doctype, name)
	if doctype == ISSUE:
		frappe.db.set_value(ISSUE, name, {"sm_car": None, "sm_stop": None, "sm_trip_time": None})
	elif doctype == RR:
		frappe.db.set_value(RR, name, {"car": None, "stop": None, "delivery_time": None})


# ---------------------------------------------------------------------------
# Needs a time
# ---------------------------------------------------------------------------


def needs_a_time() -> list[dict]:
	"""Tickets on a trip step and open goods returns with no planned stop (old bookings too)."""
	from delivery_management.customer_support import tickets as t

	no_stop = """not exists (select 1 from `tabCar Stop` s where s.reference_doctype = %(dt)s
		and s.reference_name = x.name and s.state = 'Planned')"""
	tickets = frappe.db.sql(f"""select x.name, x.customer_name, x.customer, x.sm_step as status, x.sm_trip_date as day,
			x.sm_address as address, x.sm_customer_phone as phone, x.sm_latitude as lat, x.sm_longitude as lng
		from `tabIssue` x where x.sm_step in %(steps)s and x.status not in ('Closed', 'Resolved') and {no_stop}
		order by x.creation""", {"dt": ISSUE, "steps": (t.STEP_PICKUP, t.STEP_RETURN)}, as_dict=True)
	returns = frappe.db.sql(f"""select x.name, x.customer_name, x.customer, x.status, x.delivery_date as day,
			x.address, x.phone, x.latitude as lat, x.longitude as lng
		from `tabReturn Request` x where x.kind = 'Goods' and x.status in ('Booked', 'Assigned') and {no_stop}
		order by x.creation""", {"dt": RR}, as_dict=True)
	out = []
	for doctype, kind, rows in ((ISSUE, _("Ticket"), tickets), (RR, _("Goods return"), returns)):
		for r in rows:
			out.append({"doctype": doctype, "name": r.name, "kind": kind, "customer": r.customer_name or r.customer,
				"date": str(r.day) if r.day else None, "lat": flt(r.lat), "lng": flt(r.lng), "phone": r.phone,
				"status": r.status, "address": r.address})
	return out

