"""Customer Return / Exchange from the POS: stock, accounts, the order and the shift.

Every case checks the real ledgers: the stock of each store, the cost the goods come
back at, the GL of every document (balanced, stock account = stock ledger), the
customer's balance, what POS Awesome offers as Customer Credit, the Sales Order and the
cashier's shift closing.
"""

import json

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from frappe.utils import add_days, flt, getdate, nowdate

from delivery_management.api import drivers, returns as api
from delivery_management.drivers import assignment as asg, stats
from delivery_management.orders import payments, service
from delivery_management.orders.stock import get_sellable_qty
from delivery_management.returns import service as returns
from delivery_management.slots import get_reservations
from delivery_management.tests.fixtures import PosWorld, deliver_note, send_out, warehouse
from delivery_management.tests.test_drivers import user
from delivery_management.tests.test_orders import DATA, reserved_qty, serial_status, tv_bundle
from delivery_management.tests.utils import DeliveryTestCase


def balance(customer):
	return flt(frappe.db.sql("""select sum(debit - credit) from `tabGL Entry` where party_type = 'Customer'
		and party = %s and is_cancelled = 0""", customer)[0][0], 3)


def stock(item_code, wh):
	return flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": wh}, "actual_qty"))


def outstanding(invoice):
	return flt(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"), 3)


def store_reserved(item_code, wh):
	"""What the store sees as reserved for Sales Orders (Bin), as opposed to the Stock
	Reservation Entries the POS sells around."""
	return flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": wh}, "reserved_qty"))


PIN = "4321"


class ReturnsTestCase(DeliveryTestCase):
	def setUp(self):
		super().setUp()
		self.w = PosWorld()
		self.settings(auto_create_delivery_note=1, auto_delivery_note_company=None)
		self.other = warehouse("_DM Branch 2")
		self.customer = self.w.customer
		self.slot_date = getdate(add_days(nowdate(), 200))
		self.area = self.make_area("_DM Area")
		self.use_cars(self.w.main, self.w.branch)
		self.delivery = {"area": self.area, "block_no": "305", "road_no": "512", "building_no": "1102",
			**self.car_time(self.slot_date), "ac_date": str(add_days(self.slot_date, 1))}
		from frappe.utils.password import set_encrypted_password

		set_encrypted_password("POS Profile", self.w.pos_profile, PIN, "dm_return_pin")
		self.stock_gap_before = self.stock_gap()
		self.reserved_before = store_reserved(self.w.tv, self.w.main)

	def tearDown(self):
		# Whatever a test did, the stock ledger and the stock accounts still agree.
		self.assertAlmostEqual(self.stock_gap(), self.stock_gap_before, places=3)
		super().tearDown()

	# ------------------------------------------------------------------ sales

	def branch_sale(self, lines):
		return service.submit_pos_invoice(self.w.draft_invoice(lines), dict(DATA), {})["name"]

	def order(self, lines, unpaid=False, paid=None):
		invoice = self.w.draft_invoice(lines)
		if paid is not None:
			invoice["payments"][0]["amount"] = paid
		delivery = {**self.delivery, "delivery_time": self.free_car_time(self.slot_date, lines)}
		result = service.submit_pos_order(invoice, dict(DATA), delivery, unpaid=unpaid)
		return result["name"], result["sales_order"]

	def notes(self, so, docstatus=0):
		return frappe.get_all("Delivery Note Item", filters={"against_sales_order": so, "docstatus": docstatus},
			pluck="parent", distinct=True)

	def deliver(self, so, serials=None, qty=None):
		"""The order's draft notes go out (``qty``: {item: qty} sent now, the rest later) with
		``serials`` ({item: [..]}) scanned, and are delivered."""
		for name in self.notes(so):
			if qty:
				dn = frappe.get_doc("Delivery Note", name)
				for r in dn.items:
					r.qty = qty.get(r.item_code, r.qty)
				dn.save()
			deliver_note(name, serials)

	# ------------------------------------------------------------------ returns

	def give_back(self, invoice, lines, refund="all", **extra):
		"""``lines``: {item_code: (returned, cancelled[, serials])}."""
		sale = returns.get_sale(invoice)
		req = []
		for line in sale["lines"]:
			if line["item_code"] in lines:
				spec = lines[line["item_code"]]
				req.append({"si_detail": line["si_detail"], "returned_qty": spec[0], "cancelled_qty": spec[1],
					"serial_nos": spec[2] if len(spec) > 2 else None})
		data = {"sales_invoice": invoice, "pos_profile": self.w.pos_profile, "lines": req, "pin": PIN, **extra}
		if refund == "all":
			data["refund_way"] = "cash"
		else:  # the Treasury pays it
			data.update(refund_way="treasury", treasury_note=data.get("treasury_note") or "test", refund_mode="Cash")
		return returns.make_return(data)

	# ------------------------------------------------------------------ checks

	def stock_gap(self):
		"""Stock ledger value minus the stock accounts in the GL (0 when they agree)."""
		company = self.w.company.name
		sle = flt(frappe.db.sql("""select sum(stock_value_difference) from `tabStock Ledger Entry`
			where company = %s and is_cancelled = 0""", company)[0][0])
		gl = flt(frappe.db.sql("""select sum(g.debit - g.credit) from `tabGL Entry` g join `tabAccount` a on a.name = g.account
			where g.company = %s and a.account_type = 'Stock' and g.is_cancelled = 0""", company)[0][0])
		return sle - gl

	def assert_balanced(self, *vouchers):
		for v in vouchers:
			dr, cr = frappe.db.sql("""select sum(debit), sum(credit) from `tabGL Entry` where voucher_no = %s
				and is_cancelled = 0""", v)[0]
			self.assertAlmostEqual(flt(dr), flt(cr), places=3, msg=v)

	def gl(self, voucher, account_type):
		return flt(frappe.db.sql("""select sum(g.debit - g.credit) from `tabGL Entry` g join `tabAccount` a on a.name = g.account
			where g.voucher_no = %s and a.account_type = %s and g.is_cancelled = 0""", (voucher, account_type))[0][0], 3)

	def expected_cash(self):
		from posawesome.posawesome.doctype.pos_closing_shift.closing_processing.creation import (
			make_closing_shift_from_opening,
		)

		shift = frappe.get_doc("POS Opening Shift", self.w.opening_shift)
		closing = make_closing_shift_from_opening(json.dumps(shift.as_dict(), default=str))["closing_shift"]
		return sum(flt(p.expected_amount) for p in closing.payment_reconciliation if p.mode_of_payment == "Cash")

	def available_credit(self):
		"""Customer Credit as POS Awesome offers it: return credit is never offered (the Treasury pays it)."""
		return flt(sum(r["total_credit"] for r in api.get_available_credit(self.customer, self.w.company.name)), 3)


class TestBranchReturn(ReturnsTestCase):
	def test_full_refund_same_branch(self):
		si = self.branch_sale([(self.w.tv, 1, 100), (self.w.pipe, 2, 5)])
		self.assertEqual((stock(self.w.tv, self.w.branch), stock(self.w.pipe, self.w.branch)), (1, 3))
		sn = returns.get_sale(si)["lines"][0]["serial_nos"]
		result = self.give_back(si, {self.w.tv: (1, 0, sn), self.w.pipe: (2, 0)})

		self.assertEqual((result["return_amount"], result["refunded_amount"], result["credit_amount"]), (110, 110, 0))
		self.assertEqual((stock(self.w.tv, self.w.branch), stock(self.w.pipe, self.w.branch)), (2, 5))
		self.assertEqual(serial_status(sn[0]), ("Active", self.w.branch))
		# Credit Note: sales and cost reversed at the cost the goods left with; cash out once.
		cn = result["credit_note"]
		self.assert_balanced(si, cn)
		self.assertEqual(self.gl(cn, "Stock"), -self.gl(si, "Stock"))
		self.assertEqual(self.gl(cn, "Cash"), -110)
		self.assertEqual((balance(self.customer), outstanding(si), outstanding(cn)), (0, 0, 0))
		self.assertEqual(self.available_credit(), 0)
		doc = frappe.get_doc("Customer Return", result["name"])
		self.assertEqual((doc.warehouse, doc.items[0].serial_no, doc.pos_opening_shift),
			(self.w.branch, sn[0], self.w.opening_shift))

	def test_returned_only_into_the_cashiers_branch(self):
		si = self.branch_sale([(self.w.pipe, 3, 5)])
		self.give_back(si, {self.w.pipe: (1, 0)}, warehouse=self.other)
		self.assertEqual((stock(self.w.pipe, self.w.branch), stock(self.w.pipe, self.other)), (3, 0))
		self.assertEqual(balance(self.customer), 0)

	def test_partial_then_rest_never_more_than_sold(self):
		si = self.branch_sale([(self.w.pipe, 3, 5)])
		self.give_back(si, {self.w.pipe: (2, 0)})
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_return"], 1)
		self.assertRaisesRegex(frappe.ValidationError, "only 1 can be returned", self.give_back, si, {self.w.pipe: (2, 0)})
		self.give_back(si, {self.w.pipe: (1, 0)})
		self.assertEqual(stock(self.w.pipe, self.w.branch), 5)
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_return"], 0)

	def test_treasury_refund_leaves_the_drawer_alone(self):
		si = self.branch_sale([(self.w.pipe, 2, 5)])
		cash_before = self.expected_cash()
		result = self.give_back(si, {self.w.pipe: (2, 0)}, refund="treasury", treasury_note="Wants Benefit")
		self.assertEqual((result["refunded_amount"], result["credit_amount"]), (0, 10))
		self.assertEqual(self.expected_cash(), cash_before)  # no cash moved
		self.assertEqual((balance(self.customer), self.available_credit()), (-10, 0))  # never offered in the POS
		tr = frappe.get_doc("Treasury Request", result["treasury_request"])
		self.assertEqual((tr.status, tr.source, tr.amount, tr.credit_note, tr.note), ("Pending", "POS Return", 10,
			result["credit_note"], "Wants Benefit"))

	def test_treasury_refund_needs_a_note(self):
		si = self.branch_sale([(self.w.pipe, 2, 5)])
		self.assertRaisesRegex(frappe.ValidationError, "note", returns.make_return, {"sales_invoice": si,
			"pos_profile": self.w.pos_profile, "pin": PIN, "refund_way": "treasury", "lines": [
				{"si_detail": returns.get_sale(si)["lines"][0]["si_detail"], "returned_qty": 1}]})

	def test_serial_must_be_one_sold_on_this_sale(self):
		si = self.branch_sale([(self.w.tv, 1, 100)])
		self.assertRaisesRegex(frappe.ValidationError, "was not sold on this sale", self.give_back, si,
			{self.w.tv: (1, 0, ["_DMTV-M-1"])})

	def test_a_return_cannot_be_returned(self):
		si = self.branch_sale([(self.w.pipe, 1, 5)])
		cn = self.give_back(si, {self.w.pipe: (1, 0)})["credit_note"]
		self.assertRaisesRegex(frappe.ValidationError, "already a return", returns.get_sale, cn)

	def test_retried_request_returns_the_first_result(self):
		si = self.branch_sale([(self.w.pipe, 3, 5)])
		first = self.give_back(si, {self.w.pipe: (1, 0)}, request_id="req-1")
		again = self.give_back(si, {self.w.pipe: (1, 0)}, request_id="req-1")
		self.assertEqual(first["name"], again["name"])
		self.assertEqual(stock(self.w.pipe, self.w.branch), 3)

	def test_shift_closing_counts_the_refund_once(self):
		before = self.expected_cash()
		si = self.branch_sale([(self.w.pipe, 4, 5)])
		self.assertEqual(self.expected_cash(), before + 20)
		self.give_back(si, {self.w.pipe: (2, 0)})
		self.assertEqual(self.expected_cash(), before + 10)


class TestOrderReturn(ReturnsTestCase):
	def test_delivered_order_returned_at_a_branch(self):
		si, so = self.order([(self.w.tv, 1, 100), (self.w.pipe, 2, 5)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		self.assertEqual(returns.get_sale(si)["lines"][0]["serial_nos"], ["_DMTV-M-1"])
		result = self.give_back(si, {self.w.tv: (1, 0, ["_DMTV-M-1"]), self.w.pipe: (2, 0)})

		# Stock back into the branch through a Return Delivery Note, at the delivered cost.
		self.assertEqual((stock(self.w.tv, self.w.branch), stock(self.w.pipe, self.w.branch)), (3, 7))
		self.assertEqual(serial_status("_DMTV-M-1"), ("Active", self.w.branch))
		ret = result["return_delivery_notes"][0]
		dn = self.notes(so, docstatus=1)
		self.assertEqual(self.gl(ret, "Stock"), -sum(self.gl(d, "Stock") for d in dn if d != ret))
		# The Credit Note moves no stock (it is the Return Delivery Note's job).
		cn = result["credit_note"]
		self.assertEqual((frappe.db.get_value("Sales Invoice", cn, "update_stock"), self.gl(cn, "Stock")), (0, 0))
		self.assert_balanced(si, cn, ret)
		self.assertEqual((balance(self.customer), result["refunded_amount"]), (0, 110))
		# Nothing left to deliver: closed, never delivered again, nothing reserved.
		self.assertEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")
		self.assertEqual(reserved_qty(so, self.w.tv), 0)

	def test_paid_order_cancelled_before_delivery(self):
		si, so = self.order([(self.w.tv, 2, 100)])
		self.assertEqual(reserved_qty(so, self.w.tv), 2)
		sellable = get_sellable_qty([self.w.tv], self.w.main)[self.w.tv]
		result = self.give_back(si, {self.w.tv: (0, 2)})

		self.assertEqual((result["refunded_amount"], balance(self.customer)), (200, 0))
		self.assertEqual(result["return_delivery_notes"], [])
		self.assertEqual(self.notes(so), [])  # the draft note is gone
		self.assertEqual(reserved_qty(so, self.w.tv), 0)
		self.assertEqual(get_sellable_qty([self.w.tv], self.w.main)[self.w.tv], sellable + 2)
		self.assertEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")
		self.assertEqual(get_reservations("Sales Order", so), [])
		self.assertEqual(frappe.db.count("Car Stop", {"car": self.routes.car, "state": "Planned", "stop_type": ["!=", "Depot"]}), 0)  # the car time is free again
		self.assertEqual(stock(self.w.tv, self.w.main), 3)

	def test_one_line_back_while_another_is_still_to_deliver(self):
		si, so = self.order([(self.w.tv, 1, 100), (self.w.pipe, 4, 5)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-2"]}, qty={self.w.pipe: 1})  # 3 pipes not delivered yet
		self.give_back(si, {self.w.tv: (1, 0, ["_DMTV-M-2"])})

		# The order stays open for the pipes.
		self.assertNotEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")
		self.assertEqual(reserved_qty(so, self.w.tv), 0)
		# ERPNext still offers the returned TV for delivery: the note is refused.
		again = make_delivery_note(so)
		self.assertEqual({r.item_code: r.qty for r in again.items}, {self.w.tv: 1, self.w.pipe: 3})
		again.insert()
		self.assertRaisesRegex(frappe.ValidationError, "only 0 left to deliver", deliver_note, again.name,
			{self.w.tv: ["_DMTV-M-3"]})
		# The last pipes go out: the order closes by itself.
		again = frappe.get_doc("Delivery Note", again.name)
		again.set("items", [r for r in again.items if r.item_code == self.w.pipe])
		again.save()
		deliver_note(again.name)
		self.assertEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")
		self.assertEqual(balance(self.customer), 0)

	def test_part_cancelled_before_delivery(self):
		si, so = self.order([(self.w.tv, 2, 100)])
		self.give_back(si, {self.w.tv: (0, 1)})
		self.assertEqual(reserved_qty(so, self.w.tv), 1)
		draft = frappe.get_doc("Delivery Note", self.notes(so)[0])
		self.assertEqual(draft.items[0].qty, 1)
		# The car carries one TV less, at the same time.
		stop = frappe.db.get_value("Car Stop", self.planned_stop("Delivery Note", draft.name), ["units", "start_time"],
			as_dict=True)
		self.assertEqual((stop.units, str(stop.start_time)[:5]), (1, "10:00"))
		self.assertNotEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")
		self.assertTrue(self.planned_stop("Delivery Note", draft.name))  # still to deliver: car time kept
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		self.assertEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")
		self.assertEqual(balance(self.customer), 0)

	def test_unpaid_order_delivered_and_returned(self):
		"""Nothing was paid: the TV comes back and its Credit Note clears that much of the debt."""
		si, so = self.order([(self.w.tv, 1, 100), (self.w.pipe, 2, 5)], unpaid=True)
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		self.assertEqual(api.search_sales(self.w.pos_profile, si)[0]["outstanding_amount"], 110)
		cash = self.expected_cash()
		result = self.give_back(si, {self.w.tv: (1, 0)}, refund="all")
		self.assertEqual((result["return_amount"], result["cleared_amount"], result["refunded_amount"],
			result["credit_amount"]), (100, 100, 0, 0))
		self.assertEqual((outstanding(si), outstanding(result["credit_note"])), (10, 0))
		self.assertEqual((balance(self.customer), self.expected_cash()), (10, cash))
		self.assertEqual(serial_status("_DMTV-M-1"), ("Active", self.w.branch))
		self.assert_balanced(si, result["credit_note"])
		# Delivered but not paid: the order stays open. The driver collects the rest: closed.
		self.assertNotEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")
		dn = self.notes(so, docstatus=1)[0]
		self.assertEqual(drivers.payment_summary([dn])[dn]["outstanding"], 10)
		payments.collect(si, 10, "Cash", dn, "on delivery")
		self.assertEqual((outstanding(si), balance(self.customer)), (0, 0))
		self.assertEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")

	def test_unpaid_order_all_cancelled(self):
		si, so = self.order([(self.w.tv, 1, 100)], unpaid=True)
		self.assertEqual((frappe.db.get_value("Sales Invoice", si, "docstatus"), outstanding(si)), (1, 100))
		result = self.give_back(si, {self.w.tv: (0, 1)})
		self.assertEqual((result["cleared_amount"], result["refunded_amount"]), (100, 0))
		self.assertEqual((outstanding(si), balance(self.customer)), (0, 0))
		self.assertEqual((frappe.db.get_value("Sales Order", so, "status"), store_reserved(self.w.tv, self.w.main)),
			("Closed", self.reserved_before))

	def test_part_paid_order_refunds_only_what_was_paid(self):
		si, so = self.order([(self.w.tv, 1, 100)], unpaid=True)
		payments.collect(si, 40, "Cash", "x", "deposit")
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		self.assertEqual(balance(self.customer), 60)
		result = self.give_back(si, {self.w.tv: (1, 0)})
		self.assertEqual((result["cleared_amount"], result["refunded_amount"]), (60, 40))
		self.assertEqual((balance(self.customer), outstanding(si), outstanding(result["credit_note"])), (0, 0, 0))

	def test_returned_serial_must_have_been_delivered_on_this_order(self):
		si, so = self.order([(self.w.tv, 1, 100)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		self.assertRaisesRegex(frappe.ValidationError, "was not sold on this sale", self.give_back, si,
			{self.w.tv: (1, 0, ["_DMTV-M-2"])})

	def test_nothing_delivered_cannot_be_returned_only_cancelled(self):
		si, so = self.order([(self.w.pipe, 2, 5)])
		self.assertRaisesRegex(frappe.ValidationError, "only 0 can be returned", self.give_back, si, {self.w.pipe: (1, 0)})

	def test_bundle_order_delivered_and_returned(self):
		bundle = tv_bundle(self.w)
		si, so = self.order([(bundle, 1, 150)])
		component = frappe.get_all("Product Bundle Item", filters={"parent": bundle}, fields=["item_code", "qty"])
		serial_item = next(c.item_code for c in component if frappe.db.get_value("Item", c.item_code, "has_serial_no"))
		self.deliver(so, {serial_item: ["_DMTV-M-1"]})
		before = {c.item_code: stock(c.item_code, self.w.branch) for c in component}
		result = self.give_back(si, {bundle: (1, 0)})
		for c in component:
			self.assertEqual(stock(c.item_code, self.w.branch), before[c.item_code] + c.qty)
		self.assertEqual((balance(self.customer), frappe.db.get_value("Sales Order", so, "status")), (0, "Closed"))
		self.assert_balanced(result["credit_note"], *result["return_delivery_notes"])

	def test_ac_cancelled_tv_still_delivered(self):
		si, so = self.order([(self.w.ac, 1, 300), (self.w.tv, 1, 100)])
		self.assertEqual([b.slot_type for b in get_reservations("Sales Order", so)], ["AC"])
		self.give_back(si, {self.w.ac: (0, 1)})
		# The AC installation day is free again; the TV keeps its car time and note.
		self.assertEqual(get_reservations("Sales Order", so), [])
		notes = [frappe.get_doc("Delivery Note", n) for n in self.notes(so)]
		self.assertEqual([[r.item_code for r in n.items] for n in notes], [[self.w.tv]])
		self.assertTrue(self.planned_stop("Delivery Note", notes[0].name))
		self.assertEqual((reserved_qty(so, self.w.ac), reserved_qty(so, self.w.tv)), (0, 1))
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		self.assertEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")

	def test_returned_goods_are_sellable_again(self):
		sellable = get_sellable_qty([self.w.tv], self.w.branch)[self.w.tv]
		si, so = self.order([(self.w.tv, 1, 100)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		self.give_back(si, {self.w.tv: (1, 0)})
		self.assertEqual(get_sellable_qty([self.w.tv], self.w.branch)[self.w.tv], sellable + 1)

	def test_two_returns_of_one_order(self):
		si, so = self.order([(self.w.pipe, 4, 5)])
		self.deliver(so)
		self.give_back(si, {self.w.pipe: (1, 0)})
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_return"], 3)
		self.give_back(si, {self.w.pipe: (3, 0)})
		self.assertEqual((stock(self.w.pipe, self.w.main), stock(self.w.pipe, self.w.branch)), (46, 9))
		self.assertEqual((balance(self.customer), frappe.db.get_value("Sales Order", so, "status")), (0, "Closed"))


	def test_installation_stats_count_only_goods_returned_after_delivery(self):
		def units():
			rows = stats.installation_stats(self.slot_date, self.slot_date, technician="Administrator")
			return (rows[0]["non_ac_units"], rows[0]["orders"]) if rows else (0, 0)

		def sent(lines, serial):
			si, so = self.order(lines)
			self.deliver(so, {self.w.tv: [serial]})
			note = self.notes(so, docstatus=1)[0]
			frappe.db.set_value("Delivery Note", note, "dm_driver", "Administrator")
			return si, note

		# Brought back the day after it was delivered: the work was done, it still counts.
		si, note = sent([(self.w.tv, 1, 100), (self.w.pipe, 2, 5)], "_DMTV-M-1")
		ret = self.give_back(si, {self.w.pipe: (2, 0)})["return_delivery_notes"][0]
		self.assertFalse(frappe.db.get_value("Delivery Note", ret, "dm_returned_before_delivery"))
		self.assertEqual(units(), (3, 1))
		# Brought back whole while on the way (customer not found): never delivered, not counted.
		_si, so = self.order([(self.w.tv, 1, 100)])
		send_out(self.notes(so)[0], {self.w.tv: ["_DMTV-M-2"]})
		drivers.bring_back_all(self.notes(so)[0])
		self.assertEqual(units(), (3, 1))


class TestInvoiceAcTech(ReturnsTestCase):
	def test_assigned_ac_tech_is_on_the_invoice(self):
		tech = user("_dm.ac1@example.com", asg.ROLE_AC)
		frappe.db.set_value("User", tech, "mobile_no", "+973 3300 1122")
		si, so = self.order([(self.w.ac, 1, 300), (self.w.tv, 1, 100)])
		notes = {frappe.db.get_value("Delivery Note", n, "dm_delivery_type"): n for n in self.notes(so)}
		tech_of = lambda: frappe.db.get_value("Sales Invoice", si, ["dm_ac_tech", "dm_ac_tech_name", "dm_ac_tech_mobile"])
		asg.assign(notes["AC"], tech)
		expected = (tech, frappe.db.get_value("User", tech, "full_name"), "+973 3300 1122")
		self.assertEqual(tech_of(), expected)
		# The TV note goes with its car's main driver and cannot be given another; unassigning
		# the AC Tech clears it.
		self.assertEqual(frappe.db.get_value("Delivery Note", notes["Non AC"], "dm_driver"), self.routes.driver)
		self.assertRaises(frappe.ValidationError, asg.assign, notes["Non AC"], tech)
		self.assertEqual(tech_of(), expected)
		asg.unassign(notes["AC"])
		self.assertEqual(tech_of(), (None, None, None))


class TestStoreReservation(ReturnsTestCase):
	"""Goods given back are not reserved for the order any more (Bin reserved qty, what the
	store sees), while the rest of the order stays reserved."""

	def test_returned_after_delivery_not_reserved_again(self):
		si, so = self.order([(self.w.tv, 2, 100)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]}, qty={self.w.tv: 1})
		self.assertEqual(store_reserved(self.w.tv, self.w.main), self.reserved_before + 1)
		self.give_back(si, {self.w.tv: (1, 0, ["_DMTV-M-1"])})
		self.assertEqual(store_reserved(self.w.tv, self.w.main), self.reserved_before + 1)  # only the pending one
		self.assertEqual(frappe.db.get_value("Sales Order Item", {"parent": so}, "returned_qty"), 1)

	def test_cancelled_before_delivery_not_reserved(self):
		si, so = self.order([(self.w.tv, 2, 100), (self.w.pipe, 2, 5)])
		self.give_back(si, {self.w.tv: (0, 1)})
		self.assertEqual(store_reserved(self.w.tv, self.w.main), self.reserved_before + 1)
		self.assertNotEqual(frappe.db.get_value("Sales Order", so, "status"), "Closed")

	def test_cancelled_then_delivered_one_returned(self):
		"""ERPNext recounts returned_qty from the Return Delivery Notes: the cancelled qty stays."""
		si, so = self.order([(self.w.tv, 3, 100)])
		self.give_back(si, {self.w.tv: (0, 1)})
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]}, qty={self.w.tv: 1})
		self.give_back(si, {self.w.tv: (1, 0, ["_DMTV-M-1"])})
		row = frappe.db.get_value("Sales Order Item", {"parent": so}, ["returned_qty", "dm_cancelled_qty"], as_dict=True)
		self.assertEqual((row.returned_qty, row.dm_cancelled_qty), (2, 1))
		self.assertEqual(store_reserved(self.w.tv, self.w.main), self.reserved_before + 1)
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_cancel"], 1)


	def test_closed_order_frees_its_reserved_stock(self):
		"""ERPNext keeps the reservation of a closed order; Close on the form or list frees it."""
		from delivery_management.orders.sales_order import close_or_unclose_sales_orders, update_status

		sellable = get_sellable_qty([self.w.tv], self.w.main)[self.w.tv]
		si, so = self.order([(self.w.tv, 2, 100)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]}, qty={self.w.tv: 1})
		self.assertEqual(reserved_qty(so, self.w.tv), 1)
		update_status("Closed", so)
		self.assertEqual(reserved_qty(so, self.w.tv), 0)
		self.assertEqual(get_sellable_qty([self.w.tv], self.w.main)[self.w.tv], sellable - 1)  # one TV went out
		si, so = self.order([(self.w.pipe, 2, 5)])
		close_or_unclose_sales_orders(json.dumps([so]), "Closed")
		self.assertEqual(reserved_qty(so, self.w.pipe), 0)


class TestCustomerMoney(ReturnsTestCase):
	"""Money at the till outside a sale: a payment on what a customer owes, in the cashier's shift."""

	def money(self, method, **data):
		data = {"pos_profile": self.w.pos_profile, "request_id": frappe.generate_hash(), **data}
		return getattr(api, method)(json.dumps(data))

	def test_customer_pays_an_unpaid_order_at_the_till(self):
		si, so = self.order([(self.w.tv, 1, 100)], unpaid=True)
		found = api.search_customers(self.w.pos_profile, self.customer)[0]
		self.assertEqual((found["due"], found["credit"]), (100, 0))
		cash = self.expected_cash()
		self.money("collect_payment", invoice=si, amount=60)
		self.assertEqual((outstanding(si), balance(self.customer), self.expected_cash()), (40, 40, cash + 60))
		self.assertRaisesRegex(frappe.ValidationError, "cannot be greater", self.money, "collect_payment",
			invoice=si, amount=41)

	def test_retried_request_pays_once(self):
		si, so = self.order([(self.w.tv, 1, 100)], unpaid=True)
		request_id = frappe.generate_hash()
		first = self.money("collect_payment", invoice=si, amount=30, request_id=request_id)
		frappe.db.after_commit.run()  # what a committed request leaves behind
		again = self.money("collect_payment", invoice=si, amount=30, request_id=request_id)
		self.assertEqual((first["payment_entry"], outstanding(si)), (again["payment_entry"], 70))


class TestReturnRules(ReturnsTestCase):
	"""The PIN, the Customer Service cancel, the delivery charge and goods already on a car."""

	def line(self, si, item):
		return next(l for l in returns.get_sale(si)["lines"] if l["item_code"] == item)

	def test_pin_only_for_big_items_or_old_sales(self):
		frappe.db.set_value("Item", self.w.pipe, "dm_small_item", 1)
		frappe.db.set_value("Item", self.w.tv, "dm_small_item", 0)
		si = self.branch_sale([(self.w.tv, 1, 100), (self.w.pipe, 2, 5)])
		pipe = {"si_detail": self.line(si, self.w.pipe)["si_detail"], "returned_qty": 1}
		tv = {"si_detail": self.line(si, self.w.tv)["si_detail"], "returned_qty": 1,
			"serial_nos": self.line(si, self.w.tv)["serial_nos"]}
		base = {"sales_invoice": si, "pos_profile": self.w.pos_profile, "refund_way": "cash"}
		returns.make_return({**base, "lines": [pipe]})  # small item, new sale: no PIN
		self.assertRaisesRegex(frappe.ValidationError, "Wrong PIN", returns.make_return, {**base, "lines": [tv]})
		self.assertRaisesRegex(frappe.ValidationError, "Wrong PIN", returns.make_return, {**base, "lines": [tv], "pin": "1"})
		returns.make_return({**base, "lines": [tv], "pin": PIN})
		# Older than 48 hours: even a small item needs the PIN.
		frappe.db.set_value("Sales Invoice", si, "creation", add_days(nowdate(), -3))
		self.assertTrue(returns.needs_pin(returns.get_sale(si), [pipe]))

	def test_customer_service_cancel_goes_to_the_treasury(self):
		si, so = self.order([(self.w.tv, 3, 100)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]}, qty={self.w.tv: 1})
		data = {"sales_invoice": si, "treasury_note": "Wants it by Benefit", "refund_mode": "Cash",
			"lines": [{"si_detail": self.line(si, self.w.tv)["si_detail"], "cancelled_qty": 1}]}
		bad = {**data, "lines": [{**data["lines"][0], "returned_qty": 1, "cancelled_qty": 0, "serial_nos": ["_DMTV-M-1"]}]}
		self.assertRaisesRegex(frappe.ValidationError, "pickup", returns.make_return, bad, source="Customer Service")
		cash = self.expected_cash()
		result = returns.make_return(data, source="Customer Service")
		self.assertEqual(self.expected_cash(), cash)  # no drawer
		tr = frappe.get_doc("Treasury Request", result["treasury_request"])
		self.assertEqual((tr.source, tr.amount, tr.note), ("Customer Service", 100, "Wants it by Benefit"))

	def test_branch_sale_is_not_cancelled_by_customer_service(self):
		si = self.branch_sale([(self.w.pipe, 1, 5)])
		self.assertRaises(frappe.ValidationError, returns.make_return, {"sales_invoice": si, "treasury_note": "x",
			"lines": [{"si_detail": self.line(si, self.w.pipe)["si_detail"], "cancelled_qty": 1}]},
			source="Customer Service")

	def test_delivery_charge_refunded_only_when_nothing_is_delivered(self):
		si, so = self.order([(self.w.tv, 2, 100), (self.w.service, 1, 10)])
		# One TV cancelled: the trip still happens, the charge stays.
		part = self.give_back(si, {self.w.tv: (0, 1)})
		self.assertEqual(part["refunded_amount"], 100)
		# The last TV cancelled: no trip, the charge comes back on the same Credit Note.
		rest = self.give_back(si, {self.w.tv: (0, 1)})
		self.assertEqual(rest["refunded_amount"], 110)
		self.assertEqual(len(frappe.get_all("Sales Invoice Item", filters={"parent": rest["credit_note"]})), 2)
		self.assertEqual((outstanding(si), balance(self.customer)), (0, 0))
		self.assertEqual(self.notes(so), [])

	def test_split_order_keeps_its_charge_when_a_part_was_delivered(self):
		from delivery_management.orders import split
		from delivery_management.routes import orders as route_orders

		si, so = self.order([(self.w.tv, 2, 100), (self.w.service, 1, 10)])
		[first] = self.notes(so)
		tv_row = next(r.name for r in frappe.get_doc("Delivery Note", first).items if r.item_code == self.w.tv)
		part = split.split(first, {tv_row: 1}, delivery_date=self.slot_date)
		route_orders.book_note(part, self.routes.car, self.slot_date, "16:00")
		deliver_note(part, {self.w.tv: ["_DMTV-M-1"]})  # the part without the charge is delivered
		result = self.give_back(si, {self.w.tv: (0, 1)})  # the other TV (with the charge) cancelled
		self.assertEqual(result["refunded_amount"], 100)  # the trip happened: the charge stays

	def test_delivered_order_keeps_its_delivery_charge(self):
		si, so = self.order([(self.w.tv, 1, 100), (self.w.service, 1, 10)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1"]})
		result = self.give_back(si, {self.w.tv: (1, 0, ["_DMTV-M-1"])})
		self.assertEqual(result["refunded_amount"], 100)

	def test_goods_on_a_car_the_driver_takes_off(self):
		from unittest.mock import patch

		from delivery_management.returns import recall

		si, so = self.order([(self.w.tv, 2, 100)])
		[dn] = self.notes(so)
		send_out(dn, {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		tv = self.line(si, self.w.tv)
		self.assertEqual(tv["with_driver"], 2)
		with patch.object(recall, "_chat_id", return_value="42"), patch.object(recall.frappe, "enqueue") as sent:
			told = recall.tell_driver(so, [{"so_detail": tv["so_detail"], "qty": 1}], "Customer changed mind")
			self.assertRaisesRegex(frappe.ValidationError, "Only 1", recall.tell_driver, so,
				[{"so_detail": tv["so_detail"], "qty": 2}])
		self.assertEqual(len(told), 1)
		self.assertIn("× 1", sent.call_args.kwargs["text"])
		row = frappe.get_doc("Delivery Note", dn).items[0]
		self.assertEqual(row.dm_take_off_qty, 1)
		# The driver takes it off at the customer: credited, the mark cleared.
		frappe.set_user(self.routes.driver)
		try:
			r = drivers.take_off_note(dn, [{"dn_detail": row.name, "qty": 1, "serials": ["_DMTV-M-2"]}])
		finally:
			frappe.set_user("Administrator")
		self.assertTrue(r["credit_notes"])
		self.assertEqual(frappe.db.get_value("Delivery Note Item", row.name, "dm_take_off_qty"), 0)

	def test_history_records_the_real_user_not_administrator(self):
		from delivery_management.control import log

		cs = user("_dm.hist.cs@example.com", "Customer Service")
		frappe.set_user(cs)
		try:
			with drivers._with_full_rights():
				self.assertEqual(frappe.session.user, "Administrator")
				log.add("Order cancelled", note="_dm history check")
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Order Log", {"note": "_dm history check"}, "user"), cs)
		self.assertFalse(frappe.flags.dm_real_user)
