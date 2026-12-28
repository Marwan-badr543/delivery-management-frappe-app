"""Car routes with the database: a same-day load at a branch (sold, reserved and sent out there),
the same goods coming back through the main store, moving a car time, and the patch that moved
the old TV bookings to "Needs a time". OSRM is answered by straight lines (``RouteWorld``)."""

import unittest

import frappe

from delivery_management.api import branch, stock_keeper
from delivery_management.orders import service
from delivery_management.returns import pickup
from delivery_management.routes import engine, trips
from delivery_management.routes import orders as route_orders
from delivery_management.tests.fixtures import scans_for, send_out
from delivery_management.tests.test_orders import DATA, OrdersTestCase, tv_bundle
from delivery_management.tests.test_pickup import PickupTestCase
from delivery_management.transit import service as transit

DN = "Delivery Note"


def warehouses(doctype, name):
	"""``{item_code: warehouse}`` of a document's lines."""
	return {r.item_code: r.warehouse for r in frappe.get_all(f"{doctype} Item", filters={"parent": name},
		fields=["item_code", "warehouse"])}


def reserved_in(sales_order, item_code):
	return frappe.get_all("Stock Reservation Entry", filters={"voucher_no": sales_order, "item_code": item_code,
		"docstatus": 1, "status": ["!=", "Cancelled"]}, pluck="warehouse")


class TestBranchLoad(OrdersTestCase):
	def branch_order(self, lines):
		"""A sale the car loads at the branch on its way (the suggestion's "loads at")."""
		delivery = {**self.delivery, "load_at": self.routes.branch_store}
		return service.submit_pos_order(self.w.draft_invoice(lines), dict(DATA), delivery)

	def test_goods_are_sold_reserved_and_sent_out_at_the_branch(self):
		result = self.branch_order([(self.w.tv, 1, 100), (self.w.ac, 1, 300), (self.w.service, 1, 5)])
		so, si = result["sales_order"], result["name"]
		# The car's goods from the branch; the AC still from the main store (its AC Tech loads it there).
		for doctype, name in (("Sales Order", so), ("Sales Invoice", si)):
			whs = warehouses(doctype, name)
			self.assertEqual((whs[self.w.tv], whs[self.w.ac]), (self.w.branch, self.w.main), doctype)
		self.assertFalse(frappe.db.get_value("Sales Order", so, "set_warehouse"))  # the lines differ
		self.assertEqual(reserved_in(so, self.w.tv), [self.w.branch])
		self.assertEqual(reserved_in(so, self.w.ac), [self.w.main])
		note = route_orders.non_ac_note(so)
		self.assertEqual(warehouses(DN, note)[self.w.tv], self.w.branch)
		self.assertEqual(frappe.db.get_value(DN, note, "dm_pickup_store"), self.routes.branch_store)
		ac_note = next(n for n in frappe.get_all("Delivery Note Item", filters={"against_sales_order": so},
			pluck="parent", distinct=True) if n != note)
		self.assertEqual(set(warehouses(DN, ac_note).values()), {self.w.main})

		# The branch sends it out, not the stock keeper.
		self.assertNotIn(note, [r["name"] for r in stock_keeper.get_to_send()])
		self.assertRaisesRegex(frappe.ValidationError, "Branch Send Out", send_out, note)
		self.assertIn(note, [r["name"] for r in branch.get_to_send()])
		self.assertEqual(branch.get_note_to_send(note)["car"], self.routes.car)
		branch.send_out(note, scans_for(note, {self.w.tv: ["_DMTV-B-1"]}))
		transit_store = frappe.db.get_single_value("Delivery Settings", "transit_warehouse")
		self.assertEqual(frappe.db.get_value("Serial No", "_DMTV-B-1", "warehouse"), transit_store)
		self.assertEqual(frappe.db.get_value(DN, note, "dm_delivery_status"), "On the way")

	def test_a_bundle_waits_at_the_branch_by_its_parts(self):
		bundle = tv_bundle(self.w)
		so = self.branch_order([(bundle, 1, 150)])["sales_order"]
		note = route_orders.non_ac_note(so)
		parts = frappe.get_all("Packed Item", filters={"parent": note}, fields=["item_code", "warehouse"])
		self.assertEqual({p.warehouse for p in parts}, {self.w.branch})
		self.assertIn(note, [r["name"] for r in branch.get_to_send()])
		self.assertNotIn(note, [r["name"] for r in stock_keeper.get_to_send()])

	def test_a_branch_user_sends_only_from_his_branch(self):
		so = self.branch_order([(self.w.tv, 1, 100)])["sales_order"]
		note = route_orders.non_ac_note(so)
		cashier = "_dm.branch.cashier@example.com"
		if not frappe.db.exists("User", cashier):
			frappe.get_doc({"doctype": "User", "email": cashier, "first_name": "Cashier", "send_welcome_email": 0,
				"user_type": "System User"}).insert(ignore_permissions=True)
		frappe.get_doc("User", cashier).add_roles("Sales User", "Sales")
		frappe.set_user(cashier)
		try:  # on no POS Profile of this branch yet
			self.assertRaises(frappe.PermissionError, branch.get_to_send)
		finally:
			frappe.set_user("Administrator")
		frappe.get_doc({"doctype": "POS Profile User", "parent": self.w.pos_profile, "parenttype": "POS Profile",
			"parentfield": "applicable_for_users", "user": cashier}).db_insert()
		frappe.set_user(cashier)
		try:
			self.assertIn(note, [r["name"] for r in branch.get_to_send()])
		finally:
			frappe.set_user("Administrator")

	def test_coming_back_it_goes_out_again_from_the_main_store(self):
		so = self.branch_order([(self.w.tv, 1, 100)])["sales_order"]
		note = route_orders.non_ac_note(so)
		went = frappe.db.get_value(DN, note, "dm_stop")
		branch.send_out(note, scans_for(note, {self.w.tv: ["_DMTV-B-1"]}))
		transit.bring_back_all(note)
		self.assertEqual(frappe.db.get_value("Car Stop", went, "state"), "Missed")
		rows = {r.item_code: r.name for r in frappe.get_doc("Delivery Transit", note).items}
		transit.receive(note, {rows[self.w.tv]: ["_DMTV-B-1"]}, reserve_again=True)
		# Received into the main store: the note, the reservation and the next time follow it.
		self.assertEqual(frappe.db.get_value("Serial No", "_DMTV-B-1", "warehouse"), self.w.main)
		self.assertEqual(warehouses(DN, note)[self.w.tv], self.w.main)
		self.assertEqual(reserved_in(so, self.w.tv), [self.w.main])
		self.assertFalse(frappe.db.get_value(DN, note, "dm_stop"))
		route_orders.book_note(note, self.routes.car, self.slot_date, "16:00")
		self.assertEqual(frappe.db.get_value(DN, note, "dm_pickup_store"), self.routes.main_store)
		self.assertNotIn(note, [r["name"] for r in branch.get_to_send()])
		send_out(note, {self.w.tv: ["_DMTV-B-1"]})  # the stock keeper now


