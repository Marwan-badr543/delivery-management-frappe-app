"""Return pickups (Return Request), the cancel rules, the commission of returns and free items."""

import frappe
from frappe.utils import flt

from delivery_management.orders import guards
from delivery_management.returns import pickup
from delivery_management.returns import service as returns
from delivery_management.tests.fixtures import send_out, warehouse
from delivery_management.tests.test_returns import ReturnsTestCase, outstanding, stock


class PickupTestCase(ReturnsTestCase):
	def setUp(self):
		super().setUp()
		self.ctransit, self.cstore = warehouse("_DM Customer Transit"), warehouse("_DM Customer Store")
		self.damaged = warehouse("_DM Damaged")
		self.settings(support_transit_warehouse=self.ctransit, support_store_warehouse=self.cstore,
			damaged_warehouse=self.damaged)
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

	def collect_all(self, name):
		req = frappe.get_doc(pickup.RR, name)
		return pickup.collect(name, [{"si_detail": r.si_detail, "serial_nos": (r.serial_nos or "").split()}
			for r in req.items])

	def units(self, name, *decisions):
		"""One decision per unit, in the ticket's order: ``(decision, serial or None, reason)``."""
		row = frappe.get_doc(pickup.RR, name).items[0]
		return [{"si_detail": row.si_detail, "decision": d, "serial_nos": [sn] if sn else [], "reason": why}
			for d, sn, why in decisions]


