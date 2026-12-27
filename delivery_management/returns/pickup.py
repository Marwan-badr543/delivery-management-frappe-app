"""Return tickets: the customer calls, a driver collects the goods (Return Request).

1. **Booked** — on the call, Customer Service picks the sale, the items (serials), the reason,
   the address and a time: a delivery slot (goods) or AC units on a day (AC uninstall). The
   ticket is made and the time is held in one step. The units are held too: they cannot be
   returned again (POS or another ticket).
2. **Assigned** — a TV Driver (goods) or an AC Tech (AC), in Driver Assignment, with the same
   busy / daily-unit checks as orders.
3. **Collected** — at the door the driver checks each item (serials) and takes it, or leaves
   it. What he takes is good: there is no condition check. In one step, as he leaves:
   * a Return Delivery Note (an order) or a Credit Note with stock (a branch sale) brings the
     goods into the **Transit store** (Goods in Transit);
   * the Credit Note clears what the customer still owes; the rest is his credit;
   * if the customer took the money (the driver ticks it, picks the way and the customer
     signs), a Payment Entry pays the credit from that way's own account (Cash from the company
     cash account, nothing is held by the driver). The signature goes on the ticket, the Credit
     Note and the return note. Not taken:
     the credit stays open on the Credit Note, management pays it later.
4. **Done** — the stock keeper scans the goods into the Main store (Stock Keeper page).

Not home: the time is freed and the ticket goes back to **New**: Customer Service books a new
time. Cancelled: only before it is collected; the time is freed.
"""

from __future__ import annotations

import base64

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
GOODS, AC = "Goods", "AC"
# The ways the driver can give the money back (Mode of Payment names; made by returns.setup).
REFUND_MODES = ("Cash", "Bank", "Benefit", "Floos")
ADDRESS = ("area", "block_no", "road_no", "building_no", "address")
OFFICE_ROLES = ("System Manager", "Delivery Manager", "Support Team")
STOCK_ROLES = ("System Manager", "Stock Manager", "Stock User")
MAX_SIGNATURE_BYTES = 2 * 1024 * 1024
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


def refund_modes() -> list[str]:
	"""The enabled refund ways, in the order of ``REFUND_MODES`` (names as saved)."""
	found = {m.lower(): m for m in frappe.get_all("Mode of Payment", filters={"enabled": 1,
		"name": ["in", REFUND_MODES]}, pluck="name")}
	return [found[m.lower()] for m in REFUND_MODES if m.lower() in found]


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


def collect(name: str, lines: list, took_money=0, refund_mode: str | None = None, signature: str | None = None) -> dict:
	"""``lines``: ``[{si_detail, serial_nos, refused, refuse_reason}]`` — each item taken (its
	serials checked) or left at the customer. ``took_money``: the customer got his money now,
	by ``refund_mode`` (Cash / Bank / Benefit / Floos), and signed (``signature``: a PNG data
	URL). Nothing taken: back to New."""
	from delivery_management.api.drivers import _with_full_rights

	req = _lock(name)
	_require_driver_or_office(req)
	_require_status(req, ASSIGNED)
	took_money = cint(took_money)
	if took_money:
		if refund_mode not in refund_modes():
			frappe.throw(_("Choose how the customer got the money: {0}.").format(", ".join(refund_modes())))
		if not signature:
			frappe.throw(_("The customer signs that he got the money."))
	given = {frappe._dict(r).si_detail: frappe._dict(r) for r in lines or []}
	plan_lines, left = [], []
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
		plan_lines.append({"si_detail": row.si_detail, "returned_qty": row.qty, "serial_nos": list(serials)})

	if not plan_lines:
		driver = req.driver
		_free_time(req, went=True)
		req.update({"status": NEW, "driver": None, "driver_name": None, "delivery_date": None, "delivery_time": None,
			"ac_date": None})
		req.save(ignore_permissions=True)
		_log("Return refused", req, driver=driver, note="; ".join(f"{r.item_code}: {r.refuse_reason}" for r in left))
		return {"status": NEW, "refund": 0}

	with _with_full_rights():
		result = _collect_goods(req, plan_lines, refund_mode if took_money else None)
	if req.kind == GOODS:
		_finish_stop(req)
	req.update({"status": COLLECTED, "collected_on": now_datetime(), "customer_took_money": took_money, **result})
	if took_money:
		# The customer's signature stays on the ticket, the Credit Note and the return notes.
		content = _signature_content(signature)
		req.refund_signature = _attach_signature(RR, req.name, content, f"refund_signature_{req.name}.png", "refund_signature")
		for doctype, doc in [(SI, req.credit_note)] + [("Delivery Note", n) for n in (req.return_notes or "").split()]:
			if doc:
				_attach_signature(doctype, doc, content, f"signature_{req.name}.png")
	req.save(ignore_permissions=True)
	_log("Return collected", req, driver=req.driver, amount=flt(req.return_value),
		note="; ".join(f"{r.item_code} left: {r.refuse_reason}" for r in left) or None)
	return {"status": COLLECTED, "refund": flt(req.refund_amount), "refund_mode": req.refund_mode,
		"credit": flt(result.get("open_credit")), "credit_note": req.credit_note}


