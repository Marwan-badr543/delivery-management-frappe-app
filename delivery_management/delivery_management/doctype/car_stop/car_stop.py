# Copyright (c) 2026, Marwan Badr and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class CarStop(Document):
	pass


def on_doctype_update():
	frappe.db.add_index("Car Stop", ["car", "stop_date"])
	frappe.db.add_index("Car Stop", ["reference_doctype", "reference_name"])
