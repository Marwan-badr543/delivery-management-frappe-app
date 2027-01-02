"""The everyday transactions with the money and the store checked after EVERY step.

``audit`` is run after each step: the stock ledger agrees with the bins and the stock
accounts, every voucher's GL balances, the customer's GL balance is what the invoices still
ask, serials sit where the bins say, the AC day counters equal the live bookings and every open
TV note points at its one planned car stop.
"""

import frappe
from frappe.utils import flt

from delivery_management.api import drivers as api
from delivery_management.api import treasury
from delivery_management.treasury import service as treasury_service
from delivery_management.drivers import assignment as asg
from delivery_management.orders import split
from delivery_management.orders.stock import held_for_split_notes
from delivery_management.returns import pickup
from delivery_management.returns import service as returns
from delivery_management.routes import orders as route_orders
from delivery_management.slots import get_reservations
from delivery_management.tests.fixtures import send_out
from delivery_management.tests.test_cash import account_balance
from delivery_management.tests.test_drivers import user
from delivery_management.tests.test_orders import reserved_qty
from delivery_management.tests.test_pickup import PickupTestCase
from delivery_management.tests.test_returns import balance, outstanding, stock
from delivery_management.transit import cash


class DailyCase(PickupTestCase):
	def audit(self, label=""):
		c = self.w.company.name
		self.assertAlmostEqual(self.stock_gap(), self.stock_gap_before, 3, f"{label}: stock ledger vs stock accounts")
		bad = frappe.db.sql("""select b.item_code, b.warehouse, b.actual_qty, ifnull(sum(s.actual_qty), 0) from `tabBin` b
			join `tabWarehouse` w on w.name = b.warehouse left join `tabStock Ledger Entry` s on s.item_code = b.item_code
			and s.warehouse = b.warehouse and s.is_cancelled = 0 where w.company = %s group by b.name
			having abs(b.actual_qty - ifnull(sum(s.actual_qty), 0)) > 0.001""", c)
		self.assertEqual(bad, (), f"{label}: bin differs from its ledger")
		bad = frappe.db.sql("""select voucher_no, sum(debit) - sum(credit) from `tabGL Entry` where company = %s and is_cancelled = 0
			group by voucher_type, voucher_no having abs(sum(debit) - sum(credit)) > 0.001""", c)
		self.assertEqual(bad, (), f"{label}: unbalanced voucher")
		# The customer's GL balance is what the invoices ask, less money paid but not yet put on an invoice.
		asks = flt(frappe.db.sql("select sum(outstanding_amount) from `tabSales Invoice` where customer = %s and docstatus = 1",
			self.customer)[0][0], 3)
		free = flt(frappe.db.sql("select sum(unallocated_amount) from `tabPayment Entry` where party = %s and docstatus = 1 "
			"and payment_type = 'Receive'", self.customer)[0][0], 3)
		self.assertAlmostEqual(balance(self.customer), asks - free, 2, f"{label}: customer balance vs invoices")
		for item in (self.w.tv, self.w.ac):
			for bin_ in frappe.get_all("Bin", filters={"item_code": item}, fields=["warehouse", "actual_qty"]):
				if frappe.db.get_value("Warehouse", bin_.warehouse, "company") != c:
					continue
				n = frappe.db.count("Serial No", {"item_code": item, "warehouse": bin_.warehouse})
				self.assertEqual(n, bin_.actual_qty, f"{label}: serials in {bin_.warehouse} for {item}")
		# One planned stop per document; an open TV note names exactly that stop (or none: needs a time).
		dup = frappe.db.sql("""select reference_doctype, reference_name from `tabCar Stop` where state = 'Planned'
			and reference_name is not null and serves_stop is null group by reference_doctype, reference_name having count(*) > 1""")
		self.assertEqual(dup, (), f"{label}: two planned stops for one document")
		bad = frappe.db.sql("""select dn.name from `tabDelivery Note` dn left join `tabCar Stop` s on s.reference_doctype =
			'Delivery Note' and s.reference_name = dn.name and s.state = 'Planned' where dn.docstatus = 0 and dn.is_return = 0
			and dn.customer = %s and ifnull(dn.dm_stop, '') != ifnull(s.name, '')""", self.customer)
		self.assertEqual(bad, (), f"{label}: note and car stop disagree")
		for date, units in frappe.db.sql("select delivery_date, reserved_units from `tabAC Day Capacity` where delivery_date >= %s",
				self.slot_date):
			live = frappe.db.sql("select ifnull(sum(qty), 0) from `tabDelivery Slot Reservation` where slot_type = 'AC' "
				"and status = 'Reserved' and delivery_date = %s", date)[0][0]
			self.assertEqual(units, live, f"{label}: AC units {date}")

	def note(self, so):
		return self.notes(so)[0]



