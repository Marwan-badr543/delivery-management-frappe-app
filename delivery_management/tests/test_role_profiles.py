"""Each role profile opens what the approved list says, and the server refuses the rest."""

import frappe

from delivery_management import roles as R
from delivery_management.tests.utils import DeliveryTestCase


def profile_user(profile: str) -> str:
	"""A user with exactly the roles of one profile (no other role)."""
	email = f"_dm.profile.{profile.lower().replace(' ', '.')}@example.com"
	if not frappe.db.exists("User", email):
		frappe.get_doc({"doctype": "User", "email": email, "first_name": profile, "send_welcome_email": 0,
			"user_type": "System User"}).insert(ignore_permissions=True)
	doc = frappe.get_doc("User", email)
	doc.set("roles", [{"role": r} for r in R.PROFILES[profile]])
	doc.save(ignore_permissions=True)
	return email


def page_roles(page: str) -> set[str]:
	return set(frappe.get_all("Has Role", filters={"parenttype": "Page", "parent": page}, pluck="role"))


class TestRoleProfiles(DeliveryTestCase):
	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def as_(self, profile):
		frappe.set_user(profile_user(profile))

	def test_roles_and_profiles_exist(self):
		for role in R.APP_ROLES:
			self.assertTrue(frappe.db.exists("Role", role), role)
		for profile, roles in R.PROFILES.items():
			self.assertTrue(frappe.db.exists("Role Profile", profile), profile)
			have = set(frappe.get_all("Has Role", filters={"parenttype": "Role Profile", "parent": profile}, pluck="role"))
			self.assertIn(roles[0], have)
		for old in ("TV Driver", "Technician", "Maintenance Technician"):
			self.assertFalse(frappe.db.exists("Role", old), old)

	def test_pages_follow_the_matrix(self):
		expected = {
			"delivery-schedule": {"Driver", "AC Tech", "Delivery Manager"},
			"goods-in-transit": {"Stock Keeper", "Delivery Manager", "Accountant"},
			"order-control": {"Delivery Manager", "Customer Service"},
			"branch-send-out": {"Sales", "Stock Keeper"},
			"support-tickets": {"Customer Service"},
			"maintenance-issues": {"Maintenance Tech"},
			"sales-dashboard": {"Sales Manager", "Accountant"},
		}
		for page, roles in expected.items():
			self.assertEqual(page_roles(page) - {"System Manager"}, roles, page)

	def test_sales_sells_but_cannot_take_cash_tickets_or_returns(self):
		from delivery_management.api import return_requests, stock_keeper, support, treasury

		self.as_("Salesman")
		self.assertTrue(frappe.has_permission("Sales Invoice", "create"))
		self.assertTrue(frappe.has_permission("Sales Order", "create"))
		self.assertRaises(frappe.PermissionError, stock_keeper.get_cash)
		self.assertRaises(frappe.PermissionError, treasury.receive_driver_cash, "[]")
		self.assertRaises(frappe.PermissionError, support.create_ticket, {"subject": "x"})
		self.assertRaises(frappe.PermissionError, return_requests.create, {"reason": "x"})

	def test_accountant_takes_cash_not_goods(self):
		from delivery_management.api import stock_keeper

		self.as_("Accountant")
		self.assertEqual(stock_keeper.can_receive_cash(), {"goods": False, "cash": True})
		stock_keeper.get_cash()
		stock_keeper.get_drivers()
		self.assertRaises(frappe.PermissionError, stock_keeper.get_transit)
		self.assertRaises(frappe.PermissionError, stock_keeper.receive, "x", "{}")
		self.assertTrue(frappe.has_permission("AC Tech Payment", "create"))
		self.assertTrue(frappe.has_permission("AC Tech Payment", "submit"))
		self.assertTrue(frappe.has_permission("Sales Commission Payment", "submit"))

	def test_stock_keeper_takes_goods_not_cash(self):
		from delivery_management.api import stock_keeper

		self.as_("Stock Keeper")
		self.assertEqual(stock_keeper.can_receive_cash(), {"goods": True, "cash": False})
		stock_keeper.get_transit()
		self.assertRaises(frappe.PermissionError, stock_keeper.get_cash)

	def test_delivery_manager_takes_goods_never_cash(self):
		from delivery_management.api import stock_keeper, treasury
		from delivery_management.transit import cash

		self.as_("Delivery Manager")
		self.assertEqual(stock_keeper.can_receive_cash(), {"goods": True, "cash": False})
		stock_keeper.get_transit()
		self.assertRaises(frappe.PermissionError, stock_keeper.get_cash)
		self.assertRaises(frappe.PermissionError, treasury.receive_driver_cash, '["x"]')
		self.assertRaises(frappe.PermissionError, cash.receive, ["x"])
		self.assertFalse(frappe.has_permission("Driver Cash", "read"))

	def test_customer_service_reads_order_control_only(self):
		from delivery_management.api import control, stock_keeper

		self.as_("Customer Service")
		control.get_orders()
		self.assertRaises(frappe.PermissionError, stock_keeper.get_transit)
		self.assertRaises(frappe.PermissionError, stock_keeper.get_cash)

	def test_only_system_manager_sets_commission_rules(self):
		# The Commission Rules sit at permlevel 1 of the User: no profile role may write them.
		perms = frappe.get_all("DocPerm", filters={"parent": "User", "permlevel": 1}, fields=["role", "write"]) + \
			frappe.get_all("Custom DocPerm", filters={"parent": "User", "permlevel": 1}, fields=["role", "write"])
		writers = {p.role for p in perms if p.write}
		self.assertFalse(writers & (set(R.APP_ROLES) | {"Sales Manager", "Sales User"}), writers)
