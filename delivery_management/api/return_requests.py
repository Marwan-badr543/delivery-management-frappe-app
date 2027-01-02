"""Return tickets (Return Request): the Returns tab of Support Tickets, and their rows on Driver
Assignment, Delivery Schedule, Goods in Transit and Stock Keeper. The rules: returns/pickup.py."""

import json

import frappe
from frappe import _
from frappe.utils import cint, getdate

from delivery_management.drivers import assignment as asg
from delivery_management.routes import cars as car_utils
from delivery_management.returns import pickup, service
from delivery_management.slots import engine
from delivery_management.slots.cart import profile_lines

TABS = {"open": [pickup.NEW, pickup.BOOKED, pickup.ASSIGNED], "transit": [pickup.COLLECTED],
	"done": [pickup.DONE, pickup.CANCELLED]}


def _json(value):
	return json.loads(value) if isinstance(value, str) else value


def _require_viewer():
	if not (pickup._has(pickup.STOCK_ROLES) or asg.can_manage()):  # Goods in Transit: not Customer Service
		frappe.throw(_("Not permitted"), frappe.PermissionError)


@frappe.whitelist()
def get_setup():
	return {"office": pickup.is_office(), "stock": pickup._has(pickup.STOCK_ROLES),
		"areas": frappe.get_all("Delivery Area", filters={"enabled": 1}, pluck="name", order_by="name")}


# ---------------------------------------------------------------- on the call (Customer Service)


@frappe.whitelist()
def find_customer(phone):
	"""The customer of a phone, his last address and his sales (newest first)."""
	from delivery_management.api.support import customer_orders
	from delivery_management.customer_support import tickets as t

	pickup.require_office()
	customer = t.find_customer(phone)
	if not customer:
		return {"customer": None, "orders": [], "address": {}}
	return {"customer": customer, "customer_name": frappe.db.get_value("Customer", customer, "customer_name"),
		"address": t.last_address(customer), "orders": customer_orders(customer, limit=20)}


@frappe.whitelist()
def get_sale(invoice):
	"""What of this sale can come back: each line with ``max_return`` and its serials."""
	pickup.require_office()
	sale = service.get_sale(invoice)
	# Not delivered yet (in the store, or on a car): cancelled, not picked up.
	sale["cancel_lines"] = [line for line in sale["lines"] if not sale["update_stock"]
		and (line.get("max_cancel", 0) > 0 or line.get("with_driver", 0) > 0)]
	sale["lines"] = [line for line in sale["lines"] if line.get("max_return", 0) > 0]
	sale["modes"] = frappe.get_all("Mode of Payment", filters={"enabled": 1}, pluck="name", order_by="name")
	# an AC goes back with an AC Tech on an AC day, the rest with a driver in a slot
	for line, own in zip(sale["lines"], profile_lines([[{"item_code": l["item_code"], "qty": 1}] for l in sale["lines"]])):
		line["is_ac"] = bool(own.ac_units)
	return sale


@frappe.whitelist(methods=["POST"])
def cancel_order(data):
	"""The customer cancels goods not delivered yet on the phone: the order's documents are
	returned like a POS return (no PIN, no drawer); if he paid, a Treasury Request pays him back."""
	from delivery_management.api.drivers import _with_full_rights
	from delivery_management.orders.service import quiet_messages

	pickup.require_office()
	data = _json(data)
	data["lines"] = [{"si_detail": r["si_detail"], "cancelled_qty": r["qty"]} for r in data.get("lines") or []]
	# Customer Service may not have the desk rights on invoices: the access was checked above.
	with quiet_messages(), _with_full_rights() as user:
		data["requested_by"] = user
		return service.make_return(data, source="Customer Service")


@frappe.whitelist(methods=["POST"])
def tell_driver(sales_order, lines, note=None):
	"""Goods on a car the customer cancels (``lines``: ``[{so_detail, qty}]``): the driver takes
	them off the note; he is told on Telegram."""
	from delivery_management.returns import recall

	pickup.require_office()
	return {"told": recall.tell_driver(sales_order, _json(lines), note)}


@frappe.whitelist()
def ac_days(units=1):
	"""The AC days of the booking window with room for ``units``."""
	pickup.require_office()
	return [d for d in engine.get_ac_calendar(None, None, cint(units) or 1) if d.get("available")]


@frappe.whitelist()
def suggest_pickup(date, latitude, longitude, lines):
	"""The cars' best times to pick up the goods of a new return (``lines``: ``[{si_detail, qty}]``)."""
	pickup.require_office()
	from delivery_management.api.routes import answer

	need = pickup.goods_need(_json(lines), latitude, longitude)
	if not need:
		frappe.throw(_("Only AC units come back: they are picked up on an AC day."))
	return answer(date, need)


@frappe.whitelist(methods=["POST"])
def create(data):
	"""The new return tickets (two when AC and other goods come back together)."""
	return pickup.create_all(_json(data))


@frappe.whitelist(methods=["POST"])
def book(name, data):
	pickup.book(name, _json(data))


@frappe.whitelist(methods=["POST"])
def cancel(name, reason=None):
	pickup.cancel(name, reason)


# ---------------------------------------------------------------- lists and the ticket


@frappe.whitelist()
def get_list(tab="open", search=None, limit=20, offset=0):
	pickup.require_office()
	res = pickup.listing(TABS.get(tab) or TABS["open"], search, limit=limit, offset=offset,
		order_by="delivery_date asc, delivery_time asc, creation desc" if tab == "open"
		else "modified desc")
	res["counts"] = {k: frappe.db.count(pickup.RR, {"status": ["in", v]}) for k, v in TABS.items() if k != "done"}
	return res


