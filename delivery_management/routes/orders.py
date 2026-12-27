"""Car routes for orders: the TV / non-AC goods of an order are one stop of a car, held by the
order's Non AC Delivery Note (AC goods keep their AC day and AC Tech).

* POS: the cashier picks a suggested time (car + arrival). :func:`prepare_pos` asks OSRM at the
  start of the request (no lock yet); :func:`book_pos` books the stop on the Non AC note at the
  very end, under the car lock (``orders.service.submit_pos_order``).
* A note made in the desk may be submitted without a stop. Until it has one it is listed in
  Car Routes under "Needs a time", where a manager can give it a time.
* The note's units follow its lines (split, merge, lines taken off): :func:`on_update`.
  Cancelling or deleting the note frees its stop; delivering it marks the stop Done.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, flt

from delivery_management.drivers import assignment as asg
from delivery_management.routes import cars as car_utils
from delivery_management.routes import engine
from delivery_management.routes import planner as pp
from delivery_management.routes import stores
from delivery_management.slots.cart import car_units, install_minutes, profile_cart, profile_lines
from delivery_management.slots.settings import get_settings

DN = "Delivery Note"
ON_THE_WAY = "On the way"  # = drivers.delivery_note.ON_THE_WAY (not imported: no import cycle)


def delivery_lines(items) -> list:
	"""The lines a car brings: all but AC units and AC accessories (they go with the AC Tech).
	Without an AC unit in the cart, accessories go by car too (as the cart profile says)."""
	items = [i for i in items if i.get("item_code")]
	profiles = profile_lines([[r] for r in items])
	if not any(p.has_ac for p in profiles):
		return items
	return [row for row, p in zip(items, profiles) if not (p.has_ac or p.accessory_items)]


def need_for(lines, lat, lng, store: str | None = None, minutes: int | None = None) -> engine.Need:
	"""A delivery stop for these lines: their install minutes (else the default), their units."""
	if minutes is None:
		minutes = install_minutes(lines) or get_settings().no_install_minutes
	return engine.Need(kind=engine.DELIVERY, lat=lat, lng=lng, minutes=minutes, units=car_units(lines),
		items=[dict(i) for i in lines], store=store)


# ---------------------------------------------------------------------------
# POS
# ---------------------------------------------------------------------------


def prepare_pos(items, delivery: dict) -> engine.Prepared | None:
	"""Check the chosen time and ask OSRM for its drive times (no lock). None: nothing to deliver
	by car (AC only)."""
	if not profile_cart(items).has_non_ac:  # AC only, or services only
		return None
	lines = delivery_lines(items)
	missing = [label for key, label in (("car", _("Car")), ("delivery_date", _("Delivery Date")),
		("delivery_time", _("Arrival Time"))) if not delivery.get(key)]
	if missing:
		frappe.throw(_("Choose one of the suggested delivery times ({0} missing).").format(", ".join(missing)),
			title=_("Delivery Time"))
	if not (flt(delivery.get("latitude")) and flt(delivery.get("longitude"))):
		frappe.throw(_("Put the customer's location on the map first."), title=_("Location"))
	# The goods are sold and reserved where the car loads them (goods_store): the chosen store,
	# else the main store. The engine is held to that store, so the two always agree.
	store = goods_store(delivery)
	need = need_for(lines, delivery["latitude"], delivery["longitude"], store=store.name)
	return engine.prepare(delivery["car"], delivery["delivery_date"], delivery["delivery_time"], need,
		load_at=delivery.get("load_at") or None)


def goods_store(delivery: dict | None) -> frappe._dict:
	"""The store the car loads a sale's goods at: the suggested time's store (a same-day load at
	a branch), else the main store (loaded in the morning)."""
	load_at = (delivery or {}).get("load_at")
	if not load_at:
		return stores.main_store()
	row = frappe.db.get_value(stores.STORE, {"name": load_at, "is_active": 1},
		["name", "store_name", "warehouse", "is_main", "latitude", "longitude"], as_dict=True)
	if not row:
		frappe.throw(_("The store {0} is not available for loading. Choose the time again.").format(load_at))
	return row


def goods_rows(items) -> set[int]:
	"""Indexes of the cart lines the car brings (:func:`delivery_lines`); the others (AC units
	and their accessories) stay with the AC Tech, from the main store."""
	ids = {id(r) for r in delivery_lines(items)}
	return {i for i, r in enumerate(items) if id(r) in ids}


def book_pos(sales_order: str, prep: engine.Prepared | None) -> str | None:
	"""Book the prepared stop on the order's Non AC Delivery Note (the last step of the sale)."""
	if not prep:
		return None
	dn = non_ac_note(sales_order)
	if not dn:
		frappe.throw(_("The order {0} has no Delivery Note for its goods, so no delivery time can be booked. "
			"Turn on automatic Delivery Notes in Delivery Settings.").format(sales_order))
	return attach(dn, prep)


