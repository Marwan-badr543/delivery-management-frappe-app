# Copyright (c) 2026, Marwan Badr and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class CarBlockedTime(Document):
	def validate(self):
		from delivery_management.routes.blocks import validate_block

		validate_block(self)


def on_doctype_update():
	frappe.db.add_index("Car Blocked Time", ["car", "block_date"])
