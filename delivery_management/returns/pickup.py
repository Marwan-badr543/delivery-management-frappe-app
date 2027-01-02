"""Return tickets: the customer calls, a driver collects the goods (Return Request).

1. **Booked** — on the call, Customer Service picks the sale, the items (serials), the reason,
   the address and a time: a delivery slot (goods) or AC units on a day (AC uninstall). The
   ticket is made and the time is held in one step. The units are held too: they cannot be
   returned again (POS or another ticket).
2. **Assigned** — a TV Driver (goods) or an AC Tech (AC), in Driver Assignment, with the same
   busy / daily-unit checks as orders.
3. **Collected** — at the door the driver checks each item (serials) and takes it, or leaves
   it. No document and no money: the goods are still the customer's.
4. **Done** — on the Stock Keeper page the stock keeper checks each item (serials scanned):
   * **Accepted** (Main store) or **Damaged** (Damaged store): the return is made now (Credit
     Note, Return Delivery Note into that store, the debt cleared) and a **Treasury Request**
     pays the customer (any way, whatever he paid with);
   * **Refused**: the item enters the Customer Items Store at zero value and a support ticket
     waits in Customer Service ("Ready for Return") to book the trip back.

Not home: the time is freed and the ticket goes back to **New**: Customer Service books a new
time. Cancelled: only before it is collected; the time is freed.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, flt, get_fullname, now_datetime

from delivery_management.control import log
from delivery_management.drivers import assignment as asg
from delivery_management.orders import tv_accounts
from delivery_management.returns import service
from delivery_management.routes import cars as car_utils
from delivery_management.routes import engine as route_engine
from delivery_management.routes import trips
from delivery_management.slots import engine  # AC days
from delivery_management.slots.cart import car_units, profile_cart, profile_lines
from delivery_management.slots.settings import get_settings

RR = "Return Request"
SI = "Sales Invoice"
NEW, BOOKED, ASSIGNED, COLLECTED, DONE, CANCELLED = "New", "Booked", "Assigned", "Collected", "Done", "Cancelled"
OPEN = (NEW, BOOKED, ASSIGNED)
# Units on these tickets are held (not returnable twice): until the stock keeper decides.
HELD = (NEW, BOOKED, ASSIGNED, COLLECTED)
GOODS, AC = "Goods", "AC"
ADDRESS = ("area", "block_no", "road_no", "building_no", "address")
OFFICE_ROLES = ("System Manager", "Delivery Manager", "Customer Service")
STOCK_ROLES = ("System Manager", "Stock Keeper")
EPSILON = 1e-6


# ---------------------------------------------------------------------------
# Who
# ---------------------------------------------------------------------------


def _has(roles, user=None) -> bool:
	user = user or frappe.session.user
	return user == "Administrator" or bool(set(roles) & set(frappe.get_roles(user)))


def is_office(user=None) -> bool:
	return _has(OFFICE_ROLES, user)


def require_office():
	if not is_office():
		frappe.throw(_("Only Customer Service or a manager can do this."), frappe.PermissionError)


def require_stock():
	if not _has(STOCK_ROLES):
		frappe.throw(_("Only the stock keeper can receive returns."), frappe.PermissionError)


def _lock(name: str):
	return frappe.get_doc(RR, name, for_update=True)


def _require_status(req, *allowed):
	if req.status not in allowed:
		frappe.throw(_("{0} is {1}.").format(req.name, _(req.status)), title=_("Not possible now"))


def _log(event, req, **kw):
	log.add(event, sales_order=req.sales_order, sales_invoice=req.sales_invoice, reference=(RR, req.name), **kw)


# ---------------------------------------------------------------------------
# 1. Create (with its time)
# ---------------------------------------------------------------------------


def create(data: dict) -> str:
	"""Like :func:`create_all`; returns the first return ticket (the one the screen opens)."""
	return create_all(data)[0]


def create_all(data: dict) -> list[str]:
	"""On the call. ``data``: sales_invoice, lines (si_detail, qty, serial_nos), reason, notes,
	phone, area / block_no / road_no / building_no / address, and the time: delivery_date +
	delivery_time (goods) and/or ac_date (AC units). An AC goes back with an AC Tech on an AC
	day, anything else with a driver in a slot of the area: a return of both kinds makes **two
	tickets**, each with its own time held. All or none."""
	require_office()
	data = frappe._dict(data)
	if not (data.reason or "").strip():
		frappe.throw(_("Write the reason."))
	data.route = _prepare_goods(data)  # the car's drive times, before any lock
	frappe.db.sql("select name from `tabSales Invoice` where name = %s for update", data.sales_invoice)
	sale = service.get_sale(data.sales_invoice, lock=True)
	plan = service._plan(sale, [{"si_detail": r.get("si_detail"), "returned_qty": flt(r.get("qty")),
		"serial_nos": r.get("serial_nos")} for r in (data.lines or []) if flt(r.get("qty")) > 0])
	if not plan:
		frappe.throw(_("Choose what the customer gives back."))
	if any(p.cancelled_qty for p in plan):
		frappe.throw(_("Goods never delivered are cancelled at the POS, not picked up."))
	own = profile_lines([[{"item_code": p.item_code, "qty": p.returned_qty * flt(p.conversion_factor)}] for p in plan])
	ac_rows = [p for p, u in zip(plan, own) if u.ac_units]
	goods_rows = [p for p, u in zip(plan, own) if not u.ac_units]
	return [_create_one(sale, rows, kind, data) for rows, kind in ((goods_rows, GOODS), (ac_rows, AC)) if rows]


def _create_one(sale, plan, kind, data) -> str:
	value = flt(sum(p.unit_value * p.returned_qty for p in plan), 3)
	ac_units = profile_cart([{"item_code": p.item_code, "qty": p.returned_qty * flt(p.conversion_factor)}
		for p in plan]).ac_units if kind == AC else 0
	req = frappe.get_doc({
		"doctype": RR, "sales_invoice": sale["name"], "sales_order": sale["sales_order"], "customer": sale["customer"],
		"customer_name": sale["customer_name"], "company": sale["company"], "currency": sale["currency"],
		"kind": kind, "ac_units": ac_units, "status": NEW,
		"reason": data.reason.strip(), "notes": data.notes,
		"return_value": value, "max_refund": max(value - max(flt(sale["outstanding_amount"]), 0), 0),
		"items": [{"si_detail": p.si_detail, "so_detail": p.so_detail, "item_code": p.item_code,
			"item_name": p.item_name, "qty": p.returned_qty, "serial_nos": "\n".join(p.serial_nos) or None,
			"unit_value": p.unit_value} for p in plan],
	})
	_set_contact(req, data)
	req.insert(ignore_permissions=True)
	_log("Return requested", req, amount=value, note=req.reason,
		items=[{"item_name": p.item_name, "qty": p.returned_qty, "serials": p.serial_nos} for p in plan])
	_book(req, data)
	return req.name


def goods_need(lines, lat, lng) -> route_engine.Need | None:
	"""The car stop of a new return's goods (``lines``: ``[{si_detail, qty}]``). None when nothing
	but AC units comes back."""
	codes = dict(frappe.get_all("Sales Invoice Item", filters={"name": ["in", [r.get("si_detail") for r in
		lines or []] or [""]]}, fields=["name", "item_code"], as_list=True))
	rows = [{"item_code": codes.get(r.get("si_detail")), "qty": flt(r.get("qty"))} for r in lines or []
		if flt(r.get("qty")) > 0 and codes.get(r.get("si_detail"))]
	goods = [l for l, u in zip(rows, profile_lines([[l] for l in rows])) if not u.ac_units]
	if not goods:
		return None
	return route_engine.Need(kind=route_engine.PICKUP, lat=lat, lng=lng, minutes=get_settings().goods_return_minutes,
		units=car_units(goods), stop_type=route_engine.TYPE_PICKUP)


def _prepare_goods(data):
	"""The goods of a new return ride a car (a Pickup stop): ask OSRM now, before the locks."""
	need = goods_need(data.lines, data.get("latitude"), data.get("longitude"))
	if not need:
		return None
	if not (data.get("car") and data.get("delivery_date") and data.get("delivery_time")):
		frappe.throw(_("Choose one of the suggested pickup times."))
	if not (flt(need.lat) and flt(need.lng)):
		frappe.throw(_("Put the customer's location on the map first."))
	return route_engine.prepare(data.car, data.delivery_date, data.delivery_time, need)


def _set_contact(req, data) -> None:
	"""The phone and the address: filled from the customer, Customer Service may change them."""
	phone = (data.get("phone") or "").strip()
	if not phone:
		frappe.throw(_("Write the customer's phone."))
	if any(not (data.get(f) or "").strip() for f in ("area", "block_no", "road_no", "building_no")):
		frappe.throw(_("Fill the address: area, block, road and building."))
	req.phone = phone
	for f in ADDRESS:
		req.set(f, (data.get(f) or "").strip() or None)
	if flt(data.get("latitude")) and flt(data.get("longitude")):
		req.latitude, req.longitude = flt(data.get("latitude")), flt(data.get("longitude"))


# ---------------------------------------------------------------------------
# 2. Book again / 3. Assign
# ---------------------------------------------------------------------------


def book(name: str, data: dict) -> None:
	"""Book a new time (after Customer not home) or move it. ``data`` may change the phone and
	the address too."""
	require_office()
	data = frappe._dict(data)
	if frappe.db.get_value(RR, name, "kind") == GOODS and not route_engine.planned_stop(RR, name):
		# A new time: the car's drive times before any lock (a moved one: in _book, once freed).
		data.route = trips.prepare_return(name, data.get("car"), data.get("delivery_date"), data.get("delivery_time"),
			data.get("latitude"), data.get("longitude"))
	req = _lock(name)
	_require_status(req, *OPEN)
	if any(data.get(f) for f in ("phone", *ADDRESS)):
		_set_contact(req, {**{f: req.get(f) for f in ("phone", *ADDRESS)}, **data})
	_book(req, data)


def book_stop(name: str, car, day, arrive, lat=None, lng=None) -> str:
	"""A manager gives a goods return a time on the Car Routes page ("Needs a time")."""
	if not asg.can_manage():
		frappe.throw(_("Only a System Manager or Delivery Manager can do this."), frappe.PermissionError)
	data = frappe._dict(car=car, delivery_date=day, delivery_time=arrive, latitude=lat, longitude=lng)
	if not route_engine.planned_stop(RR, name):
		data.route = trips.prepare_return(name, car, day, arrive, lat, lng)
	req = _lock(name)
	_require_status(req, *OPEN)
	_book(req, data)
	return req.stop


def _book(req, data) -> None:
	"""Hold the time, freeing the old one: a stop of a car for goods (its main driver collects),
	AC units on a day for an AC (the AC Tech is chosen in Driver Assignment)."""
	common = dict(customer=req.customer, contact_phone=req.phone, add_to_existing=True,
		remarks=_("Return pickup {0}").format(req.name))
	if req.kind == AC:
		if not data.get("ac_date"):
			frappe.throw(_("Choose the uninstall day."))
		engine.lock_in_order(engine.get_reservations(RR, req.name), ac_dates=[data.ac_date])
		engine.release(RR, req.name)
		engine.reserve(RR, req.name, ac_date=data.ac_date, ac_units=cint(req.ac_units) or 1, **common)
		req.ac_date, req.delivery_date, req.delivery_time = data.ac_date, data.ac_date, None
		req.driver = req.driver_name = None
		req.status = BOOKED
	else:
		old_cars = route_engine.cars_of_stops(RR, req.name)
		if old_cars:
			# Moved: lock the old and the new car in order, free the old time, then measure the
			# new one (a time next to the old stop is then possible too).
			route_engine.lock_cars([data.get("car"), *old_cars])
			trips.release(RR, req.name)
			data.route = None
		if not data.get("route"):
			if not (data.get("car") and data.get("delivery_date") and data.get("delivery_time")):
				frappe.throw(_("Choose one of the suggested pickup times."))
			data.route = trips.prepare_return(req.name, data.car, data.delivery_date, data.delivery_time,
				data.get("latitude"), data.get("longitude"))
		trips.attach_return(req, data.route)
		req.ac_date = None
		req.status = ASSIGNED  # the car's main driver collects it
	req.save(ignore_permissions=True)
	_log("Return booked", req, driver=req.driver,
		note=" ".join(str(v) for v in (req.get("car"), req.delivery_date, req.delivery_time) if v))


def driver_options(name: str) -> list[dict]:
	req = frappe.get_doc(RR, name)
	if req.kind != AC:
		return []  # a goods return goes with the car booked for it
	out = []
	for d in asg.drivers_for(asg.TYPE_AC):
		try:
			_check_driver(req, d.user, fresh=False)
			out.append({**d, "available": True, "label": ""})
		except frappe.ValidationError as e:
			out.append({**d, "available": False, "label": str(e)})
	frappe.clear_messages()
	return out


def _check_driver(req, driver: str, fresh: bool = True) -> None:
	"""An AC return: the AC Tech must be free for its units that day."""
	role = asg.ROLE_FOR_TYPE[asg.TYPE_AC]
	if role not in frappe.get_roles(driver):
		frappe.throw(_("{0} is not a {1}.").format(driver, role))
	override = frappe.db.get_value(asg.DAY_LIMIT, {**asg._DAY_LIMIT_PARENT, "driver": driver,
		"work_date": req.ac_date}, "max_orders")
	limit = asg.effective_max_orders(override, asg.global_ac_max())
	if limit is None:
		return
	mine = cint(asg.assigned_ac_units(req.ac_date, driver=driver).get(driver))
	if req.driver == driver and req.status == ASSIGNED:
		mine -= cint(req.ac_units)
	if mine + cint(req.ac_units) > limit:
		frappe.throw(_("{0}/{1} AC units on that day").format(mine, limit))


def assign(name: str, driver: str) -> None:
	"""AC returns: the delivery office gives the AC Tech (goods go with the booked car)."""
	if not asg.can_manage():  # Customer Service makes the return; the delivery office assigns
		frappe.throw(_("Only the delivery office can assign drivers."), frappe.PermissionError)
	req = _lock(name)
	if req.kind != AC:
		frappe.throw(_("A goods return goes with the car booked for it: move its time to change the car."))
	_require_status(req, BOOKED, ASSIGNED)
	asg._lock_driver(driver)
	_check_driver(req, driver)
	req.driver, req.driver_name, req.status = driver, get_fullname(driver), ASSIGNED
	req.save(ignore_permissions=True)
	_log("Return driver assigned", req, driver=driver)


# ---------------------------------------------------------------------------
# Side paths
# ---------------------------------------------------------------------------


def _require_driver_or_office(req):
	"""Goods: the staff of the booked car. AC: the AC Tech. Managers: both."""
	if asg.can_manage():
		return
	if req.kind == GOODS and req.get("car") and car_utils.can_act(req.car):
		return
	if req.kind == AC and req.driver and req.driver == frappe.session.user:
		return
	frappe.throw(_("This pickup is not yours."), frappe.PermissionError)


def _free_time(req, went: bool) -> None:
	"""Goods: the car's stop is Missed (it went) or freed. AC: the AC day is freed."""
	if req.kind == AC:
		engine.release(RR, req.name)
	elif went:
		trips.missed(RR, req.name)
	else:
		trips.release(RR, req.name)
	req.update({"car": None, "stop": None})


