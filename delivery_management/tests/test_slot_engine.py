"""Unit tests for the AC day engine (TV orders are planned on car routes: test_routes.py).

Run: bench --site <site> run-tests --app delivery_management --module delivery_management.tests.test_slot_engine
"""

import datetime
from unittest.mock import patch

import frappe

from delivery_management.slots import (
	SlotUnavailableError,
	get_ac_calendar,
	get_ac_day_status,
	get_reservations,
	rebuild_from_ledger,
	release,
	release_reservation,
	reschedule,
	reserve,
	set_ac_day_capacity,
	set_ac_day_manual_block,
)
from delivery_management.slots import engine
from delivery_management.slots.timeutils import is_too_soon, to_time_str
from delivery_management.tests.utils import DAY, NOW, TOMORROW, DeliveryTestCase

REF = "ToDo"  # any real document works as a booking owner


class TestTimeUtils(DeliveryTestCase):
	def test_time_normalisation(self):
		self.assertEqual(to_time_str("9:5"), "09:05:00")
		self.assertEqual(to_time_str("16:00"), "16:00:00")
		self.assertEqual(to_time_str("16:00:00.000000"), "16:00:00")
		self.assertEqual(to_time_str(datetime.timedelta(hours=16, minutes=30)), "16:30:00")
		self.assertEqual(to_time_str(datetime.time(7, 0)), "07:00:00")
		self.assertRaises(frappe.ValidationError, to_time_str, "25:00")
		self.assertRaises(frappe.ValidationError, to_time_str, "abc")

	def test_lead_time_user_example(self):
		"""Lead 2h at 15:00: 16:00 and 17:00 are disabled, 18:00 is the first open slot."""
		self.assertTrue(is_too_soon(DAY, "14:00", 2, NOW))  # passed
		self.assertTrue(is_too_soon(DAY, "16:00", 2, NOW))
		self.assertTrue(is_too_soon(DAY, "17:00", 2, NOW))  # boundary is inclusive
		self.assertFalse(is_too_soon(DAY, "18:00", 2, NOW))
		self.assertFalse(is_too_soon(TOMORROW, "08:00", 2, NOW))

	def test_lead_time_crosses_midnight(self):
		late = datetime.datetime.combine(DAY, datetime.time(23, 0))
		self.assertTrue(is_too_soon(TOMORROW, "00:30", 2, late))
		self.assertFalse(is_too_soon(TOMORROW, "01:30", 2, late))

	def test_zero_lead_time_still_blocks_past(self):
		self.assertTrue(is_too_soon(DAY, "15:00", 0, NOW))
		self.assertFalse(is_too_soon(DAY, "15:01", 0, NOW))


