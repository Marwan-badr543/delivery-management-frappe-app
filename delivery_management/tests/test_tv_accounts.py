"""TV accounts for POS sales: which items count, numbering, notes and clean-up.

The accounts database is replaced by an in-memory fake; tests never connect out.
"""

from unittest.mock import patch

import frappe

from delivery_management.orders import service, tv_accounts
from delivery_management.tests.fixtures import PosWorld, item, item_group
from delivery_management.tests.test_orders import DATA
from delivery_management.tests.utils import DeliveryTestCase


class FakeAccountsDB:
	"""The ``lines`` table: (member_id, username, password) rows."""

	def __init__(self, rows=()):
		self.rows = list(rows)
		self.down = False

	def connect(self):
		if self.down:
			raise ConnectionError("accounts database unreachable")
		return _FakeConn(self)


class _FakeConn:
	def __init__(self, db):
		self.db = db
		self.pending = []

	def cursor(self):
		return _FakeCursor(self)

	def commit(self):
		self.db.rows += self.pending
		self.pending = []

	def rollback(self):
		self.pending = []

	def close(self):
		pass


class _FakeCursor:
	def __init__(self, conn):
		self.conn = conn
		self.result = None

	def __enter__(self):
		return self

	def __exit__(self, *exc):
		return False

	def execute(self, sql, args):
		rows = self.conn.db.rows
		if sql.startswith("select"):
			member, prefix = args
			mine = [r for r in rows if r[0] == member and r[1].startswith(prefix[:-1])]
			self.result = (mine[-1][1],) if mine else None
		elif sql.startswith("delete"):
			member, usernames = args
			self.conn.db.rows = [r for r in rows if not (r[0] == member and r[1] in usernames)]

	def executemany(self, sql, values):
		self.conn.pending += [(v[0], v[1], v[2]) for v in values]

	def fetchone(self):
		return self.result


class TVAccountsTestCase(DeliveryTestCase):
	def setUp(self):
		super().setUp()
		self.w = PosWorld()
		self.use_cars(self.w.main, self.w.branch)  # an order's TV goes by car
		item_group("_DM TV Group", is_group=1)
		item_group("_DM Smart TV", parent="_DM TV Group")
		self.smart_tv = item("_DM Smart TV 55", "_DM Smart TV")
		self.remote = item("_DM TV Remote", "_DM Smart TV", serial=0)
		settings = frappe.get_single("Delivery Settings")
		settings.set("tv_items", [{"item_code": self.w.tv}])
		settings.set("tv_item_groups", [{"item_group": "_DM TV Group"}])
		settings.set("tv_excluded_items", [{"item_code": self.remote}])
		settings.update({"tv_account_host": "accounts.invalid", "tv_account_member_id": 1410})
		settings.save()
		# The fake lives on this base class: every class sharing the world sees the same one.
		patcher = patch.object(tv_accounts.AccountsDB, "connect", lambda _db: TVAccountsTestCase.accounts_db.connect())
		patcher.start()
		self.addCleanup(patcher.stop)

	def each_test(self):
		super().each_test()
		# The accounts database is outside ours: a fresh one for every test.
		self.accounts = TVAccountsTestCase.accounts_db = FakeAccountsDB([(1410, "ERP-9198", "x"), (999, "ERP-50000", "x")])

	def sale(self, lines, mobile="36001122"):
		invoice = self.w.draft_invoice(lines)
		invoice["contact_mobile"] = mobile
		return invoice


class TestTVClassification(TVAccountsTestCase):
	def test_listed_item_group_member_and_exclusion(self):
		codes = tv_accounts.get_tv_item_codes([self.w.tv, self.smart_tv, self.remote, self.w.ac])
		self.assertEqual(codes, {self.w.tv, self.smart_tv})

	def test_units_follow_stock_qty(self):
		lines = [{"item_code": self.smart_tv, "qty": 2, "conversion_factor": 1},
			{"item_code": self.remote, "qty": 3}, {"item_code": self.w.ac, "qty": 1}]
		self.assertEqual(tv_accounts.tv_units(lines), 2)

	def test_tv_inside_a_bundle_counts(self):
		from delivery_management.tests.test_orders import tv_bundle

		bundle = tv_bundle(self.w)  # a TV + 2 pipes
		self.assertEqual(tv_accounts.tv_units([{"item_code": bundle, "qty": 2, "conversion_factor": 1}]), 2)


