"""Regression tests for fixes that had no test of their own (health check).

Each class reuses the setup of the module that owns the feature; every test runs inside a
transaction that is rolled back.
"""

import json
import unittest

import frappe
from frappe.utils import add_days, add_months, flt, nowdate

from delivery_management.returns import pickup
from delivery_management.returns import service as returns
from delivery_management.slots import get_reservations
from delivery_management.tests.fixtures import deliver_note, send_out
from delivery_management.tests.test_drivers import DAY, DriversTestCase, user
from delivery_management.tests.test_orders import DATA
from delivery_management.tests.test_pickup import PickupTestCase
from delivery_management.tests.test_returns import ReturnsTestCase
from delivery_management.tests.test_sales_stats import SECOND, SalesStatsCase
from delivery_management.tests.test_split import SplitTestCase
from delivery_management.tests.test_support import SupportTestCase
from delivery_management.tests.test_transit import TransitTestCase
from delivery_management.tests.utils import DeliveryTestCase


# ---------------------------------------------------------------------------
# Setup (install / migrate)
# ---------------------------------------------------------------------------


class TestSetupHealth(DeliveryTestCase):
	def test_support_tickets_never_auto_close(self):
		from delivery_management import install

		frappe.db.set_single_value("Support Settings", "close_issue_after_days", 7)
		install.ensure_tickets_not_auto_closed()
		self.assertEqual(frappe.db.get_single_value("Support Settings", "close_issue_after_days"), 0)

	def test_old_return_requests_page_is_removed(self):
		from delivery_management.returns.setup import remove_old_page

		if not frappe.db.exists("Page", "return-requests"):
			# Written straight to the table: no JSON file is exported for it.
			frappe.get_doc({"doctype": "Page", "name": "return-requests", "page_name": "return-requests",
				"title": "Return Requests", "module": "Delivery Management", "standard": "No"}).db_insert()
		self.assertTrue(frappe.db.exists("Page", "return-requests"))
		remove_old_page()
		self.assertFalse(frappe.db.exists("Page", "return-requests"))


# ---------------------------------------------------------------------------
# Returns
# ---------------------------------------------------------------------------