class TestAcCapacity(DeliveryTestCase):
	def test_units_not_orders_are_counted(self):
		self.settings(global_ac_daily_capacity=5)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=3, now=NOW)
		self.assertEqual(self.ac_reserved(TOMORROW), 3)
		status = get_ac_day_status(TOMORROW, units=2, now=NOW)
		self.assertEqual((status["remaining"], status["available"]), (2, True))
		self.assertFalse(get_ac_day_status(TOMORROW, units=3, now=NOW)["available"])

	def test_order_bigger_than_remaining_is_rejected_whole(self):
		self.settings(global_ac_daily_capacity=20)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=18, now=NOW)
		with self.assertRaises(SlotUnavailableError):
			reserve(REF, self.ref("SO-2"), ac_date=TOMORROW, ac_units=3, now=NOW)
		self.assertEqual(self.ac_reserved(TOMORROW), 18)
		reserve(REF, self.ref("SO-3"), ac_date=TOMORROW, ac_units=2, now=NOW)
		status = get_ac_day_status(TOMORROW, now=NOW)
		self.assertEqual((status["reserved"], status["available"]), (20, False))
		self.assertIn(engine.REASON_FULL, status["reasons"])
		self.assertEqual(frappe.db.get_value(engine.AC_DAY, engine.ac_day_key(TOMORROW), "is_full"), 1)

	def test_single_order_with_many_units(self):
		self.settings(global_ac_daily_capacity=20)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=20, now=NOW)
		self.assertFalse(get_ac_day_status(TOMORROW, now=NOW)["available"])

	def test_release_frees_exact_units_from_ledger(self):
		self.settings(global_ac_daily_capacity=5)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=3, now=NOW)
		reserve(REF, self.ref("SO-2"), ac_date=TOMORROW, ac_units=2, now=NOW)
		release(REF, self.ref("SO-1"))
		self.assertEqual(self.ac_reserved(TOMORROW), 2)
		self.assertEqual(frappe.db.get_value(engine.AC_DAY, engine.ac_day_key(TOMORROW), "is_full"), 0)

	def test_date_override_beats_global(self):
		self.settings(global_ac_daily_capacity=5)
		set_ac_day_capacity(TOMORROW, 1)
		self.assertEqual(get_ac_day_status(TOMORROW, now=NOW)["capacity"], 1)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)
		with self.assertRaises(SlotUnavailableError):
			reserve(REF, self.ref("SO-2"), ac_date=TOMORROW, ac_units=1, now=NOW)
		# Other days still use the global value.
		self.assertEqual(get_ac_day_status(TOMORROW + datetime.timedelta(days=1), now=NOW)["capacity"], 5)
		set_ac_day_capacity(TOMORROW, None)
		self.assertEqual(get_ac_day_status(TOMORROW, now=NOW)["capacity"], 5)
		reserve(REF, self.ref("SO-2"), ac_date=TOMORROW, ac_units=1, now=NOW)

	def test_zero_capacity_closes_day(self):
		set_ac_day_capacity(TOMORROW, 0)
		self.assertFalse(get_ac_day_status(TOMORROW, units=1, now=NOW)["available"])
		with self.assertRaises(SlotUnavailableError):
			reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)
		self.settings(global_ac_daily_capacity=0)
		self.assertFalse(get_ac_day_status(TOMORROW + datetime.timedelta(days=1), units=1, now=NOW)["available"])

	def test_negative_override_rejected(self):
		self.assertRaises(frappe.ValidationError, set_ac_day_capacity, TOMORROW, -1)

	def test_manual_block_survives_release(self):
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)
		set_ac_day_manual_block(TOMORROW, True)
		release(REF, self.ref("SO-1"))
		status = get_ac_day_status(TOMORROW, units=1, now=NOW)
		self.assertIn(engine.REASON_MANUAL, status["reasons"])
		with self.assertRaises(SlotUnavailableError):
			reserve(REF, self.ref("SO-2"), ac_date=TOMORROW, ac_units=1, now=NOW)
		set_ac_day_manual_block(TOMORROW, False)
		reserve(REF, self.ref("SO-2"), ac_date=TOMORROW, ac_units=1, now=NOW)

	def test_global_capacity_change_resyncs(self):
		self.settings(global_ac_daily_capacity=2)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=2, now=NOW)
		key = engine.ac_day_key(TOMORROW)
		self.assertEqual(frappe.db.get_value(engine.AC_DAY, key, "is_full"), 1)
		settings = frappe.get_single("Delivery Settings")
		settings.global_ac_daily_capacity = 4
		settings.flags.ignore_mandatory = True
		settings.save()
		self.assertEqual(frappe.db.get_value(engine.AC_DAY, key, ["is_full", "effective_capacity"]), (0, 4))

	def test_past_ac_day_rejected(self):
		with self.assertRaises(SlotUnavailableError):
			reserve(REF, self.ref("SO-1"), ac_date=DAY - datetime.timedelta(days=1), ac_units=1, now=NOW)
		self.assertIn(engine.REASON_PAST, get_ac_day_status(DAY - datetime.timedelta(days=1), now=NOW)["reasons"])

	def test_zero_units_rejected(self):
		self.assertRaises(frappe.ValidationError, reserve, REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=0, now=NOW)

	def test_calendar(self):
		self.settings(global_ac_daily_capacity=1)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)
		cal = get_ac_calendar(DAY, 3, units=1, now=NOW)
		self.assertEqual([d["available"] for d in cal], [True, False, True])