class TestMoveCarTime(OrdersTestCase):
	CARS = 2

	def tv_order(self, time="10:00", car=None):
		so = service.submit_pos_order(self.w.draft_invoice([(self.w.tv, 1, 100)]), dict(DATA),
			{**self.delivery, **self.car_time(self.slot_date, time, car), "ac_date": None})["sales_order"]
		return route_orders.non_ac_note(so)

	def test_move_next_to_its_own_time(self):
		note = self.tv_order()
		old = frappe.db.get_value(DN, note, "dm_stop")
		# Overlaps the old stop: possible only because the old time is freed first, in the same transaction.
		new = route_orders.book_note(note, self.routes.car, self.slot_date, "10:20")
		self.assertFalse(frappe.db.exists("Car Stop", old))
		self.assertEqual(frappe.db.count("Car Stop", {"reference_name": note, "state": "Planned", "stop_type": ["!=", "Depot"]}), 1)
		self.assertEqual((frappe.db.get_value(DN, note, "dm_stop"), str(frappe.db.get_value(DN, note,
			"dm_delivery_time"))[:5]), (new, "10:20"))

	def test_move_to_another_car_gives_its_main_driver(self):
		note = self.tv_order()
		route_orders.book_note(note, self.routes.cars[1], self.slot_date, "12:00")
		self.assertEqual(frappe.db.get_value(DN, note, ["dm_car", "dm_driver"]),
			(self.routes.cars[1], self.routes.drivers[1]))
		self.assertEqual(frappe.db.count("Car Stop", {"car": self.routes.cars[0], "state": "Planned", "stop_type": ["!=", "Depot"]}), 0)

	def test_failed_move_keeps_the_old_time(self):
		note = self.tv_order("10:00")
		self.tv_order("14:00")
		old = frappe.db.get_value(DN, note, ["dm_stop", "dm_delivery_time"])
		frappe.db.savepoint("move")
		self.assertRaises(engine.TimeUnavailable, route_orders.book_note, note, self.routes.car, self.slot_date, "14:00")
		frappe.db.rollback(save_point="move")  # what the request does on an error
		self.assertEqual(frappe.db.get_value(DN, note, ["dm_stop", "dm_delivery_time"]), old)
		self.assertEqual(frappe.db.get_value("Car Stop", old[0], "state"), "Planned")

	def test_more_than_the_car_holds_is_refused_and_nothing_is_sold(self):
		frappe.db.set_value("Delivery Car", self.routes.car, "max_units", 1)
		orders = frappe.db.count("Sales Order", {"customer": self.w.customer})
		frappe.db.savepoint("full")
		self.assertRaisesRegex(engine.TimeUnavailable, "no room", service.submit_pos_order,
			self.w.draft_invoice([(self.w.tv, 2, 100)]), dict(DATA), {**self.delivery, "ac_date": None})
		frappe.db.rollback(save_point="full")  # what the request does on an error
		self.assertEqual(frappe.db.count("Sales Order", {"customer": self.w.customer}), orders)
		self.assertEqual(frappe.db.count("Car Stop", {"car": self.routes.car, "state": "Planned", "stop_type": ["!=", "Depot"]}), 0)

	def test_an_order_on_the_way_keeps_its_time(self):
		note = self.tv_order()
		send_out(note)
		self.assertRaisesRegex(frappe.ValidationError, "out with the car", route_orders.book_note, note,
			self.routes.car, self.slot_date, "16:00")