def not_home(name: str, note: str | None = None) -> None:
	req = _lock(name)
	_require_driver_or_office(req)
	_require_status(req, ASSIGNED)
	if not (note or "").strip():
		frappe.throw(_("Write a note: what happened at the door."))
	driver = req.driver
	_free_time(req, went=True)
	req.update({"status": NEW, "driver": None, "driver_name": None, "delivery_date": None, "delivery_time": None,
		"ac_date": None, "not_home_count": cint(req.not_home_count) + 1})
	req.save(ignore_permissions=True)
	_log("Return not home", req, driver=driver, note=note)


def cancel(name: str, reason: str | None = None) -> None:
	require_office()
	if not (reason or "").strip():
		frappe.throw(_("Write why the return is cancelled."))
	req = _lock(name)
	_require_status(req, *OPEN)
	_free_time(req, went=False)
	req.status = CANCELLED
	req.cancel_reason = reason.strip()
	req.save(ignore_permissions=True)
	_log("Return cancelled", req, note=reason)


# ---------------------------------------------------------------------------
# 4. Collect (at the door)
# ---------------------------------------------------------------------------


def collect(name: str, lines: list) -> dict:
	"""``lines``: ``[{si_detail, serial_nos, refused, refuse_reason}]`` — each item taken (its
	serials checked) or left at the customer. No document and no money at the door: the goods
	are still the customer's until the stock keeper accepts them (``receive``). Nothing taken:
	back to New."""
	req = _lock(name)
	_require_driver_or_office(req)
	_require_status(req, ASSIGNED)
	given = {frappe._dict(r).si_detail: frappe._dict(r) for r in lines or []}
	taken, left = [], []
	for row in req.items:
		g = given.get(row.si_detail)
		if not g:
			frappe.throw(_("Take or leave {0}.").format(row.item_name or row.item_code))
		if cint(g.refused):
			if not (g.refuse_reason or "").strip():
				frappe.throw(_("Say why {0} is left with the customer.").format(row.item_name or row.item_code))
			row.refused, row.refuse_reason, row.collected_qty = 1, g.refuse_reason.strip(), 0
			left.append(row)
			continue
		serials = g.serial_nos if g.serial_nos is not None else (row.serial_nos or "").split()
		if isinstance(serials, str):
			serials = serials.split()
		wanted = set((row.serial_nos or "").split())
		if wanted and set(serials) != wanted:
			frappe.throw(_("{0}: scan exactly the serials of this return ({1}).").format(
				row.item_code, ", ".join(sorted(wanted))), title=_("Serial numbers"))
		row.refused, row.refuse_reason, row.collected_qty = 0, None, row.qty
		taken.append(row)

	if not taken:
		driver = req.driver
		_free_time(req, went=True)
		req.update({"status": NEW, "driver": None, "driver_name": None, "delivery_date": None, "delivery_time": None,
			"ac_date": None})
		req.save(ignore_permissions=True)
		_log("Return refused", req, driver=driver, note="; ".join(f"{r.item_code}: {r.refuse_reason}" for r in left))
		return {"status": NEW}

	if req.kind == GOODS:
		_finish_stop(req)
	entry = _to_transit(req, taken)
	req.update({"status": COLLECTED, "collected_on": now_datetime(), "transit_entry": entry})
	req.save(ignore_permissions=True)
	_log("Return collected", req, driver=req.driver, note="; ".join(f"{r.item_code} left: {r.refuse_reason}" for r in left) or None)
	return {"status": COLLECTED}