def _finish_stop(req) -> None:
	"""The car carries what was taken (items left at the customer give their room back)."""
	stop = route_engine.planned_stop(RR, req.name)
	if not stop:
		return
	taken = car_units([{"item_code": r.item_code, "qty": r.collected_qty} for r in req.items if flt(r.collected_qty)])
	route_engine.change_units(stop, taken)
	route_engine.mark_done(stop)


def _collect_goods(req, plan_lines, refund_mode: str | None) -> dict:
	"""The documents of the pickup: goods into the Transit store, the Credit Note, the debt
	cleared, and the refund when the customer took it."""
	from delivery_management.transit.service import stores

	_main, transit = stores()
	frappe.db.sql("select name from `tabSales Invoice` where name = %s for update", req.sales_invoice)
	si = frappe.get_doc(SI, req.sales_invoice)
	sale = service.get_sale(si.name, lock=True, exclude_request=req.name)
	plan = service._plan(sale, plan_lines)
	owed = flt(sale["outstanding_amount"])
	profile = frappe._dict(name=si.pos_profile, posa_cash_mode_of_payment=None)
	cn = service._credit_note(si, plan, transit, None, profile, 0, owed)
	cn.remarks = _("Return pickup {0}: {1}").format(req.name, req.reason or "")
	tv_accounts.remove_from_sale(si.name, sale["sales_order"], tv_accounts.tv_units(
		[{"item_code": p.item_code, "qty": p.returned_qty, "conversion_factor": p.conversion_factor} for p in plan]))
	return_notes = [] if cint(si.update_stock) else service._return_delivered(plan, transit)
	cn.submit()
	service._clear_debt(si.name, cn.name)
	if sale["sales_order"]:
		service.settle_order(sale["sales_order"])
	credit = -flt(frappe.db.get_value(SI, cn.name, "outstanding_amount"))
	refund_entry, refund = None, 0
	if refund_mode and credit > 0.0005:
		refund = flt(credit, 3)
		refund_entry = _refund(req, cn.name, refund, refund_mode)
	return {"credit_note": cn.name, "return_notes": "\n".join(return_notes) or None, "refund_entry": refund_entry,
		"refund_mode": refund_mode if refund_entry else None, "refund_amount": refund,
		"open_credit": max(credit - refund, 0)}


