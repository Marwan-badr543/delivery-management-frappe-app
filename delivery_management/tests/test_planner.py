"""Car routes maths (``routes/planner.py``): pure unit tests, no site, no database.

They run in milliseconds, with or without bench:

    env/bin/python -m unittest delivery_management.tests.test_planner   (from apps/delivery_management)

Times are minutes since midnight (480 = 08:00); every expected value below is worked out by hand.
"""

import datetime
import unittest

from delivery_management.routes import planner as pp
from delivery_management.routes.planner import Gap, Legs

GAP = Gap(start=480, end=720, units=0, travel=20)  # 08:00 -> 12:00, the car drives 20 min A -> B anyway


class TestTimes(unittest.TestCase):
	def test_minutes_from_every_shape(self):
		self.assertEqual(pp.minutes(None), 0)
		self.assertEqual(pp.minutes(datetime.time(10, 30)), 630)
		self.assertEqual(pp.minutes(datetime.timedelta(hours=8, minutes=5)), 485)
		self.assertEqual(pp.minutes("14:45:00"), 885)
		self.assertEqual(pp.minutes("9:05"), 545)

	def test_hhmm(self):
		self.assertEqual(pp.hhmm(630), "10:30")
		self.assertEqual(pp.hhmm(0), "00:00")
		self.assertEqual(pp.hhmm(545.9), "09:05")

	def test_round_up_never_promises_earlier(self):
		self.assertEqual([pp.round_up(m) for m in (0, 600, 601, 614, 615)], [0, 600, 615, 615, 615])


class TestCarOut(unittest.TestCase):
	def test_out_only_today_after_shift_start_with_stops(self):
		self.assertTrue(pp.is_car_out(True, 600, 480, True))
		self.assertTrue(pp.is_car_out(True, 480, 480, True))  # the shift just started
		self.assertFalse(pp.is_car_out(True, 470, 480, True))  # before its shift
		self.assertFalse(pp.is_car_out(False, 600, 480, True))  # another day
		self.assertFalse(pp.is_car_out(True, 600, 480, False))  # an empty car stays at the main store

	def test_from_now(self):
		gap = Gap(480, 600, 2, 20)
		self.assertIsNone(pp.from_now(gap, 600))  # over
		self.assertIsNone(pp.from_now(gap, 700))
		self.assertIs(pp.from_now(gap, 400), gap)  # starts later: untouched
		self.assertEqual(pp.from_now(gap, 500), Gap(500, 600, 2, 20))  # only what is ahead


class TestRoom(unittest.TestCase):
	def test_has_room(self):
		self.assertTrue(pp.has_room(Gap(0, 10, 10, 0), 2, 12))
		self.assertFalse(pp.has_room(Gap(0, 10, 10, 0), 3, 12))

	def test_has_room_on_every_route_it_rides(self):
		self.assertTrue(pp.has_room_all([3, 10, 5], 2, 12))
		self.assertFalse(pp.has_room_all([3, 11], 2, 12))  # one full route is enough to refuse
		self.assertTrue(pp.has_room_all([], 2, 12))


class TestBlocked(unittest.TestCase):
	def test_moved_past_a_blocked_period(self):
		self.assertEqual(pp.skip_blocked(600, 30, 900, [(620, 660)]), 660)
		self.assertEqual(pp.skip_blocked(600, 30, 900, [(630, 660)]), 600)  # ends exactly when it starts

	def test_moved_past_several_or_refused(self):
		blocked = [(610, 640), (650, 700)]
		self.assertEqual(pp.skip_blocked(600, 30, 900, blocked), 700)
		self.assertIsNone(pp.skip_blocked(600, 30, 690, blocked))  # past the latest time

	def test_overlaps(self):
		self.assertTrue(pp.overlaps_blocked(600, 30, [(620, 660)]))
		self.assertFalse(pp.overlaps_blocked(660, 30, [(620, 660)]))