def _finish_stop(req) -> None:
	"""The car carries what was taken (items left at the customer give their room back)."""
	stop = route_engine.planned_stop(RR, req.name)
	if not stop:
		return
	taken = car_units([{"item_code": r.item_code, "qty": r.collected_qty} for r in req.items if flt(r.collected_qty)])
	route_engine.change_units(stop, taken)
	route_engine.mark_done(stop)


# ---------------------------------------------------------------------------
# 5. Receive (stock keeper): accept into the Main store, accept as damaged, or refuse
# ---------------------------------------------------------------------------

ACCEPT, DAMAGED, REFUSE = "Accepted", "Damaged", "Refused"


def receive(name: str, decisions: list) -> dict:
	"""``decisions``: one per **unit** taken: ``[{si_detail, decision (Accepted / Damaged / Refused),
	serial_nos (that unit's serials), reason}]``. Every unit of the ticket is decided, with its serials.

	* Accepted / Damaged: the unit leaves the Customer Items Transit Store (zero value) and the
	  return is made now (Credit Note, Return Delivery Note into the Main or the Damaged store, the
	  debt cleared, the order settled) and, if the customer has money to get, a Treasury Request.
	* Refused: the unit stays the customer's: it moves (zero value) into the Customer Items Store
	  and a support ticket waits in Customer Service ("Ready for Return") to give it back."""
	from delivery_management.api.drivers import _with_full_rights

	require_stock()
	req = _lock(name)
	if req.kind == AC and req.status == ASSIGNED:
		# The AC Tech brings the AC straight to the stock keeper: he takes all of it.
		for row in req.items:
			row.collected_qty, row.refused = row.qty, 0
		req.collected_on = now_datetime()
	else:
		_require_status(req, COLLECTED)
	if req.credit_note and not req.get("treasury_requests"):
		return _receive_old(req, decisions)
	per_row: dict[str, list] = {}
	for d in decisions or []:
		d = frappe._dict(d)
		if d.decision not in (ACCEPT, DAMAGED, REFUSE):
			frappe.throw(_("Accept, accept as damaged or refuse every unit."))
		if d.decision == REFUSE and not (d.reason or "").strip():
			frappe.throw(_("Say why each refused unit is refused."))
		d.serial_nos = [s.strip() for s in (d.serial_nos if isinstance(d.serial_nos, list) else (d.serial_nos or "").split()) if s.strip()]
		per_row.setdefault(d.si_detail, []).append(d)
	groups: dict[str, dict] = {}  # {store: {si_detail: {qty, serials}}}
	refused, transit_out = [], []
	for row in req.items:
		qty = flt(row.collected_qty)
		if not qty:
			continue
		units = per_row.get(row.si_detail) or []
		label = row.item_name or row.item_code
		if len(units) != int(round(qty)):
			frappe.throw(_("{0}: decide each of the {1} unit(s).").format(label, int(round(qty))))
		wanted = (row.serial_nos or "").split()
		got = [s for u in units for s in u.serial_nos]
		if wanted and sorted(got) != sorted(wanted):
			frappe.throw(_("{0}: scan exactly the serials that came back ({1}).").format(
				label, ", ".join(wanted)), title=_("Serial numbers"))
		if wanted:
			# Each unit carries its own serials: one per serialised part (a bundle: each part's).
			need, of_item = unit_parts(row.item_code), serial_items(wanted)
			for u in units:
				have: dict[str, int] = {}
				for sn in u.serial_nos:
					have[of_item.get(sn)] = have.get(of_item.get(sn), 0) + 1
				if have != need:
					frappe.throw(_("{0}: each unit needs its own serials ({1}).").format(label,
						", ".join(f"{c} × {q}" for c, q in need.items())), title=_("Serial numbers"))
		counts = {}
		for u in units:
			counts[u.decision] = counts.get(u.decision, 0) + 1
			transit_out.append((row, u))
			if u.decision == REFUSE:
				refused.append((row, u))
			else:
				store = _main_store() if u.decision == ACCEPT else _damaged_store()
				g = groups.setdefault(store, {}).setdefault(row.si_detail, {"qty": 0, "serials": []})
				g["qty"] += 1
				g["serials"] += u.serial_nos
		row.decision = ", ".join(f"{_(k)} {v}" for k, v in counts.items())
		row.decision_reason = "; ".join(u.reason.strip() for u in units if (u.reason or "").strip()) or None

	credit_notes, notes, requests, tickets = [], [], [], []
	with _with_full_rights() as user:  # the stock keeper: the Treasury sees who asked
		if req.get("transit_entry"):
			# Out of the customer items transit store (zero value) before the real return / the give-back.
			_zero_move(req, "Material Issue", [(row, u) for row, u in transit_out if u.decision != REFUSE], None)
			_zero_move(req, "Material Transfer", refused, _customer_store())
		for store, lines in groups.items():
			result = _return_goods(req, [{"si_detail": k, "returned_qty": v["qty"], "serial_nos": v["serials"]}
				for k, v in lines.items()], store, user)
			credit_notes.append(result["credit_note"])
			notes += result["return_notes"]
			if result["treasury_request"]:
				requests.append(result["treasury_request"])
		for row, u in refused:
			tickets += _give_back_ticket(req, row, u, moved=bool(req.get("transit_entry")))
	req.update({"status": DONE, "received_on": now_datetime(), "received_by": frappe.session.user,
		"credit_note": "\n".join(credit_notes) or None, "return_notes": "\n".join(notes) or None,
		"treasury_requests": "\n".join(requests) or None, "support_tickets": "\n".join(tickets) or None})
	req.save(ignore_permissions=True)
	_log("Return received", req, note="; ".join(f"{r.item_code}: {r.decision}" + (f" ({r.decision_reason})" if r.decision_reason else "")
		for r in req.items if r.get("decision")))
	return {"credit_notes": credit_notes, "treasury_requests": requests, "support_tickets": tickets}


