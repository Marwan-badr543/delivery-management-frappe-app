"""Endpoints of the Stock Keeper and Goods in Transit pages (``transit.service``).

The Stock Keeper and the delivery office (System Manager /
Delivery Manager) send an order's goods out with its driver and receive them back.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt, getdate

from delivery_management import roles as R
from delivery_management.api.drivers import format_address
from delivery_management.drivers import assignment as asg
from delivery_management.drivers.delivery_note import RETURNED
from delivery_management.transit import cash
from delivery_management.transit import service as transit

ROLES = (R.SYSTEM_MANAGER, R.DELIVERY_MANAGER, R.STOCK_KEEPER)
CASH_ROLES = (R.SYSTEM_MANAGER, R.ACCOUNTANT)  # drivers' cash: never the Delivery Manager
DN = "Delivery Note"


def _require_cash_office():
	if frappe.session.user != "Administrator" and not set(CASH_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Only the Accountant or the System Manager can see and receive drivers' cash."), frappe.PermissionError)


def _require_stock_keeper():
	if frappe.session.user != "Administrator" and not set(ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Only the stock keeper or the delivery office can do this."), frappe.PermissionError)


@frappe.whitelist()
def get_stores():
	_require_stock_keeper()
	main, transit_store = transit.stores()
	return {"main": main, "transit": transit_store}


# ---------------------------------------------------------------------------
# Send out
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_to_send(search=None, work_date=None):
	"""Draft order notes still in the main store with a driver (an AC Tech, or a car's main
	driver), earliest first. Same-day loads at a branch are sent out by the branch."""
	_require_stock_keeper()
	return to_send([transit.stores()[0]], search, work_date)


def to_send(warehouses: list[str], search=None, work_date=None) -> list[dict]:
	"""Draft order notes with a driver whose goods all wait in one of ``warehouses``."""
	day = "dn.dm_work_date"  # indexed (drivers.delivery_note.set_work_date)
	conditions = ["dn.docstatus = 0", "dn.is_return = 0", "(dn.dm_delivery_status is null or dn.dm_delivery_status = '')",
		"dn.dm_driver is not null and dn.dm_driver != ''",
		# A car's order goes out only with its planned stop (an old booking needs a time first).
		"(dn.dm_delivery_type = 'AC' or ifnull(dn.dm_stop, '') != '')",
		# Every stock line (bundle parts included: a bundle parent is no stock item) waits in
		# one of the warehouses: the same rule as transit.service.note_store.
		f"exists ({_stock_rows('in')})", f"not exists ({_stock_rows('not in')})"]
	values = {"whs": tuple(warehouses) or ("",)}
	if work_date:
		conditions.append(f"{day} = %(day)s")
		values["day"] = getdate(work_date)
	if search:
		conditions.append("(dn.name like %(q)s or dn.customer_name like %(q)s or dn.contact_mobile like %(q)s)")
		values["q"] = f"%{search.strip()}%"
	rows = frappe.db.sql(
		f"""select dn.name, dn.customer_name, dn.dm_delivery_type as order_type, dn.dm_driver as driver,
			dn.dm_delivery_area as area, dn.dm_block_no as block_no, dn.dm_road_no as road_no,
			dn.dm_building_no as building_no, dn.shipping_address, dn.address_display,
			{day} as work_date, dn.dm_delivery_time as delivery_time, dn.total_qty, dn.dm_car as car
		from `tabDelivery Note` dn where {' and '.join(conditions)}
		order by {day} is null, {day}, dn.dm_delivery_time, dn.name limit 200""",
		values,
		as_dict=True,
	)
	return [_row(r) for r in rows]


def _stock_rows(op: str) -> str:
	return f"""select 1 from `tabDelivery Note Item` i join `tabItem` it on it.name = i.item_code
			where i.parent = dn.name and it.is_stock_item = 1 and ifnull(i.warehouse, '') {op} %(whs)s
		union all select 1 from `tabPacked Item` p join `tabItem` it on it.name = p.item_code
			where p.parent = dn.name and p.parenttype = 'Delivery Note' and it.is_stock_item = 1
			and ifnull(p.warehouse, '') {op} %(whs)s"""


def _row(r) -> dict:
	r.address = format_address(r)
	r.driver_name = frappe.utils.get_fullname(r.driver) if r.driver else None
	r.delivery_time = r.delivery_time and str(r.delivery_time)
	for f in ("shipping_address", "address_display", "block_no", "road_no", "building_no"):
		r.pop(f, None)
	return r


@frappe.whitelist()
def get_note_to_send(delivery_note):
	"""The stock lines to hand over, and how many serials each needs."""
	_require_stock_keeper()
	return note_to_send(frappe.get_doc(DN, delivery_note))


def note_to_send(dn) -> dict:
	return {
		"name": dn.name, "customer_name": dn.customer_name, "order_type": dn.dm_delivery_type,
		"driver": dn.dm_driver, "driver_name": frappe.utils.get_fullname(dn.dm_driver) if dn.dm_driver else None,
		"status": dn.dm_delivery_status, "docstatus": dn.docstatus, "car": dn.get("dm_car"),
		"lines": [{"key": line.key, "item_code": line.item_code, "item_name": line.item_name, "qty": line.qty,
			"uom": line.stock_uom, "has_serial_no": line.has_serial_no, "bundle_item": line.bundle_item,
			"warehouse": line.warehouse} for line in transit.stock_lines(dn)],
	}


@frappe.whitelist()
def scan_serial(serial_no, warehouse):
	"""The item of a scanned serial in ``warehouse`` (the server checks the scans again)."""
	_require_stock_keeper()
	return serial_in(serial_no, warehouse)


def serial_in(serial_no, warehouse) -> dict:
	r = frappe.db.get_value("Serial No", (serial_no or "").strip(), ["name", "item_code", "warehouse", "status"],
		as_dict=True)
	if not r:
		return {"problem": _("Serial {0} does not exist.").format(serial_no)}
	if r.warehouse != warehouse or r.status != "Active":
		return {"problem": _("Serial {0} is not in {1}.").format(r.name, warehouse)}
	return {"serial_no": r.name, "item_code": r.item_code}


@frappe.whitelist(methods=["POST"])
def send_out(delivery_note, scans):
	_require_stock_keeper()
	scans = frappe.parse_json(scans) if isinstance(scans, str) else scans
	return {"transit": transit.dispatch(delivery_note, scans or {})}


# ---------------------------------------------------------------------------
# Receive back / Goods in Transit
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_transit(search=None, driver=None, status=None, coming_back_only=0):
	"""Every Delivery Transit with its lines: out, delivered, back in the store and still
	coming back."""
	_require_stock_keeper()
	filters = {}
	if driver:
		filters["driver"] = driver
	if status:
		filters["status"] = status
	or_filters = None
	if search:
		q = f"%{search.strip()}%"
		or_filters = {"name": ["like", q], "customer_name": ["like", q], "mobile_no": ["like", q],
			"driver_name": ["like", q]}
	docs = frappe.get_all(transit.TRANSIT, filters=filters, or_filters=or_filters, fields=["*"],
		order_by="out_at asc", limit=500)
	# Everything the page needs in a few queries for all the transits, not 2 documents each.
	names = [d.name for d in docs] or [""]
	notes = [d.delivery_note for d in docs] or [""]
	children = lambda doctype, parenttype, parents, fields: frappe.get_all(doctype, filters={"parent": ["in", parents],
		"parenttype": parenttype}, fields=["parent", *fields], order_by="idx asc")
	lines = _group(children("Delivery Transit Item", transit.TRANSIT, names, ["name", "item_code", "item_name",
		"stock_uom", "qty", "delivered_qty", "received_qty", "serial_no", "delivered_serials", "received_serials",
		"dn_detail", "packed_item", "bundle_item"]))
	dns = {d.name: d for d in frappe.get_all(DN, filters={"name": ["in", notes]},
		fields=["name", "docstatus", "dm_delivery_status", "dm_car"])}
	dn_items = _group(children("Delivery Note Item", DN, notes, ["name", "item_code", "qty", "stock_qty",
		"conversion_factor", "serial_no", "warehouse"]))
	packed = _group(children("Packed Item", DN, notes, ["name", "item_code", "qty", "parent_item",
		"parent_detail_docname", "serial_no", "warehouse"]))
	codes = {r.item_code for rows in (*dn_items.values(), *packed.values()) for r in rows}
	items = {i.name: i for i in frappe.get_all("Item", filters={"name": ["in", list(codes) or [""]]},
		fields=transit.ITEM_FIELDS)}
	out = []
	for doc in docs:
		doc = _Doc(doc, items=lines.get(doc.name, []))
		dn = _Doc(dns.get(doc.delivery_note) or {"docstatus": 2})
		dn.update(items=dn_items.get(dn.name, []), packed_items=packed.get(dn.name, []))
		waiting = transit.pending(doc, dn, items)
		if frappe.utils.cint(coming_back_only) and not waiting:
			continue
		out.append({
			**{f: doc.get(f) for f in ("name", "delivery_note", "sales_order", "status", "delivery_type", "customer",
				"customer_name", "mobile_no", "address", "driver", "driver_name", "work_date", "out_at", "out_entry",
				"back_entries")},
			"out_by": frappe.utils.get_fullname(doc.out_by),
			"note_status": dn.dm_delivery_status, "whole_order_back": dn.dm_delivery_status == RETURNED, "car": dn.dm_car,
			"items": [{"name": r.name, "item_code": r.item_code, "item_name": r.item_name, "uom": r.stock_uom,
				"bundle_item": r.bundle_item, "qty": flt(r.qty), "delivered_qty": flt(r.delivered_qty),
				"received_qty": flt(r.received_qty), "serial_no": r.serial_no,
				"coming_back": waiting[r.name].qty if r.name in waiting else 0,
				"coming_back_serials": waiting[r.name].serials if r.name in waiting else [],
				"has_serial_no": frappe.get_cached_value("Item", r.item_code, "has_serial_no")} for r in doc.items],
		})
	return out


class _Doc(frappe._dict):
	"""A document read with get_all, with child rows: ``.items`` is the rows, not dict.items."""

	items = property(lambda self: self["items"])


def _group(rows) -> dict[str, list]:
	out: dict[str, list] = {}
	for r in rows:
		out.setdefault(r.parent, []).append(r)
	return out


@frappe.whitelist()
def get_drivers():
	if not (_has(ROLES) or _has(CASH_ROLES)):
		_require_stock_keeper()
	return sorted({d.user: d for d in asg.drivers_for(asg.TYPE_NON_AC) + asg.drivers_for(asg.TYPE_AC)}.values(),
		key=lambda d: (d.full_name or "").lower())


@frappe.whitelist(methods=["POST"])
def receive(transit_name, scans, reserve_again=0):
	_require_stock_keeper()
	scans = frappe.parse_json(scans) if isinstance(scans, str) else scans
	return {"stock_entry": transit.receive(transit_name, scans or {}, bool(frappe.utils.cint(reserve_again)))}


# ---------------------------------------------------------------------------
# Cash with the drivers (Goods in Transit page, Cash tab)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def can_receive_cash() -> dict:
	"""What the Goods in Transit page shows: the goods (stock keeper, delivery office), the cash
	(Accountant, System Manager)."""
	access = {"goods": _has(ROLES), "cash": _has(CASH_ROLES)}
	if not (access["goods"] or access["cash"]):
		_require_stock_keeper()
	return access


def _has(roles) -> bool:
	return frappe.session.user == "Administrator" or bool(set(roles) & set(frappe.get_roles()))


@frappe.whitelist()
def get_cash(search=None, driver=None):
	"""Cash collected on delivery and not handed over yet, oldest first, with where the
	order's goods are now."""
	_require_cash_office()
	conditions, values = ["1=1"], {}
	if driver:
		conditions.append("c.driver = %(driver)s")
		values["driver"] = driver
	if search:
		conditions.append("""(c.delivery_note like %(q)s or c.return_request like %(q)s or c.support_ticket like %(q)s or c.customer_name like %(q)s or c.driver_name like %(q)s
			or c.sales_order like %(q)s or c.sales_invoice like %(q)s)""")
		values["q"] = f"%{search.strip()}%"
	rows = frappe.db.sql(
		f"""select c.name, c.driver, c.driver_name, c.amount, c.currency, c.collected_at, c.delivery_note, c.sales_order,
			c.sales_invoice, c.return_request, c.support_ticket, c.customer_name, c.mode_of_payment, c.payment_entry, dn.docstatus as note_docstatus,
			dn.dm_delivery_status as note_status, dn.dm_delivery_type as delivery_type
		from `tab{cash.CASH}` c left join `tabDelivery Note` dn on dn.name = c.delivery_note
		where {" and ".join(conditions)} order by c.collected_at asc""",
		values,
		as_dict=True,
	)
	for r in rows:
		r.goods = ("Refund paid" if r.return_request else "Repair paid" if r.support_ticket else "Delivered" if r.note_docstatus == 1 else "With the driver" if r.note_status == "On the way"
			else "Coming back" if r.note_status == RETURNED else "Back in the store")
	return rows


@frappe.whitelist(methods=["POST"])
def receive_cash(names):
	"""The office counted and received this cash from the driver."""
	_require_cash_office()
	names = frappe.parse_json(names) if isinstance(names, str) else names
	return {"journal_entries": cash.receive(names)}
