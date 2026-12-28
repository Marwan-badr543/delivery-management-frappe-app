"""Roles rebuilt as one profile per person (``delivery_management.roles``).

* TV Driver -> Driver, Maintenance Technician -> Maintenance Tech: renamed, so every user and
  permission that had them keeps them.
* Technician is removed (the driver makes the on-site visits). Its users are printed; they get
  nothing automatically.
* Users who did a role's work through a standard role keep it: Support Team -> Customer
  Service, Stock User -> Stock Keeper, Accounts Manager -> Accountant, Sales User -> Sales.
* The profiles are created. Frappe / ERPNext profiles are never touched.
No user's role profile is set or changed.
"""

import frappe

from delivery_management import roles as R


def execute():
	for old, new in R.RENAMED.items():
		if frappe.db.exists("Role", old) and not frappe.db.exists("Role", new):
			frappe.rename_doc("Role", old, new, force=True)

	for role in R.REMOVED:
		if not frappe.db.exists("Role", role):
			continue
		users = frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent")
		if users:
			print(f"Role {role} removed from: {', '.join(sorted(set(users)))}")
		for dt in ("Has Role", "Custom DocPerm", "DocPerm"):
			frappe.db.delete(dt, {"role": role})
		frappe.delete_doc("Role", role, force=True, ignore_permissions=True)

	R.ensure_roles()
	for new, old in R.TAKEN_FROM.items():
		for user in frappe.get_all("Has Role", filters={"role": old, "parenttype": "User"}, pluck="parent"):
			if user in ("Administrator", "Guest") or frappe.db.exists("Has Role",
					{"parent": user, "parenttype": "User", "role": new}):
				continue
			frappe.get_doc({"doctype": "Has Role", "parent": user, "parenttype": "User", "parentfield": "roles",
				"role": new}).db_insert()

	R.ensure_profiles()
	frappe.clear_cache()