def _customer_transit() -> str:
	from delivery_management.customer_support import flow

	return flow._transit()


def _customer_store() -> str:
	from delivery_management.customer_support import flow

	return flow.main_store()


def _to_transit(req, rows) -> str | None:
	"""At collection: the goods taken are still the customer's. They enter the Customer Items
	Transit Store at zero value (like support items), with their serials: no return document."""
	from delivery_management.api.drivers import _with_full_rights

	units = [(row, frappe._dict(serial_nos=(row.serial_nos or "").split(), qty=flt(row.collected_qty))) for row in rows]
	with _with_full_rights():
		return _zero_move(req, "Material Receipt", units, _customer_transit(), whole=True)


def _zero_move(req, purpose: str, units, target: str | None, whole: bool = False) -> str | None:
	"""One zero-value Stock Entry for ``units`` (``(row, unit)``): from the Customer Items Transit
	Store (not for a receipt) to ``target`` (none for an issue). A bundle moves by its parts."""
	source = None if purpose == "Material Receipt" else _customer_transit()
	items = []
	for row, u in units:
		qty = flt(u.get("qty")) if whole else 1
		for code, serial in _units(row.item_code, qty, u.serial_nos):
			items.append({"item_code": code, "qty": 1, "s_warehouse": source, "t_warehouse": target,
				"basic_rate": 0, "allow_zero_valuation_rate": 1, "conversion_factor": 1,
				"use_serial_batch_fields": 1 if serial else 0, "serial_no": serial or ""})
	if not items:
		return None
	se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": purpose, "purpose": purpose,
		"company": frappe.db.get_value("Warehouse", source or target, "company"), "remarks": _("Return pickup {0}: customer's goods, not our stock").format(req.name),
		"items": items})
	se.flags.ignore_permissions = True
	se.insert()
	se.submit()
	return se.name