def non_ac_note(sales_order: str) -> str | None:
	rows = frappe.db.sql("""select distinct dn.name from `tabDelivery Note` dn join `tabDelivery Note Item` i
		on i.parent = dn.name where i.against_sales_order = %s and dn.docstatus = 0 and dn.is_return = 0
		and dn.dm_delivery_type = %s order by dn.creation""", (sales_order, asg.TYPE_NON_AC))
	return rows[0][0] if rows else None


# ---------------------------------------------------------------------------
# Booking a note (POS, desk, Car Routes)
# ---------------------------------------------------------------------------


def note_need(dn, lat=None, lng=None) -> engine.Need:
	lat = lat if lat is not None else dn.get("dm_latitude")
	lng = lng if lng is not None else dn.get("dm_longitude")
	if not (flt(lat) and flt(lng)):
		frappe.throw(_("{0} has no location. Put the customer's location on the map first.").format(dn.name),
			title=_("Location"))
	# The store its goods are reserved in (stock lines only: a service line's warehouse means nothing).
	stock = set(frappe.get_all("Item", filters={"name": ["in", [i.item_code for i in dn.items] or [""]],
		"is_stock_item": 1}, pluck="name"))
	warehouses = {i.warehouse for i in dn.items if i.get("warehouse") and i.item_code in stock}
	store = stores.store_of_warehouse(warehouses.pop()) if len(warehouses) == 1 else None
	return need_for([i.as_dict() for i in dn.items], lat, lng, store=(store or {}).get("name"))


def book_note(delivery_note: str, car: str, day, arrive, load_at: str | None = None, lat=None, lng=None) -> str:
	"""Give a note a time, or move it to another (Car Routes, the note's buttons). One
	transaction: the old time is freed only together with taking the new one."""
	frappe.db.sql("select name from `tabDelivery Note` where name = %s for update", delivery_note)
	dn = frappe.get_doc(DN, delivery_note)
	if dn.docstatus != 0 or dn.is_return:
		frappe.throw(_("Only a draft order note can get a delivery time."))
	if dn.get("dm_delivery_type") == asg.TYPE_AC:
		frappe.throw(_("AC orders keep their AC day and AC Tech (Driver Assignment)."))
	if dn.get("dm_delivery_status") == ON_THE_WAY:
		frappe.throw(_("The goods of {0} are out with the car. Its time changes only once they are back.").format(dn.name))
	old_cars = engine.cars_of_stops(DN, dn.name)
	if old_cars:  # a move: lock both cars in order, free the old time, then measure the new one
		engine.lock_cars([car, *old_cars])
		engine.release_all(DN, dn.name)
	prep = engine.prepare(car, day, arrive, note_need(dn, lat, lng), load_at)
	return attach(dn.name, prep)


def attach(delivery_note: str, prep: engine.Prepared) -> str:
	"""Commit the stop and write it on the note (straight to the database: the note's own hooks
	are not needed and must not run twice)."""
	info = _stop_info(delivery_note)
	stop = engine.commit(prep, reference=(DN, delivery_note), info=info, purpose=_("Delivery"))
	row = frappe.db.get_value(engine.STOP, stop, ["car", "stop_date", "start_time", "store", "latitude", "longitude"],
		as_dict=True)
	driver = car_utils.main_driver(row.car)
	# A morning load is at the main store (its stop names no store): "Loaded At" is never blank.
	loaded_at = row.store or frappe.db.get_value(stores.STORE, {"is_main": 1, "is_active": 1}, "name")
	frappe.db.set_value(DN, delivery_note, {
		"dm_car": row.car, "dm_stop": stop, "dm_driver": driver, "dm_delivery_date": row.stop_date,
		"dm_delivery_time": row.start_time, "dm_work_date": row.stop_date, "dm_pickup_store": loaded_at,
		"dm_latitude": row.latitude, "dm_longitude": row.longitude,
	})
	return stop


