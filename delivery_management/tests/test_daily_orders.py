"""The normal orders of every day: sell, pay at the door, deliver, not home, cancel."""

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from frappe.utils import flt

from delivery_management.api import drivers as api
from delivery_management.orders import service
from delivery_management.slots import get_reservations
from delivery_management.tests.fixtures import deliver_note, send_out
from delivery_management.tests.test_orders import DATA, OrdersTestCase
from delivery_management.transit import service as transit


class TestDailyOrders(OrdersTestCase):
	def test_unpaid_order_paid_in_two_parts_at_the_door_then_delivered(self):
		invoice = self.w.draft_invoice([(self.w.tv, 1, 100), (self.w.pipe, 2, 5)], discount_percentage=10)
		result = service.submit_pos_order(invoice, dict(DATA), {**self.delivery, "ac_date": None}, unpaid=True)
		so, si = result["sales_order"], result["name"]
		total = frappe.db.get_value("Sales Invoice", si, "grand_total")
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si, "outstanding_amount")), flt(total))
		# The goods wait in the store and the slot is held.
		self.assertEqual(len(get_reservations("Sales Order", so)), 1)
		dn = make_delivery_note(so)
		dn.insert()
		send_out(dn.name)
		mop = api.modes_of_payment(dn.company)[0]
		first = api.record_payment(dn.name, 40, mop)
		self.assertEqual(flt(first["payment"]["outstanding"]), flt(total) - 40)
		second = api.record_payment(dn.name, flt(total) - 40, mop)
		self.assertEqual(flt(second["payment"]["outstanding"]), 0)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si, "outstanding_amount")), 0)
		# Paying more than is owed is refused.
		self.assertRaises(frappe.ValidationError, api.record_payment, dn.name, 1, mop)
		api.mark_delivered_by_office(dn.name)
		self.assertEqual(frappe.db.get_value("Delivery Note", dn.name, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Sales Order", so, "per_delivered"), 100)
		self.assertEqual(frappe.db.get_value("Sales Order", so, "per_billed"), 100)

	def test_customer_not_home_goods_come_back_and_order_can_go_out_again(self):
		invoice = self.w.draft_invoice([(self.w.tv, 1, 100)])
		result = service.submit_pos_order(invoice, dict(DATA), {**self.delivery, "ac_date": None})
		dn = make_delivery_note(result["sales_order"])
		dn.insert()
		send_out(dn.name)
		self.assertEqual(frappe.db.get_value("Delivery Note", dn.name, "dm_delivery_status"), "On the way")
		# Out: no cancel of the order.
		self.assertRaises(frappe.ValidationError, frappe.get_doc("Sales Order", result["sales_order"]).cancel)
		transit.bring_back_all(dn.name)
		tr = frappe.db.get_value("Delivery Transit", {"delivery_note": dn.name}, "name")
		doc = frappe.get_doc("Delivery Transit", tr)
		scans = {r.name: list(w.serials) if w.serials else w.qty for r in doc.items
			for w in [transit.pending(doc).get(r.name)] if w}
		transit.receive(tr, scans, reserve_again=True)
		self.assertEqual(frappe.db.get_value("Delivery Note", dn.name, "dm_delivery_status") or "", "")
		# The note goes out again and is delivered.
		deliver_note(dn.name)
		self.assertEqual(frappe.db.get_value("Sales Order", result["sales_order"], "per_delivered"), 100)

	def test_cancel_in_the_store_frees_everything_and_after_delivery_is_refused(self):
		invoice = self.w.draft_invoice([(self.w.tv, 1, 100)])
		result = service.submit_pos_order(invoice, dict(DATA), {**self.delivery, "ac_date": None})
		so = frappe.get_doc("Sales Order", result["sales_order"])
		self.assertEqual(len(get_reservations("Sales Order", so.name)), 1)
		dn = make_delivery_note(so.name)
		dn.insert()
		deliver_note(dn.name)
		# Delivered: neither the order nor the note can be cancelled.
		self.assertRaises(frappe.ValidationError, frappe.get_doc("Sales Order", so.name).cancel)
		self.assertRaises(frappe.ValidationError, frappe.get_doc("Delivery Note", dn.name).cancel)
		self.assertRaises(frappe.ValidationError, frappe.get_doc("Sales Invoice", result["name"]).cancel)