def _receive_old(req, decisions) -> dict:
	"""A ticket collected before the stock keeper's check existed: its Credit Note and Return
	Delivery Note are made and its goods are in the Transit store. Accepted or damaged only:
	one Material Transfer from the Transit store into the Main or the Damaged store."""
	from delivery_management.api.drivers import _with_full_rights
	from delivery_management.transit.service import stores

	_main, transit = stores()
	# The dialog sends one decision per unit: an old ticket is decided per line (one transfer).
	given: dict = {}
	for d in decisions or []:
		d = frappe._dict(d)
		g = given.setdefault(d.si_detail, frappe._dict(d, reasons=[]))
		if g.decision != d.decision:
			frappe.throw(_("This ticket was credited at the door: give all units of an item the same decision."))
		if (d.reason or "").strip():
			g.reasons.append(d.reason.strip())
	for g in given.values():
		g.reason = "; ".join(g.reasons)
	rows = []
	for row in req.items:
		if not flt(row.collected_qty):
			continue
		g = given.get(row.si_detail)
		if not g or g.decision not in (ACCEPT, DAMAGED):
			frappe.throw(_("{0} was already credited at the door: accept it or accept it as damaged.").format(
				row.item_name or row.item_code))
		row.decision, row.decision_reason = g.decision, (g.reason or "").strip() or None
		target = _main_store() if g.decision == ACCEPT else _damaged_store()
		for code, serial in _units(row.item_code, flt(row.collected_qty), (row.serial_nos or "").split()):
			rows.append({"item_code": code, "qty": 1, "s_warehouse": transit, "t_warehouse": target,
				"conversion_factor": 1, "serial_no": serial, "use_serial_batch_fields": 1 if serial else 0})
	with _with_full_rights():
		se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
			"purpose": "Material Transfer", "company": req.company,
			"remarks": _("Return pickup {0} received").format(req.name), "items": rows})
		se.flags.ignore_permissions = True
		se.insert()
		se.submit()
	req.update({"status": DONE, "receive_entries": se.name, "received_on": now_datetime(),
		"received_by": frappe.session.user})
	req.save(ignore_permissions=True)
	_log("Return received", req)
	return {"credit_notes": [req.credit_note], "treasury_requests": [], "support_tickets": []}


