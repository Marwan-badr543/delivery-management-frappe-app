"""Branch Send Out: a branch hands a same-day load to the car that loads it there.

A car already out for the day loads an order at a branch that has the goods (car routes,
"loads at"): the order's goods are reserved in that branch's warehouse. The branch's POS
users (POS Profile ▸ Applicable for Users) scan the serials and send them out from their own
store; the rest is the same as a send-out from the main store (``transit.service.dispatch``).
"""

from __future__ import annotations

import frappe
from frappe import _

from delivery_management.api import stock_keeper
from delivery_management.routes import cars as car_utils
from delivery_management.routes import stores
from delivery_management.transit import service as transit

DN = "Delivery Note"


def my_branches(user: str | None = None) -> list[dict]:
	"""The branch stores this user sends out from: the stores of the POS Profiles he may use
	(every branch store for the delivery office). The main store is the Stock Keeper's."""
	user = user or frappe.session.user
	branch_stores = [s for s in stores.active_stores() if not s.is_main]
	if car_utils.is_manager(user):
		return branch_stores
	warehouses = set(frappe.db.sql_list("""select p.warehouse from `tabPOS Profile` p
		join `tabPOS Profile User` u on u.parent = p.name and u.parenttype = 'POS Profile'
		where u.user = %s and p.disabled = 0""", user))
	return [s for s in branch_stores if s.warehouse in warehouses]


def _warehouses() -> list[str]:
	whs = [s.warehouse for s in my_branches()]
	if not whs:
		frappe.throw(_("You send out from no branch: your POS Profile's warehouse is not on the Delivery Store list."),
			frappe.PermissionError)
	return whs


@frappe.whitelist()
def get_branches():
	return [{"name": s.name, "store_name": s.store_name, "warehouse": s.warehouse} for s in my_branches()]


@frappe.whitelist()
def get_to_send(warehouse=None, search=None, work_date=None):
	whs = _warehouses()
	if warehouse:
		if warehouse not in whs:
			frappe.throw(_("Not your branch."), frappe.PermissionError)
		whs = [warehouse]
	return stock_keeper.to_send(whs, search, work_date)


def _note(delivery_note: str):
	dn = frappe.get_doc(DN, delivery_note)
	if transit.note_store(transit.stock_lines(dn)) not in _warehouses():
		frappe.throw(_("{0} does not leave from your branch.").format(dn.name), frappe.PermissionError)
	return dn


@frappe.whitelist()
def get_note_to_send(delivery_note):
	return stock_keeper.note_to_send(_note(delivery_note))


@frappe.whitelist()
def scan_serial(serial_no, warehouse):
	if warehouse not in _warehouses():
		frappe.throw(_("Not your branch."), frappe.PermissionError)
	return stock_keeper.serial_in(serial_no, warehouse)


@frappe.whitelist(methods=["POST"])
def send_out(delivery_note, scans):
	scans = frappe.parse_json(scans) if isinstance(scans, str) else scans
	return {"transit": transit.dispatch(delivery_note, scans or {}, branches=set(_warehouses()))}
