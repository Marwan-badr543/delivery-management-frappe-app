"""The roles and role profiles of the workflow: one profile per person (approved list).

The app makes its own roles, named like the profiles, and gives each profile the standard
Frappe / ERPNext roles the person also needs to open the documents (Sales Invoice, Stock
Entry, Issue...). The app's code checks only its own roles (and System Manager).

Older roles the app made are renamed (users keep them) or removed: see
``patches/role_profiles.py``. A user who does not match a profile gets roles by hand, with no
profile set (a profile replaces the user's roles when saved).
"""

from __future__ import annotations

import frappe

SYSTEM_MANAGER = "System Manager"
SALES = "Sales"
DRIVER = "Driver"
AC_TECH = "AC Tech"
STOCK_KEEPER = "Stock Keeper"
CUSTOMER_SERVICE = "Customer Service"
MAINTENANCE_TECH = "Maintenance Tech"
SALES_MANAGER = "Sales Manager"  # ERPNext's own role
DELIVERY_MANAGER = "Delivery Manager"
ACCOUNTANT = "Accountant"

# The roles the app creates (Sales Manager is ERPNext's).
APP_ROLES = {
	SALES: None,
	DRIVER: "/desk/delivery-schedule",
	AC_TECH: "/desk/delivery-schedule",
	STOCK_KEEPER: "/desk/stock-keeper",
	CUSTOMER_SERVICE: "/desk/support-tickets",
	MAINTENANCE_TECH: "/desk/maintenance-issues",
	DELIVERY_MANAGER: None,
	ACCOUNTANT: None,
}

# Profile -> roles. The first role is the app's; the others open the standard documents.
PROFILES = {
	# "Salesman": ERPNext ships its own "Sales" profile, which is never touched.
	"Salesman": [SALES, "Sales User", "Accounts User"],  # POS sale = Sales Invoice (Accounts User)
	"Driver": [DRIVER],
	"AC Tech": [AC_TECH],
	"Stock Keeper": [STOCK_KEEPER, "Stock User"],
	"Customer Service": [CUSTOMER_SERVICE, "Support Team"],  # Issue / Customer documents
	"Maintenance Tech": [MAINTENANCE_TECH],
	"Sales Manager": [SALES_MANAGER, "Sales User"],
	"Delivery Manager": [DELIVERY_MANAGER, "Stock User"],
	"Accountant": [ACCOUNTANT, "Accounts User", "Accounts Manager"],
}

# Older roles of the app: renamed so the users and permissions keep them.
RENAMED = {"TV Driver": DRIVER, "Maintenance Technician": MAINTENANCE_TECH}
# Older roles of the app that are gone (the driver makes the on-site visits now).
REMOVED = ("Technician",)
# Who had the work of a new role before, through a standard role: they keep it.
TAKEN_FROM = {CUSTOMER_SERVICE: "Support Team", STOCK_KEEPER: "Stock User", ACCOUNTANT: "Accounts Manager",
	SALES: "Sales User"}


def ensure_roles() -> None:
	for role, home in APP_ROLES.items():
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1,
				"home_page": home}).insert(ignore_permissions=True)
		elif home and not frappe.db.get_value("Role", role, "home_page"):
			frappe.db.set_value("Role", role, "home_page", home)


def ensure_profiles() -> None:
	"""Create a missing profile; one that exists keeps the roles an admin gave it."""
	for name, roles in PROFILES.items():
		if not frappe.db.exists("Role Profile", name):
			frappe.get_doc({"doctype": "Role Profile", "role_profile": name,
				"roles": [{"role": r} for r in roles if frappe.db.exists("Role", r)]}).insert(ignore_permissions=True)


def ensure() -> None:
	ensure_roles()
	ensure_profiles()