def _main_store() -> str:
	from delivery_management.routes.stores import main_store

	return main_store().warehouse


def _damaged_store() -> str:
	store = frappe.db.get_single_value("Delivery Settings", "damaged_warehouse")
	if not store:
		frappe.throw(_("Set the Damaged Store in Delivery Settings (Support tab) first."))
	return store


def _return_goods(req, plan_lines, store: str, user: str) -> dict:
	"""The return of the accepted goods: Credit Note, Return Delivery Notes (an order) or stock on
	the Credit Note (a branch sale) into ``store``, the debt cleared, the order settled, and a
	Treasury Request for the customer's money."""
	from delivery_management.treasury.service import request_refund

	frappe.db.sql("select name from `tabSales Invoice` where name = %s for update", req.sales_invoice)
	si = frappe.get_doc(SI, req.sales_invoice)
	sale = service.get_sale(si.name, lock=True, exclude_request=req.name)
	plan = service._plan(sale, plan_lines)
	owed = flt(sale["outstanding_amount"])
	profile = frappe._dict(name=si.pos_profile, posa_cash_mode_of_payment=None)
	cn = service._credit_note(si, plan, store, None, profile, 0, owed)
	cn.remarks = _("Return pickup {0}: {1}").format(req.name, req.reason or "")
	tv_accounts.remove_from_sale(si.name, sale["sales_order"], tv_accounts.tv_units(
		[{"item_code": p.item_code, "qty": p.returned_qty, "conversion_factor": p.conversion_factor} for p in plan]))
	return_notes = [] if cint(si.update_stock) else service._return_delivered(plan, store)
	cn.submit()
	service._clear_debt(si.name, cn.name)
	if sale["sales_order"]:
		service.settle_order(sale["sales_order"])
	request = request_refund(source="Stock Keeper", credit_note=cn.name, return_request=req.name, requested_by=user,
		return_notes=return_notes, note=_("Return pickup {0} accepted by the stock keeper: {1}").format(req.name, req.reason or ""))
	return {"credit_note": cn.name, "return_notes": return_notes, "treasury_request": request}


