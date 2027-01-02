"""Endpoints of the Driver Assignment, Delivery Schedule and Installation Statistics pages.

Access (System Manager = admin in the old system):
* Driver Assignment: System Manager / Delivery Manager.
* Delivery Schedule: everyone sees all orders (a filter shows one's own). Acting on an order:
  the staff of its car (TV / other goods), its AC Tech (AC), System Manager / Delivery Manager.
* Installation Statistics: only System Manager sees everyone; others see their own numbers.
"""

from __future__ import annotations

import base64
import re
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_months, cint, flt, getdate, nowdate, strip_html

from delivery_management.drivers import assignment as asg
from delivery_management.drivers.delivery_note import DELIVERED, ON_THE_WAY, RETURNED, sales_order_of
from delivery_management.drivers import stats
from delivery_management.orders import payments
from delivery_management.routes import cars as car_utils
from delivery_management.returns import service as returns
from delivery_management.transit import cash
from delivery_management.transit import service as transit

DN = "Delivery Note"
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
SIGNATURE_PREFIX = "signature_"
SALE_PRINT_FORMAT = "Show Satellite Tax Invoice"  # invoices and Credit Notes printed for the customer
MEDIA_EXTENSIONS = ("jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "mp4", "mov", "webm", "3gp", "mkv")


@contextmanager
def _with_full_rights():
	"""Run ERPNext code that re-checks desk permissions, after our own access check.

	``frappe.set_user`` also replaces the session id and data; they are put back, or
	the caller's browser would be logged out by the response cookie.
	"""
	session = frappe.local.session
	user, sid, data = session.user, session.sid, session.data
	form_dict = frappe.local.form_dict
	acting = frappe.flags.dm_real_user
	frappe.set_user("Administrator")
	frappe.flags.dm_real_user = acting or user  # the history records who really did it
	try:
		yield user
	finally:
		frappe.set_user(user)
		frappe.flags.dm_real_user = acting
		frappe.local.session.sid = sid
		frappe.local.session.data = data
		frappe.local.form_dict = form_dict


def _require_manager():
	if not asg.can_manage():
		frappe.throw(_("Only a System Manager or Delivery Manager can do this."), frappe.PermissionError)


def _require_staff():
	if not (asg.can_manage() or asg.is_driver()):
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def can_act(row, user: str | None = None) -> bool:
	"""AC: its AC Tech. Other orders: the staff of its car. Managers: all."""
	user = user or frappe.session.user
	if asg.can_manage(user):
		return True
	if row.get("order_type", row.get("dm_delivery_type")) == asg.TYPE_AC:
		return row.get("driver", row.get("dm_driver")) == user
	car = row.get("car", row.get("dm_car"))
	return bool(car) and car_utils.can_act(car, user)


def _require_order_access(delivery_note: str) -> None:
	"""Acting on an order (see :func:`can_act`)."""
	row = frappe.db.get_value(DN, delivery_note, ["dm_delivery_type", "dm_driver", "dm_car"], as_dict=True)
	if not row or not can_act(row):
		frappe.throw(_("Only the staff of this order's car (or its AC Tech) can do this."), frappe.PermissionError)


def _type(order_type: str) -> str:
	if order_type not in (asg.TYPE_AC, asg.TYPE_NON_AC):
		frappe.throw(_("Unknown order type {0}").format(order_type))
	return order_type


def _date_column(order_type: str) -> str:
	"""AC orders are worked on their installation day."""
	return "dn.dm_work_date"  # the installation day for AC (drivers.delivery_note.set_work_date), indexed


# ---------------------------------------------------------------------------
# Shared row building
# ---------------------------------------------------------------------------

_ROW_FIELDS = """dn.name, dn.customer, dn.customer_name, dn.contact_mobile, dn.docstatus, dn.status, dn.dm_delivery_status,
	dn.dm_delivery_type as order_type, dn.dm_driver as driver, dn.dm_delivery_area as area,
	dn.dm_delivery_date as delivery_date, dn.dm_delivery_time as delivery_time,
	dn.dm_ac_installation_date as ac_date, dn.dm_ac_units as ac_units, dn.dm_block_no as block_no,
	dn.dm_road_no as road_no, dn.dm_building_no as building_no, dn.shipping_address, dn.address_display,
	dn.grand_total, dn.posting_date, dn.dm_car as car, dn.dm_latitude as latitude, dn.dm_longitude as longitude"""


def format_address(row) -> str:
	parts = [row.get("area")]
	for label, field in ((_("Block"), "block_no"), (_("Road"), "road_no"), (_("Building"), "building_no")):
		if row.get(field):
			parts.append(f"{label} {row.get(field)}")
	parts = [p for p in parts if p]
	if len(parts) > 1:
		return ", ".join(parts)
	text = strip_html((row.get("shipping_address") or row.get("address_display") or "").replace("<br>", ", "))
	text = re.sub(r"\s*,\s*(,\s*)+", ", ", text).strip(" ,\n")
	return text or ", ".join(parts)


def _phones(rows) -> dict:
	customers = list({r.customer for r in rows if r.customer and not r.contact_mobile})
	if not customers:
		return {}
	return dict(frappe.get_all("Customer", filters={"name": ["in", customers]}, fields=["name", "mobile_no"],
		as_list=True))


def _full_names(users) -> dict:
	users = [u for u in set(users) if u]
	if not users:
		return {}
	return {u.name: u.full_name or u.name for u in
		frappe.get_all("User", filters={"name": ["in", users]}, fields=["name", "full_name"])}


def payment_summary(delivery_notes: list[str]) -> dict[str, dict]:
	"""Paid / outstanding of the Sales Invoice(s) of each Delivery Note's order.

	Goods returned are not paid money: the total is net of the order's Credit Notes.
	"""
	if not delivery_notes:
		return {}
	links = frappe.db.sql(
		"""select distinct dni.parent as dn, coalesce(nullif(dni.against_sales_invoice, ''), sii.parent) as si
		from `tabDelivery Note Item` dni
		left join `tabSales Invoice Item` sii on sii.sales_order = dni.against_sales_order
			and ifnull(dni.against_sales_order, '') != '' and sii.docstatus = 1
		where dni.parent in %(dns)s""",
		{"dns": tuple(delivery_notes)},
		as_dict=True,
	)
	invoices = list({l.si for l in links if l.si})
	si = {}
	if invoices:
		returned = dict(frappe.db.sql("""select return_against, sum(if(rounded_total = 0, grand_total, rounded_total))
			from `tabSales Invoice` where docstatus = 1 and is_return = 1 and return_against in %(si)s
			group by return_against""", {"si": invoices}))
		for r in frappe.get_all("Sales Invoice", filters={"name": ["in", invoices], "docstatus": 1,
				"is_return": 0}, fields=["name", "rounded_total", "grand_total", "outstanding_amount", "currency"]):
			r.total = flt(r.rounded_total or r.grand_total) + flt(returned.get(r.name))
			r.outstanding = max(flt(r.outstanding_amount), 0)
			si[r.name] = r
	out = {}
	for dn in delivery_notes:
		rows = [si[l.si] for l in links if l.dn == dn and l.si in si]
		total = sum(r.total for r in rows)
		outstanding = sum(r.outstanding for r in rows)
		out[dn] = {
			"invoices": [r.name for r in rows],
			"total": total,
			"paid": max(total - outstanding, 0),
			"outstanding": outstanding,
			"currency": rows[0].currency if rows else None,
			"status": "No Invoice" if not rows else ("Paid" if outstanding <= 0.005 else
				("Unpaid" if outstanding >= total - 0.005 else "Partly Paid")),
		}
	return out


def _finish_rows(rows) -> list[dict]:
	phones = _phones(rows)
	names = _full_names(r.driver for r in rows)
	pay = payment_summary([r.name for r in rows])
	for r in rows:
		r.phone = r.contact_mobile or phones.get(r.customer)
		r.address = format_address(r)
		r.driver_name = names.get(r.driver)
		r.payment = pay.get(r.name)
		r.work_date = (r.ac_date or r.delivery_date) if r.order_type == asg.TYPE_AC else r.delivery_date
		r.delivery_time = r.delivery_time and str(r.delivery_time)
		r.can_act = can_act(r)
		for f in ("shipping_address", "address_display", "contact_mobile"):
			r.pop(f, None)
	return rows


# ---------------------------------------------------------------------------
# Driver Assignment page
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_areas():
	"""Area names for the page filters (drivers have no read access to Delivery Area)."""
	_require_staff()
	return frappe.get_all("Delivery Area", pluck="name", order_by="name asc", ignore_permissions=True)


@frappe.whitelist()
def get_drivers(order_type, with_technicians=0):
	"""The TV Drivers / AC Techs (the TV Drivers make the support trips too)."""
	_require_staff()
	return asg.drivers_for(_type(order_type))


@frappe.whitelist()
def get_assignment_orders(order_type, search=None, assigned_status=None, driver=None, area=None,
		delivery_date=None, limit=20, offset=0):
	"""Delivery Notes not delivered yet (draft: in the store, out with the driver or coming
	back) of one type, earliest first: the driver can change at any of these times."""
	_require_manager()
	if _type(order_type) != asg.TYPE_AC:
		frappe.throw(_("Driver Assignment is for AC orders. TV and other orders go with their car (Car Routes)."))
	order_type = asg.TYPE_AC
	date_col = _date_column(order_type)
	conditions = ["dn.docstatus = 0", "dn.is_return = 0", "dn.dm_delivery_type = %(type)s"]
	values = {"type": order_type}
	if assigned_status == "assigned":
		conditions.append("dn.dm_driver is not null and dn.dm_driver != ''")
	elif assigned_status == "unassigned":
		conditions.append("(dn.dm_driver is null or dn.dm_driver = '')")
	if driver:
		conditions.append("dn.dm_driver = %(driver)s")
		values["driver"] = driver
	if area:
		conditions.append("dn.dm_delivery_area = %(area)s")
		values["area"] = area
	if delivery_date:
		conditions.append(f"{date_col} = %(day)s")
		values["day"] = getdate(delivery_date)
	if search:
		conditions.append("""(dn.name like %(search)s or dn.customer_name like %(search)s
			or dn.contact_mobile like %(search)s or dn.customer like %(search)s)""")
		values["search"] = f"%{search.strip()}%"
	where = " and ".join(conditions)
	# The page offers 10 to 100 per page: never more, whatever is asked.
	limit, offset = min(cint(limit) or 20, 100), max(cint(offset), 0)
	# AC return pickups are listed with the orders, one sorted page of all.
	parts = [f"""select 'dn' as kind, dn.name, {date_col} as d, dn.dm_delivery_time as tm from `tabDelivery Note` dn
		where {where}"""]
	return_where, return_values = _return_filters(order_type, assigned_status, driver, area, delivery_date, search)
	parts.append(f"""select 'return', rr.name, rr.delivery_date, rr.delivery_time from `tabReturn Request` rr
		where {return_where}""")
	values.update(return_values)
	union = " union all ".join(parts)
	total = frappe.db.sql(f"select count(*) from ({union}) u", values)[0][0]
	keys = frappe.db.sql(f"""select kind, name from ({union}) u order by d is null, d asc, tm asc, name asc
		limit %(limit)s offset %(offset)s""", {**values, "limit": limit, "offset": offset}, as_dict=True)
	dns = [k.name for k in keys if k.kind == "dn"]
	by_name = {r.name: r for r in _finish_rows(frappe.db.sql(
		f"select {_ROW_FIELDS} from `tabDelivery Note` dn where dn.name in %(names)s", {"names": dns},
		as_dict=True))} if dns else {}
	by_name.update({r["name"]: r for r in _return_rows([k.name for k in keys if k.kind == "return"])})
	rows = [by_name[k.name] for k in keys if k.name in by_name]
	return {"rows": rows, "total": total, "untyped": untyped_orders(),
		"loads": driver_loads(order_type, getdate(delivery_date)) if delivery_date else {}}


def driver_loads(order_type: str, day) -> dict:
	"""``{driver: [jobs, left]}`` on one day (left = not delivered yet): one grouped query on
	the indexed day column (plus the support trips for TV drivers), whatever the number of
	drivers or orders."""
	loads = {d: [cint(n), cint(left)] for d, n, left in frappe.db.sql(f"""select dn.dm_driver, count(*),
		sum(dn.docstatus = 0) from `tabDelivery Note` dn
		where {_date_column(order_type)} = %(day)s and dn.docstatus < 2 and dn.is_return = 0
		and dn.dm_delivery_type = %(type)s and dn.dm_driver is not null and dn.dm_driver != ''
		group by dn.dm_driver""", {"day": day, "type": order_type})}
	return loads


def _return_filters(order_type, assigned_status, driver, area, delivery_date, search) -> tuple[str, dict]:
	"""Return pickups waiting for (or with) a driver: Booked / Assigned, goods or AC."""
	conditions = ["rr.kind = %(rr_kind)s", "rr.status in ('Booked', 'Assigned')"]
	values = {"rr_kind": "AC" if order_type == asg.TYPE_AC else "Goods"}
	if assigned_status == "assigned":
		conditions.append("rr.driver is not null and rr.driver != ''")
	elif assigned_status == "unassigned":
		conditions.append("(rr.driver is null or rr.driver = '')")
	if driver:
		conditions.append("rr.driver = %(driver)s")
	if area:
		conditions.append("rr.area = %(area)s")
	if delivery_date:
		conditions.append("rr.delivery_date = %(day)s")
	if search:
		conditions.append("""(rr.name like %(search)s or rr.customer_name like %(search)s
			or rr.phone like %(search)s or rr.sales_invoice like %(search)s)""")
	return " and ".join(conditions), values


def _return_rows(names: list[str]) -> list[dict]:
	if not names:
		return []
	from delivery_management.api.return_requests import as_order_row
	from delivery_management.returns import pickup

	rows = frappe.get_all(pickup.RR, filters={"name": ["in", names]}, fields=pickup.LIST_FIELDS)
	return [frappe._dict(as_order_row(r)) for r in pickup.with_items(rows)]


def untyped_orders() -> list[dict]:
	"""Draft Delivery Notes with AC and non-AC items and no Order Type chosen yet."""
	# No ifnull() on the column, so the (type, docstatus, work date) index is used.
	return frappe.db.sql("""select name, customer_name, posting_date from `tabDelivery Note`
		where (dm_delivery_type is null or dm_delivery_type = '') and docstatus = 0 and is_return = 0
		order by posting_date asc limit 50""", as_dict=True)


@frappe.whitelist()
def get_driver_options(delivery_note):
	_require_manager()
	return asg.availability(delivery_note)


@frappe.whitelist(methods=["POST"])
def assign_driver(delivery_note, driver=None):
	_require_manager()
	if not driver:
		return asg.unassign(delivery_note)
	return asg.assign(delivery_note, driver)


@frappe.whitelist()
def get_ac_loads(work_date):
	_require_manager()
	loads, global_max = asg.ac_loads(work_date)
	return {"work_date": getdate(work_date), "max_orders_per_day": global_max, "loads": loads}


@frappe.whitelist(methods=["POST"])
def set_ac_limit(driver, work_date, max_orders=None):
	_require_manager()
	asg.set_day_limit(driver, work_date, max_orders)
	return get_ac_loads(work_date)


# ---------------------------------------------------------------------------
# Delivery Schedule page (drivers)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_schedule(order_type, start_date=None, end_date=None, status=None, search=None, driver=None, area=None,
		mine=0, car=None):
	"""Delivery Notes out of the store (On the way, Returned) or delivered in a date range.
	Everyone sees all. ``mine``: only the user's own (his cars' orders, or his AC jobs)."""
	_require_staff()
	order_type = _type(order_type)
	date_col = _date_column(order_type)
	start = getdate(start_date or nowdate())
	end = getdate(end_date or add_months(start, 1))
	conditions = ["dn.docstatus < 2", "dn.is_return = 0", "dn.dm_delivery_type = %(type)s",
		# Out of the store (with a driver), or booked and still in the store (a car / an AC Tech given).
		"""((dn.dm_delivery_status in %(states)s and ifnull(dn.dm_driver, '') != '')
			or (dn.docstatus = 0 and ifnull(dn.dm_delivery_status, '') = ''
				and (ifnull(dn.dm_car, '') != '' or ifnull(dn.dm_driver, '') != '')))""",
		f"{date_col} between %(start)s and %(end)s"]
	values = {"type": order_type, "start": start, "end": end, "states": (ON_THE_WAY, RETURNED, DELIVERED)}
	my_cars = None
	if cint(mine) and order_type == asg.TYPE_AC:
		conditions.append("dn.dm_driver = %(me)s")
		values["me"] = frappe.session.user
	elif cint(mine):
		my_cars = car_utils.cars_of()
		conditions.append("dn.dm_car in %(my_cars)s")
		values["my_cars"] = tuple(my_cars) or ("",)
	elif car and order_type != asg.TYPE_AC:
		my_cars = [car]
		conditions.append("dn.dm_car = %(car)s")
		values["car"] = car
	elif driver:
		conditions.append("dn.dm_driver = %(driver)s")
		values["driver"] = driver
	# The status is filtered after the counts (below): the status buttons show every count.
	if area:
		conditions.append("dn.dm_delivery_area = %(area)s")
		values["area"] = area
	if search:
		conditions.append("(dn.name like %(search)s or dn.customer_name like %(search)s or dn.contact_mobile like %(search)s)")
		values["search"] = f"%{search.strip()}%"
	rows = frappe.db.sql(
		f"""select {_ROW_FIELDS} from `tabDelivery Note` dn where {' and '.join(conditions)}
		order by {date_col} asc, dn.dm_delivery_time asc, dn.name asc limit 1000""",  # safety cap
		values,
		as_dict=True,
	)
	rows = _finish_rows(rows)
	# Return pickups of this type, among the orders, by day and time.
	from delivery_management.api.return_requests import schedule_rows

	from delivery_management.returns import pickup

	returns = schedule_rows("AC" if order_type == asg.TYPE_AC else "Goods", start, end,
		driver=driver, search=search, area=area, cars=my_cars)
	for r in returns:
		r["can_act"] = can_act({"order_type": order_type, "driver": r.get("driver"), "car": r.get("car")})
	if order_type != asg.TYPE_AC:  # the maintenance visits go with the TV / Non AC orders
		from delivery_management.api.support import schedule_trips

		visits = schedule_trips(start, end, search=search, cars=my_cars, area=area)
		for r in visits:
			r["can_act"] = can_act({"order_type": order_type, "driver": r.get("driver"), "car": r.get("car")})
		returns = returns + visits
	if returns:
		rows = sorted(rows + returns, key=lambda r: (str(r.get("work_date") or ""), _hhmm(r.get("delivery_time")),
			r.get("name")))
	# Count per status on the rows already read (one pass, at most the 1000-row cap), then keep
	# the chosen status: no second query.
	return_state = {pickup.ASSIGNED: "on_the_way", pickup.COLLECTED: "returned", pickup.DONE: "delivered"}
	note_state = {ON_THE_WAY: "on_the_way", RETURNED: "returned", DELIVERED: "delivered"}
	counts = {"booked": 0, "on_the_way": 0, "returned": 0, "delivered": 0}
	for r in rows:
		if r.get("kind") == "maintenance":
			r["state"] = {"Done": "delivered", ON_THE_WAY: "on_the_way"}.get(r.get("status"), "booked")
		elif r.get("kind") == "return":
			r["state"] = return_state.get(r.get("status"))
		else:
			r["state"] = note_state.get(r.get("dm_delivery_status"), "booked")
		if r["state"] in counts:
			counts[r["state"]] += 1
	counts["all"] = len(rows)
	if status in ("booked", "on_the_way", "returned", "delivered"):
		rows = [r for r in rows if r["state"] == status]
	return {"rows": rows, "counts": counts, "start_date": start, "end_date": end, "can_manage": asg.can_manage(),
		"my_cars": car_utils.cars_of()}