class TestPickup(PickupTestCase):
	def test_collected_goods_wait_in_transit_at_zero_value(self):
		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		req = frappe.get_doc(pickup.RR, name)
		# Booked on the call: a Pickup stop of the car, its main driver collects.
		self.assertEqual((req.status, req.return_value), ("Assigned", 100))
		self.assertEqual((req.car, req.driver), (self.routes.car, self.driver))
		stop = frappe.db.get_value("Car Stop", self.stop(name), ["stop_type", "units"], as_dict=True)
		self.assertEqual((stop.stop_type, stop.units), ("Pickup", 1))
		# Held: the POS cannot return the same TV while the pickup is open.
		line = returns.get_sale(si)["lines"][0]
		self.assertEqual((line["max_return"], line["serial_nos"]), (1, ["_DMTV-M-2"]))
		self.assertRaisesRegex(frappe.ValidationError, "car booked", pickup.assign, name, self.driver)
		self.assertRaises(frappe.ValidationError, pickup.collect, name,
			[{"si_detail": req.items[0].si_detail, "serial_nos": ["_DMTV-M-2"]}])
		self.collect_all(name)
		self.assertIsNone(self.stop(name))
		req.reload()
		# No money, no return documents: the TV is still the customer's, in the transit store at zero value.
		self.assertEqual(req.status, "Collected")
		self.assertFalse(req.credit_note or req.treasury_requests)
		self.assertEqual(stock(self.w.tv, self.ctransit), 1)
		self.assertEqual(frappe.db.get_value("Serial No", "_DMTV-M-1", "warehouse"), self.ctransit)
		self.assertEqual(frappe.db.get_value("Stock Entry", req.transit_entry, "total_incoming_value"), 0)
		self.assertEqual(outstanding(si), 0)

	def test_accepted_unit_is_returned_and_the_treasury_pays(self):
		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		self.collect_all(name)
		self.assertRaisesRegex(frappe.ValidationError, "decide each", pickup.receive, name, [])
		self.assertRaisesRegex(frappe.ValidationError, "scan exactly", pickup.receive, name,
			self.units(name, ("Accepted", "_DMTV-M-2", "")))
		main = stock(self.w.tv, self.w.main)
		res = pickup.receive(name, self.units(name, ("Accepted", "_DMTV-M-1", "")))
		req = frappe.get_doc(pickup.RR, name)
		self.assertEqual(req.status, "Done")
		self.assertEqual((stock(self.w.tv, self.w.main), stock(self.w.tv, self.ctransit)), (main + 1, 0))
		self.assertEqual(frappe.db.get_value("Serial No", "_DMTV-M-1", "warehouse"), self.w.main)
		self.assertEqual(frappe.db.get_value("Sales Invoice", req.credit_note, "grand_total"), -100)
		# The commission belongs to the salesman of the sale.
		self.assertEqual(frappe.db.get_value("Sales Invoice", req.credit_note, "dm_salesman"),
			frappe.db.get_value("Sales Invoice", si, "dm_salesman"))
		[tr] = res["treasury_requests"]
		self.assertEqual(frappe.db.get_value("Treasury Request", tr, ["status", "amount", "source"]),
			("Pending", 100, "Stock Keeper"))

	def test_each_unit_decided_alone(self):
		"""Two TVs of one line: one accepted, one damaged, one refused, per unit, serial or not."""
		si, so = self.delivered_order([(self.w.tv, 3, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2", "_DMTV-M-3"]})
		name = self.request(si, self.w.tv, 3, ["_DMTV-M-1", "_DMTV-M-2", "_DMTV-M-3"])
		self.collect_all(name)
		self.assertRaisesRegex(frappe.ValidationError, "why", pickup.receive, name, self.units(name,
			("Accepted", "_DMTV-M-1", ""), ("Damaged", "_DMTV-M-2", ""), ("Refused", "_DMTV-M-3", "")))
		res = pickup.receive(name, self.units(name, ("Accepted", "_DMTV-M-1", ""), ("Damaged", "_DMTV-M-2", "Screen"),
			("Refused", "_DMTV-M-3", "Not ours to take")))
		where = {sn: frappe.db.get_value("Serial No", sn, "warehouse") for sn in ("_DMTV-M-1", "_DMTV-M-2", "_DMTV-M-3")}
		self.assertEqual(where, {"_DMTV-M-1": self.w.main, "_DMTV-M-2": self.damaged, "_DMTV-M-3": self.cstore})
		self.assertEqual(len(res["credit_notes"]), 2)  # one per store
		self.assertEqual(sorted(-flt(frappe.db.get_value("Sales Invoice", n, "grand_total")) for n in res["credit_notes"]),
			[100, 100])
		self.assertEqual(stock(self.w.tv, self.ctransit), 0)
		[ticket] = res["support_tickets"]
		self.assertEqual(frappe.db.get_value("Issue", ticket, "sm_serial_no"), "_DMTV-M-3")
		# The refused TV waits in the Customer Items Store: not returnable until it is given back.
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_return"], 0)

	def test_bundle_units_decided_alone(self):
		from delivery_management.tests.test_orders import tv_bundle

		bundle = tv_bundle(self.w)
		si, so = self.delivered_order([(bundle, 2, 150)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		name = self.request(si, bundle, 2, ["_DMTV-M-1", "_DMTV-M-2"])
		self.collect_all(name)
		self.assertEqual((stock(self.w.tv, self.ctransit), stock(self.w.pipe, self.ctransit)), (2, 4))
		# One unit with both TVs: refused, each unit carries its own.
		self.assertRaisesRegex(frappe.ValidationError, "own serials", pickup.receive, name, [
			{"si_detail": frappe.get_doc(pickup.RR, name).items[0].si_detail, "decision": "Accepted",
				"serial_nos": ["_DMTV-M-1", "_DMTV-M-2"]},
			{"si_detail": frappe.get_doc(pickup.RR, name).items[0].si_detail, "decision": "Accepted", "serial_nos": []}])
		main = (stock(self.w.tv, self.w.main), stock(self.w.pipe, self.w.main))
		res = pickup.receive(name, self.units(name, ("Accepted", "_DMTV-M-1", ""), ("Refused", "_DMTV-M-2", "Broken by customer")))
		self.assertEqual((stock(self.w.tv, self.w.main), stock(self.w.pipe, self.w.main)), (main[0] + 1, main[1] + 2))
		self.assertEqual((stock(self.w.tv, self.cstore), stock(self.w.pipe, self.cstore)), (1, 2))
		self.assertEqual((stock(self.w.tv, self.ctransit), stock(self.w.pipe, self.ctransit)), (0, 0))
		self.assertEqual(len(res["support_tickets"]), 3)  # the TV and the 2 pipes of the refused unit
		self.assertEqual(-flt(frappe.db.get_value("Sales Invoice", res["credit_notes"][0], "grand_total")), 150)

	def test_treasury_pays_or_rejects(self):
		from delivery_management.treasury import service as treasury

		si = self.branch_sale([(self.w.pipe, 4, 5)])
		a = self.give_back(si, {self.w.pipe: (2, 0)}, refund="treasury")
		b = self.give_back(si, {self.w.pipe: (2, 0)}, refund="treasury")
		pe = treasury.pay(a["treasury_request"], "Cash", "paid at the office")
		self.assertEqual(frappe.db.get_value("Treasury Request", a["treasury_request"], ["status", "payment_entry"]),
			("Paid", pe))
		self.assertEqual(outstanding(a["credit_note"]), 0)
		self.assertRaises(frappe.ValidationError, treasury.pay, a["treasury_request"], "Cash")  # once
		self.assertRaises(frappe.ValidationError, treasury.reject, b["treasury_request"], "")  # a reason
		treasury.reject(b["treasury_request"], "Customer keeps credit")
		self.assertEqual(frappe.db.get_value("Treasury Request", b["treasury_request"], "status"), "Rejected")
		self.assertEqual(outstanding(b["credit_note"]), -10)  # nothing else moves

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