class TestReturnsHealth(ReturnsTestCase):
	def test_resold_serial_cannot_be_returned_from_the_old_sale(self):
		# Sale A: two TVs delivered; one comes back and is sold again on sale B.
		si_a, so_a = self.order([(self.w.tv, 2, 100)])
		self.deliver(so_a, {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		self.give_back(si_a, {self.w.tv: (1, 0, ["_DMTV-M-1"])})
		self.assertEqual(frappe.db.get_value("Serial No", "_DMTV-M-1", "warehouse"), self.w.branch)
		invoice = self.w.draft_invoice([(self.w.tv, 1, 100)])
		invoice["items"][0]["serial_no"] = "_DMTV-M-1"
		from delivery_management.orders import service

		si_b = service.submit_pos_invoice(invoice, dict(DATA), {})["name"]
		self.assertIsNone(frappe.db.get_value("Serial No", "_DMTV-M-1", "warehouse"))  # with customer B

		# Sale A still has one TV with the customer, but never the one now on sale B.
		line = returns.get_sale(si_a)["lines"][0]
		self.assertEqual((line["max_return"], line["serial_nos"]), (1, ["_DMTV-M-2"]))
		self.assertRaisesRegex(frappe.ValidationError, "was not sold on this sale", self.give_back, si_a,
			{self.w.tv: (1, 0, ["_DMTV-M-1"])})
		# Sale B owns it.
		self.assertEqual(returns.get_sale(si_b)["lines"][0]["serial_nos"], ["_DMTV-M-1"])

	def test_same_line_twice_in_one_return_is_refused(self):
		si = self.branch_sale([(self.w.pipe, 4, 5)])
		detail = returns.get_sale(si)["lines"][0]["si_detail"]
		line = {"si_detail": detail, "returned_qty": 1, "cancelled_qty": 0}
		self.assertRaisesRegex(frappe.ValidationError, "twice", returns.make_return,
			{"sales_invoice": si, "pos_profile": self.w.pos_profile, "lines": [line, dict(line)], "refund_all": 1})
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_return"], 4)  # nothing came back

	def test_cancelled_order_in_store_deletes_notes_and_frees_bookings(self):
		si, so = self.order([(self.w.tv, 1, 100)])
		notes = self.notes(so)
		self.assertTrue(notes)
		self.assertTrue(get_reservations("Sales Order", so))
		frappe.get_doc("Sales Invoice", si).cancel()
		frappe.get_doc("Sales Order", so).cancel()
		self.assertEqual(self.notes(so), [])
		for n in notes:
			self.assertFalse(frappe.db.exists("Delivery Note", n))
			self.assertEqual(get_reservations("Delivery Note", n), [])
		self.assertEqual(get_reservations("Sales Order", so), [])
		self.assertEqual(self.counter(self.area, self.slot_date, "10:00"), 0)

	# "Update Items" goes through the app's override (hooks: override_whitelisted_methods), which
	# checks the booked order before ERPNext saves its rows.
	def test_update_items_refused_on_a_booked_order(self):
		from delivery_management.orders.sales_order import update_child_qty_rate

		_si, so = self.order([(self.w.tv, 1, 100)])
		self.assertTrue(get_reservations("Sales Order", so))
		row = frappe.get_doc("Sales Order", so).items[0]
		trans = json.dumps([{"docname": row.name, "item_code": row.item_code, "qty": 2, "rate": row.rate,
			"uom": row.uom, "conversion_factor": row.conversion_factor, "delivery_date": str(row.delivery_date)}])
		self.assertRaisesRegex(frappe.ValidationError, "holds a delivery booking", update_child_qty_rate,
			"Sales Order", trans, so)
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", row.name, "qty")), 1)
		# A rate change keeps the items: allowed.
		self.assertEqual(frappe.get_attr("frappe.get_hooks")("override_whitelisted_methods")
			["erpnext.controllers.accounts_controller.update_child_qty_rate"][-1],
			"delivery_management.orders.sales_order.update_child_qty_rate")


class TestSplitReturnHealth(SplitTestCase):
	def test_serials_of_one_line_on_two_notes_return_together(self):
		si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		part = self.split_tv(first)
		deliver_note(first, {self.w.tv: ["_DMTV-M-1"]})
		deliver_note(part, {self.w.tv: ["_DMTV-M-2"]})
		line = returns.get_sale(si)["lines"][0]
		self.assertEqual(sorted(line["serial_nos"]), ["_DMTV-M-1", "_DMTV-M-2"])

		result = self.give_back(si, {self.w.tv: (2, 0, ["_DMTV-M-1", "_DMTV-M-2"])})
		self.assertEqual(len(result["return_delivery_notes"]), 2)  # one per original note
		for sn in ("_DMTV-M-1", "_DMTV-M-2"):
			self.assertEqual(frappe.db.get_value("Serial No", sn, "warehouse"), self.w.branch)
		self.assertEqual(returns.get_sale(si)["lines"][0]["max_return"], 0)


# ---------------------------------------------------------------------------
# Cash with the drivers
# ---------------------------------------------------------------------------


class TestCashGuardsHealth(TransitTestCase):
	def test_handed_over_cash_cannot_be_cancelled(self):
		from delivery_management.api import drivers as api
		from delivery_management.transit import cash

		si, so = self.order([(self.w.tv, 1, 100)], unpaid=True)
		dn = self.note(so)
		send_out(dn, {self.w.tv: ["_DMTV-M-2"]})
		out = api.record_payment(dn, 60, "Cash")
		[row] = frappe.get_all("Driver Cash", filters={"delivery_note": dn}, pluck="name")
		[je] = cash.receive([row])

		pe = frappe.get_doc("Payment Entry", out["payment_entry"])
		self.assertRaisesRegex(frappe.ValidationError, "already received this cash", pe.cancel)
		self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1)
		self.assertRaisesRegex(frappe.ValidationError, "handed over", frappe.get_doc("Journal Entry", je).cancel)
		self.assertEqual(frappe.db.get_value("Journal Entry", je, "docstatus"), 1)


# ---------------------------------------------------------------------------
# Return pickups (Return Request)
# ---------------------------------------------------------------------------


class TestPickupHealth(PickupTestCase):
	def test_ac_pickup_books_ac_day_units_and_needs_an_ac_tech(self):
		from delivery_management.drivers import assignment as asg

		si, so = self.delivered_order([(self.w.ac, 1, 300)], {self.w.ac: ["_DMAC-M-OLD1"]})
		day = str(add_days(self.slot_date, 5))
		before = flt(self.ac_reserved(day))
		line = next(l for l in returns.get_sale(si)["lines"] if l["item_code"] == self.w.ac)
		name = pickup.create({"sales_invoice": si, "reason": "Defective", "phone": "33001122", "area": self.area,
			"block_no": "1", "road_no": "2", "building_no": "3", "address": "Flat 4",
			"lines": [{"si_detail": line["si_detail"], "qty": 1, "serial_nos": ["_DMAC-M-OLD1"]}], "ac_date": day})
		req = frappe.get_doc(pickup.RR, name)
		self.assertEqual((req.kind, req.ac_units, req.status, str(req.ac_date)), ("AC", 1, "Booked", day))
		self.assertEqual(flt(self.ac_reserved(day)), before + 1)
		self.assertEqual([b.slot_type for b in get_reservations(pickup.RR, name)], ["AC"])

		self.assertRaisesRegex(frappe.ValidationError, "is not a", pickup.assign, name, self.driver)  # a TV Driver
		tech = user("_dm.pickup.actech@example.com", asg.ROLE_AC)
		pickup.assign(name, tech)
		self.assertEqual(frappe.db.get_value(pickup.RR, name, ["status", "driver"]), ("Assigned", tech))

		pickup.cancel(name, "Customer keeps it")
		self.assertEqual(flt(self.ac_reserved(day)), before)
		self.assertEqual(get_reservations(pickup.RR, name), [])

	def test_return_of_ac_and_tv_makes_two_tickets_each_with_its_own_time(self):
		from delivery_management.api import return_requests as rr_api

		si, so = self.delivered_order([(self.w.ac, 1, 300), (self.w.tv, 1, 100)],
			{self.w.ac: ["_DMAC-M-OLD1"], self.w.tv: ["_DMTV-M-1"]})
		sale = rr_api.get_sale(si)
		flags = {l["item_code"]: l["is_ac"] for l in sale["lines"]}
		self.assertEqual((flags[self.w.ac], flags[self.w.tv]), (True, False))
		day = str(add_days(self.slot_date, 5))
		before = flt(self.ac_reserved(day))
		lines = [{"si_detail": l["si_detail"], "qty": 1, "serial_nos": l["serial_nos"][:1]} for l in sale["lines"]]
		# no AC day given: refused, nothing is made
		data = {"sales_invoice": si, "reason": "Defective", "phone": "33001122", "area": self.area, "block_no": "1",
			"road_no": "2", "building_no": "3", "address": "Flat 4", "lines": lines, **self.slot()}
		frappe.db.savepoint("mixed_return")
		self.assertRaisesRegex(frappe.ValidationError, "uninstall day", pickup.create_all, data)
		frappe.db.rollback(save_point="mixed_return")  # a failed request is rolled back whole
		self.assertFalse(frappe.db.exists(pickup.RR, {"sales_invoice": si}))
		names = pickup.create_all({**data, "ac_date": day})
		self.assertEqual(len(names), 2)
		kinds = {frappe.db.get_value(pickup.RR, n, "kind"): n for n in names}
		self.assertEqual(set(kinds), {"Goods", "AC"})
		self.assertEqual([b.slot_type for b in get_reservations(pickup.RR, kinds["Goods"])], ["Delivery"])
		self.assertEqual([b.slot_type for b in get_reservations(pickup.RR, kinds["AC"])], ["AC"])
		self.assertEqual(flt(self.ac_reserved(day)), before + 1)
		# cancelling a ticket frees its own time
		pickup.cancel(kinds["AC"], "Keeps it")
		pickup.cancel(kinds["Goods"], "Keeps it")
		self.assertEqual(flt(self.ac_reserved(day)), before)
		self.assertEqual(get_reservations(pickup.RR, kinds["Goods"]), [])

	def test_customer_signature_on_delivery_goes_on_the_invoice_too(self):
		from delivery_management.api import drivers as drivers_api

		si, so = self.delivered_order([(self.w.tv, 1, 100)], {self.w.tv: ["_DMTV-M-1"]})
		dn = frappe.db.get_value("Delivery Note Item", {"against_sales_order": so}, "parent")
		png = "data:image/png;base64,iVBORw0KGgo="
		drivers_api.upload_attachment(dn, "photo.png", png)
		drivers_api.upload_attachment(dn, "signature_Customer_1.png", png)
		on = lambda dt, name: sorted(frappe.get_all("File", filters={"attached_to_doctype": dt, "attached_to_name": name},
			pluck="file_name"))
		self.assertEqual([n[:5] for n in on("Delivery Note", dn)], ["photo", "signa"])
		self.assertEqual([n[:10] for n in on("Sales Invoice", si)], ["signature_"])  # the signature only, not the photo

	def test_customer_service_only_makes_the_return(self):
		from delivery_management.api import return_requests as rr_api

		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		cs = user("_dm.rr.cs@example.com", "Support Team")
		other = user("_dm.rr.other@example.com", "TV Driver")
		try:
			frappe.set_user(cs)
			name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])  # CS makes (and books) it
			can = rr_api.get_detail(name)["can"]
			self.assertEqual((can["book"], can["cancel"], can["assign"], can["collect"], can["receive"]),
				(True, True, False, False, False))
			self.assertRaises(frappe.PermissionError, rr_api.driver_options, name)
			self.assertRaises(frappe.PermissionError, pickup.assign, name, self.driver)
			self.assertRaises(frappe.PermissionError, rr_api.get_in_transit)
			frappe.set_user("Administrator")
			pickup.assign(name, self.driver)  # the delivery office assigns
			frappe.set_user(cs)
			lines = [{"si_detail": r.si_detail, "serial_nos": ["_DMTV-M-1"]} for r in frappe.get_doc(pickup.RR, name).items]
			self.assertRaises(frappe.PermissionError, pickup.collect, name, lines)
			self.assertRaises(frappe.PermissionError, pickup.not_home, name, "nobody")
			frappe.set_user(other)  # another driver: not his pickup
			self.assertRaises(frappe.PermissionError, pickup.collect, name, lines)
			frappe.set_user(self.driver)  # the assigned driver
			self.assertTrue(rr_api.get_detail(name)["can"]["collect"])
		finally:
			frappe.set_user("Administrator")

	def test_pickup_in_schedule_then_transit_and_wrong_serial_refused(self):
		from delivery_management.api import drivers as drivers_api
		from delivery_management.api import return_requests as rr_api

		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		pickup.assign(name, self.driver)

		rows = drivers_api.get_schedule("Non AC", start_date=str(self.slot_date), end_date=str(self.slot_date),
			driver=self.driver)["rows"]
		self.assertIn(("return", name), [(r["kind"], r["name"]) for r in rows])
		# The driver sees it too, on his own schedule.
		frappe.set_user(self.driver)
		try:
			mine = drivers_api.get_schedule("Non AC", start_date=str(self.slot_date), end_date=str(self.slot_date))
		finally:
			frappe.set_user("Administrator")
		self.assertIn(name, [r["name"] for r in mine["rows"] if r["kind"] == "return"])

		self.collect_all(name)
		self.assertIn(name, [r["name"] for r in rr_api.get_in_transit()])
		self.assertRaisesRegex(frappe.ValidationError, "scan exactly", pickup.receive, name, {self.w.tv: ["_DMTV-M-2"]})
		self.assertEqual(frappe.db.get_value(pickup.RR, name, "status"), "Collected")
		pickup.receive(name, {self.w.tv: ["_DMTV-M-1"]})
		self.assertNotIn(name, [r["name"] for r in rr_api.get_in_transit()])