class TestDailyMoney(DailyCase):
	def test_the_audit_really_catches_a_broken_ledger(self):
		self.order([(self.w.tv, 1, 100)])
		self.audit("clean")
		frappe.db.sql("update `tabBin` set actual_qty = actual_qty + 1 where item_code = %s and warehouse = %s",
			(self.w.tv, self.w.main))
		with self.assertRaises(AssertionError):
			self.audit("bin changed by hand")
		frappe.db.rollback()
		self.setUp()
		si, so = self.order([(self.w.tv, 1, 100)])
		frappe.db.sql("update `tabGL Entry` set debit = debit + 5 where voucher_no = %s and debit > 0 limit 1", si)
		with self.assertRaises(AssertionError):
			self.audit("GL changed by hand")

	def test_paid_order_assign_send_deliver(self):
		main0, transit0 = stock(self.w.tv, self.w.main), stock(self.w.tv, self.transit)
		si, so = self.order([(self.w.tv, 1, 100), (self.w.pipe, 2, 5)])
		self.audit("order made")
		self.assertEqual((outstanding(si), reserved_qty(so, self.w.tv)), (0, 1))
		self.assertEqual(stock(self.w.tv, self.w.main), main0)  # nothing moved yet
		dn = self.note(so)
		self.assertEqual(frappe.db.get_value("Delivery Note", dn, "dm_driver"), self.routes.driver)  # the car's
		send_out(dn)
		self.audit("sent out")
		self.assertEqual((stock(self.w.tv, self.w.main), stock(self.w.tv, self.transit)), (main0 - 1, transit0 + 1))
		self.assertEqual(frappe.db.get_value("Delivery Note", dn, "dm_delivery_status"), "On the way")
		api.mark_delivered_by_office(dn)
		self.audit("delivered")
		self.assertEqual(stock(self.w.tv, self.transit), transit0)  # left the transit store for the customer
		self.assertEqual(stock(self.w.pipe, self.w.main), 48)
		self.assertEqual(frappe.db.get_value("Sales Order", so, ["per_delivered", "per_billed"]), (100, 100))
		self.assertEqual(frappe.db.get_value("Sales Invoice", si, "grand_total"), 110)
		self.assertNotEqual(self.gl(dn, "Stock"), 0)  # the cost left the stock account

	def test_unpaid_order_cash_with_driver_then_handed_over(self):
		si, so = self.order([(self.w.tv, 1, 100)], unpaid=True)
		self.assertEqual(outstanding(si), 100)
		dn = self.note(so)
		driver = self.routes.driver
		send_out(dn)
		drivers_acc, store_cash = cash.drivers_account(self.w.company.name), cash.store_cash_account("Cash", self.w.company.name)
		d0, s0 = account_balance(drivers_acc), account_balance(store_cash)
		frappe.set_user(driver)
		out = api.record_payment(dn, 60, "Cash")
		frappe.set_user("Administrator")
		self.audit("part paid to the driver")
		self.assertEqual((outstanding(si), account_balance(drivers_acc) - d0, account_balance(store_cash) - s0), (40, 60, 0))
		out2 = api.record_payment(dn, 40, "Benefit")
		self.audit("rest paid by Benefit")
		self.assertEqual(outstanding(si), 0)
		self.assertEqual(account_balance(drivers_acc) - d0, 60)  # Benefit is not driver cash
		self.assertTrue(out["held_by_driver"] and not out2.get("held_by_driver"))
		api.mark_delivered_by_office(dn)
		self.audit("delivered")
		row = frappe.get_all("Driver Cash", filters={"delivery_note": dn}, pluck="name")
		self.assertEqual(len(row), 1)  # only the cash; Benefit is not held by the driver
		treasury.receive_driver_cash(row)
		self.audit("cash handed over")
		self.assertEqual((account_balance(drivers_acc) - d0, account_balance(store_cash) - s0), (0, 60))

	def test_cancel_before_delivery_with_a_car_time(self):
		main0 = stock(self.w.tv, self.w.main)
		si, so = self.order([(self.w.tv, 2, 100)])
		dn = self.note(so)
		self.audit("booked on the car")
		cash0 = self.expected_cash()
		result = self.give_back(si, {self.w.tv: (0, 2)})
		self.audit("cancelled")
		self.assertEqual((result["refunded_amount"], balance(self.customer), stock(self.w.tv, self.w.main)), (200, 0, main0))
		self.assertEqual((reserved_qty(so, self.w.tv), get_reservations("Sales Order", so)), (0, []))
		self.assertFalse(frappe.db.exists("Delivery Note", dn))
		self.assertFalse(frappe.db.exists("Car Stop", {"reference_name": dn}))  # the car time is free
		self.assertEqual(self.expected_cash(), cash0 - 200)  # the cashier's shift shows the refund

	def test_change_the_car_time(self):
		si, so = self.order([(self.w.tv, 1, 100)])
		dn = self.note(so)
		old = frappe.db.get_value("Delivery Note", dn, "dm_stop")
		route_orders.book_note(dn, self.routes.car, self.slot_date, "16:00")
		self.audit("time changed")
		self.assertFalse(frappe.db.exists("Car Stop", old))
		self.assertEqual(str(frappe.db.get_value("Delivery Note", dn, "dm_delivery_time"))[:5], "16:00")

	def test_split_and_send_separately(self):
		main0 = stock(self.w.tv, self.w.main)
		si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		line = next(r.name for r in frappe.get_doc("Delivery Note", first).items)
		part = split.split(first, {line: 1}, delivery_date=self.slot_date)
		self.audit("split: the part needs a time")
		route_orders.book_note(part, self.routes.car, self.slot_date, "16:00")
		self.audit("split part booked")
		self.assertEqual(reserved_qty(so, self.w.tv), 2)
		send_out(first, {self.w.tv: ["_DMTV-M-1"]})
		self.audit("first part out")
		# While part 1 is out ERPNext keeps no reservation on the line: the POS holds part 2.
		self.assertEqual(held_for_split_notes([self.w.tv], self.w.main), {self.w.tv: 1})
		self.assertEqual(stock(self.w.tv, self.w.main), main0 - 1)
		api.mark_delivered_by_office(first)
		self.audit("first part delivered")
		self.assertEqual((reserved_qty(so, self.w.tv), held_for_split_notes([self.w.tv], self.w.main)), (1, {}))
		self.assertEqual(frappe.db.get_value("Sales Order", so, "per_delivered"), 50)
		send_out(part, {self.w.tv: ["_DMTV-M-2"]})
		api.mark_delivered_by_office(part)
		self.audit("second part delivered")
		self.assertEqual((frappe.db.get_value("Sales Order", so, "per_delivered"), stock(self.w.tv, self.w.main)), (100, main0 - 2))
		self.assertEqual(reserved_qty(so, self.w.tv), 0)

	def test_pos_return_after_delivery(self):
		main0 = stock(self.w.tv, self.w.branch)
		si, so = self.order([(self.w.tv, 2, 100)])
		self.deliver(so, {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		self.audit("delivered")
		cash0 = self.expected_cash()
		result = self.give_back(si, {self.w.tv: (1, 0, ["_DMTV-M-1"])})
		self.audit("returned at the POS")
		self.assertEqual((result["refunded_amount"], balance(self.customer), outstanding(result["credit_note"])), (100, 100 - 100 + 0, 0))
		self.assertEqual(stock(self.w.tv, self.w.branch), main0 + 1)  # comes back into the cashier's branch
		self.assertEqual(self.expected_cash(), cash0 - 100)
		self.assertEqual(frappe.db.get_value("Serial No", "_DMTV-M-1", "warehouse"), self.w.branch)

	def test_support_ticket_return_after_installation_cash(self):
		si, so = self.delivered_order([(self.w.tv, 2, 100)], {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		self.audit("delivered")
		name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		self.audit("ticket booked")
		store_cash = cash.store_cash_account("Cash", self.w.company.name)
		drivers_acc = cash.drivers_account(self.w.company.name)
		s0, d0, m0 = account_balance(store_cash), account_balance(drivers_acc), stock(self.w.tv, self.w.main)
		self.collect_all(name)
		self.audit("collected")
		# No money moves at collection: the TV waits in the customer transit store at zero value.
		self.assertEqual((account_balance(store_cash) - s0, account_balance(drivers_acc) - d0), (0, 0))
		self.assertEqual((stock(self.w.tv, self.ctransit), stock(self.w.tv, self.w.main)), (1, m0))
		res = pickup.receive(name, self.units(name, ("Accepted", "_DMTV-M-1", "")))
		self.audit("received")
		self.assertEqual((stock(self.w.tv, self.ctransit), stock(self.w.tv, self.w.main)), (0, m0 + 1))
		self.assertEqual(balance(self.customer), -100)  # owed by the Treasury
		treasury_service.pay(res["treasury_requests"][0], "Cash")
		self.audit("treasury paid")
		self.assertEqual((balance(self.customer), account_balance(store_cash) - s0), (0, -100))


# ---------------------------------------------------------------------------- commission and installation

from frappe.utils import add_days, add_months, getdate, nowdate

import delivery_management.tests.test_commission_payment as _cp
import delivery_management.tests.test_sales_stats as _ss
from delivery_management.delivery_management.doctype.ac_tech_payment.ac_tech_payment import (
	expense_account_of,
)
from delivery_management.delivery_management.doctype.sales_commission_payment import (
	sales_commission_payment as scp,
)
from delivery_management.drivers import stats
from delivery_management.stats import sales


class TestDailyCommission(DailyCase):
	"""Commission of delivered orders: paid, then returned through the support-ticket workflow."""

	rule = _ss.SalesStatsCase.rule
	set_owner = _ss.SalesStatsCase.set_owner
	set_created = _ss.SalesStatsCase.set_created
	row = _ss.SalesStatsCase.row
	unpaid = _cp.TestSalesCommissionPayment.unpaid
	pay = _cp.TestSalesCommissionPayment.pay

	def setUp(self):
		super().setUp()
		_ss.make_user(_ss.SECOND, ["Sales", "Sales User"])
		self.today = getdate(add_days(nowdate(), 4000))
		self.company = self.w.company.name
		frappe.db.set_value("Item", self.w.pipe, "dm_small_item", 1)
		self.m1 = sales.month_start(add_months(nowdate(), -30))
		self.m2 = getdate(add_months(self.m1, 1))
		self.rule(_ss.SECOND, self.m1, small_items_target=4, min_percent=1, max_percent=3)
		self.cash = frappe.db.get_value("Account", {"company": self.company, "account_type": "Cash", "is_group": 0})

	def mine(self, name, month):
		self.set_owner(name, _ss.SECOND)
		self.set_created(name, f"{month} 10:00:00")

	def test_paid_commission_then_support_return_is_taken_back_next_payment(self):
		si, so = self.order([(self.w.tv, 2, 100)])
		self.mine(si, self.m1)
		self.deliver(so, {self.w.tv: ["_DMTV-M-1", "_DMTV-M-2"]})
		first = self.pay(self.m1)
		self.audit("commission 1 paid")
		self.assertEqual(flt(first.total_amount), 1.5)  # 200 x 1% x 75%
		gl = {g.account: (flt(g.debit), flt(g.credit)) for g in frappe.get_all("GL Entry", fields=["account", "debit", "credit"],
			filters={"voucher_no": first.journal_entry, "is_cancelled": 0})}
		self.assertEqual(gl[scp.commission_account_of(self.company)], (1.5, 0))
		self.assertEqual(gl[self.cash], (0, 1.5))
		# Next month: the customer calls, the driver collects one TV, the money goes back.
		name = self.request(si, self.w.tv, 1, ["_DMTV-M-1"])
		self.collect_all(name)
		pickup.receive(name, self.units(name, ("Accepted", "_DMTV-M-1", "")))
		self.audit("returned")
		note = frappe.db.get_value(pickup.RR, name, "credit_note")
		self.assertEqual(frappe.db.get_value("Sales Invoice", note, "dm_salesman"), _ss.SECOND)
		self.set_created(note, f"{self.m2} 10:00:00")
		# A new sale of the month carries the deduction: 100 sold less what was paid on the returned TV.
		sold = self.branch_sale([(self.w.tv, 2, 100)])
		self.mine(sold, self.m2)
		second = self.pay(self.m2)
		self.audit("commission 2 paid")
		ded = next(r for r in second.invoices if r.sales_invoice == note)
		self.assertEqual((ded.deduction, flt(ded.commission)), (1, -0.75))
		self.assertEqual(flt(second.total_amount), 0.75)  # 200 x 1% x 75% = 1.5, less the 0.75 taken back
		# Net over both payments = commission of what stayed sold (300 net x 1% x 75%).
		self.assertEqual(flt(first.total_amount) + flt(second.total_amount), 2.25)
		self.assertEqual(self.unpaid(self.m2)["invoices"], [])


class TestDailyInstallation(DailyCase):
	"""AC installation: statistics, the AC Tech Payment and an AC returned after it was installed."""

	def test_installation_stats_payment_and_return_after_install(self):
		tech = user("_dm.daily.ac@example.com", "AC Tech")
		frappe.db.set_value("User", tech, "dm_ac_unit_cost", 10)
		self.settings(ac_tech_max_orders_per_day=5)
		si, so = self.order([(self.w.ac, 2, 300)])
		dn = self.note(so)
		asg.assign(dn, tech)
		self.audit("assigned to the AC Tech")
		send_out(dn, {self.w.ac: ["_DMAC-M-OLD1", "_DMAC-M-OLD2"]})
		self.audit("sent out")
		self.assertEqual(stock(self.w.ac, self.w.main), 2)
		api.mark_delivered_by_office(dn)
		self.audit("installed")
		start, end = add_days(self.slot_date, -1), add_days(self.slot_date, 3)
		row = next(r for r in stats.installation_stats(start, end, tech))
		self.assertEqual((row["ac_units"], row["unpaid"]), (2, 20))
		self.assertEqual(frappe.db.get_value("Sales Invoice", si, "grand_total"), 600)
		# The AC Tech is paid: expense to the cash account, never twice.
		pay = frappe.get_doc({"doctype": "AC Tech Payment", "company": self.company_name(), "technician": tech,
			"paid_from": frappe.db.get_value("Account", {"company": self.company_name(), "account_type": "Cash", "is_group": 0}),
			"items": [{"delivery_note": dn}]})
		pay.insert()
		pay.submit()
		self.audit("technician paid")
		gl = {(g.account, flt(g.debit), flt(g.credit)) for g in frappe.get_all("GL Entry", fields=["account", "debit", "credit"],
			filters={"voucher_no": pay.journal_entry, "is_cancelled": 0})}
		self.assertEqual(gl, {(expense_account_of(self.company_name()), 20, 0), (pay.paid_from, 0, 20)})
		self.assertEqual(next(r for r in stats.installation_stats(start, end, tech))["unpaid"], 0)
		# The customer calls after the installation: one AC comes back through the support ticket.
		day = str(add_days(self.slot_date, 2))
		sale = returns.get_sale(si)
		line = next(l for l in sale["lines"] if l["item_code"] == self.w.ac)
		name = pickup.create({"sales_invoice": si, "reason": "Defective", "phone": "33001122", "area": self.area, "block_no": "1",
			"road_no": "2", "building_no": "3", "address": "Flat 4",
			"lines": [{"si_detail": line["si_detail"], "qty": 1, "serial_nos": ["_DMAC-M-OLD1"]}], "ac_date": day})
		self.audit("AC return booked")
		self.assertEqual(self.ac_reserved(add_days(self.slot_date, 2)), 1)
		pickup.assign(name, tech)
		self.collect_all(name)
		self.audit("AC collected")
		res = pickup.receive(name, self.units(name, ("Accepted", "_DMAC-M-OLD1", "")))
		self.audit("AC received")
		self.assertEqual(stock(self.w.ac, self.w.main), 3)
		treasury_service.pay(res["treasury_requests"][0], "Cash")
		self.audit("treasury paid")
		self.assertEqual(outstanding(frappe.db.get_value(pickup.RR, name, "credit_note")), 0)
		# The paid installation stays paid; the returned unit does not make it payable again.
		self.assertEqual(next(r for r in stats.installation_stats(start, end, tech))["unpaid"], 0)
		self.assertEqual(balance(self.customer), 0)

	def test_ac_refused_straight_from_the_ac_tech(self):
		"""The AC Tech brings the AC to the stock keeper (no collect): refused, it is the customer's again."""
		tech = user("_dm.daily.ac2@example.com", "AC Tech")
		self.settings(ac_tech_max_orders_per_day=5)
		si, so = self.order([(self.w.ac, 1, 300)])
		dn = self.note(so)
		asg.assign(dn, tech)
		send_out(dn, {self.w.ac: ["_DMAC-M-OLD1"]})
		api.mark_delivered_by_office(dn)
		line = next(l for l in returns.get_sale(si)["lines"] if l["item_code"] == self.w.ac)
		name = pickup.create({"sales_invoice": si, "reason": "Defective", "phone": "33001122", "area": self.area,
			"block_no": "1", "road_no": "2", "building_no": "3", "address": "Flat 4", "ac_date": str(add_days(self.slot_date, 2)),
			"lines": [{"si_detail": line["si_detail"], "qty": 1, "serial_nos": ["_DMAC-M-OLD1"]}]})
		pickup.assign(name, tech)
		res = pickup.receive(name, self.units(name, ("Refused", "_DMAC-M-OLD1", "Not faulty")))
		self.assertEqual((res["credit_notes"], res["treasury_requests"], len(res["support_tickets"])), ([], [], 1))
		self.assertEqual(frappe.db.get_value("Serial No", "_DMAC-M-OLD1", "warehouse"), self.cstore)
		self.assertEqual(frappe.db.get_value(pickup.RR, name, "status"), "Done")
		self.assertEqual(balance(self.customer), 0)

	def company_name(self):
		return self.w.company.name
