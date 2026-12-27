# Copyright (c) 2026, Marwan Badr and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class DeliveryArea(Document):
	def validate(self):
		self.area_name = (self.area_name or "").strip()
