"""Shared fixtures. Every test runs inside a transaction that is rolled back.

Speed: building a test world (``setUp``: company, stores, items, stock, cars...) takes ~5 s, so it
is built ONCE and a savepoint is marked. Every test starts from that savepoint and is rolled back to
it afterwards, so each test still sees exactly the same fresh world. The next test class of the same
module reuses the world too when its ``setUp`` is the same (same ``setUp`` methods, same ``CARS``).

Nothing is ever committed: the world is rolled back when a class with another ``setUp`` comes, and
at the end of every module (a module cleanup, before Frappe's own commit at the end of the run).
A test that ends the transaction itself (a full rollback) makes the next test build the world again.
``REUSE_SETUP = False`` on a class goes back to one ``setUp`` per test."""

import copy
import datetime
import faulthandler
import unittest

import frappe
from frappe.tests.utils import FrappeTestCase

from delivery_management.tests.fixtures import TEST_COMPANY, ensure_test_company, warehouse

# A Monday far in the future, so real "now" never interferes.
DAY = datetime.date(2031, 3, 3)
NOW = datetime.datetime(2031, 3, 3, 15, 0, 0)  # Monday 15:00
TOMORROW = DAY + datetime.timedelta(days=1)


WORLD_SAVEPOINT = "dm_test_world"
# The live world: {"key", "attrs" (what setUp made), "writes", "cleanups" (patches setUp started)}.
_world: dict | None = None


def _drop_world():
	"""Stop the world's patches and roll it back (idempotent)."""
	global _world
	if _world is None:
		return
	world, _world = _world, None
	while world["cleanups"]:
		fn, args, kwargs = world["cleanups"].pop()
		fn(*args, **kwargs)
	frappe.db.rollback()
	frappe.defaults._clear_cache("__default")  # the default company is back to the site's
	frappe.clear_document_cache("Delivery Settings", "Delivery Settings")
	frappe.set_user("Administrator")