def _stop_info(delivery_note: str) -> dict:
	dn = frappe.db.get_value(DN, delivery_note, ["customer_name", "dm_delivery_area", "dm_block_no", "dm_road_no",
		"dm_building_no", "contact_mobile"], as_dict=True) or {}
	parts = [dn.get("dm_delivery_area"), dn.get("dm_block_no") and _("Block {0}").format(dn.dm_block_no),
		dn.get("dm_road_no") and _("Road {0}").format(dn.dm_road_no),
		dn.get("dm_building_no") and _("Building {0}").format(dn.dm_building_no)]
	return {"title": dn.get("customer_name"), "address": ", ".join(p for p in parts if p),
		"note": dn.get("contact_mobile")}


def unbook_note(delivery_note: str) -> None:
	"""Free the note's planned stop (Car Routes "Remove", a cancelled order)."""
	engine.release_all(DN, delivery_note)
	frappe.db.set_value(DN, delivery_note, {"dm_car": None, "dm_stop": None, "dm_pickup_store": None,
		"dm_delivery_time": None}, update_modified=False)


# ---------------------------------------------------------------------------
# Delivery Note hooks
# ---------------------------------------------------------------------------


def on_update(doc, method=None):
	"""Lines changed (taken off, split, merged, a desk edit): the stop carries the new units. Changed
	to AC: the car time is freed (drivers.delivery_note cleared the note's car fields)."""
	if doc.docstatus != 0 or doc.is_return:
		return
	if doc.get("dm_delivery_type") == asg.TYPE_AC:
		if doc.has_value_changed("dm_delivery_type"):
			engine.release_all(DN, doc.name)
		return
	if not doc.get("dm_stop"):
		return
	stop = engine.planned_stop(DN, doc.name)
	if not stop:
		return
	units = car_units([i.as_dict() for i in doc.items])
	if units != cint(frappe.db.get_value(engine.STOP, stop, "units")):
		engine.change_units(stop, units)


def on_submit(doc, method=None):
	"""Delivered: the stop is done (history)."""
	if doc.is_return:
		return
	stop = engine.planned_stop(DN, doc.name)
	if stop:
		engine.mark_done(stop)


def on_cancel(doc, method=None):
	if not doc.is_return:
		engine.release_all(DN, doc.name)


def on_trash(doc, method=None):
	if not doc.is_return:
		engine.release_all(DN, doc.name)


def missed(delivery_note: str) -> None:
	"""The customer was not there: the goods ride back, the stop stays as history (Missed) and the
	note goes back to "Needs a time"."""
	stop = engine.planned_stop(DN, delivery_note)
	if stop:
		engine.mark_missed(stop)
	frappe.db.set_value(DN, delivery_note, {"dm_stop": None, "dm_delivery_time": None}, update_modified=False)


# ---------------------------------------------------------------------------
# Needs a time
# ---------------------------------------------------------------------------


def needs_a_time(limit: int = 300) -> list[dict]:
	"""Open order notes (TV / non-AC) with no planned stop, oldest first."""
	rows = frappe.db.sql("""select dn.name, dn.customer, dn.customer_name, dn.dm_delivery_date, dn.dm_delivery_area,
			dn.dm_block_no, dn.dm_road_no, dn.dm_building_no, dn.dm_latitude, dn.dm_longitude, dn.dm_delivery_status,
			dn.contact_mobile, dn.creation
		from `tabDelivery Note` dn
		where dn.docstatus = 0 and dn.is_return = 0 and ifnull(dn.dm_delivery_type, '') != %(ac)s
			and ifnull(dn.dm_delivery_status, '') in ('', 'Returned')
			and not exists (select 1 from `tabCar Stop` s where s.reference_doctype = 'Delivery Note'
				and s.reference_name = dn.name and s.state = 'Planned')
		order by dn.creation limit %(limit)s""", {"ac": asg.TYPE_AC, "limit": cint(limit)}, as_dict=True)
	return [{"doctype": DN, "name": r.name, "kind": "Delivery", "customer": r.customer_name or r.customer,
		"date": str(r.dm_delivery_date) if r.dm_delivery_date else None, "lat": flt(r.dm_latitude),
		"lng": flt(r.dm_longitude), "phone": r.contact_mobile, "status": r.dm_delivery_status or "",
		"address": ", ".join(str(p) for p in (r.dm_delivery_area, r.dm_block_no and f"B{r.dm_block_no}",
			r.dm_road_no and f"R{r.dm_road_no}", r.dm_building_no and f"Bld {r.dm_building_no}") if p)}
		for r in rows]


def arrival_window(arrive) -> str:
	"""What the customer is told: a 1-hour window from the arrival (as the old website)."""
	m = pp.minutes(arrive)
	return f"{pp.hhmm(m)} - {pp.hhmm(m + 60)}"