def _hhmm(value) -> str:
	"""A time (timedelta "8:15:00", "13:30", None) as "08:15", so times sort as times, not as text."""
	if not value:
		return ""
	h, _sep, rest = str(value).partition(":")
	return f"{int(h):02d}:{rest[:2]}" if h.isdigit() else str(value)


@frappe.whitelist()
def get_order_detail(delivery_note):
	_require_staff()  # everyone sees every order; the buttons follow ``can_act``
	dn = frappe.get_doc(DN, delivery_note)
	row = frappe.db.sql(f"select {_ROW_FIELDS} from `tabDelivery Note` dn where dn.name = %s", delivery_note,
		as_dict=True)[0]
	row = _finish_rows([row])[0]
	row.stops = route_stops(dn.name)
	serials = {line.key: line.serials for line in transit.stock_lines(dn)} if dn.docstatus == 0 else {}
	row.items = [{"name": i.name, "item_code": i.item_code, "item_name": i.item_name, "qty": i.qty, "uom": i.uom,
"serial_no": i.serial_no, "returned_qty": flt(i.qty) - returns.net_qty(i),
		"take_off_qty": flt(i.get("dm_take_off_qty")),
		# The serials of the units (a bundle's serialised components) the driver can bring back.
		"serials": [{"item_code": code, "serials": sns} for k, sns in serials.items()
			for name, code in [k.split("|", 1)] if name == i.name and sns]} for i in dn.items]
	row.packed_items = [{"parent_item": p.parent_item, "item_code": p.item_code, "item_name": p.item_name,
		"qty": p.qty} for p in (dn.get("packed_items") or [])]
	row.documents = sale_documents(dn)
	row.sales_order = sales_order_of(dn)
	row.notes = frappe.db.get_value("Sales Order", row.sales_order, "posa_notes") if row.sales_order and \
		frappe.db.has_column("Sales Order", "posa_notes") else None
	row.attachments = frappe.get_all("File", filters={"attached_to_doctype": DN, "attached_to_name": dn.name},
		fields=["file_name", "file_url", "creation"], order_by="creation desc")
	row.modes_of_payment = modes_of_payment(dn.company)
	row.print_format = frappe.db.get_value("Property Setter", {"doc_type": DN, "property": "default_print_format"},
		"value") or "Standard"
	return row