def _give_back_ticket(req, row, unit, moved: bool) -> list[str]:
	"""A refused unit goes back to the customer: a support ticket per stock unit (a bundle by its
	parts), its item in the Customer Items Store (zero value, not our stock), waiting for Customer
	Service to book the trip back (step Ready for Return)."""
	from delivery_management.customer_support import flow
	from delivery_management.customer_support import tickets as t

	made = []
	for item_code, serial in _units(row.item_code, 1, unit.serial_nos):
		name = t.create_ticket({
			"subject": _("Refused return {0}: give back to the customer").format(req.name),
			"description": _("The stock keeper refused this returned item: {0}").format(unit.reason),
			"customer_phone": req.phone, "customer": req.customer, "sales_invoice": req.sales_invoice,
			"item_code": item_code, "serial_no": serial,
			"area": req.area, "block_no": req.block_no, "road_no": req.road_no, "building_no": req.building_no,
			"address": req.address, "latitude": req.latitude, "longitude": req.longitude,
		})
		ticket = frappe.get_doc(t.ISSUE, name)
		if moved:
			ticket.sm_warehouse = flow.main_store()  # moved there with the others
		else:
			flow._move(ticket, "Material Receipt", None, flow.main_store(), serial)
		flow._set_step(ticket, t.STEP_READY)
		t._save(ticket)
		t.add_note(ticket, _("Refused return"), _("In the Customer Items Store. Book a time to give it back."))
		made.append(name)
	return made


