"""AC day on the Sales Order itself.

``dm_ac_installation_date`` is optional on any Sales Order, from the POS or made by hand in
the Desk. When it is filled, submitting the order books that AC capacity (``before_submit``).
Cancelling releases it (``events.on_sales_order_cancel``). ``validate`` refuses a day that is
not free, so a user cannot pick a full day by typing it in.

The TV / other goods are a stop of a car, held by the order's Non AC Delivery Note
(``routes.orders``); the order's delivery date and time only show what was booked.
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.utils import flt

from delivery_management.orders import address as address_utils
from delivery_management.slots import engine, profile_cart
from delivery_management.slots.timeutils import to_date

REASON_LABELS = {
	engine.REASON_PAST: "it is in the past",
	engine.REASON_MANUAL: "it is closed",
	engine.REASON_FULL: "it is full",
	engine.REASON_NOT_ENOUGH: "there is not enough capacity left",
}


def validate(doc, method=None):
	_validate_address_numbers(doc)
	booking = requested_booking(doc)
	if doc.docstatus == 0:
		_check_available(doc, booking)


def before_submit(doc, method=None):
	# The POS books at the very end of its request (orders.service.submit_pos_order), so the
	# day / slot row stays locked for milliseconds, not for the whole sale.
	if frappe.flags.dm_book_later:
		return
	book(doc)


def book(doc) -> None:
	"""Book the capacity the order's schedule asks for and does not hold yet."""
	booking = requested_booking(doc)
	held = {r.slot_type for r in engine.get_reservations(doc.doctype, doc.name)}
	if engine.SLOT_AC in held:
		booking.pop("ac_date", None)
		booking.pop("ac_units", None)
	if not booking:
		return
	engine.reserve(
		doc.doctype,
		doc.name,
		customer=doc.customer,
		contact_phone=doc.get("contact_mobile") or frappe.db.get_value("Customer", doc.customer, "mobile_no"),
		**booking,
	)


def requested_booking(doc) -> dict:
	"""The capacity the order's schedule fields ask for, as ``engine.reserve`` kwargs."""
	booking: dict = {}
	if not doc.get("dm_delivery_date"):
		# A Time field defaults to "now" on new documents; without a date it means nothing.
		doc.dm_delivery_time = None

	ac_units = profile_cart(doc.get("items") or []).ac_units
	doc.dm_ac_units = ac_units
	if doc.get("dm_ac_installation_date"):
		if not ac_units:
			frappe.throw(
				_("This order has no AC unit to install. Clear the AC Installation Date."),
				title=_("AC Installation"),
			)
		booking.update(ac_date=to_date(doc.dm_ac_installation_date), ac_units=ac_units)
	return booking


def _check_available(doc, booking: dict) -> None:
	"""Early, non-locking check; ``engine.reserve`` re-checks under a lock on submit."""
	held = {r.slot_type: r for r in engine.get_reservations(doc.doctype, doc.name)} if not doc.is_new() else {}

	if booking.get("ac_date") and engine.SLOT_AC not in held:
		day = engine.get_ac_day_status(booking["ac_date"], booking["ac_units"])
		if not day["available"]:
			_refuse(_("AC installation on {0} cannot take {1} unit(s): {2} ({3} left).").format(
				frappe.format(booking["ac_date"], "Date"), booking["ac_units"], _reasons(day["reasons"]),
				day["remaining"]))


def _reasons(reasons) -> str:
	return ", ".join(_(REASON_LABELS.get(r, r)) for r in reasons)


def _refuse(message: str) -> None:
	frappe.throw(message, engine.SlotUnavailableError, title=_("Slot not available"))


def _validate_address_numbers(doc) -> None:
	address_utils.clean_numbers(doc)