def route_stops(delivery_note: str) -> list[dict]:
	"""The order's car stops (planned, done, missed), newest first."""
	from delivery_management.routes import engine

	return [{"car": s.car, "date": str(s.stop_date), "time": str(s.start_time)[:5], "state": s.state,
		"store": s.store} for s in reversed(engine.stops_of(DN, delivery_note))]


def sale_documents(dn) -> list[dict]:
	"""The order's invoices and their Credit Notes, for the driver to print."""
	invoices = (payment_summary([dn.name]).get(dn.name) or {}).get("invoices") or []
	if not invoices:
		return []
	return frappe.get_all("Sales Invoice", filters={"docstatus": 1, "name": ["in", invoices]},
		fields=["name", "is_return", "grand_total", "posting_date"], order_by="posting_date, creation") + \
		frappe.get_all("Sales Invoice", filters={"docstatus": 1, "is_return": 1, "return_against": ["in", invoices]},
			fields=["name", "is_return", "grand_total", "posting_date"], order_by="posting_date, creation")


@frappe.whitelist()
def print_sale_document(delivery_note, invoice):
	"""PDF of an invoice or Credit Note of the order (drivers have no rights on invoices)."""
	_require_staff()
	if invoice not in {d.name for d in sale_documents(frappe.get_doc(DN, delivery_note))}:
		frappe.throw(_("{0} is not an invoice of this order.").format(invoice), frappe.PermissionError)
	with _with_full_rights():
		pdf = frappe.get_print("Sales Invoice", invoice, SALE_PRINT_FORMAT, as_pdf=True)
	frappe.local.response.filename = f"{invoice}.pdf"
	frappe.local.response.filecontent = pdf
	frappe.local.response.type = "pdf"


