"""The pure route maths (routes/planner.py): ported 1:1 from showsatallite_v2's
test_pickup_planner.py, plus the gap scoring and the new drop / pickup rules.

No database: runs with ``python -m unittest delivery_management.tests.test_route_planner``.
"""

import unittest

from delivery_management.routes import planner as pp

# One gap: the car leaves A at 10:00 (600) and must be at B by 14:00 (840); it carries 3 units; A -> B = 30 min
GAP = pp.Gap(start=600, end=840, units=3, travel=30)
NEAR = pp.Legs(to_store=10, to_order=20, to_next=25)  # cost 10 + 20 + 25 - 30 = 25
FAR = pp.Legs(to_store=40, to_order=30, to_next=25)  # cost 65


class LoadPlanTest(unittest.TestCase):
	"""v2 test_pickup_planner, same numbers."""

	def test_car_is_out_only_today_after_shift_start_with_stops(self):
		self.assertTrue(pp.is_car_out(is_today=True, now=540, shift_start=480, has_stops=True))
		self.assertTrue(pp.is_car_out(is_today=True, now=480, shift_start=480, has_stops=True))
		self.assertFalse(pp.is_car_out(is_today=True, now=540, shift_start=480, has_stops=False))
		self.assertFalse(pp.is_car_out(is_today=True, now=540, shift_start=600, has_stops=True))
		self.assertFalse(pp.is_car_out(is_today=False, now=540, shift_start=480, has_stops=True))

	def test_from_now_keeps_gaps_not_started(self):
		self.assertEqual(pp.from_now(GAP, now=590), GAP)

	def test_from_now_plans_the_current_gap_from_now(self):
		cut = pp.from_now(GAP, now=610)
		self.assertEqual((cut.start, cut.end, cut.units), (610, GAP.end, GAP.units))

	def test_from_now_skips_a_gap_that_is_over(self):
		self.assertIsNone(pp.from_now(GAP, now=GAP.end))

	def test_room_counts_only_this_gap(self):
		self.assertTrue(pp.has_room(GAP, units=9, max_units=12))
		self.assertFalse(pp.has_room(GAP, units=10, max_units=12))

	def test_plan_times_and_cost(self):
		p = pp.load_plan(GAP, "S1", NEAR, loading=10, service=30, not_before=0)
		self.assertEqual(p.at_store, 610)
		self.assertEqual(p.leave_store, 620)
		self.assertEqual(p.earliest, 640)
		self.assertEqual(p.latest, 785)
		self.assertEqual(p.cost, 25)

	def test_plan_respects_not_before(self):
		self.assertEqual(pp.load_plan(GAP, "S1", NEAR, loading=10, service=30, not_before=700).earliest, 700)

	def test_plan_does_not_fit(self):
		tight = pp.Gap(start=600, end=660, units=0, travel=30)
		self.assertIsNone(pp.load_plan(tight, "S1", NEAR, loading=10, service=30, not_before=0))

	def test_best_plan_is_cheapest_store(self):
		best = pp.best_load_plan(GAP, {"Main": FAR, "Branch": NEAR}, 10, 30, 0, main_store="Main")
		self.assertEqual(best.store, "Branch")

	def test_best_plan_tie_goes_to_main_store(self):
		best = pp.best_load_plan(GAP, {"Branch": NEAR, "Main": NEAR}, 10, 30, 0, main_store="Main")
		self.assertEqual(best.store, "Main")

	def test_best_plan_for_a_chosen_arrival(self):
		self.assertIsNone(pp.best_load_plan(GAP, {"Branch": NEAR}, 10, 30, 0, arrive=635))
		self.assertEqual(pp.best_load_plan(GAP, {"Branch": NEAR}, 10, 30, 0, arrive=700).store, "Branch")

	def test_best_plan_none_when_no_store(self):
		self.assertIsNone(pp.best_load_plan(GAP, {}, 10, 30, 0))

	def test_evaluate_load_rounds_up_and_skips_blocks(self):
		plan, arrive = pp.evaluate_load(GAP, {"Branch": NEAR}, 10, 30, 0, blocked=[])
		self.assertEqual(arrive, 645)  # earliest 640 -> 10:45
		plan, arrive = pp.evaluate_load(GAP, {"Branch": NEAR}, 10, 30, 0, blocked=[(630, 700)])
		self.assertEqual(arrive, 705)  # after the block, rounded up


