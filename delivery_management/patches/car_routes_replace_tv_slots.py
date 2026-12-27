"""TV orders, tickets and goods returns are planned on the cars' routes now (``routes``).

The TV time slots go: their bookings in the ledger (AC days stay), the slot doctypes with
their data, and the old Delivery Slots page (renamed AC Days). What held an old slot and has
not left yet loses its old driver and time, so nothing goes out without a car: it shows in
Car Routes > "Needs a time" until someone picks a car time for it.

Runs before ``after_migrate`` creates the new custom fields (``dm_stop``, ``sm_stop``): only
old columns are used, and a stop column is read only when it already exists.
"""

import frappe


def execute():
	frappe.db.delete("Delivery Slot Reservation", {"slot_type": ["!=", "AC"]})
	if frappe.db.exists("Page", "delivery-slots"):
		frappe.delete_doc("Page", "delivery-slots", ignore_permissions=True, force=True)

	# Only AC Techs keep Driver Schedule rows.
	frappe.db.delete("Driver Schedule", {"order_type": ["!=", "AC"]})

	no_stop = " and ifnull(dm_stop, '') = ''" if frappe.db.has_column("Delivery Note", "dm_stop") else ""
	frappe.db.sql(f"""update `tabDelivery Note` set dm_driver = null, dm_delivery_time = null
		where docstatus = 0 and is_return = 0 and ifnull(dm_delivery_type, '') != 'AC'
		and ifnull(dm_delivery_status, '') in ('', 'Returned'){no_stop}""")

	# Tickets waiting for a pickup or a return trip (the item has not left with a driver).
	if frappe.db.has_column("Issue", "sm_step"):
		no_stop = " and ifnull(sm_stop, '') = ''" if frappe.db.has_column("Issue", "sm_stop") else ""
		frappe.db.sql(f"""update `tabIssue` set sm_driver = null, sm_trip_time = null
			where sm_step in ('Pickup', 'Return') and status not in ('Closed', 'Resolved'){no_stop}""")

	# Goods returns booked on an old slot, not collected yet.
	no_stop = " and ifnull(stop, '') = ''" if frappe.db.has_column("Return Request", "stop") else ""
	frappe.db.sql(f"""update `tabReturn Request` set driver = null, driver_name = null, delivery_time = null,
		status = 'Booked' where kind = 'Goods' and status in ('Booked', 'Assigned'){no_stop}""")

	# Last, after the data changes: dropping a table commits (DDL). Only what is still there,
	# read fresh (a cached table list could be stale), so a re-run does nothing.
	for doctype in ("Delivery Slot Counter", "Delivery Disabled Slot", "Delivery Work Hour"):
		if frappe.db.exists("DocType", doctype):
			frappe.delete_doc("DocType", doctype, ignore_permissions=True, force=True, ignore_missing=True)
		if frappe.db.table_exists(doctype, cached=False):
			frappe.db.sql_ddl(f"drop table if exists `tab{doctype}`")