@frappe.whitelist(methods=["POST"])
def take_off_note(delivery_note, lines):
	"""At the customer: goods not installed come off the note (and are credited)."""
	_require_order_access(delivery_note)
	lines = frappe.parse_json(lines) if isinstance(lines, str) else lines
	with _with_full_rights() as user:
		frappe.flags.dm_requested_by = user  # the Treasury sees the driver as the one who asked
		notes = transit.take_off_note(delivery_note, lines)
	return {"credit_notes": notes}


@frappe.whitelist(methods=["POST"])
def bring_back_all(delivery_note):
	"""Customer not found: the whole order comes back to the store."""
	_require_order_access(delivery_note)
	transit.bring_back_all(delivery_note)
	return {"dm_delivery_status": RETURNED}


def modes_of_payment(company) -> list[str]:
	return frappe.get_all("Mode of Payment Account", filters={"company": company, "default_account": ["is", "set"],
		"parenttype": "Mode of Payment"}, pluck="parent", distinct=True, order_by="parent asc")


@frappe.whitelist(methods=["POST"])
def record_payment(delivery_note, amount, mode_of_payment):
	"""Payment Entry for the order's invoice (the old "Record Payment" on delivery)."""
	_require_order_access(delivery_note)
	summary = payment_summary([delivery_note]).get(delivery_note, {})
	if not summary.get("invoices"):
		frappe.throw(_("No Sales Invoice is linked to this order."))
	if summary["outstanding"] <= 0.005:
		frappe.throw(_("This order is already fully paid."))
	si = next(name for name in summary["invoices"]
		if flt(frappe.db.get_value("Sales Invoice", name, "outstanding_amount")) > 0)

	# ERPNext / HRMS check desk permissions on the invoice while building and validating
	# the Payment Entry; a driver has none on invoices. His access to this order was
	# checked above, so the entry is made with full rights and then credited to him.
	# Cash stays with the driver (Cash With Drivers) until the office receives it.
	driver = frappe.db.get_value(DN, delivery_note, "dm_driver")
	held = bool(driver) and cash.is_cash(mode_of_payment)
	with _with_full_rights() as user:
		company = frappe.db.get_value("Sales Invoice", si, "company")
		pe = payments.collect(si, amount, mode_of_payment, delivery_note,
			_("Collected on delivery of {0} by {1}").format(delivery_note, user),
			paid_to=cash.drivers_account(company) if held else None)
		frappe.db.set_value("Payment Entry", pe.name, {"owner": user, "modified_by": user}, update_modified=False)
		if held:
			cash.hold(pe, delivery_note, driver)
	return {"payment_entry": pe.name, "payment": payment_summary([delivery_note])[delivery_note], "held_by_driver": held}