class DeliveryTestCase(FrappeTestCase):
	REUSE_SETUP = True

	@classmethod
	def setUpClass(cls):
		if _world is None:
			super().setUpClass()
		else:
			# Frappe commits at the start of a class ("flush"): that would save the live world.
			frappe.db.commit = lambda *args, **kwargs: None
			try:
				super().setUpClass()
			finally:
				del frappe.db.commit
		# Frappe rolls back at the end of a class: the world (if the next class reuses it) stays;
		# _drop_world rolls it back when it is no longer needed.
		# (by name: Frappe has two copies of it, IntegrationTestCase's and FrappeTestCase's).
		cls._class_cleanups = [c for c in cls._class_cleanups if getattr(c[0], "__name__", "") != "_rollback_db"]

	@classmethod
	def _world_key(cls):
		setups = tuple(k.__dict__["setUp"] for k in cls.__mro__ if "setUp" in k.__dict__)
		return setups, getattr(cls, "CARS", None)

	def _callSetUp(self):
		global _world
		if not self.REUSE_SETUP:
			_drop_world()
			return super()._callSetUp()
		if _world is not None and _world["key"] == self._world_key():
			for key, value in _world["attrs"].items():
				setattr(self, key, self._fresh(value))
			self.each_test()
			return
		_drop_world()
		before, first_cleanup = set(self.__dict__), len(self._cleanups)
		self.setUp()
		# Cleanups setUp registered (patches) stop with the world, not after this test; the per-test
		# watchdog of Frappe's own setUp stays with the test.
		keep = [c for c in self._cleanups[first_cleanup:] if c[0] is faulthandler.cancel_dump_traceback_later]
		cleanups = [c for c in self._cleanups[first_cleanup:] if c not in keep]
		self._cleanups[first_cleanup:] = keep
		frappe.db.savepoint(WORLD_SAVEPOINT)
		_world = {"key": self._world_key(), "cleanups": cleanups, "writes": frappe.db.transaction_writes,
			"attrs": {k: self._fresh(self.__dict__[k]) for k in set(self.__dict__) - before}}
		unittest.addModuleCleanup(_drop_world)  # never outlives its module
		self.each_test()

	@staticmethod
	def _fresh(value):
		"""A copy of a plain container (a test may change it in place), the object itself otherwise."""
		return copy.copy(value) if isinstance(value, dict | list | set) else value

	def each_test(self):
		"""State outside the database, made fresh before every test (fakes; the POS terminal unlock,
		kept in Redis, which a rollback does not undo). Subclasses call super()."""
		pos_profile = getattr(getattr(self, "w", None), "pos_profile", None)
		if pos_profile:
			from delivery_management.tests.fixtures import unlock_terminal

			frappe.set_user("Administrator")
			unlock_terminal(pos_profile)

	def _back_to_world(self):
		"""Undo this test: back to the world's savepoint, as a full rollback would (caches, files)."""
		if _world is None:
			return
		try:
			frappe.db.rollback(save_point=WORLD_SAVEPOINT)
		except Exception:
			_drop_world()  # the test ended the transaction itself: the next test builds it again
			return
		frappe.db.before_commit.reset()
		frappe.db.after_commit.reset()
		frappe.db.after_rollback.run()  # clears the caches of documents the test changed, its files
		frappe.db.transaction_writes = _world["writes"]

	def setUp(self):
		frappe.db.rollback()
		self._refs = {}
		frappe.set_user("Administrator")
		ensure_test_company()
		# The app falls back to the default company; during a test that is the test company.
		frappe.db.set_default("company", TEST_COMPANY)
		frappe.defaults._clear_cache("__default")
		# Every order gets its notes (a TV needs one for its car time), whatever the site's company.
		self.settings(auto_create_delivery_note=1, auto_delivery_note_company=None,
			global_ac_daily_capacity=20, slot_lead_time_hours=2, booking_window_days=30,
			main_warehouse=warehouse("_DM Main"), transit_warehouse=warehouse("_DM Transit"),
			support_workshop_warehouse=warehouse("_DM Workshop"))
		# Orders reserve their stock (the tests check it), whatever the site's Stock Settings.
		frappe.db.set_single_value("Stock Settings", {"enable_stock_reservation": 1, "auto_reserve_stock": 1})
		frappe.clear_document_cache("Stock Settings", "Stock Settings")

	def tearDown(self):
		if self.REUSE_SETUP:
			self._back_to_world()
		else:
			frappe.db.rollback()
			frappe.defaults._clear_cache("__default")  # the default company is back to the site's
		frappe.clear_document_cache("Delivery Settings", "Delivery Settings")
		frappe.clear_document_cache("Stock Settings", "Stock Settings")
		frappe.set_user("Administrator")

	# ------------------------------------------------------------------ helpers

	def ref(self, label: str) -> str:
		"""A real document to own a booking (the ledger validates its link)."""
		cache = self.__dict__.setdefault("_refs", {})
		if label not in cache:
			cache[label] = frappe.get_doc({"doctype": "ToDo", "description": label}).insert().name
		return cache[label]

	def settings(self, **values):
		for field, value in values.items():
			frappe.db.set_single_value("Delivery Settings", field, value)
		frappe.clear_document_cache("Delivery Settings", "Delivery Settings")

	def make_area(self, name="_DM Area", enabled=1):
		"""An address area (car routes plan by the map pin, not by area)."""
		if not frappe.db.exists("Delivery Area", name):
			frappe.get_doc({"doctype": "Delivery Area", "area_name": name, "enabled": enabled}).insert()
		return name

	def use_cars(self, main, branch=None, cars=1):
		"""Stores, car(s) and a straight-line OSRM for orders that go by car (``fixtures.RouteWorld``)."""
		from delivery_management.tests.fixtures import RouteWorld

		self.routes = RouteWorld(self, main, branch, cars)
		return self.routes

	def car_time(self, day, time="10:00", car=None, load_at=None):
		"""The POS car-time fields: a car of ``use_cars`` at ``time`` (main store, morning load)."""
		from delivery_management.tests.fixtures import CUSTOMER_POINT

		return {"car": car or self.routes.car, "delivery_date": str(day), "delivery_time": time, "load_at": load_at,
			"latitude": CUSTOMER_POINT[0], "longitude": CUSTOMER_POINT[1]}

	def free_car_time(self, day, lines, prefer="10:00", car=None):
		"""When a cart (``[(item_code, qty, ...)]``) can be delivered: ``prefer`` on an empty car day,
		else the car's first suggested time (a car is at one customer at a time)."""
		from delivery_management.routes import orders as route_orders
		from delivery_management.tests.fixtures import CUSTOMER_POINT

		car = car or self.routes.car
		goods = route_orders.delivery_lines([{"item_code": code, "qty": qty, "conversion_factor": 1}
			for code, qty, *_rest in lines])
		if not goods or not frappe.db.exists("Car Stop", {"car": car, "stop_date": day}):
			return prefer
		need = route_orders.need_for(goods, *CUSTOMER_POINT, store=self.routes.main_store)
		return self._first_time(day, need, car)

	def free_pickup_time(self, day, units=1, car=None):
		"""The car's first suggested time to collect ``units`` from the customer."""
		from delivery_management.routes import engine
		from delivery_management.slots.settings import get_settings
		from delivery_management.tests.fixtures import CUSTOMER_POINT

		need = engine.Need(kind=engine.PICKUP, lat=CUSTOMER_POINT[0], lng=CUSTOMER_POINT[1],
			minutes=get_settings().goods_return_minutes, units=units, stop_type=engine.TYPE_PICKUP)
		return self._first_time(day, need, car or self.routes.car)

	@staticmethod
	def _first_time(day, need, car):
		from delivery_management.routes import engine

		options = engine.suggest(day, need, car=car)
		if not options:
			raise AssertionError(f"{car} has no free time on {day}")
		return options[0]["arrive"]

	def planned_stop(self, doctype, name):
		from delivery_management.routes import engine

		return engine.planned_stop(doctype, name)

	def ac_reserved(self, date):
		from delivery_management.slots.engine import AC_DAY, ac_day_key

		return frappe.db.get_value(AC_DAY, ac_day_key(date), "reserved_units")
