"""After an AC booking moves (AC Days page, Delivery Note "Move Installation Day"), copy its new
day onto the documents that show it. Only the AC day: TV times live on the car's stops."""

import frappe

from delivery_management.slots import get_reservations

AC = "AC"


def stamp_schedule(reference_doctype: str, reference_name: str, moved_from=None, moved_to: str | None = None) -> None:
	if reference_doctype == "Return Request" and moved_to:
		day = frappe.db.get_value("Delivery Slot Reservation", moved_to, "delivery_date")
		frappe.db.set_value(reference_doctype, reference_name, "ac_date", day)
		return
	if reference_doctype == "Delivery Note":  # a split part holds its own day
		_stamp_notes([reference_name], _ac_day(reference_doctype, reference_name))
		return
	if reference_doctype != "Sales Order":
		return
	day = _ac_day(reference_doctype, reference_name)
	frappe.db.set_value("Sales Order", reference_name, "dm_ac_installation_date", day)
	for invoice in frappe.get_all("Sales Invoice Item", filters={"sales_order": reference_name, "docstatus": ["<", 2]},
			pluck="parent", distinct=True):
		frappe.db.set_value("Sales Invoice", invoice, "dm_ac_installation_date", day)

	from delivery_management.orders.split import own_booking_notes

	notes = frappe.get_all("Delivery Note Item", filters={"against_sales_order": reference_name, "docstatus": ["<", 2]},
		pluck="parent", distinct=True)
	own = own_booking_notes(notes)  # split parts keep their own day
	_stamp_notes([n for n in notes if n not in own], day)


def _ac_day(doctype: str, name: str):
	return next((r.delivery_date for r in get_reservations(doctype, name) if r.slot_type == AC), None)


def _stamp_notes(names: list[str], day) -> None:
	"""The AC notes not delivered yet show the day; their AC Tech row follows it."""
	from delivery_management.drivers.assignment import sync_assignment
	from delivery_management.drivers.delivery_note import DELIVERED, refresh_work_date

	if not names:
		return
	notes = frappe.db.sql_list("""select name from `tabDelivery Note` where name in %s and dm_delivery_type = %s
		and ifnull(dm_delivery_status, '') != %s""", (tuple(names), AC, DELIVERED))
	for note in notes:
		frappe.db.set_value("Delivery Note", note, "dm_ac_installation_date", day)
		refresh_work_date(note)
		sync_assignment(frappe.get_doc("Delivery Note", note))