@frappe.whitelist(methods=["POST"])
def upload_attachment(delivery_note, filename, filedata):
	"""Attach a photo / file or the customer's signature to the Delivery Note."""
	_require_order_access(delivery_note)
	if "," in filedata[:100]:
		filedata = filedata.split(",", 1)[1]
	content = base64.b64decode(filedata)
	if len(content) > MAX_ATTACHMENT_BYTES:
		frappe.throw(_("The file is too large (max 25 MB)."))
	file = frappe.get_doc({
		"doctype": "File",
		"file_name": filename,
		"attached_to_doctype": DN,
		"attached_to_name": delivery_note,
		"content": content,
		"is_private": 1,
	})
	file.flags.ignore_permissions = True
	file.insert()
	if filename.startswith(SIGNATURE_PREFIX):
		# The customer's signature also goes on the order's invoice(s), like on the note.
		for invoice in (payment_summary([delivery_note]).get(delivery_note) or {}).get("invoices") or []:
			copy = frappe.get_doc({"doctype": "File", "file_name": filename, "attached_to_doctype": "Sales Invoice",
				"attached_to_name": invoice, "content": content, "is_private": 1})
			copy.flags.ignore_permissions = True
			copy.insert()
	return {"file_url": file.file_url, "attached_to": f"{DN} {delivery_note}"}