class TestSingleStop(unittest.TestCase):
	def test_as_early_as_possible_cost_is_the_detour(self):
		# Arrive 08:00 + 30 drive = 08:30; detour 30 + 25 - 20 = 35.
		self.assertEqual(pp.evaluate_single(GAP, 30, 25, 30, 0, 40, [], False), (510, 35))

	def test_rounded_up_to_a_quarter(self):
		self.assertEqual(pp.evaluate_single(GAP, 32, 25, 30, 0, 40, [], False), (525, 37))

	def test_does_not_fit(self):
		self.assertIsNone(pp.evaluate_single(GAP, 120, 100, 30, 0, 40, [], False))  # 250 min in a 240 min gap
		self.assertIsNone(pp.evaluate_single(GAP, 30, 25, 30, 700, 40, [], False))  # not before 11:40 > latest 11:05
		# 08:32 rounds to 08:45, after the latest 08:40.
		self.assertIsNone(pp.evaluate_single(Gap(480, 575, 0, 20), 32, 25, 30, 0, 40, [], False))

	def test_blocked_period_pushes_it_later_or_out(self):
		self.assertEqual(pp.evaluate_single(GAP, 30, 25, 30, 0, 40, [(500, 540)], False), (540, 35))
		self.assertIsNone(pp.evaluate_single(GAP, 30, 25, 30, 0, 40, [(500, 700)], False))

	def test_empty_car_far_goes_to_the_middle_of_the_day(self):
		day = Gap(480, 1200, 0, 0)
		# earliest 08:20, latest 19:10, middle 13:45; half as far as "far": 08:20 + (13:45 - 08:20) / 2 = 11:02 -> 11:15.
		self.assertEqual(pp.evaluate_single(day, 20, 20, 30, 0, 40, [], True), (675, 40))
		self.assertEqual(pp.evaluate_single(day, 20, 20, 30, 0, 0, [], True), (825, 40))  # far not set: the middle
		self.assertEqual(pp.evaluate_single(day, 60, 60, 30, 0, 40, [], True)[0], 825)  # farther than far: the middle

	def test_why_it_does_not_fit(self):
		self.assertIn("cannot reach the place by 08:20", pp.single_fits(GAP, 500, 30, 30, 25))
		self.assertIn("next stop by 12:00", pp.single_fits(GAP, 700, 30, 30, 25))
		self.assertIsNone(pp.single_fits(GAP, 600, 30, 30, 25))


LOAD_GAP = Gap(600, 780, 2, 20)  # 10:00 -> 13:00


class TestLoadBefore(unittest.TestCase):
	def test_plan(self):
		# At the store 10:10, loaded 10:20, at the customer 10:35 at the earliest, 12:10 at the latest.
		plan = pp.load_plan(LOAD_GAP, "S", Legs(10, 15, 20), 10, 30, 0)
		self.assertEqual(plan, pp.LoadPlan("S", 610, 620, 635, 730, 25))
		self.assertIsNone(pp.load_plan(LOAD_GAP, "S", Legs(10, 15, 130), 10, 30, 0))

	def test_cheapest_store_then_the_main_store(self):
		self.assertEqual(pp.best_load_plan(LOAD_GAP, {"Main": Legs(10, 15, 20), "Branch": Legs(5, 10, 20)}, 10, 30, 0,
			"Main").store, "Branch")
		self.assertEqual(pp.best_load_plan(LOAD_GAP, {"Branch": Legs(15, 10, 20), "Main": Legs(10, 15, 20)}, 10, 30, 0,
			"Main").store, "Main")  # same cost: the main store

	def test_only_stores_that_make_the_asked_time(self):
		stores = {"Main": Legs(10, 15, 10), "Branch": Legs(5, 10, 25)}
		self.assertEqual(pp.best_load_plan(LOAD_GAP, stores, 10, 30, 0, "Main").store, "Main")  # cheaper
		self.assertEqual(pp.best_load_plan(LOAD_GAP, stores, 10, 30, 0, "Main", arrive=630).store, "Branch")
		self.assertIsNone(pp.best_load_plan(LOAD_GAP, stores, 10, 30, 0, "Main", arrive=620))

	def test_evaluate_rounds_and_skips_blocked(self):
		stores = {"Main": Legs(10, 15, 20)}
		self.assertEqual(pp.evaluate_load(LOAD_GAP, stores, 10, 30, 0, [])[1], 645)
		self.assertEqual(pp.evaluate_load(LOAD_GAP, stores, 10, 30, 0, [(640, 700)])[1], 705)
		self.assertEqual(pp.evaluate_load(LOAD_GAP, stores, 10, 30, 0, [(640, 720)])[1], 720)
		self.assertIsNone(pp.evaluate_load(LOAD_GAP, stores, 10, 30, 0, [(640, 725)]))  # 12:15 > latest 12:10


class TestDropAfter(unittest.TestCase):
	def test_plan_and_evaluate(self):
		gap = Gap(600, 780, 0, 20)
		# Customer from 10:15; then 30 min there, 20 to the workshop, 10 unloading, 10 back: latest 11:50.
		self.assertEqual(pp.drop_plan(gap, 15, 20, 10, 10, 30, 0), pp.DropPlan(615, 710, 25))
		self.assertEqual(pp.evaluate_drop(gap, 15, 20, 10, 10, 30, 0, [])[1], 615)
		self.assertIsNone(pp.evaluate_drop(gap, 15, 20, 10, 10, 30, 720, []))


class TestPure(unittest.TestCase):
	def test_no_database_no_network(self):
		self.assertNotIn("frappe", vars(pp))
		self.assertNotIn("requests", vars(pp))