# ---------------------------------------------------------------------------
# Support ticket trips
# ---------------------------------------------------------------------------


class TestSupportTripHealth(SupportTestCase):
	def test_admin_move_updates_the_ticket_trip(self):
		from delivery_management.api import admin

		name = self.open_ticket()
		self.book(name)
		[booking] = get_reservations("Issue", name)
		new_day = add_days(self.slot_date, 1)
		admin.move_reservation(booking.name, area=self.area, date=str(new_day), time="16:00")
		trip = frappe.db.get_value("Issue", name, ["sm_area", "sm_trip_date", "sm_trip_time"], as_dict=True)
		self.assertEqual((trip.sm_area, str(trip.sm_trip_date), str(trip.sm_trip_time)[:5]),
			(self.area, str(new_day), "16:00"))
		[moved] = get_reservations("Issue", name)
		self.assertEqual((str(moved.delivery_date), str(moved.delivery_time)[:5]), (str(new_day), "16:00"))


# ---------------------------------------------------------------------------
# Driver Assignment / installation statistics
# ---------------------------------------------------------------------------


class TestDriversHealth(DriversTestCase):
	def test_assignment_page_returns_at_most_100_rows(self):
		from delivery_management.api.drivers import get_assignment_orders
		from delivery_management.tests.fixtures import company

		have = get_assignment_orders("Non AC", limit=1)["total"]
		if have <= 100:
			# Bare draft notes straight into the table: enough rows to see the cap, cheaply.
			comp = company().name
			frappe.db.bulk_insert("Delivery Note",
				["name", "docstatus", "is_return", "dm_delivery_type", "customer", "company", "posting_date",
					"dm_delivery_date", "dm_delivery_time"],
				[(f"_DM-HC-{i:04d}", 0, 0, "Non AC", self.customer, comp, nowdate(), DAY, "10:00:00")
					for i in range(101 - have + 5)])
		res = get_assignment_orders("Non AC", limit=100000)
		self.assertGreater(res["total"], 100)
		self.assertEqual(len(res["rows"]), 100)

	def test_unpaid_installations_leave_out_paid_notes(self):
		from delivery_management.api import drivers as api
		from delivery_management.drivers import assignment as asg
		from delivery_management.drivers import stats
		from delivery_management.tests.fixtures import company

		comp = company().name
		cash_account = frappe.db.get_value("Account", {"company": comp, "account_type": "Cash", "is_group": 0})
		frappe.db.set_value("User", self.ac1, "dm_ac_unit_cost", 10)
		self.settings(ac_tech_max_orders_per_day=5)
		installed = []
		for i in range(2):
			dn = self.dn([(self.ac, 1)], ac_day=add_days(DAY, i))
			asg.assign(dn.name, self.ac1)
			self.send(dn)
			api.mark_delivered_by_office(dn.name)
			installed.append(dn.name)
		names = lambda **kw: [r.name for r in stats.delivered_notes(DAY, add_days(DAY, 1), self.ac1, **kw)]
		self.assertEqual(sorted(names(unpaid_only=True)), sorted(installed))

		doc = frappe.get_doc({"doctype": "AC Tech Payment", "company": comp, "technician": self.ac1,
			"paid_from": cash_account, "items": [{"delivery_note": installed[0]}]})
		doc.insert()
		self.assertEqual(sorted(names(unpaid_only=True)), sorted(installed))  # a draft pays nothing
		doc.submit()
		self.assertEqual(names(unpaid_only=True), installed[1:])
		self.assertEqual(sorted(names()), sorted(installed))