class TestTVAccountsOnPosSale(TVAccountsTestCase):
	def test_invoice_gets_one_account_per_unit_in_its_notes(self):
		invoice = self.sale([(self.w.tv, 2, 100), (self.w.pipe, 1, 2)])
		result = service.submit_pos_invoice(invoice, DATA, {})

		notes = frappe.db.get_value("Sales Invoice", result["name"], "posa_notes")
		self.assertEqual(notes, "Username (1): ERP-9199\nPassword (1): 36001122\n"
			"Username (2): ERP-9200\nPassword (2): 36001122")
		self.assertIn((1410, "ERP-9200", "36001122"), self.accounts.rows)

	def test_order_puts_the_accounts_on_the_sales_order_too(self):
		invoice = self.sale([(self.w.tv, 1, 100)])
		invoice["posa_notes"] = "Call before coming"
		result = service.submit_pos_order(invoice, DATA, {"block_no": "1", "road_no": "2", "building_no": "3",
			"area": self.make_area(), **self.car_time("2031-03-04")})

		expected = "Call before coming\nUsername (1): ERP-9199\nPassword (1): 36001122"
		self.assertEqual(frappe.db.get_value("Sales Order", result["sales_order"], "posa_notes"), expected)
		self.assertEqual(frappe.db.get_value("Sales Invoice", result["name"], "posa_notes"), expected)

	def test_no_tv_no_account(self):
		service.submit_pos_invoice(self.sale([(self.w.pipe, 1, 2)]), DATA, {})
		self.assertEqual(len(self.accounts.rows), 2)

	def test_failed_sale_makes_no_account(self):
		invoice = self.sale([(self.w.tv, 1, 100), (self.w.ac, 2, 300)])  # branch has one AC only
		self.assertRaises(frappe.ValidationError, service.submit_pos_invoice, invoice, DATA, {})
		self.assertEqual(len(self.accounts.rows), 2)

	def test_rolled_back_sale_deletes_its_accounts(self):
		service.submit_pos_invoice(self.sale([(self.w.tv, 1, 100)]), DATA, {})
		self.assertEqual(len(self.accounts.rows), 3)
		frappe.db.rollback()
		self.assertEqual(len(self.accounts.rows), 2)

	def test_sale_goes_on_when_the_accounts_database_is_down(self):
		self.accounts.down = True
		result = service.submit_pos_invoice(self.sale([(self.w.tv, 1, 100)]), DATA, {})
		self.assertEqual(frappe.db.get_value("Sales Invoice", result["name"], "docstatus"), 1)
		self.assertFalse(frappe.db.get_value("Sales Invoice", result["name"], "posa_notes"))

	def test_desk_order_gets_no_account(self):
		so = frappe.get_doc({"doctype": "Sales Order", "customer": self.w.customer, "company": self.w.company.name,
			"delivery_date": "2031-03-04", "set_warehouse": self.w.main,
			"items": [{"item_code": self.w.tv, "qty": 1, "rate": 100}]}).insert()
		self.assertFalse(so.posa_notes)
		self.assertEqual(len(self.accounts.rows), 2)

	def test_not_configured_makes_nothing(self):
		self.settings(tv_account_host=None)
		service.submit_pos_invoice(self.sale([(self.w.tv, 1, 100)]), DATA, {})
		self.assertEqual(len(self.accounts.rows), 2)


class TestTVAccountsOnReturn(TVAccountsTestCase):
	"""TVs given back lose their accounts, once the return is saved."""

	def give_back(self, invoice, returned=0, cancelled=0):
		from frappe.utils.password import set_encrypted_password

		from delivery_management.returns import service as returns

		set_encrypted_password("POS Profile", self.w.pos_profile, "4321", "dm_return_pin")
		line = returns.get_sale(invoice)["lines"][0]
		return returns.make_return({"sales_invoice": invoice, "pos_profile": self.w.pos_profile, "refund_way": "cash", "pin": "4321",
			"lines": [{"si_detail": line["si_detail"], "returned_qty": returned, "cancelled_qty": cancelled,
				"serial_nos": line["serial_nos"][:returned]}]})

	def test_returned_tv_deletes_the_last_account_of_the_sale(self):
		si = service.submit_pos_invoice(self.sale([(self.w.tv, 2, 100)]), DATA, {})["name"]
		result = self.give_back(si, returned=1)

		self.assertEqual(result["tv_accounts"], ["ERP-9200"])
		self.assertIn((1410, "ERP-9200", "36001122"), self.accounts.rows)  # only once the return is committed
		frappe.db.after_commit.run()
		self.assertEqual([r[1] for r in self.accounts.rows if r[0] == 1410], ["ERP-9198", "ERP-9199"])
		self.assertEqual(frappe.db.get_value("Sales Invoice", si, "posa_notes"),
			"Username (1): ERP-9199\nPassword (1): 36001122")

	def test_cancelled_order_tv_deletes_its_account_from_the_order_too(self):
		invoice = self.sale([(self.w.tv, 1, 100)])
		invoice["posa_notes"] = "Call before coming"
		result = service.submit_pos_order(invoice, DATA, {"block_no": "1", "road_no": "2", "building_no": "3",
			"area": self.make_area(), **self.car_time("2031-03-04")})
		self.give_back(result["name"], cancelled=1)
		frappe.db.after_commit.run()
		self.assertNotIn("ERP-9199", [r[1] for r in self.accounts.rows])
		self.assertEqual(frappe.db.get_value("Sales Order", result["sales_order"], "posa_notes"), "Call before coming")
