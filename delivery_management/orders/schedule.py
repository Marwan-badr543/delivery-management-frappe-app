"""Keep the schedule shown on Sales Orders/Invoices equal to what the ledger holds."""

import frappe

from delivery_management.slots import get_reservations


def stamp_schedule(reference_doctype: str, reference_name: str, moved_from=None, moved_to: str | None = None) -> None:
	"""After an admin moves a booking, copy the new slot onto the order and its invoices (or,
	for a split part's own booking, onto that Delivery Note; for a ticket or a return pickup,
	onto it when the moved trip is its current one)."""
	if reference_doctype == "Delivery Note":
		_stamp_note(reference_name)
		return
	if reference_doctype in ("Issue", "Return Request") and moved_from and moved_to:
		_stamp_trip(reference_doctype, reference_name, moved_from, moved_to)
		return
	if reference_doctype != "Sales Order":
		return
	values = {"dm_delivery_area": None, "dm_delivery_date": None, "dm_delivery_time": None,
		"dm_ac_installation_date": None}
	for r in get_reservations(reference_doctype, reference_name):
		if r.slot_type == "AC":
			values["dm_ac_installation_date"] = r.delivery_date
		else:
			values.update(dm_delivery_area=r.area, dm_delivery_date=r.delivery_date, dm_delivery_time=r.delivery_time)
	frappe.db.set_value("Sales Order", reference_name, values)
	invoices = frappe.get_all("Sales Invoice Item", filters={"sales_order": reference_name, "docstatus": ["<", 2]},
		pluck="parent", distinct=True)
	for invoice in invoices:
		frappe.db.set_value("Sales Invoice", invoice, values)
	# Delivery Notes of the order not delivered yet show the same schedule; keep their driver row in step.
	from delivery_management.drivers.assignment import sync_assignment
	from delivery_management.drivers.delivery_note import DELIVERED, OTHER_TYPE_FIELDS, refresh_work_date

	from delivery_management.orders.split import own_booking_notes

	notes = frappe.get_all("Delivery Note Item", filters={"against_sales_order": reference_name, "docstatus": ["<", 2]},
		pluck="parent", distinct=True)
	own = own_booking_notes(notes)  # split parts keep their own day
	for note in notes:
		if note in own:
			continue
		if frappe.db.get_value("Delivery Note", note, "dm_delivery_status") == DELIVERED:
			continue
		# The AC note of a split order keeps no delivery slot, the Non AC note no AC day.
		skip = OTHER_TYPE_FIELDS.get(frappe.db.get_value("Delivery Note", note, "dm_delivery_type"), ())
		frappe.db.set_value("Delivery Note", note, {k: v for k, v in values.items() if k not in skip})
		refresh_work_date(note)
		sync_assignment(frappe.get_doc("Delivery Note", note))


def _stamp_note(delivery_note: str) -> None:
	from delivery_management.drivers.assignment import sync_assignment
	from delivery_management.drivers.delivery_note import refresh_work_date

	values = {}
	for r in get_reservations("Delivery Note", delivery_note):
		if r.slot_type == "AC":
			values["dm_ac_installation_date"] = r.delivery_date
		else:
			values.update(dm_delivery_area=r.area, dm_delivery_date=r.delivery_date, dm_delivery_time=r.delivery_time)
	if values:
		frappe.db.set_value("Delivery Note", delivery_note, values)
		refresh_work_date(delivery_note)
		sync_assignment(frappe.get_doc("Delivery Note", delivery_note))


def _stamp_trip(doctype: str, name: str, old, new_row: str) -> None:
	"""A ticket's / return pickup's current trip is the one on its own fields: when the moved
	booking was that trip, the fields follow it (driver checks use them)."""
	new = frappe.db.get_value("Delivery Slot Reservation", new_row, ["slot_type", "area", "delivery_date",
		"delivery_time", "qty"], as_dict=True)
	if doctype == "Issue":
		fields = ("sm_area", "sm_trip_date", "sm_trip_time")
		current = frappe.db.get_value(doctype, name, list(fields), as_dict=True)
		if str(current.sm_trip_date) == str(old.delivery_date) and str(current.sm_trip_time) == str(old.delivery_time):
			frappe.db.set_value(doctype, name, dict(zip(fields, (new.area, new.delivery_date, new.delivery_time))))
		return
	if new.slot_type == "AC":
		frappe.db.set_value(doctype, name, "ac_date", new.delivery_date)
	else:
		frappe.db.set_value(doctype, name, {"area": new.area, "delivery_date": new.delivery_date,
			"delivery_time": new.delivery_time})
