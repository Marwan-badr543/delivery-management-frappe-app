"""Return pickups (Return Request), the cancel rules, the commission of returns and free items."""

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account
from frappe.utils import flt

from delivery_management.orders import guards
from delivery_management.returns import pickup
from delivery_management.returns import service as returns
from delivery_management.tests.fixtures import send_out
from delivery_management.tests.test_returns import ReturnsTestCase, outstanding, stock


SIGNATURE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


class PickupTestCase(ReturnsTestCase):
	def setUp(self):
		super().setUp()
		from delivery_management.returns.setup import ensure_refund_modes

		ensure_refund_modes()
		self.transit = frappe.db.get_single_value("Delivery Settings", "transit_warehouse")
		self.driver = self.routes.driver  # goods returns go with the booked car's main driver

	def delivered_order(self, lines, serials, **kw):
		si, so = self.order(lines, **kw)
		self.deliver(so, serials)
		return si, so

	def slot(self, time=None):
		"""A free pickup time of the car on the day."""
		return {**self.car_time(self.slot_date, time or self.free_pickup_time(self.slot_date)), "load_at": None}

	def stop(self, name):
		return self.planned_stop(pickup.RR, name)

	def request(self, si, item, qty=1, serials=None):
		"""Customer Service on the call: the ticket and its time in one step."""
		sale = returns.get_sale(si)
		line = next(l for l in sale["lines"] if l["item_code"] == item)
		return pickup.create({"sales_invoice": si, "reason": "Defective", "phone": "33001122", "area": self.area,
			"block_no": "1", "road_no": "2", "building_no": "3", "address": "Flat 4",
			"lines": [{"si_detail": line["si_detail"], "qty": qty, "serial_nos": serials}], **self.slot()})

	def collect_all(self, name, mode=None):
		req = frappe.get_doc(pickup.RR, name)
		return pickup.collect(name, [{"si_detail": r.si_detail, "serial_nos": (r.serial_nos or "").split()}
			for r in req.items], took_money=1 if mode else 0, refund_mode=mode, signature=SIGNATURE if mode else None)