class TestAcBookings(DeliveryTestCase):
	def test_second_booking_of_one_document_is_refused(self):
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)
		with self.assertRaises(SlotUnavailableError):
			reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)
		self.assertEqual(self.ac_reserved(TOMORROW), 1)

	def test_reschedule_frees_the_old_day(self):
		later = TOMORROW + datetime.timedelta(days=1)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=2, now=NOW)
		reschedule(REF, self.ref("SO-1"), ac_date=later, ac_units=2, now=NOW)
		self.assertEqual((self.ac_reserved(TOMORROW), self.ac_reserved(later)), (0, 2))
		self.assertEqual(len(get_reservations(REF, self.ref("SO-1"))), 1)

	def test_move_keeps_owner_and_units(self):
		later = TOMORROW + datetime.timedelta(days=1)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=2, now=NOW)
		row = get_reservations(REF, self.ref("SO-1"))[0]
		new = engine.move_reservation(row.name, ac_date=later, now=NOW)
		self.assertEqual((self.ac_reserved(TOMORROW), self.ac_reserved(later)), (0, 2))
		moved = frappe.db.get_value(engine.LEDGER, new, ["reference_name", "qty", "status"], as_dict=True)
		self.assertEqual((moved.reference_name, moved.qty, moved.status), (self.ref("SO-1"), 2, engine.STATUS_RESERVED))

	def test_failed_move_keeps_the_old_day(self):
		self.settings(global_ac_daily_capacity=2)
		later = TOMORROW + datetime.timedelta(days=1)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=2, now=NOW)
		reserve(REF, self.ref("SO-2"), ac_date=later, ac_units=2, now=NOW)
		row = get_reservations(REF, self.ref("SO-1"))[0]
		frappe.db.savepoint("before_move")
		with self.assertRaises(SlotUnavailableError):
			engine.move_reservation(row.name, ac_date=later, now=NOW)
		frappe.db.rollback(save_point="before_move")
		self.assertEqual((self.ac_reserved(TOMORROW), self.ac_reserved(later)), (2, 2))
		self.assertEqual(get_reservations(REF, self.ref("SO-1"))[0].name, row.name)

	def test_set_units_shrinks_and_grows_within_capacity(self):
		self.settings(global_ac_daily_capacity=4)
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=3, now=NOW)
		row = get_reservations(REF, self.ref("SO-1"))[0]
		engine.set_ac_units(row.name, 1)
		self.assertEqual(self.ac_reserved(TOMORROW), 1)
		self.assertRaises(SlotUnavailableError, engine.set_ac_units, row.name, 5)
		engine.set_ac_units(row.name, 0)
		self.assertEqual((self.ac_reserved(TOMORROW), get_reservations(REF, self.ref("SO-1"))), (0, []))

	def test_manual_booking_can_be_forced_and_released(self):
		self.settings(global_ac_daily_capacity=1)
		reserve(ac_date=TOMORROW, ac_units=1, now=NOW)
		names = reserve(ac_date=TOMORROW, ac_units=1, force=True, now=NOW, remarks="phone order")
		self.assertEqual(self.ac_reserved(TOMORROW), 2)
		self.assertEqual(frappe.db.get_value(engine.LEDGER, names[0], "forced"), 1)
		self.assertTrue(release_reservation(names[0]))
		self.assertFalse(release_reservation(names[0]))
		self.assertEqual(self.ac_reserved(TOMORROW), 1)

	def test_old_tv_rows_are_not_bookings(self):
		"""Rows of the old TV slots (removed by the car routes patch) never count as a booking."""
		frappe.get_doc({"doctype": engine.LEDGER, "slot_type": "Delivery", "status": engine.STATUS_RESERVED,
			"reference_doctype": REF, "reference_name": self.ref("SO-1"), "delivery_date": TOMORROW,
			"qty": 1}).insert(ignore_permissions=True)
		self.assertEqual(get_reservations(REF, self.ref("SO-1")), [])
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)


class TestConsistency(DeliveryTestCase):
	def test_rebuild_from_ledger_repairs_days(self):
		reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=3, now=NOW)
		reserve(REF, self.ref("SO-2"), ac_date=TOMORROW, ac_units=1, now=NOW)
		release(REF, self.ref("SO-2"))
		frappe.db.set_value(engine.AC_DAY, engine.ac_day_key(TOMORROW), "reserved_units", 0)  # corrupt
		rebuild_from_ledger(DAY)
		self.assertEqual(self.ac_reserved(TOMORROW), 3)

	def test_concurrent_first_insert_is_handled(self):
		"""Our snapshot says "no row" but another transaction inserted it: the duplicate insert
		is absorbed and the booking counts on top of the winner's."""
		engine._insert_if_missing(engine.AC_DAY, engine.ac_day_key(TOMORROW), delivery_date=TOMORROW,
			reserved_units=1)
		with patch.object(engine, "_row_exists", return_value=False):
			reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=2, now=NOW)
		self.assertEqual(self.ac_reserved(TOMORROW), 3)
		self.assertEqual(frappe.db.count(engine.AC_DAY, {"delivery_date": TOMORROW}), 1)

	def test_ledger_row_cannot_be_deleted_while_reserved(self):
		name = reserve(REF, self.ref("SO-1"), ac_date=TOMORROW, ac_units=1, now=NOW)[0]
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc(engine.LEDGER, name)