@frappe.whitelist(methods=["POST"])
def mark_delivered(delivery_note):
	"""The driver confirms an On the way Delivery Note Delivered, after uploading a photo
	or video and the customer's signature (the office uses ``mark_delivered_by_office``)."""
	_require_order_access(delivery_note)
	_require_on_the_way(delivery_note)
	files = frappe.get_all("File", filters={"attached_to_doctype": DN, "attached_to_name": delivery_note},
		pluck="file_name")
	signed = any(f.startswith(SIGNATURE_PREFIX) for f in files)
	media = any(not f.startswith(SIGNATURE_PREFIX) and f.rsplit(".", 1)[-1].lower() in MEDIA_EXTENSIONS
		for f in files)
	missing = ([] if media else [_("a photo or video of the delivery")]) + \
		([] if signed else [_("the customer's signature")])
	if missing:
		frappe.throw(_("Upload {0} first.").format(_(" and ").join(missing)), title=_("Not delivered yet"))

	return _set_delivered(delivery_note)


@frappe.whitelist(methods=["POST"])
def mark_delivered_by_office(delivery_note):
	"""Delivered from the Delivery Note form (System Manager / Delivery Manager), without the
	driver's photo and signature."""
	if not asg.can_manage():
		frappe.throw(_("Only a Delivery Manager can mark an order delivered from the office."), frappe.PermissionError)
	_require_on_the_way(delivery_note)
	return _set_delivered(delivery_note)