class SingleStopTest(unittest.TestCase):
	"""v2 _evaluate_route / _arrival_and_cost / _skip_blocked."""

	def test_car_with_stops_comes_as_early_as_possible(self):
		arrive, cost = pp.evaluate_single(GAP, to_p=20, from_p=25, service=30, not_before=0, far=40,
			blocked=[], empty_car=False)
		self.assertEqual(arrive, 630)  # 10:00 + 20 min
		self.assertEqual(cost, 15)  # detour: 20 + 25 - 30

	def test_empty_car_moves_far_stops_to_the_middle(self):
		day = pp.Gap(start=480, end=1080, units=0, travel=0)  # 08:00-18:00, store -> store
		near, _ = pp.evaluate_single(day, to_p=10, from_p=10, service=30, not_before=0, far=40,
			blocked=[], empty_car=True)
		far, cost = pp.evaluate_single(day, to_p=40, from_p=40, service=30, not_before=0, far=40,
			blocked=[], empty_car=True)
		self.assertLess(near, far)
		self.assertEqual(far, pp.round_up((520 + 1010) / 2))  # ratio 1 = the middle of [earliest, latest]
		self.assertEqual(cost, 80)  # the full round trip

	def test_not_before_and_fit(self):
		arrive, _ = pp.evaluate_single(GAP, 20, 25, 30, not_before=700, far=40, blocked=[], empty_car=False)
		self.assertEqual(arrive, 705)
		self.assertIsNone(pp.evaluate_single(GAP, 120, 100, 30, 0, 40, [], False))  # 250 min > 240

	def test_blocked_push_or_drop(self):
		arrive, _ = pp.evaluate_single(GAP, 20, 25, 30, 0, 40, blocked=[(620, 690)], empty_car=False)
		self.assertEqual(arrive, 690)
		self.assertIsNone(pp.evaluate_single(GAP, 20, 25, 30, 0, 40, blocked=[(620, 800)], empty_car=False))

	def test_single_fits_reasons(self):
		self.assertIsNone(pp.single_fits(GAP, 630, 30, 20, 25))
		self.assertIn("cannot reach the place", pp.single_fits(GAP, 610, 30, 20, 25))
		self.assertIn("next stop", pp.single_fits(GAP, 800, 30, 20, 25))


class DropPlanTest(unittest.TestCase):
	"""New: a ticket pickup P, then the workshop W where the item is unloaded."""

	def test_times_and_cost(self):
		p = pp.drop_plan(GAP, to_p=20, to_drop=15, drop_to_next=25, unloading=10, service=15, not_before=0)
		self.assertEqual(p.earliest, 620)
		self.assertEqual(p.latest, 840 - 25 - 10 - 15 - 15)
		self.assertEqual(p.cost, 30)  # 20 + 15 + 25 - 30

	def test_does_not_fit(self):
		tight = pp.Gap(start=600, end=660, units=0, travel=10)
		self.assertIsNone(pp.drop_plan(tight, 20, 15, 25, 10, 15, 0))

	def test_evaluate_drop_rounds_up(self):
		plan, arrive = pp.evaluate_drop(GAP, 20, 15, 25, 10, 15, 0, blocked=[])
		self.assertEqual(arrive, 630)


class RoomTest(unittest.TestCase):
	def test_main_store_load_needs_room_on_every_route_it_rides(self):
		self.assertTrue(pp.has_room_all([3, 5, 9], 3, 12))
		self.assertFalse(pp.has_room_all([3, 10, 9], 3, 12))

	def test_nothing_counted_fits_a_full_car(self):
		self.assertTrue(pp.has_room_all([12, 12], 0, 12))


class TimeHelpersTest(unittest.TestCase):
	def test_minutes_and_hhmm(self):
		import datetime

		self.assertEqual(pp.minutes(datetime.time(9, 30)), 570)
		self.assertEqual(pp.minutes(datetime.timedelta(hours=9, minutes=30)), 570)
		self.assertEqual(pp.minutes("09:30:00"), 570)
		self.assertEqual(pp.hhmm(570), "09:30")
		self.assertEqual(pp.round_up(631), 645)
		self.assertEqual(pp.round_up(630), 630)


if __name__ == "__main__":
	unittest.main()
