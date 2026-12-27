"""Split delivery: part of an order on another day as its own Delivery Note."""

import frappe
from frappe.utils import add_days, cint

from delivery_management.api import admin, drivers as api
from delivery_management.orders import split
from delivery_management.routes import engine as route_engine
from delivery_management.routes import orders as route_orders
from delivery_management.slots import engine
from delivery_management.orders.stock import held_for_split_notes
from delivery_management.tests.fixtures import send_out
from delivery_management.tests.test_orders import reserved_qty
from delivery_management.tests.test_transit import TransitTestCase

DN = "Delivery Note"


class SplitTestCase(TransitTestCase):
	def qty(self, name):
		qty = {}
		for r in frappe.get_doc(DN, name).items:
			qty[r.item_code] = qty.get(r.item_code, 0) + r.qty
		return qty

	def line(self, name, item_code):
		return next(r.name for r in frappe.get_doc(DN, name).items if r.item_code == item_code)

	def bookings(self, doctype, name):
		return {r.slot_type: r for r in engine.get_reservations(doctype, name)}

	def split_tv(self, name, qty=1, time="16:00"):
		"""Part of the TV to a new note, which then gets the car at ``time`` (None: no time yet)."""
		part = split.split(name, {self.line(name, self.w.tv): qty}, delivery_date=self.slot_date)
		if time:
			route_orders.book_note(part, self.routes.car, self.slot_date, time)
		return part