@frappe.whitelist()
def get_schedule_options(area=None, date=None, items=None, sales_order=None):
	"""Free AC days for the Sales Order form's AC day picker."""
	if not frappe.has_permission("Sales Order", "write"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	items = json.loads(items) if isinstance(items, str) else (items or [])
	profile = profile_cart(items)
	result = {"ac_units": profile.ac_units, "slots": [], "ac_days": []}
	if profile.ac_units:
		result["ac_days"] = [d for d in engine.get_ac_calendar(None, None, profile.ac_units) if d["available"]]
	return result


@frappe.whitelist(methods=["POST"])
def update_status(status, name):
	"""ERPNext's Close / Re-open of the Sales Order form; a closed order's reserved stock is freed."""
	from erpnext.selling.doctype.sales_order.sales_order import update_status as erpnext_update_status

	from delivery_management.orders import guards

	if status == "Closed":
		guards.before_close(name)
	elif frappe.db.get_value("Sales Order", name, "status") == "Closed":
		guards.before_reopen(name)
	erpnext_update_status(status, name)
	if status == "Closed":
		guards.after_close(name)


@frappe.whitelist(methods=["POST"])
def close_or_unclose_sales_orders(names, status):
	"""ERPNext's Close / Re-open of the Sales Order list; closed orders' reserved stock is freed."""
	import json

	from erpnext.selling.doctype.sales_order.sales_order import close_or_unclose_sales_orders as erpnext_close

	from delivery_management.orders import guards

	for name in json.loads(names):
		if status == "Closed":
			guards.before_close(name)
		else:
			guards.before_reopen(name)
	erpnext_close(names, status)
	if status == "Closed":
		for name in json.loads(names):
			if frappe.db.get_value("Sales Order", name, "status") == "Closed":
				guards.after_close(name)


def before_update_after_submit(doc, method=None):
	"""ERPNext's Update Items saves a submitted order without the booking code: refused while the
	order holds an AC day or a car time, so neither can drift from the items."""
	before = doc.get_doc_before_save()
	if not before or not holds_booking(doc.name):
		return
	def qtys(d):
		return sorted((r.item_code, flt(r.qty)) for r in d.items)
	if qtys(before) != qtys(doc):
		frappe.throw(_("{0} holds a delivery booking: its items cannot be changed here. Cancel lines on "
			"Return / Exchange, or make a new order.").format(doc.name), title=_("Booked order"))


def holds_booking(sales_order: str) -> bool:
	"""An AC day of the order, or a planned car stop of one of its notes."""
	return bool(engine.get_reservations("Sales Order", sales_order) or frappe.db.sql("""select 1 from `tabCar Stop` s
		where s.reference_doctype = 'Delivery Note' and s.state = 'Planned' and s.reference_name in (select i.parent
		from `tabDelivery Note Item` i where i.against_sales_order = %s and i.docstatus = 0) limit 1""", sales_order))


@frappe.whitelist()
def update_child_qty_rate(parent_doctype, trans_items, parent_doctype_name, child_docname="items"):
	"""ERPNext's "Update Items". It saves the rows before the order, so the order's own check
	(``before_update_after_submit``) never sees the old quantities: a booked Sales Order is
	checked here first, against the rows as they are saved now. Rates may still change."""
	from erpnext.controllers.accounts_controller import update_child_qty_rate as erpnext_update

	if parent_doctype == "Sales Order" and holds_booking(parent_doctype_name):
		rows = json.loads(trans_items) if isinstance(trans_items, str) else trans_items
		saved = {r.name: (r.item_code, flt(r.qty)) for r in frappe.get_all("Sales Order Item",
			filters={"parent": parent_doctype_name, "parenttype": parent_doctype}, fields=["name", "item_code", "qty"])}
		asked = {r.get("docname"): (r.get("item_code"), flt(r.get("qty"))) for r in rows}
		if asked != saved:
			frappe.throw(_("{0} holds a delivery booking: its items cannot be changed here. Cancel lines on "
				"Return / Exchange, or make a new order.").format(parent_doctype_name), title=_("Booked order"))
	return erpnext_update(parent_doctype, trans_items, parent_doctype_name, child_docname)