def _refund(req, credit_note: str, amount: float, mode: str) -> str:
	"""Pay the customer (Debtors ← the way's own account). Cash comes straight out of the
	company's cash account: nothing is held by the driver and nothing waits in Goods in Transit."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

	pe = get_payment_entry(SI, credit_note)
	pe.set("references", [])
	pe.append("references", {"reference_doctype": SI, "reference_name": credit_note, "allocated_amount": -amount})
	pe.mode_of_payment = mode
	pe.paid_from = get_bank_cash_account(mode, req.company)["account"]
	pe.paid_from_account_currency = frappe.get_cached_value("Account", pe.paid_from, "account_currency")
	pe.paid_amount = pe.received_amount = amount
	pe.update({"reference_no": req.name, "reference_date": frappe.utils.nowdate(),
		"remarks": _("Refund of return pickup {0}, paid by {1} at the door").format(req.name, req.driver_name or req.driver)})
	pe.flags.ignore_permissions = True
	pe.insert()
	pe.submit()
	log.add("Refund", sales_order=req.sales_order, sales_invoice=req.sales_invoice, amount=amount,
		mode_of_payment=mode, driver=req.driver, reference=("Payment Entry", pe.name))
	return pe.name


def _signature_content(data_url: str) -> bytes:
	data = data_url.split(",", 1)[1] if "," in data_url[:100] else data_url
	content = base64.b64decode(data)
	if len(content) > MAX_SIGNATURE_BYTES:
		frappe.throw(_("The signature is too large."))
	return content


def _attach_signature(doctype: str, name: str, content: bytes, filename: str, field: str | None = None) -> str:
	file = frappe.get_doc({"doctype": "File", "file_name": filename, "attached_to_doctype": doctype,
		"attached_to_name": name, "attached_to_field": field, "content": content, "is_private": 1})
	file.flags.ignore_permissions = True
	file.insert()
	return file.file_url


# ---------------------------------------------------------------------------
# 5. Receive (stock keeper)
# ---------------------------------------------------------------------------


def stock_lines(req) -> list[dict]:
	"""What came back into the Transit store, one line per stock item (a bundle by its parts)."""
	merged: dict[str, dict] = {}

	def add(code, qty, serials):
		line = merged.setdefault(code, {"item_code": code, "item_name": frappe.get_cached_value("Item", code, "item_name"),
			"qty": 0, "serials": []})
		line["qty"] += qty
		line["serials"] += serials

	for row in req.items:
		if not flt(row.collected_qty):
			continue
		serials = (row.serial_nos or "").split()
		parts = service._bundle_parts(row.item_code)
		if parts:
			items = dict(frappe.get_all("Serial No", filters={"name": ["in", serials or [""]]},
				fields=["name", "item_code"], as_list=True))
			for code, per in parts.items():
				if frappe.get_cached_value("Item", code, "is_stock_item"):
					add(code, flt(row.collected_qty) * per, [s for s in serials if items.get(s) == code])
		elif frappe.get_cached_value("Item", row.item_code, "is_stock_item"):
			cf = flt(frappe.db.get_value("Sales Invoice Item", row.si_detail, "conversion_factor")) or 1
			add(row.item_code, flt(row.collected_qty) * cf, serials)
	for line in merged.values():
		line["has_serial_no"] = bool(line["serials"])
	return list(merged.values())


def receive(name: str, scans: dict | None = None) -> str:
	"""The stock keeper scans every serial that came back; the goods move from the Transit
	store into the Main store. Returns the Stock Entry."""
	from delivery_management.api.drivers import _with_full_rights
	from delivery_management.transit.service import stores

	require_stock()
	req = _lock(name)
	_require_status(req, COLLECTED)
	main, transit = stores()
	scans = scans or {}
	rows = []
	for line in stock_lines(req):
		if line["serials"]:
			got = [s.strip() for s in scans.get(line["item_code"]) or [] if s and s.strip()]
			if sorted(got) != sorted(line["serials"]):
				frappe.throw(_("{0}: scan exactly the serials that came back ({1}).").format(
					line["item_code"], ", ".join(line["serials"])), title=_("Serial numbers"))
		rows.append({"item_code": line["item_code"], "qty": line["qty"], "s_warehouse": transit, "t_warehouse": main,
			"conversion_factor": 1, "serial_no": "\n".join(line["serials"]) or None,
			"use_serial_batch_fields": 1 if line["serials"] else 0})
	if not rows:
		frappe.throw(_("Nothing to receive."))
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
	return se.name


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------

LIST_FIELDS = ["name", "status", "kind", "customer", "customer_name", "phone", "sales_invoice", "sales_order",
	"area", "block_no", "road_no", "building_no", "address", "latitude", "longitude", "car", "delivery_date",
	"delivery_time", "ac_date", "ac_units",
	"driver", "driver_name", "return_value", "max_refund", "reason", "notes", "not_home_count", "credit_note",
	"return_notes", "refund_entry", "refund_mode", "refund_amount", "customer_took_money", "collected_on",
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
					"collected_qty", "refused", "refuse_reason"], order_by="idx"):
			items.setdefault(i.parent, []).append(i)
	for r in rows:
		r["items"] = items.get(r.name, [])
		r["delivery_time"] = str(r.delivery_time) if r.get("delivery_time") else None
		r["full_address"] = full_address(r)
	return rows


def listing(status=None, search=None, driver=None, limit=50, offset=0, order_by="creation desc") -> dict:
	filters = {}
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
