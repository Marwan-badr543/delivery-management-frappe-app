"""Sales Dashboard: invoice counts by status and branch, and the top products."""

import frappe
from frappe.utils import nowdate

from delivery_management.orders import service
from delivery_management.stats import dashboard
from delivery_management.tests.test_orders import DATA, OrdersTestCase


class TestSalesDashboard(OrdersTestCase):
	def sell(self, lines):
		return service.submit_pos_invoice(self.w.draft_invoice(lines), dict(DATA))["name"]

	def counts(self):
		today = nowdate()
		return ({r.status: r.count for r in dashboard.status_stats(today, today)},
			{a["area"]: a["count"] for a in dashboard.area_stats(today, today)},
			{p.item_code: p.qty for p in dashboard.top_products(today, today, self.w.pos_profile)})

	def test_sales_count_by_branch_and_product(self):
		status, areas, top = self.counts()
		self.sell([(self.w.tv, 1, 100)])
		cancelled = self.sell([(self.w.tv, 1, 100)])
		doc = frappe.get_doc("Sales Invoice", cancelled)
		doc.flags.dm_force_cancel = True  # a branch sale is returned, never cancelled, in the shop
		doc.cancel()

		status2, areas2, top2 = self.counts()
		self.assertEqual(status2.get("Paid", 0) - status.get("Paid", 0), 2 - 1)
		self.assertEqual(status2.get("Cancelled", 0) - status.get("Cancelled", 0), 1)
		# The cancelled sale counts neither for the branch nor for the products.
		self.assertEqual(areas2[self.w.pos_profile] - areas.get(self.w.pos_profile, 0), 1)
		self.assertEqual(top2[self.w.tv] - top.get(self.w.tv, 0), 1)
		self.assertIn(dashboard.ONLINE, areas2)

	def test_partly_returned_sale_still_counts_less_the_return(self):
		from frappe.utils.password import set_encrypted_password

		from delivery_management.returns import service as returns

		set_encrypted_password("POS Profile", self.w.pos_profile, "4321", "dm_return_pin")
		status, areas, top = self.counts()
		name = self.sell([(self.w.tv, 2, 100)])
		line = returns.get_sale(name)["lines"][0]
		returns.make_return({"sales_invoice": name, "pos_profile": self.w.pos_profile, "refund_way": "cash", "pin": "4321",
			"lines": [{"si_detail": line["si_detail"], "returned_qty": 1, "serial_nos": line["serial_nos"][:1]}]})
		_status2, areas2, top2 = self.counts()
		self.assertEqual(areas2[self.w.pos_profile] - areas.get(self.w.pos_profile, 0), 1)
		self.assertEqual(top2[self.w.tv] - top.get(self.w.tv, 0), 1)

	def test_branch_sale_in_all_territories_is_not_online(self):
		today = nowdate()
		online = {a["area"]: a["count"] for a in dashboard.area_stats(today, today)}[dashboard.ONLINE]
		name = self.sell([(self.w.tv, 1, 100)])
		frappe.db.set_value("Sales Invoice", name, "territory", dashboard.ONLINE_TERRITORY)
		self.assertEqual({a["area"]: a["count"] for a in dashboard.area_stats(today, today)}[dashboard.ONLINE], online)

	def test_summary_counts_draft_delivery_notes_as_pending(self):
		before = dashboard.summary()["pending_orders"]
		service.submit_pos_order(self.w.draft_invoice([(self.w.tv, 1, 100)]), dict(DATA),
			{**self.delivery, "ac_date": None})  # its draft note is made with the order
		dashboard.summary.clear_cache()  # the totals are kept 10 minutes
		self.assertEqual(dashboard.summary()["pending_orders"], before + 1)

	def test_page_result_comes_from_the_background_job(self):
		from delivery_management.api import dashboard as api

		self.sell([(self.w.tv, 1, 100)])
		state = api.start(nowdate(), nowdate())  # tests run the job at once
		self.assertEqual(state["status"], "done")
		self.assertEqual(api.status(state["key"])["status"], "done")
		result = state["result"]
		self.assertEqual(set(result["top_products"]), {"", dashboard.ONLINE, *(a["area"] for a in result["areas"])})
		self.assertIn(self.w.tv, [p["item_code"] for p in result["top_products"][self.w.pos_profile]])
		self.assertEqual(api.status("no-such-run")["status"], "expired")
		self.assertRaises(frappe.ValidationError, api.start, nowdate(), "2000-01-01")