# ---------------------------------------------------------------------------
# Sales Commission Payment
# ---------------------------------------------------------------------------


class TestCommissionRowsHealth(SalesStatsCase):
	"""Set up like test_commission_payment (its class has tests of its own, so it is not inherited)."""

	def setUp(self):
		from delivery_management.stats import sales

		super().setUp()
		frappe.db.set_value("Item", self.w.pipe, "dm_small_item", 1)
		self.m1 = sales.month_start(add_months(nowdate(), -30))
		self.rule(SECOND, self.m1, small_items_target=4, min_percent=1, max_percent=3)
		self.cash = frappe.db.get_value("Account", {"company": self.company, "account_type": "Cash", "is_group": 0})

	def sale(self, lines, at):
		name = self.sell(lines, owner=SECOND)
		self.set_created(name, at)
		return name

	def test_a_removed_row_comes_back_on_save(self):
		from delivery_management.delivery_management.doctype.sales_commission_payment import (
			sales_commission_payment as scp,
		)

		kept = self.sale([(self.w.tv, 1, 100)], f"{self.m1} 10:00:00")
		sold = self.sale([(self.w.tv, 1, 100)], f"{self.m1} 10:00:00")
		ret = self.credit_note(sold, self.w.tv, owner=SECOND)
		self.set_created(ret, f"{self.m1} 11:00:00")
		state = scp.start_unpaid(SECOND, self.company, str(self.m1), 1, "Total (incl. VAT)", None)
		self.assertEqual(state["status"], "done")
		doc = frappe.get_doc({"doctype": "Sales Commission Payment", "company": self.company,
			"salesman": SECOND, "to_month": self.m1, "paid_from": self.cash, "basis": "Total (incl. VAT)",
			"exclude_services": 1,
			"invoices": [{"sales_invoice": r["sales_invoice"]} for r in state["result"]["invoices"]]})
		doc.insert()
		self.assertEqual(sorted(r.sales_invoice for r in doc.invoices), sorted([kept, sold, ret]))
		total = flt(doc.total_amount)

		# The return row is removed on the form: the server puts it back.
		doc.set("invoices", [r for r in doc.invoices if r.sales_invoice != ret])
		doc.save()
		doc.reload()
		self.assertEqual(sorted(r.sales_invoice for r in doc.invoices), sorted([kept, sold, ret]))
		self.assertEqual(flt(doc.total_amount), total)