def _units(item_code: str, qty: float, serials: list[str]) -> list[tuple[str, str | None]]:
	"""``(item, serial)`` per stock unit: a bundle by its parts (each part's serials), an item by
	its serials, else one per unit."""
	parts = service._bundle_parts(item_code) or {item_code: 1}
	of_item = dict(frappe.get_all("Serial No", filters={"name": ["in", serials or [""]]}, fields=["name", "item_code"],
		as_list=True))
	units = []
	for code, per in parts.items():
		if not frappe.get_cached_value("Item", code, "is_stock_item"):
			continue
		mine = [s for s in serials if of_item.get(s) == code]
		units += [(code, s) for s in mine] if mine else [(code, None)] * int(round(qty * per))
	return units


def unit_parts(item_code: str) -> dict[str, int]:
	"""Serials one unit brings, per item: a bundle one per serialised part (by its qty), a
	serialised item 1, else none."""
	parts = service._bundle_parts(item_code) or {item_code: 1}
	return {c: int(round(q)) for c, q in parts.items() if frappe.get_cached_value("Item", c, "has_serial_no")}


def serial_items(serials: list[str]) -> dict[str, str]:
	return dict(frappe.get_all("Serial No", filters={"name": ["in", serials or [""]]}, fields=["name", "item_code"],
		as_list=True))


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------

LIST_FIELDS = ["name", "status", "kind", "customer", "customer_name", "phone", "sales_invoice", "sales_order",
	"area", "block_no", "road_no", "building_no", "address", "latitude", "longitude", "car", "delivery_date",
	"delivery_time", "ac_date", "ac_units",
	"driver", "driver_name", "return_value", "max_refund", "reason", "notes", "not_home_count", "credit_note",
	"return_notes", "treasury_requests", "support_tickets", "transit_entry", "collected_on",
	"received_on", "receive_entries", "cancel_reason", "creation", "modified"]


def full_address(r) -> str:
	parts = [r.get("area"), r.get("block_no") and f"Block {r['block_no']}", r.get("road_no") and f"Road {r['road_no']}",
		r.get("building_no") and f"Building {r['building_no']}", r.get("address")]
	return ", ".join(p for p in parts if p)


def with_items(rows: list) -> list:
	"""The rows with their items (one query) and their address in one line."""
	items: dict = {}
	if rows:
		for i in frappe.get_all("Return Request Item", filters={"parent": ["in", [r.name for r in rows]]},
				fields=["parent", "si_detail", "item_code", "item_name", "qty", "serial_nos", "unit_value",
					"collected_qty", "refused", "refuse_reason", "decision", "decision_reason"], order_by="idx"):
			items.setdefault(i.parent, []).append(i)
	for lst in items.values():
		for i in lst:
			# The dialog places each scanned serial in the next unit still missing that part.
			i.unit_parts = unit_parts(i.item_code)
			i.serials_per_unit = sum(i.unit_parts.values())
			i.serial_items = serial_items((i.serial_nos or "").split())
	for r in rows:
		r["items"] = items.get(r.name, [])
		r["delivery_time"] = str(r.delivery_time) if r.get("delivery_time") else None
		r["full_address"] = full_address(r)
	return rows


def listing(status=None, search=None, driver=None, limit=50, offset=0, order_by="creation desc", kind=None) -> dict:
	filters = {"kind": kind} if kind else {}
	if status:
		filters["status"] = ["in", status] if isinstance(status, (list, tuple)) else status
	if driver:
		filters["driver"] = driver
	or_filters = None
	if search:
		q = f"%{search.strip()}%"
		or_filters = {"name": ["like", q], "customer_name": ["like", q], "phone": ["like", q],
			"sales_invoice": ["like", q], "sales_order": ["like", q]}
	total = len(frappe.get_all(RR, filters=filters, or_filters=or_filters, pluck="name", limit=1000))
	rows = frappe.get_all(RR, filters=filters, or_filters=or_filters, fields=LIST_FIELDS, order_by=order_by,
		limit=min(cint(limit) or 50, 200), start=cint(offset))
	return {"rows": with_items(rows), "total": total}
