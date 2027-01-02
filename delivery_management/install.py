"""Install/migrate setup. Idempotent and safe on production: it adds roles, role profiles, custom
fields and default settings only. It never creates business data."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

ROLE = "Delivery Manager"


def _delivery_fields(insert_after: str, editable: bool) -> list[dict]:
	"""Schedule + address fields. ``editable``: on the Sales Order they can be filled by
	hand (booked on submit, see orders/sales_order.py); on the Sales Invoice they only
	mirror the order."""
	ro = {"read_only": 1, "no_copy": 1}
	rw = {"read_only": 0, "no_copy": 1} if editable else ro
	return [
		{"fieldname": "dm_delivery_section", "fieldtype": "Section Break", "label": "Delivery Schedule",
			"insert_after": insert_after, "collapsible": 0},
		{"fieldname": "dm_order_type", "fieldtype": "Select", "label": "POS Order Type",
			"options": "\nInvoice\nOrder", "insert_after": "dm_delivery_section", "in_standard_filter": 1, **ro},
		{"fieldname": "dm_delivery_area", "fieldtype": "Link", "label": "Delivery Area", "options": "Delivery Area",
			"insert_after": "dm_order_type", "in_standard_filter": 1, **rw},
		{"fieldname": "dm_delivery_date", "fieldtype": "Date", "label": "Delivery Date",
			"insert_after": "dm_delivery_area", "in_standard_filter": 1, **rw,
			**({"description": "TV / non-AC goods: the arrival time is booked on the Delivery Note "
				"(<b>Delivery Time</b> button there, or Car Routes)."} if editable else {})},
		{"fieldname": "dm_delivery_time", "fieldtype": "Time", "label": "Arrival Time",
			"insert_after": "dm_delivery_date", **rw},
		{"fieldname": "dm_column_break_1", "fieldtype": "Column Break", "insert_after": "dm_delivery_time"},
		{"fieldname": "dm_ac_installation_date", "fieldtype": "Date", "label": "AC Installation Date",
			"insert_after": "dm_column_break_1", "in_standard_filter": 1, **rw},
		{"fieldname": "dm_ac_units", "fieldtype": "Int", "label": "AC Units", "insert_after": "dm_ac_installation_date",
			"description": "Counted from the AC items.", **ro},
		{"fieldname": "dm_column_break_2", "fieldtype": "Column Break", "insert_after": "dm_ac_units"},
		{"fieldname": "dm_block_no", "fieldtype": "Data", "label": "Block No", "insert_after": "dm_column_break_2", **rw},
		{"fieldname": "dm_road_no", "fieldtype": "Data", "label": "Road No", "insert_after": "dm_block_no", **rw},
		{"fieldname": "dm_building_no", "fieldtype": "Data", "label": "Building No", "insert_after": "dm_road_no", **rw},
		# Car routes (routes/engine.py): the customer's pin and the car that brings it.
		{"fieldname": "dm_latitude", "fieldtype": "Float", "label": "Latitude", "precision": "7",
			"insert_after": "dm_building_no", **rw},
		{"fieldname": "dm_longitude", "fieldtype": "Float", "label": "Longitude", "precision": "7",
			"insert_after": "dm_latitude", **rw},
		{"fieldname": "dm_car", "fieldtype": "Link", "label": "Car", "options": "Delivery Car",
			"insert_after": "dm_longitude", "in_standard_filter": 1, "search_index": 1, **ro},
		{"fieldname": "dm_pickup_store", "fieldtype": "Link", "label": "Loaded At", "options": "Delivery Store",
			"insert_after": "dm_car", **ro,
			"description": "The store the car loads this order at on its way, when it does not load it at the main store in the morning."},
	]


def _delivery_note_fields() -> list[dict]:
	"""Delivery Schedule section of the Delivery Note: the order's schedule (read-only,
	copied from the Sales Order), its Order Type and the driver (set from the Driver
	Assignment page)."""
	fields = [f for f in _delivery_fields("ignore_pricing_rule", editable=False) if f["fieldname"] != "dm_order_type"]
	for f in fields:
		if f["fieldname"] == "dm_delivery_area":
			f["insert_after"] = "dm_delivery_status"
		if f["fieldname"] == "dm_delivery_date":
			f["in_list_view"] = 1
	return fields[:1] + [
		{"fieldname": "dm_delivery_type", "fieldtype": "Select", "label": "Order Type", "options": "\nAC\nNon AC",
			"insert_after": "dm_delivery_section", "in_list_view": 1, "in_standard_filter": 1, "bold": 1,
			"no_copy": 1, "search_index": 1,
			"description": "Set from the items (AC item groups, like the POS). An order with AC and non-AC "
				"items has no type until you choose one."},
		{"fieldname": "dm_driver", "fieldtype": "Link", "label": "Driver / AC Tech", "options": "User",
			"insert_after": "dm_delivery_type", "read_only": 1, "no_copy": 1, "in_list_view": 1,
			"in_standard_filter": 1, "search_index": 1,
			"description": "AC: assigned on the <a href='/desk/driver-assignment'>Driver Assignment</a> page. "
				"Other orders: the main driver of the car (holds the goods and the money)."},
		{"fieldname": "dm_stop", "fieldtype": "Link", "label": "Car Stop", "options": "Car Stop",
			"insert_after": "dm_driver", "read_only": 1, "no_copy": 1, "hidden": 1},
		{"fieldname": "dm_delivery_status", "fieldtype": "Select", "label": "Delivery Status",
			"options": "\nOn the way\nDelivered\nReturned", "insert_after": "dm_driver", "read_only": 1,
			"allow_on_submit": 1, "no_copy": 1, "in_standard_filter": 1, "search_index": 1,
			"description": "On the way when the stock keeper sends its goods out (Stock Keeper page; the note stays a "
				"draft), Delivered when the driver submits it at the customer, Returned when the whole order comes "
				"back (customer not found) until the stock keeper receives it."},
		{"fieldname": "dm_work_date", "fieldtype": "Date", "label": "Work Date", "insert_after": "dm_delivery_status",
			"read_only": 1, "no_copy": 1, "hidden": 1, "search_index": 1,
			"description": "AC installation date (AC) or delivery date: kept for searching."},
		{"fieldname": "dm_split_from", "fieldtype": "Link", "label": "Split From", "options": "Delivery Note",
			"insert_after": "dm_delivery_status", "read_only": 1, "no_copy": 1, "depends_on": "dm_split_from",
			"search_index": 1,
			"description": "Part of the order moved from this note to another day (Split Delivery)."},
		{"fieldname": "dm_returned_before_delivery", "fieldtype": "Check", "label": "Returned Before Delivery",
			"insert_after": "dm_delivery_status", "read_only": 1, "no_copy": 1, "depends_on": "eval:doc.is_return",
			"description": "The note it returns was still On the way: never delivered or installed, so its "
				"units are taken off the Installation Statistics."},
		{"fieldname": "dm_customer_return", "fieldtype": "Check", "label": "Customer Return",
			"insert_after": "dm_returned_before_delivery", "read_only": 1, "no_copy": 1, "depends_on": "eval:doc.is_return",
			"description": "Made by a Customer Return (POS): the customer gave these goods back for good. Without it "
				"the goods only came back, and the order still has to deliver them."},
	] + fields[1:]


def _issue_fields() -> list[dict]:
	"""Support ticket fields on Issue (customer_support/flow.py). Set from the Support
	pages, so read-only here."""
	ro = {"read_only": 1, "no_copy": 1}
	return [
		{"fieldname": "sm_stage", "fieldtype": "Select", "label": "Support Stage", "insert_after": "status",
			"options": "\nCustomer Service\nTechnician\nMaintenance Technician", "in_standard_filter": 1,
			"search_index": 1, **ro, "description": "Moved on the <a href='/desk/support-tickets'>Support Tickets</a> pages."},
		{"fieldname": "sm_step", "fieldtype": "Select", "label": "Support Step", "insert_after": "sm_stage",
			"options": "\nCustomer Service\nPickup\nTo Workshop\nUnder Repair\nReady for Return\nReturn\nOut for Return\nBack to Store\nClosed",
			"in_list_view": 1, "in_standard_filter": 1, "search_index": 1, "bold": 1, **ro},
		{"fieldname": "sm_section", "fieldtype": "Section Break", "label": "Support Ticket", "insert_after": "description",
			"collapsible": 0, "depends_on": "sm_stage"},
		{"fieldname": "sm_customer_phone", "fieldtype": "Data", "options": "Phone", "label": "Customer Phone",
			"insert_after": "sm_section", "in_standard_filter": 1, "search_index": 1, **ro},
		{"fieldname": "sm_sales_invoice", "fieldtype": "Link", "options": "Sales Invoice", "label": "Sales Invoice",
			"insert_after": "sm_customer_phone", **ro},
		{"fieldname": "sm_delivery_note", "fieldtype": "Link", "options": "Delivery Note", "label": "Delivery Note",
			"insert_after": "sm_sales_invoice", **ro},
		{"fieldname": "sm_item_code", "fieldtype": "Link", "options": "Item", "label": "Item", "insert_after": "sm_delivery_note", **ro},
		{"fieldname": "sm_serial_no", "fieldtype": "Link", "options": "Serial No", "label": "Serial No",
			"insert_after": "sm_item_code", **ro},
		{"fieldname": "sm_warranty_expiry", "fieldtype": "Date", "label": "Warranty Until", "insert_after": "sm_serial_no", **ro,
			"description": "The serial's warranty expiry, else the invoice date + the item's warranty period."},
		{"fieldname": "sm_warehouse", "fieldtype": "Link", "options": "Warehouse", "label": "Item Is In",
			"insert_after": "sm_warranty_expiry", **ro},
		{"fieldname": "sm_column_1", "fieldtype": "Column Break", "insert_after": "sm_warehouse"},
		{"fieldname": "sm_area", "fieldtype": "Link", "options": "Delivery Area", "label": "Area", "insert_after": "sm_column_1", **ro},
		{"fieldname": "sm_block_no", "fieldtype": "Data", "label": "Block", "insert_after": "sm_area", **ro},
		{"fieldname": "sm_road_no", "fieldtype": "Data", "label": "Road", "insert_after": "sm_block_no", **ro},
		{"fieldname": "sm_building_no", "fieldtype": "Data", "label": "Building", "insert_after": "sm_road_no", **ro},
		{"fieldname": "sm_address", "fieldtype": "Small Text", "label": "Full Address", "insert_after": "sm_building_no", **ro},
		{"fieldname": "sm_column_2", "fieldtype": "Column Break", "insert_after": "sm_address"},
		{"fieldname": "sm_trip_date", "fieldtype": "Date", "label": "Trip Date", "insert_after": "sm_column_2",
			"in_list_view": 1, "search_index": 1, **ro},
		{"fieldname": "sm_trip_time", "fieldtype": "Time", "label": "Trip Time", "insert_after": "sm_trip_date", **ro},
		{"fieldname": "sm_car", "fieldtype": "Link", "options": "Delivery Car", "label": "Trip Car",
			"insert_after": "sm_trip_time", "in_standard_filter": 1, "search_index": 1, **ro},
		{"fieldname": "sm_stop", "fieldtype": "Link", "options": "Car Stop", "label": "Car Stop",
			"insert_after": "sm_car", "hidden": 1, **ro},
		{"fieldname": "sm_latitude", "fieldtype": "Float", "label": "Latitude", "precision": "7",
			"insert_after": "sm_address", **ro},
		{"fieldname": "sm_longitude", "fieldtype": "Float", "label": "Longitude", "precision": "7",
			"insert_after": "sm_latitude", **ro},
		{"fieldname": "sm_driver", "fieldtype": "Link", "options": "User", "label": "Trip Driver",
			"insert_after": "sm_stop", "in_standard_filter": 1, "search_index": 1, **ro},
		{"fieldname": "sm_cs_user", "fieldtype": "Link", "options": "User", "label": "Customer Service",
			"insert_after": "sm_driver", "in_standard_filter": 1, "search_index": 1, **ro},
		{"fieldname": "sm_technician", "fieldtype": "Link", "options": "User", "label": "Pickup Technician",
			"insert_after": "sm_cs_user", "search_index": 1, **ro},
		{"fieldname": "sm_reports_section", "fieldtype": "Section Break", "label": "Support Reports",
			"insert_after": "sm_technician", "depends_on": "sm_stage"},
		{"fieldname": "sm_cs_report", "fieldtype": "Small Text", "label": "Customer Service Report",
			"insert_after": "sm_reports_section", **ro},
		{"fieldname": "sm_tech_visits", "fieldtype": "Table", "options": "Support Technician Visit",
			"label": "Technician Visits", "insert_after": "sm_cs_report", **ro},
		{"fieldname": "sm_maint_report", "fieldtype": "Small Text", "label": "Workshop Report",
			"insert_after": "sm_tech_visits", **ro},
		{"fieldname": "sm_repair_result", "fieldtype": "Select", "label": "Repair Result",
			"options": "\nRepaired\nNot repairable", "insert_after": "sm_maint_report", **ro},
		{"fieldname": "sm_maint_report_by", "fieldtype": "Link", "options": "User", "label": "Workshop Report By",
			"insert_after": "sm_repair_result", **ro},
		{"fieldname": "sm_parts_cost", "fieldtype": "Currency", "label": "Spare Parts Cost", "insert_after": "sm_maint_report_by",
			**ro, "description": "Parts taken for this repair minus parts returned (Spare Part Requests)."},
		{"fieldname": "sm_repair_cost", "fieldtype": "Currency", "label": "Repair Cost", "insert_after": "sm_parts_cost",
			**ro, "description": "Set by the workshop technician."},
		{"fieldname": "sm_total_cost", "fieldtype": "Currency", "label": "Total Repair Cost", "insert_after": "sm_repair_cost",
			**ro, "bold": 1},
		{"fieldname": "sm_repair_invoice", "fieldtype": "Link", "options": "Sales Invoice", "label": "Repair Invoice",
			"insert_after": "sm_total_cost", **ro, "no_copy": 1,
			"description": "TV out of warranty, repaired: the customer pays the repair cost (the driver takes it on the return)."},
		{"fieldname": "sm_resolved_by", "fieldtype": "Link", "options": "User", "label": "Resolved By",
			"insert_after": "sm_maint_report_by", **ro},
		{"fieldname": "sm_last_note", "fieldtype": "Small Text", "label": "Last Note",
			"insert_after": "sm_resolved_by", **ro},
		{"fieldname": "sm_not_home_count", "fieldtype": "Int", "label": "Customer Not Home (times)",
			"insert_after": "sm_last_note", **ro},
	]


OLD_ISSUE_FIELDS = ("sm_visit_datetime", "sm_maint_technician", "sm_pickup_section", "sm_pickup_area", "sm_pickup_date",
	"sm_pickup_time")


def remove_old_support_fields():
	"""Fields of the old support flow (visit time, maintenance technician, pickup slot)."""
	for fieldname in OLD_ISSUE_FIELDS:
		name = frappe.db.get_value("Custom Field", {"dt": "Issue", "fieldname": fieldname})
		if name:
			frappe.delete_doc("Custom Field", name, ignore_permissions=True, force=True)


def get_custom_fields() -> dict:
	return {
		"Branch": [
			{"fieldname": "dm_sales_target", "fieldtype": "Currency", "label": "Sales Target", "insert_after": "branch",
				"description": "Monthly sales this branch should reach (Sales Statistics)."},
			{"fieldname": "dm_pos_profiles", "fieldtype": "Table MultiSelect", "label": "POS Profiles",
				"options": "Branch POS Profile", "insert_after": "dm_sales_target",
				"description": "Sales made through these POS Profiles count for this branch. A POS Profile belongs to one branch only."},
		],
		"Issue": _issue_fields(),
		"POS Profile": [
			{"fieldname": "dm_return_pin", "fieldtype": "Password", "label": "Return PIN",
				"insert_after": "warehouse",
				"description": "The manager types it on the cashier's screen to allow a return (not needed for "
					"Small Items returned within 48 hours of the sale)."},
		],
		"Item Group": [
			{"fieldname": "dm_car_units", "fieldtype": "Data", "label": "Car Capacity (units)", "insert_after": "parent_item_group",
				"description": "Space one item of this group takes in a delivery car. 0 = none. Empty = the same as its "
				"parent group (the nearest group above with a number)."},
		],
		"Item": [
			{"fieldname": "dm_has_delivery_charge", "fieldtype": "Check", "label": "Has Delivery Charge",
				"insert_after": "is_sales_item",
				"description": "In the POS, adding this item also adds the Delivery Charge Item (Delivery Settings), "
					"once per order."},
			{"fieldname": "dm_small_item", "fieldtype": "Check", "label": "Small Item",
				"insert_after": "dm_has_delivery_charge",
				"description": "Counts toward the salesman's Small Items Target (Sales Statistics commission). "
					"A POS return of only Small Items, within 48 hours of the sale, needs no manager PIN."},
			{"fieldname": "dm_install_section", "fieldtype": "Section Break", "label": "Delivery Minutes",
				"insert_after": "dm_small_item", "collapsible": 1},
			{"fieldname": "dm_table_minutes", "fieldtype": "Int", "label": "Table Install Minutes",
				"insert_after": "dm_install_section", "non_negative": 1,
				"description": "Minutes at the customer for one unit without a wall installation (Car Routes)."},
			{"fieldname": "dm_column_install", "fieldtype": "Column Break", "insert_after": "dm_table_minutes"},
			{"fieldname": "dm_wall_minutes", "fieldtype": "Int", "label": "Wall Install Minutes",
				"insert_after": "dm_column_install", "non_negative": 1,
				"description": "Minutes for one unit hung on the wall: used when the item counts as TV (Delivery Settings) and the order has a Wall Installation Item."},
		],
		"Delivery Note": _delivery_note_fields(),
		"Delivery Note Item": [
			{"fieldname": "dm_take_off_qty", "fieldtype": "Float", "label": "Customer Cancelled (take off)",
				"insert_after": "qty", "read_only": 1, "no_copy": 1,
				"description": "The customer cancelled this many on the phone / at a branch: the driver takes them off the note (Items not delivered)."},
		],
		# Frozen when the invoice is saved (stats/units.py); Sales Statistics sums them.
		"Sales Invoice Item": [
			{"fieldname": f, "fieldtype": "Float", "label": label, "insert_after": after, "read_only": 1, "no_copy": 1,
				"description": "Set when the invoice is saved, with bundles counted by their contents."}
			for f, label, after in (("dm_ac_units", "AC Units", "stock_qty"), ("dm_non_ac_units", "Non-AC Units", "dm_ac_units"),
				("dm_small_units", "Small Item Units", "dm_non_ac_units"))
		],
		"Stock Entry": [
			{"fieldname": "dm_delivery_note", "fieldtype": "Link", "label": "Delivery Note (Transit)",
				"options": "Delivery Note", "insert_after": "stock_entry_type", "read_only": 1, "no_copy": 1,
				"search_index": 1, "depends_on": "dm_delivery_note",
				"description": "The order's goods sent out with its driver, or back (Stock Keeper page)."},
			{"fieldname": "sm_spare_request", "fieldtype": "Link", "options": "Spare Part Request", "label": "Spare Part Request",
				"insert_after": "dm_delivery_note", "read_only": 1, "no_copy": 1, "search_index": 1,
				"depends_on": "sm_spare_request", "description": "Workshop spare parts taken or returned (Spare Parts page)."},
		],
		# Level 1: only a System Manager sees or sets it, not the user on their own profile.
		"User": [
			{"fieldname": "dm_ac_unit_cost", "fieldtype": "Currency", "label": "AC Unit Installation Cost",
				"insert_after": "mobile_no", "permlevel": 1, "non_negative": 1,
				"description": "Paid to this AC Tech for each AC unit installed (Installation Statistics)."},
			{"fieldname": "dm_commission_section", "fieldtype": "Section Break", "label": "Sales Commission",
				"insert_after": "dm_ac_unit_cost", "permlevel": 1},
			{"fieldname": "dm_commission_rules", "fieldtype": "Table", "label": "Commission Rules",
				"options": "Sales Commission Rule", "insert_after": "dm_commission_section", "permlevel": 1,
				"description": "One row per month: targets and the commission range of that month. A month without "
					"a row uses the closest one, so one row is enough until something changes (Sales Statistics, "
					"Sales Commission Payment)."},
		],
		"Address": [
			{"fieldname": "dm_delivery_area", "fieldtype": "Link", "label": "Delivery Area",
				"options": "Delivery Area", "insert_after": "address_line2"},
			{"fieldname": "dm_block_no", "fieldtype": "Data", "label": "Block No", "insert_after": "dm_delivery_area"},
			{"fieldname": "dm_road_no", "fieldtype": "Data", "label": "Road No", "insert_after": "dm_block_no"},
			{"fieldname": "dm_building_no", "fieldtype": "Data", "label": "Building No", "insert_after": "dm_road_no"},
			{"fieldname": "dm_latitude", "fieldtype": "Float", "label": "Latitude", "precision": "7",
				"insert_after": "dm_building_no", "description": "The pin on the map (set from the POS or Support)."},
			{"fieldname": "dm_longitude", "fieldtype": "Float", "label": "Longitude", "precision": "7",
				"insert_after": "dm_latitude"},
		],
		"Sales Order Item": [
			{"fieldname": "dm_cancelled_qty", "fieldtype": "Float", "label": "Cancelled Qty",
				"insert_after": "delivered_qty", "read_only": 1, "allow_on_submit": 1, "no_copy": 1,
				"description": "Cancelled before delivery through a Customer Return. Counted in Returned Qty: "
					"never delivered, not reserved."},
		],
		# On the Details tab, just above the items.
		"Sales Order": _delivery_fields("ignore_pricing_rule", editable=True),
		"Sales Invoice": _delivery_fields("ignore_pricing_rule", editable=False) + [
			# Sales commission (stats/sales.py): who made the sale, and the payment that paid its commission.
			{"fieldname": "dm_salesman", "fieldtype": "Link", "label": "Salesman", "options": "User",
				"insert_after": "dm_ac_tech", "hidden": 1, "read_only": 1, "no_copy": 1, "allow_on_submit": 1},
			{"fieldname": "dm_support_ticket", "fieldtype": "Link", "label": "Support Ticket", "options": "Issue",
				"insert_after": "dm_commission_payment", "read_only": 1, "no_copy": 1, "search_index": 1},
			{"fieldname": "dm_commission_payment", "fieldtype": "Link", "label": "Commission Payment",
				"options": "Sales Commission Payment", "insert_after": "dm_salesman", "hidden": 1, "read_only": 1,
				"no_copy": 1, "allow_on_submit": 1},
			# Set when the order's AC Delivery Note is assigned (drivers/assignment.py), printed on the invoice.
			{"fieldname": "dm_ac_tech", "fieldtype": "Link", "label": "AC Tech", "options": "User",
				"insert_after": "dm_ac_units", "read_only": 1, "allow_on_submit": 1, "no_copy": 1,
				"description": "Set from the Driver Assignment page."},
			{"fieldname": "dm_ac_tech_name", "fieldtype": "Data", "label": "AC Tech Name", "insert_after": "dm_ac_tech",
				"read_only": 1, "allow_on_submit": 1, "no_copy": 1},
			{"fieldname": "dm_ac_tech_mobile", "fieldtype": "Data", "label": "AC Tech Mobile", "options": "Phone",
				"insert_after": "dm_ac_tech_name", "read_only": 1, "allow_on_submit": 1, "no_copy": 1},
		],
	}


DELIVERY_NOTE_PRINT_FORMAT = "Show Satellite Delivery Note"


def ensure_delivery_note_print_format():
	"""The app's Delivery Note print (driver, returned goods) is the default, unless someone
	chose a print format of their own (not one of ERPNext's standard ones)."""
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	current = frappe.db.get_value("Property Setter", {"doc_type": "Delivery Note", "property": "default_print_format"},
		"value")
	if current == DELIVERY_NOTE_PRINT_FORMAT or not frappe.db.exists("Print Format", DELIVERY_NOTE_PRINT_FORMAT):
		return
	if current and frappe.db.get_value("Print Format", current, "standard") != "Yes":
		return
	make_property_setter("Delivery Note", None, "default_print_format", DELIVERY_NOTE_PRINT_FORMAT, "Data",
		for_doctype=True, validate_fields_for_doctype=False)


def ensure_role():
	"""The workflow's roles and role profiles (``delivery_management.roles``)."""
	from delivery_management import roles

	roles.ensure()


def ensure_default_settings():
	"""Every Delivery Settings field with a default gets it once, when it was never saved: a field
	added later is not written for an existing site, and the first save of the form would store
	0 for it (e.g. 0 minutes at a customer: a car could then be at two customers at once)."""
	saved = set(frappe.db.sql_list("select field from `tabSingles` where doctype = 'Delivery Settings'"))
	for df in frappe.get_meta("Delivery Settings").fields:
		if df.default not in (None, "") and df.fieldname not in saved and df.fieldtype not in ("Table", "Table MultiSelect"):
			frappe.db.set_single_value("Delivery Settings", df.fieldname, df.default)
	_ensure_ac_item_groups()
	if not frappe.db.get_single_value("Delivery Settings", "main_warehouse") and frappe.db.exists(
		"Warehouse", "Stores - SHD"
	):
		frappe.db.set_single_value("Delivery Settings", "main_warehouse", "Stores - SHD")


def _ensure_ac_item_groups():
	"""AC groups became a list. Carry over the old single ``ac_item_group`` value,
	or default to "Air Conditioner"."""
	if frappe.db.count("Delivery AC Item Group", {"parent": "Delivery Settings"}):
		return
	old = frappe.db.sql(
		"select value from `tabSingles` where doctype = 'Delivery Settings' and field = 'ac_item_group'"
	)
	group = (old and old[0][0]) or "Air Conditioner"
	if not frappe.db.exists("Item Group", group):
		return
	settings = frappe.get_single("Delivery Settings")
	settings.append("ac_item_groups", {"item_group": group})
	settings.flags.ignore_mandatory = True
	settings.save(ignore_permissions=True)
	frappe.db.delete("Singles", {"doctype": "Delivery Settings", "field": "ac_item_group"})


def ensure_tickets_not_auto_closed():
	"""A support ticket is closed only by its own workflow, never by ERPNext's daily auto-close
	of "Replied" tickets (a repair waiting for parts would be closed after 7 days)."""
	if frappe.db.exists("DocType", "Support Settings"):
		frappe.db.set_single_value("Support Settings", "close_issue_after_days", 0)


def after_install():
	after_migrate()


def ensure_indexes():
	"""Sales Statistics reads the submitted invoices of one company created in a period. Frappe
	already indexes ``creation`` alone, so our old copy of that index is replaced."""
	if frappe.db.has_index("tabSales Invoice", "dm_creation_index"):
		frappe.db.sql_ddl("alter table `tabSales Invoice` drop index `dm_creation_index`")
	frappe.db.add_index("Sales Invoice", ["company", "docstatus", "creation"], index_name="dm_sales_stats_index")
	# Sales Commission Payment: a salesman's invoices whose commission is not paid yet.
	frappe.db.add_index("Sales Invoice", ["dm_salesman", "dm_commission_payment", "creation"],
		index_name="dm_commission_index")
	# Driver Assignment / Schedule, Stock Keeper and Installation Statistics: one type, one state, by day.
	frappe.db.add_index("Delivery Note", ["dm_delivery_type", "docstatus", "dm_work_date"], index_name="dm_type_work_date_index")
	# Finding a customer by phone (POS search, new support tickets, returns).
	frappe.db.add_index("Customer", ["mobile_no"], index_name="dm_mobile_no_index")
	frappe.db.add_index("Contact Phone", ["phone"], index_name="dm_phone_index")


DRIVER_ROLES = ("AC Tech", "Driver")


def ensure_driver_roles():
	"""Gives the car staff read/print on Delivery Note (they see every order: Delivery Schedule)."""
	from frappe.permissions import add_permission, update_permission_property

	for role in DRIVER_ROLES:
		if not frappe.db.exists("Custom DocPerm", {"parent": "Delivery Note", "role": role, "permlevel": 0}):
			add_permission("Delivery Note", role, 0)
			update_permission_property("Delivery Note", role, 0, "print", 1)


def ensure_support_roles():
	"""Driver / Maintenance Tech read Issue (the workshop only its own tickets,
	``customer_support.permissions``); Customer Service also has ERPNext's Support Team."""
	from frappe.permissions import add_permission

	from delivery_management.customer_support.tickets import ROLE_MAINT, ROLE_TECH

	for role in (ROLE_TECH, ROLE_MAINT):
		if not frappe.db.exists("Custom DocPerm", {"parent": "Issue", "role": role}):
			add_permission("Issue", role, 0)


def ensure_returns_not_reserved():
	"""Goods returned (or cancelled) on a Sales Order are not reserved for it any more
	(``returns.service``)."""
	frappe.db.set_single_value("Selling Settings", "dont_reserve_sales_order_qty_on_sales_return", 1)


def ensure_ac_installation_account():
	"""Expense account AC Tech Payments are posted to, under Direct Expenses of each company."""
	from delivery_management.delivery_management.doctype.ac_tech_payment.ac_tech_payment import (
		EXPENSE_ACCOUNT_NAME,
		expense_account_of,
	)

	for company in frappe.get_all("Company", pluck="name"):
		parent = frappe.db.get_value("Account", {"account_name": "Direct Expenses", "company": company, "is_group": 1})
		if not parent or expense_account_of(company):
			continue
		frappe.get_doc({"doctype": "Account", "account_name": EXPENSE_ACCOUNT_NAME, "parent_account": parent,
			"company": company, "account_type": "Expense Account"}).insert(ignore_permissions=True)


def ensure_drivers_cash_account():
	from delivery_management.transit.cash import ensure_accounts

	ensure_accounts()


def ensure_repair_billing():
	from delivery_management.customer_support.repair_bill import ensure_setup

	ensure_setup()


def remove_old_commission_fields():
	"""Targets and the commission range moved to the User's Commission Rules."""
	for field in ("dm_sales_target", "dm_small_items_target"):
		name = frappe.db.get_value("Custom Field", {"dt": "User", "fieldname": field})
		if name:
			frappe.delete_doc("Custom Field", name, ignore_permissions=True)
	frappe.db.delete("Singles", {"doctype": "Delivery Settings",
		"field": ["in", ["commission_min_percent", "commission_max_percent"]]})


# The company's stores (megahome.bh store locator, Google Maps pins). Created once when missing;
# a store already there keeps what the user set. Each needs a ledger warehouse: the one whose
# name matches, else a new one under the default company (nothing when no company exists yet:
# the next migrate creates them).
DEFAULT_STORES = [
	# store name, warehouse name, is main, latitude, longitude
	("Main store", "Stores", 1, 26.210239, 50.537406),
	("Jidhafs", "Jidhafs", 0, 26.2163334, 50.5380219),
	("Nuwaidrat", "Nuwaidrat", 0, 26.1329325, 50.6000989),
	("Banijamra", "Banijamra", 0, 26.2092476, 50.4570471),
	("Muharraq", "Muharraq", 0, 26.25298, 50.61882),
]


def ensure_default_stores():
	company = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {}, "name")
	if not company:
		# A fresh site: the setup wizard makes the company later and runs this again (after_setup_wizard).
		print("Delivery Management: no company yet, the stores are made after the setup wizard")
		return
	has_main = frappe.db.exists("Delivery Store", {"is_main": 1})
	for name, wh_name, is_main, lat, lng in DEFAULT_STORES:
		if frappe.db.exists("Delivery Store", name):
			continue
		warehouse = frappe.db.get_value("Warehouse", {"warehouse_name": wh_name, "company": company, "is_group": 0})
		if not warehouse:
			parent = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1,
				"parent_warehouse": ["in", ["", None]]}, "name")
			warehouse = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": wh_name, "company": company,
				"parent_warehouse": parent}).insert(ignore_permissions=True).name
		if frappe.db.exists("Delivery Store", {"warehouse": warehouse}):
			continue  # this warehouse is already another store
		frappe.get_doc({"doctype": "Delivery Store", "store_name": name, "warehouse": warehouse,
			"is_main": 1 if is_main and not has_main else 0, "is_active": 1, "latitude": lat,
			"longitude": lng}).insert(ignore_permissions=True)
	if not frappe.db.get_single_value("Delivery Settings", "main_warehouse"):
		main = frappe.db.get_value("Delivery Store", {"is_main": 1}, "warehouse")
		if main:
			frappe.db.set_single_value("Delivery Settings", "main_warehouse", main)