@frappe.whitelist()
def get_detail(name):
	"""The ticket, its history (Order Log) and what this user may do now."""
	req = frappe.get_doc(pickup.RR, name)
	mine = (req.kind == pickup.GOODS and bool(req.get("car")) and car_utils.can_act(req.car)) or (
		req.kind == pickup.AC and bool(req.driver) and req.driver == frappe.session.user)
	if not (mine or pickup.is_office() or pickup._has(pickup.STOCK_ROLES) or asg.can_manage()
			or frappe.has_permission(pickup.RR, "read")):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	row = frappe._dict({f: req.get(f) for f in pickup.LIST_FIELDS})
	row = pickup.with_items([row])[0]
	row["history"] = frappe.get_all("Order Log", filters={"reference_doctype": pickup.RR, "reference_name": name},
		fields=["event", "note", "amount", "driver", "owner", "creation"], order_by="creation asc", limit=100)
	row["owed"] = frappe.db.get_value("Sales Invoice", req.sales_invoice, "outstanding_amount")
	office = pickup.is_office()
	is_open = req.status in pickup.OPEN
	row["can"] = {
		"book": office and is_open, "cancel": office and is_open,
		"assign": asg.can_manage() and req.kind == pickup.AC and req.status in (pickup.BOOKED, pickup.ASSIGNED),
		"collect": req.status == pickup.ASSIGNED and (mine or asg.can_manage()),
		"receive": pickup._has(pickup.STOCK_ROLES) and (req.status == pickup.COLLECTED
			or (req.kind == pickup.AC and req.status == pickup.ASSIGNED)),
	}
	return row


# ---------------------------------------------------------------- Driver Assignment / Delivery Schedule


@frappe.whitelist()
def driver_options(name):
	if not asg.can_manage():
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	return pickup.driver_options(name)


@frappe.whitelist(methods=["POST"])
def assign(name, driver):
	pickup.assign(name, driver)


@frappe.whitelist(methods=["POST"])
def not_home(name, note=None):
	pickup.not_home(name, note)


@frappe.whitelist(methods=["POST"])
def collect(name, lines):
	return pickup.collect(name, _json(lines))


# ---------------------------------------------------------------- Goods in Transit / Stock Keeper


@frappe.whitelist()
def get_in_transit(search=None, driver=None, kind=None):
	"""Pickups on the way to the stock keeper, who accepts or refuses each item: goods once
	collected; an AC as soon as its AC Tech is assigned (Stock Keeper, AC returns tab)."""
	_require_viewer()
	if kind == pickup.AC:
		return pickup.listing([pickup.ASSIGNED, pickup.COLLECTED], search, driver=driver or None, limit=200,
			order_by="ac_date asc", kind=pickup.AC)["rows"]
	return pickup.listing([pickup.COLLECTED], search, driver=driver or None, limit=200,
		order_by="collected_on asc", kind=kind or None)["rows"]


@frappe.whitelist(methods=["POST"])
def receive(name, decisions):
	"""``decisions``: ``[{si_detail, decision (Accepted / Damaged / Refused), serial_nos, reason}]``."""
	return pickup.receive(name, _json(decisions) or [])


# ---------------------------------------------------------------- rows for the order lists


def schedule_rows(kind: str, start=None, end=None, driver=None, search=None, area=None, status=None,
		cars=None) -> list[dict]:
	"""Delivery Schedule: the pickups (``kind`` Goods / AC) in the date range: to collect
	(Assigned), coming back (Collected) or received (Done). Everyone sees all goods returns; an AC
	Tech his own AC returns. ``cars``: only goods returns of these cars."""
	states = {"on_the_way": (pickup.ASSIGNED,), "returned": (pickup.COLLECTED,), "delivered": (pickup.DONE,)}.get(
		status, (pickup.ASSIGNED, pickup.COLLECTED, pickup.DONE))
	conditions = ["rr.kind = %(kind)s", "rr.status in %(states)s", "rr.driver is not null"]
	values = {"kind": kind, "states": states}
	if start:
		conditions.append("rr.delivery_date >= %(start)s")
		values["start"] = getdate(start)
	if end:
		conditions.append("rr.delivery_date <= %(end)s")
		values["end"] = getdate(end)
	if kind == pickup.AC and not asg.can_manage():
		conditions.append("rr.driver = %(me)s")
		values["me"] = frappe.session.user
	elif cars is not None:
		conditions.append("rr.car in %(cars)s")
		values["cars"] = tuple(cars) or ("",)
	elif driver:
		conditions.append("rr.driver = %(driver)s")
		values["driver"] = driver
	if area:
		conditions.append("rr.area = %(area)s")
		values["area"] = area
	if search:
		conditions.append("(rr.name like %(q)s or rr.customer_name like %(q)s or rr.phone like %(q)s)")
		values["q"] = f"%{search.strip()}%"
	rows = frappe.db.sql(f"""select {", ".join("rr." + f for f in pickup.LIST_FIELDS)} from `tabReturn Request` rr
		where {" and ".join(conditions)} order by rr.delivery_date, rr.delivery_time, rr.name limit 500""",
		values, as_dict=True)
	return [as_order_row(r) for r in pickup.with_items(rows)]


def as_order_row(r) -> dict:
	"""A Return Request in the shape of the order rows (``kind`` = return)."""
	return {**r, "kind": "return", "address": r.full_address, "work_date": r.delivery_date,
		"order_type": "Return"}
