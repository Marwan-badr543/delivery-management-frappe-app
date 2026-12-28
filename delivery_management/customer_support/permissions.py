"""The workshop sees only the tickets that reached it, in the desk too (the same rule as
``tickets.can_view``). Drivers see every ticket.

A user with a full-access role (System Manager, Customer Service, ...) is not limited.
"""

import frappe

from delivery_management.customer_support.tickets import ROLE_MAINT, ROLE_TECH

LIMITED_ROLES = {ROLE_MAINT}
# Roles that see every Issue anyway (ERPNext's own Issue permissions, the car staff).
FULL_ROLES = {"System Manager", "Customer Service", "Support Team", "Administrator", "Projects User", "HR User",
	"HR Manager", ROLE_TECH}


def only_own_tickets(user: str | None = None) -> bool:
	user = user or frappe.session.user
	roles = set(frappe.get_roles(user))
	return bool(roles & LIMITED_ROLES) and not roles & FULL_ROLES


def get_permission_query_conditions(user=None, doctype=None):
	user = user or frappe.session.user
	if not only_own_tickets(user):
		return ""
	return "`tabIssue`.sm_step not in ('', 'Customer Service', 'Pickup')"


def has_permission(doc, ptype=None, user=None, debug=False):
	user = user or frappe.session.user
	if not only_own_tickets(user):
		return True
	from delivery_management.customer_support.tickets import can_view

	return can_view(doc, user)


def on_issue_trash(doc, method=None):
	from delivery_management.routes import trips

	trips.release(doc.doctype, doc.name)