class TestOldBookingsPatch(PickupTestCase):
	"""Old TV bookings (before car routes) lose their driver and time and wait in "Needs a time"."""

	def test_old_bookings_need_a_time(self):
		from delivery_management.patches import car_routes_replace_tv_slots as patch

		# An open TV note booked the old way: a driver and a time, no car stop; its ledger slot and schedule row.
		_si, so = self.order([(self.w.tv, 1, 100)])
		note = self.notes(so)[0]
		engine.release_all(DN, note)
		frappe.db.set_value(DN, note, {"dm_stop": None, "dm_car": None, "dm_driver": self.driver,
			"dm_delivery_time": "10:00"})
		frappe.get_doc({"doctype": "Delivery Slot Reservation", "slot_type": "Delivery", "status": "Reserved",
			"reference_doctype": DN, "reference_name": note, "delivery_date": self.slot_date, "qty": 1}).db_insert()
		frappe.get_doc({"doctype": "Driver Schedule", "delivery_note": note, "order_type": "Non AC",
			"driver": self.driver}).db_insert()
		# A goods return assigned the old way.
		si, so2 = self.delivered_order([(self.w.tv, 1, 100)], {self.w.tv: ["_DMTV-M-2"]})
		ret = self.request(si, self.w.tv, 1, ["_DMTV-M-2"])
		trips.release(pickup.RR, ret)
		frappe.db.set_value(pickup.RR, ret, {"car": None, "stop": None, "status": "Assigned", "driver": self.driver})
		# A ticket waiting for its pickup with an old driver.
		ticket = frappe.get_doc({"doctype": "Issue", "name": "_DM-OLD-TICKET", "subject": "Old", "status": "Open",
			"sm_step": "Pickup", "sm_driver": self.driver, "sm_trip_time": "11:00"})
		ticket.db_insert()
		# And an AC booking, which stays.
		_si, ac_so = self.order([(self.w.ac, 1, 300)])
		ac_rows = frappe.db.count("Delivery Slot Reservation", {"reference_name": ac_so, "slot_type": "AC"})

		patch.execute()

		self.assertEqual(frappe.db.get_value(DN, note, ["dm_driver", "dm_delivery_time"]), (None, None))
		self.assertFalse(frappe.db.exists("Delivery Slot Reservation", {"slot_type": "Delivery"}))
		self.assertFalse(frappe.db.exists("Driver Schedule", note))
		self.assertIn(note, [r["name"] for r in route_orders.needs_a_time()])
		self.assertEqual(frappe.db.get_value(pickup.RR, ret, ["status", "driver"]), ("Booked", None))
		self.assertEqual(frappe.db.get_value("Issue", ticket.name, ["sm_driver", "sm_trip_time"]), (None, None))
		waiting = {(r["doctype"], r["name"]) for r in trips.needs_a_time()}
		self.assertTrue({(pickup.RR, ret), ("Issue", ticket.name)} <= waiting)
		self.assertEqual(frappe.db.count("Delivery Slot Reservation", {"reference_name": ac_so, "slot_type": "AC"}),
			ac_rows)
		# Anything with a car stop is left alone.
		_si, so3 = self.order([(self.w.tv, 1, 100)])
		booked = self.notes(so3)[0]
		patch.execute()
		self.assertEqual(frappe.db.get_value(DN, booked, "dm_driver"), self.routes.driver)


class TestListArguments(unittest.TestCase):
	"""What the Car Routes page sends when no car is chosen ("" / "null"), or a real list."""

	def test_empty_or_missing_is_no_filter(self):
		from delivery_management.api.routes import _json

		for sent in ("", "  ", "null", None, [], "[]"):
			self.assertEqual(_json(sent), [], repr(sent))
		self.assertEqual(_json('["Car 1"]'), ["Car 1"])
		self.assertEqual(_json(["Car 1"]), ["Car 1"])