def _require_on_the_way(delivery_note):
	if frappe.db.get_value(DN, delivery_note, "dm_delivery_status") != ON_THE_WAY:
		frappe.throw(_("Only an order that is On the way can be marked as delivered."))


def _set_delivered(delivery_note):
	"""Submit the note: the goods leave the transit store to the customer. A note submitted
	before the transit store (already out of stock) is only marked Delivered."""
	dn = frappe.get_doc(DN, delivery_note)
	if dn.docstatus == 1:
		dn.db_set("dm_delivery_status", DELIVERED)
		returns.settle_orders_of(delivery_note)
	else:
		with _with_full_rights():
			dn.flags.dm_transit = True
			dn.flags.ignore_permissions = True
			dn.submit()
	return {"dm_delivery_status": DELIVERED}


# ---------------------------------------------------------------------------
# Installation Statistics page
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_installation_stats(start_date, end_date, technician=None, unit="all"):
	_require_staff()
	see_all = asg.is_admin()
	if not see_all:
		# Only a System Manager sees everyone; any other user sees only his own numbers.
		if technician and technician != frappe.session.user:
			frappe.throw(_("You can only view your own installation statistics."), frappe.PermissionError)
		technician = frappe.session.user
	return {
		"rows": stats.installation_stats(getdate(start_date), getdate(end_date), technician, unit),
		"technicians": [] if not see_all else sorted(
			{d.user: d for d in asg.drivers_for(asg.TYPE_NON_AC) + asg.drivers_for(asg.TYPE_AC)}.values(),
			key=lambda d: (d.full_name or "").lower()),
		"can_manage": see_all,
		"currency": frappe.defaults.get_global_default("currency"),
	}