class TestPickup(PickupTestCase):
	def test_whole_journey_cash_from_the_driver(self):
		from delivery_management.transit import cash

		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		req = frappe.get_doc(pickup.RR, name)
		# Booked on the call: a Pickup stop of the car, its main driver collects.
		self.assertEqual((req.status, req.return_value, req.max_refund), ("Assigned", 100, 100))
		self.assertEqual((req.car, req.driver), (self.routes.car, self.driver))
		stop = frappe.db.get_value("Car Stop", self.stop(name), ["stop_type", "units"], as_dict=True)
		self.assertEqual((stop.stop_type, stop.units), ("Pickup", 1))
		# Held: the POS cannot return the same TV while the pickup is open.
		line = returns.get_sale(si)["lines"][0]
		self.assertEqual((line["max_return"], line["serial_nos"]), (1, ["_DMTV-M-2"]))
		# Not an AC Tech job: nobody assigns it by hand.
		self.assertRaisesRegex(frappe.ValidationError, "car booked", pickup.assign, name, self.driver)
		# The money needs the way and the customer's signature.
		lines = [{"si_detail": req.items[0].si_detail, "serial_nos": ["_DMTV-M-1"]}]
		self.assertRaises(frappe.ValidationError, pickup.collect, name, lines, 1, None, SIGNATURE)
		self.assertRaises(frappe.ValidationError, pickup.collect, name, lines, 1, "Cash", None)
		self.assertRaises(frappe.ValidationError, pickup.collect, name, [{**lines[0], "serial_nos": ["_DMTV-M-2"]}])
		in_transit = stock(self.w.tv, self.transit)
		self.collect_all(name, "Cash")
		self.assertIsNone(self.stop(name))
		self.assertEqual(frappe.db.get_value("Car Stop", req.stop, "state"), "Done")
		req.reload()
		self.assertEqual((req.status, req.customer_took_money, req.refund_mode, req.refund_amount), ("Collected", 1, "Cash", 100))
		self.assertTrue(req.refund_signature)
		self.assertEqual(stock(self.w.tv, self.transit), in_transit + 1)
		self.assertEqual(frappe.db.get_value("Serial No", "_DMTV-M-1", "warehouse"), self.transit)
		self.assertEqual(frappe.db.get_value("Sales Invoice", req.credit_note, "grand_total"), -100)
		self.assertEqual(outstanding(req.credit_note), 0)  # refunded in full
		# The refund comes straight out of the cash account: nothing held by the driver, nothing in Goods in Transit.
		self.assertFalse(frappe.db.exists("Driver Cash", {"payment_entry": req.refund_entry}))
		self.assertFalse(frappe.db.exists("Driver Cash", {"return_request": name}))
		pe = frappe.get_doc("Payment Entry", req.refund_entry)
		self.assertNotEqual(pe.paid_from, cash.drivers_account(req.company))
		self.assertEqual(pe.paid_from, get_bank_cash_account("Cash", req.company)["account"])
		# The commission belongs to the salesman of the sale.
		self.assertEqual(frappe.db.get_value("Sales Invoice", req.credit_note, "dm_salesman"),
			frappe.db.get_value("Sales Invoice", si, "dm_salesman"))
		# The customer's signature is on the ticket, the Credit Note and the return note.
		for dt, dn in [(pickup.RR, name), ("Sales Invoice", req.credit_note), ("Delivery Note", req.return_notes.split()[0])]:
			self.assertTrue(frappe.db.exists("File", {"attached_to_doctype": dt, "attached_to_name": dn,
				"file_name": ["like", "%signature%"]}), dt)

		# The stock keeper scans it in.
		self.assertRaises(frappe.ValidationError, pickup.receive, name, {})
		main = stock(self.w.tv, self.w.main)
		pickup.receive(name, {self.w.tv: ["_DMTV-M-1"]})
		self.assertEqual(stock(self.w.tv, self.w.main), main + 1)
		self.assertEqual(frappe.db.get_value(pickup.RR, name, "status"), "Done")

	def test_money_by_another_way_or_kept_as_credit(self):
		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		first = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		self.collect_all(first, "Benefit")
		req = frappe.get_doc(pickup.RR, first)
		pe = frappe.db.get_value("Payment Entry", req.refund_entry, ["paid_from", "paid_amount", "mode_of_payment"], as_dict=True)
		self.assertEqual((pe.mode_of_payment, flt(pe.paid_amount)), ("Benefit", 100))
		self.assertEqual(pe.paid_from, get_bank_cash_account("Benefit", req.company)["account"])  # the mode's account
		self.assertFalse(frappe.db.exists("Driver Cash", {"return_request": first}))

		second = self.request(si, self.w.tv, 1, ["_DMTV-M-2"])
		self.collect_all(second)
		req = frappe.get_doc(pickup.RR, second)
		self.assertFalse(req.refund_entry)
		self.assertEqual(outstanding(req.credit_note), -100)  # the customer's credit

	def test_not_home_left_and_cancel(self):
		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		went = frappe.db.get_value(pickup.RR, name, "stop")
		self.assertRaises(frappe.ValidationError, pickup.not_home, name)  # a note is needed
		pickup.not_home(name, "No answer")
		self.assertEqual(frappe.db.get_value(pickup.RR, name, ["status", "car", "stop"]), ("New", None, None))
		# The car went: the stop stays as history and gives back its room.
		self.assertEqual(frappe.db.get_value("Car Stop", went, "state"), "Missed")
		self.assertIsNone(self.stop(name))
		pickup.book(name, self.slot())
		self.assertTrue(self.stop(name))
		req = frappe.get_doc(pickup.RR, name)
		self.assertRaises(frappe.ValidationError, pickup.collect, name, [{"si_detail": req.items[0].si_detail,
			"refused": 1}])  # a reason is needed
		pickup.collect(name, [{"si_detail": req.items[0].si_detail, "refused": 1, "refuse_reason": "Wrong item"}])
		self.assertEqual(frappe.db.get_value(pickup.RR, name, "status"), "New")
		self.assertFalse(frappe.db.get_value(pickup.RR, name, "delivery_date"))
		self.assertRaises(frappe.ValidationError, pickup.cancel, name)  # a reason is needed
		pickup.book(name, self.slot())
		booked = self.stop(name)
		pickup.cancel(name, "Customer keeps it")
		self.assertFalse(frappe.db.exists("Car Stop", booked))  # never went: the time is simply free
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_return"], 2)  # no longer held

	def test_shared_discount(self):
		si, so = self.order([(self.w.tv, 2, 100)])
		frappe.db.set_value("Sales Invoice", si, "discount_amount", 20)  # read back by the credit note
		self.deliver(so, {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		sale = frappe.get_doc("Sales Invoice", si)
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		note = make_sales_return(si)
		note.items = note.items[:1]
		note.items[0].qty = -1
		returns._share_discount(note, sale)
		self.assertAlmostEqual(-flt(note.discount_amount), 10, places=3)


class TestCancelRules(PickupTestCase):
	def test_delivered_note_and_its_order_cannot_be_cancelled(self):
		si, so = self.delivered_order([(self.w.tv, 1, 100)], {self.w.tv: ["_DMTV-M-1"]})
		dn = frappe.get_doc("Delivery Note", self.notes(so, 1)[0])
		self.assertRaises(frappe.ValidationError, dn.cancel)
		self.assertRaises(frappe.ValidationError, guards.check_nothing_left_store, so)

	def test_goods_out_block_cancel_and_close(self):
		si, so = self.order([(self.w.tv, 1, 100)])
		send_out(self.notes(so)[0], {self.w.tv: ["_DMTV-M-1"]})
		self.assertRaises(frappe.ValidationError, guards.check_not_out, so)
		from delivery_management.orders.sales_order import update_status

		self.assertRaises(frappe.ValidationError, update_status, "Closed", so)

	def test_close_in_store_frees_notes_and_bookings(self):
		from delivery_management.orders.sales_order import update_status

		si, so = self.order([(self.w.tv, 1, 100)])
		stop = self.planned_stop("Delivery Note", self.notes(so)[0])
		update_status("Closed", so)
		self.assertFalse(frappe.db.exists("Car Stop", stop))
		self.assertFalse(self.notes(so))
		self.assertRaises(frappe.ValidationError, update_status, "Draft", so)  # no re-open

	def test_return_documents_cannot_be_cancelled_alone(self):
		si, so = self.delivered_order([(self.w.tv, 1, 100)], {self.w.tv: ["_DMTV-M-1"]})
		result = self.give_back(si, {self.w.tv: (1, 0, ["_DMTV-M-1"])})
		cn = frappe.get_doc("Sales Invoice", result["credit_note"])
		self.assertRaises(frappe.ValidationError, cn.cancel)

	def test_native_pos_return_is_refused(self):
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		si = self.branch_sale([(self.w.pipe, 1, 5)])
		ret = make_sales_return(si)
		ret.insert()
		self.assertRaises(frappe.ValidationError, ret.submit)

	def test_cancelled_ac_units_free_the_day(self):
		si, so = self.order([(self.w.ac, 2, 300)])
		day = frappe.db.get_value("Sales Order", so, "dm_ac_installation_date")
		before = frappe.db.get_value("AC Day Capacity", {"delivery_date": day}, "reserved_units")
		self.give_back(si, {self.w.ac: (0, 1)})
		self.assertEqual(frappe.db.get_value("AC Day Capacity", {"delivery_date": day}, "reserved_units"), before - 1)
		dn = frappe.get_doc("Delivery Note", self.notes(so)[0])
		self.assertEqual(dn.dm_ac_units, 1)


class TestFreeItems(PickupTestCase):
	def test_free_item_is_billed_on_its_order_line(self):
		from delivery_management.orders import service as orders
		from delivery_management.tests.test_orders import DATA

		rule = frappe.get_doc({"doctype": "Pricing Rule", "title": "_DM free pipe", "apply_on": "Item Code",
			"items": [{"item_code": self.w.tv}], "selling": 1, "price_or_product_discount": "Product",
			"same_item": 0, "free_item": self.w.pipe, "free_qty": 1, "company": self.w.company.name,
			"currency": self.w.company.default_currency}).insert(ignore_permissions=True)
		invoice = self.w.draft_invoice([(self.w.tv, 1, 100)])
		if not any(r.get("is_free_item") for r in invoice["items"]):
			invoice["items"].append({"item_code": self.w.pipe, "qty": 1, "rate": 0, "price_list_rate": 0, "uom": "Nos",
				"conversion_factor": 1, "is_free_item": 1, "pricing_rules": rule.name, "posa_row_id": "free"})
		result = orders.submit_pos_order(invoice, dict(DATA), {**self.delivery, "ac_date": None})
		so = frappe.get_doc("Sales Order", result["sales_order"])
		free = next(r for r in so.items if r.item_code == self.w.pipe)
		si_row = frappe.db.get_value("Sales Invoice Item", {"parent": result["name"], "item_code": self.w.pipe},
			["so_detail", "sales_order"], as_dict=True)
		self.assertEqual((si_row.sales_order, si_row.so_detail), (so.name, free.name))
		self.assertEqual(flt(so.per_billed), 100)
