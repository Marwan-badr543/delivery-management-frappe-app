from frappe.model.document import Document


class ReturnRequest(Document):
	def on_trash(self):
		import frappe
		from frappe import _

		frappe.throw(_("A return request is never deleted: cancel it instead."))