def ensure_car_units():
	"""First time only (no group has a number yet): the TV Item Groups take 1 unit each, as before."""
	if frappe.db.sql("select 1 from `tabItem Group` where ifnull(dm_car_units, '') != '' limit 1"):
		return
	groups = frappe.get_all("Delivery TV Item Group", filters={"parent": "Delivery Settings"}, pluck="item_group")
	if not groups and frappe.db.exists("Item Group", "Television"):
		groups = ["Television"]
	for group in groups:
		frappe.db.set_value("Item Group", group, "dm_car_units", "1", update_modified=False)


def remove_old_pages():
	"""Technician Issues was merged into the Delivery Schedule (the same drivers use both)."""
	for page in ("technician-issues",):
		if frappe.db.exists("Page", page):
			frappe.delete_doc("Page", page, force=True, ignore_permissions=True)


def after_migrate():
	ensure_role()
	ensure_driver_roles()
	ensure_support_roles()
	create_custom_fields(get_custom_fields(), ignore_validate=True, update=True)
	ensure_default_settings()
	ensure_default_stores()
	ensure_car_units()
	ensure_returns_not_reserved()
	ensure_tickets_not_auto_closed()
	ensure_ac_installation_account()
	ensure_drivers_cash_account()
	ensure_repair_billing()
	remove_old_commission_fields()
	remove_old_support_fields()
	remove_old_pages()
	ensure_delivery_note_print_format()
	ensure_indexes()


def after_setup_wizard(args=None):
	"""A fresh site has no company when the app is installed and migrated, so the stores, accounts
	and settings that need one are skipped. The setup wizard has just made the company: run the
	same steps as a migrate now (each only adds what is missing)."""
	for method in frappe.get_hooks("after_migrate", app_name="delivery_management"):
		frappe.get_attr(method)()
