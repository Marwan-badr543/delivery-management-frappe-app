"""A TV repaired out of warranty: the customer pays the cost, the driver takes it on the return.
Never for an AC, never under warranty, never when not repairable."""

import frappe
from frappe.utils import flt

from delivery_management.api import support as api
from delivery_management.customer_support import repair_bill
from delivery_management.tests.test_support import SupportTestCase


class TestRepairBill(SupportTestCase):
	def costs(self, name, parts=5, repair=20):
		frappe.db.set_value("Issue", name, {"sm_parts_cost": parts, "sm_repair_cost": repair,
			"sm_total_cost": parts + repair})

	def old_tv(self):
		"""A TV sold to the customer whose warranty ended: (invoice, serial)."""
		invoice, serial = self.sold_tv()
		frappe.db.set_value("Serial No", serial, "warranty_expiry_date", "2020-01-01")
		return invoice, serial

	def repaired(self, result="Repaired", cost=True):
		invoice, serial = self.old_tv()
		name = self.at_pickup(sales_invoice=invoice)
		self.to_workshop(name, serial)
		self.serial = serial
		if cost:
			self.costs(name)
		self.proof(name, "repair", self.maint)
		self.as_(self.maint, api.finish_repair, name, result, "Board replaced")
		return name

	def test_tv_out_of_warranty_is_billed_at_cost(self):
		name = self.repaired()
		invoice = frappe.db.get_value("Issue", name, "sm_repair_invoice")
		self.assertTrue(invoice)
		si = frappe.get_doc("Sales Invoice", invoice)
		self.assertEqual((si.docstatus, si.customer, si.dm_support_ticket), (1, self.w.customer, name))
		self.assertEqual(flt(si.grand_total), 25)  # parts 5 + repair 20, no VAT
		# The company's own currency at rate 1, whatever the default price list is in.
		currency = frappe.db.get_value("Company", si.company, "default_currency")
		self.assertEqual((si.currency, flt(si.conversion_rate), flt(si.base_grand_total)), (currency, 1, 25))
		self.assertFalse(si.taxes)
		self.assertEqual(si.items[0].item_code, repair_bill.ITEM)
		self.assertEqual(frappe.db.get_value("Account", si.items[0].income_account, "account_name"), "Repair Income")
		self.assertFalse(si.dm_salesman)  # no commission on repairs
		self.assertEqual(flt(si.outstanding_amount), 25)

	def test_no_bill_under_warranty(self):
		invoice, serial = self.sold_tv()
		name = self.at_pickup(sales_invoice=invoice)
		self.to_workshop(name, serial)
		self.costs(name)
		self.proof(name, "repair", self.maint)
		self.as_(self.maint, api.finish_repair, name, "Repaired", "Board replaced")
		self.assertFalse(frappe.db.get_value("Issue", name, "sm_repair_invoice"))

	def test_no_bill_when_not_repairable_or_free(self):
		self.assertFalse(frappe.db.get_value("Issue", self.repaired("Not repairable"), "sm_repair_invoice"))
		name = self.repaired(cost=False)  # nothing to pay
		self.assertFalse(frappe.db.get_value("Issue", name, "sm_repair_invoice"))

	def test_no_bill_for_an_ac(self):
		ticket = frappe._dict(customer=self.w.customer, sm_repair_result="Repaired", sm_total_cost=25,
			sm_item_code=self.w.ac, sm_warranty_expiry=None)
		self.assertFalse(repair_bill.is_billed(ticket))
		ticket.sm_item_code = self.w.tv
		self.assertTrue(repair_bill.is_billed(ticket))

	def test_driver_takes_cash_on_the_return(self):
		name = self.repaired()
		self.book(name, "16:00")
		self.as_(self.office, api.assign_driver, name, self.tech2)
		self.as_(self.maint, api.send_out, name, self.serial)
		detail = self.as_(self.tech2, api.get_ticket_detail, name, "schedule")
		self.assertTrue(detail["can"]["collect_repair"])
		self.assertEqual(detail["repair_bill"]["outstanding"], 25)
		# Only his own trip.
		self.assertRaises(frappe.PermissionError, self.as_, self.tech1, api.collect_repair, name, 25, "Cash")
		self.assertRaises(frappe.ValidationError, self.as_, self.tech2, api.collect_repair, name, 30, "Cash")
		res = self.as_(self.tech2, api.collect_repair, name, 25, "Cash")
		self.assertTrue(res["held_by_driver"])
		invoice = frappe.db.get_value("Issue", name, "sm_repair_invoice")
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount")), 0)
		row = frappe.db.get_value("Driver Cash", {"support_ticket": name}, ["driver", "amount", "sales_invoice"], as_dict=True)
		self.assertEqual((row.driver, flt(row.amount), row.sales_invoice), (self.tech2, 25, invoice))
		self.assertIn("Cash With Drivers", frappe.db.get_value("Payment Entry", res["payment_entry"], "paid_to"))

	def test_unpaid_is_handed_over_and_stays_as_debt(self):
		name = self.repaired()
		self.book(name, "16:00")
		self.as_(self.office, api.assign_driver, name, self.tech2)
		self.as_(self.maint, api.send_out, name, self.serial)
		self.proof(name, "customer", self.tech2, "handover.mp4")
		self.proof(name, "signature", self.tech2, "sign.png")
		self.as_(self.tech2, api.complete_return, name)
		self.assertEqual(self.step(name), "Closed")
		invoice = frappe.db.get_value("Issue", name, "sm_repair_invoice")
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount")), 25)