class TestSplitDelivery(SplitTestCase):
	def test_part_goes_to_a_new_note_of_the_same_order(self):
		_si, so = self.order([(self.w.tv, 2, 100), (self.w.pipe, 3, 5)])
		first = self.note(so)
		part = self.split_tv(first)

		self.assertEqual(self.qty(first), {self.w.tv: 1, self.w.pipe: 3})
		self.assertEqual(self.qty(part), {self.w.tv: 1})
		self.assertEqual(sorted(self.notes(so)), sorted([first, part]))  # the order lists both
		doc = frappe.get_doc(DN, part)
		self.assertEqual((doc.dm_split_from, doc.dm_delivery_type, str(doc.dm_delivery_time)[:5]), (first, "Non AC", "16:00"))
		# Its own stop on the car; the first note keeps its own, with one TV less in the car.
		self.assertEqual(frappe.db.get_value("Car Stop", self.planned_stop(DN, part), "units"), 1)
		self.assertEqual(frappe.db.get_value("Car Stop", self.planned_stop(DN, first), "units"), 1)
		# The goods stay reserved for the order.
		self.assertEqual(reserved_qty(so, self.w.tv), 2)
		self.assertIn("Delivery split", frappe.get_all("Order Log", filters={"sales_order": so}, pluck="event"))

	def test_new_part_needs_a_time(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		part = self.split_tv(first, time=None)
		doc = frappe.get_doc(DN, part)
		self.assertEqual((doc.dm_car, doc.dm_stop, doc.dm_driver), (None, None, None))
		self.assertIn(part, [r["name"] for r in route_orders.needs_a_time()])
		from delivery_management.transit import service as transit

		self.assertRaisesRegex(frappe.ValidationError, "delivery time", transit.dispatch, part, {})

	def test_part_to_another_place_loses_the_pin(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		same = split.split(first, {self.line(first, self.w.tv): 1}, delivery_date=self.slot_date)
		self.assertTrue(frappe.db.get_value(DN, same, "dm_latitude"))  # same address: same pin
		split.merge(same)
		moved = split.split(first, {self.line(first, self.w.tv): 1}, delivery_date=self.slot_date,
			address={"dm_block_no": "9"})
		self.assertEqual(frappe.db.get_value(DN, moved, ["dm_latitude", "dm_longitude"]), (0, 0))
		self.assertRaisesRegex(frappe.ValidationError, "location", route_orders.note_need, frappe.get_doc(DN, moved))

	def test_fixed_discount_is_shared_not_copied(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		frappe.db.set_value(DN, first, {"additional_discount_percentage": 0, "discount_amount": 20})
		part = self.split_tv(first)
		self.assertEqual([frappe.db.get_value(DN, n, "discount_amount") for n in (first, part)], [10, 10])
		split.merge(part)
		self.assertEqual(frappe.db.get_value(DN, first, "discount_amount"), 20)

	def test_sending_one_part_keeps_the_rest_reserved(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		part = self.split_tv(first)

		send_out(first, {self.w.tv: ["_DMTV-M-2"]})
		# ERPNext keeps no reservation on the line while part 1 is out: the POS holds part 2.
		self.assertEqual(held_for_split_notes([self.w.tv], self.w.main), {self.w.tv: 1})
		api.mark_delivered_by_office(first)
		self.assertEqual(reserved_qty(so, self.w.tv), 1)
		self.assertEqual(held_for_split_notes([self.w.tv], self.w.main), {})

		send_out(part, {self.w.tv: ["_DMTV-M-3"]})
		self.assertEqual(reserved_qty(so, self.w.tv), 0)
		api.mark_delivered_by_office(part)
		self.assertEqual(frappe.db.get_value("Sales Order", so, "per_delivered"), 100)

	def test_part_coming_back_is_reserved_again_without_double(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		self.split_tv(first)
		send_out(first, {self.w.tv: ["_DMTV-M-2"]})
		api.bring_back_all(first)
		self.receive(first, {self.w.tv: ["_DMTV-M-2"]}, reserve_again=1)
		self.assertEqual(reserved_qty(so, self.w.tv), 2)

	def test_both_parts_out_one_comes_back(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		part = self.split_tv(first)
		send_out(first, {self.w.tv: ["_DMTV-M-2"]})
		send_out(part, {self.w.tv: ["_DMTV-M-3"]})
		api.bring_back_all(first)
		self.receive(first, {self.w.tv: ["_DMTV-M-2"]}, reserve_again=1)
		self.assertEqual(reserved_qty(so, self.w.tv), 0)  # part 2 is still out: not yet
		api.mark_delivered_by_office(part)  # would fail on a reservation in the Main Store
		self.assertEqual(reserved_qty(so, self.w.tv), 1)  # the part back in the store

	def test_part_goes_to_another_area(self):
		other = self.make_area("_DM Split Area")
		_si, so = self.order([(self.w.tv, 3, 100)])
		first = self.note(so)
		part = split.split(first, {self.line(first, self.w.tv): 1}, delivery_date=self.slot_date,
			address={"dm_delivery_area": other, "dm_block_no": "9", "dm_road_no": "", "dm_building_no": "77"})

		doc = frappe.get_doc(DN, part)
		self.assertEqual((doc.dm_delivery_area, doc.dm_block_no, doc.dm_road_no, doc.dm_building_no), (other, "9", None, "77"))
		self.assertEqual(frappe.db.get_value(DN, first, "dm_delivery_area"), self.area)  # the first note stays
		# Pinned again when it gets its car time.
		route_orders.book_note(part, self.routes.car, self.slot_date, "16:00", lat=26.10, lng=50.50)
		self.assertEqual(frappe.db.get_value("Car Stop", self.planned_stop(DN, part), ["latitude", "longitude"]),
			(26.10, 50.50))

	def test_ac_units_move_to_the_new_day(self):
		_si, so = self.order([(self.w.ac, 2, 300)])
		first = self.note(so)
		ac_day = add_days(self.slot_date, 2)
		part = split.split(first, {self.line(first, self.w.ac): 1}, ac_date=ac_day)

		self.assertEqual(cint(self.bookings("Sales Order", so)["AC"].qty), 1)
		mine = self.bookings(DN, part)["AC"]
		self.assertEqual((cint(mine.qty), str(mine.delivery_date)), (1, str(ac_day)))
		self.assertEqual((frappe.db.get_value(DN, first, "dm_ac_units"), frappe.db.get_value(DN, part, "dm_ac_units")),
			(1, 1))
		self.assertEqual(str(frappe.db.get_value(DN, part, "dm_ac_installation_date")), str(ac_day))

	def test_merge_back(self):
		_si, so = self.order([(self.w.ac, 2, 300)])
		first = self.note(so)
		part = split.split(first, {self.line(first, self.w.ac): 1}, ac_date=add_days(self.slot_date, 2))
		self.assertEqual(split.merge(part), first)

		self.assertFalse(frappe.db.exists(DN, part))
		self.assertEqual(self.qty(first), {self.w.ac: 2})
		self.assertEqual(cint(self.bookings("Sales Order", so)["AC"].qty), 2)
		self.assertEqual(self.bookings(DN, part), {})

	def test_moving_one_note_leaves_the_other_alone(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		part = self.split_tv(first)
		before = self.planned_stop(DN, part)
		route_orders.book_note(first, self.routes.car, add_days(self.slot_date, 1), "10:00")
		self.assertEqual(str(frappe.db.get_value(DN, first, "dm_delivery_date")), str(add_days(self.slot_date, 1)))
		self.assertEqual(str(frappe.db.get_value(DN, part, "dm_delivery_date")), str(self.slot_date))
		self.assertEqual(self.planned_stop(DN, part), before)
		self.assertRaises(frappe.ValidationError, admin.get_delivery_note_booking, part)  # no AC day to move

	def test_order_with_a_driver_cancelled_before_delivery(self):
		si, so = self.order([(self.w.tv, 1, 100)])
		name = self.note(so)
		self.assertEqual(frappe.db.get_value(DN, name, "dm_driver"), self.routes.driver)  # the car's main driver
		self.give_back(si, {self.w.tv: (0, 1)})
		self.assertFalse(frappe.db.exists(DN, name))
		self.assertEqual(frappe.db.count("Car Stop", {"car": self.routes.car, "state": "Planned", "stop_type": ["!=", "Depot"]}), 0)

	def test_cancelled_before_delivery_from_both_notes(self):
		si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		part = self.split_tv(first)
		self.give_back(si, {self.w.tv: (0, 2)})
		self.assertFalse(frappe.db.exists(DN, part))
		self.assertEqual(frappe.db.count("Car Stop", {"car": self.routes.car, "state": "Planned", "stop_type": ["!=", "Depot"]}), 0)  # both stops freed


class TestSplitRules(SplitTestCase):
	def test_what_cannot_be_split(self):
		_si, so = self.order([(self.w.tv, 2, 100), (self.w.service, 1, 5)])
		first = self.note(so)
		tv, fee = self.line(first, self.w.tv), self.line(first, self.w.service)
		when = {"delivery_date": self.slot_date}
		self.assertRaisesRegex(frappe.ValidationError, "at least one", split.split, first, {tv: 2}, **when)
		self.assertRaisesRegex(frappe.ValidationError, "only goods", split.split, first, {fee: 1}, **when)
		self.assertRaisesRegex(frappe.ValidationError, "at most", split.split, first, {tv: 3}, **when)
		self.assertRaisesRegex(frappe.ValidationError, "whole", split.split, first, {tv: 0.5}, **when)

	def test_not_once_the_goods_left(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		send_out(first, {self.w.tv: ["_DMTV-M-2", "_DMTV-M-3"]})
		self.assertRaisesRegex(frappe.ValidationError, "already left", self.split_tv, first)

	def test_taken_time_is_refused_and_the_split_stays(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		part = self.split_tv(first, time=None)
		frappe.db.savepoint("before_book")
		self.assertRaises(route_engine.TimeUnavailable, route_orders.book_note, part, self.routes.car,
			self.slot_date, "10:00")  # the first note's time
		frappe.db.rollback(save_point="before_book")
		self.assertIsNone(self.planned_stop(DN, part))
		self.assertEqual(str(frappe.db.get_value("Car Stop", self.planned_stop(DN, first), "start_time"))[:5], "10:00")

	def test_office_only(self):
		_si, so = self.order([(self.w.tv, 2, 100)])
		first = self.note(so)
		frappe.set_user("Guest")
		try:
			self.assertRaises(frappe.PermissionError, self.split_tv, first)
		finally:
			frappe.set_user("Administrator")
