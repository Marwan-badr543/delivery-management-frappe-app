"""Delivery Car: a car, its shift, its limit, its main driver and its staff.

* Everyone sees every car's stops. Only the car's **staff** (and System Manager / Delivery
  Manager) press the buttons on them.
* The **main driver** holds the money and the goods of the car's orders (``dm_driver`` on the
  Delivery Note, ``sm_driver`` on a ticket, ``driver`` on a return) and appears in
  Installation Statistics. When he changes, the car's open orders move to the new one.
* A user may be in several cars: saving shows a warning, never an error.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_fullname, get_time

from delivery_management.slots.settings import get_settings

CAR = "Delivery Car"
ROLE_STAFF = "TV Driver"
MANAGER_ROLES = ("System Manager", "Delivery Manager")
# Map colours given to a car that has none (in order of creation).
PALETTE = ("#2e6f8e", "#e3120b", "#1f7a4d", "#8e44ad", "#d35400", "#16a085", "#c0392b", "#2c3e50", "#b7950b", "#7f8c8d")


class DeliveryCarController(Document):
	def validate(self):
		self.car_name = (self.car_name or "").strip()
		if get_time(self.shift_end) <= get_time(self.shift_start):
			frappe.throw(_("The shift must end after it starts."), title=_("Shift"))
		if cint(self.max_units) < 0:
			frappe.throw(_("Max Units cannot be negative."))
		if not self.color:
			self.color = PALETTE[frappe.db.count(CAR) % len(PALETTE)]
		users = [row.user for row in self.staff]
		if len(users) != len(set(users)):
			frappe.throw(_("A person is in the staff list twice."), title=_("Staff"))
		if self.main_driver and self.main_driver not in users:
			self.append("staff", {"user": self.main_driver})
		self._warn_shared_staff()

	def _warn_shared_staff(self):
		users = [row.user for row in self.staff]
		if not users:
			return
		rows = frappe.db.sql("""select s.user, c.name from `tabDelivery Car Staff` s join `tabDelivery Car` c
			on c.name = s.parent where s.parenttype = 'Delivery Car' and c.is_active = 1 and c.name != %s
			and s.user in %s""", (self.name or "", tuple(users)), as_dict=True)
		if rows:
			shared = {}
			for r in rows:
				shared.setdefault(r.user, []).append(r.name)
			frappe.msgprint("<br>".join(_("{0} is also in {1}.").format(frappe.bold(get_fullname(u)), ", ".join(cars))
				for u, cars in shared.items()), title=_("Staff in more than one car"), indicator="orange")

	def on_update(self):
		for row in self.staff:
			if ROLE_STAFF not in frappe.get_roles(row.user):
				user = frappe.get_doc("User", row.user)
				user.flags.ignore_permissions = True
				user.add_roles(ROLE_STAFF)
		before = self.get_doc_before_save()
		if before and before.main_driver != self.main_driver:
			move_open_orders(self.name, self.main_driver)


def move_open_orders(car: str, driver: str) -> None:
	"""The car's open orders follow its new main driver: notes not delivered, the goods out with
	the car, open tickets and returns. Cash already handed to someone stays with him."""
	name = get_fullname(driver)
	frappe.db.sql("""update `tabDelivery Note` set dm_driver = %s where dm_car = %s and docstatus = 0
		and is_return = 0""", (driver, car))
	# Only goods still out with the car: a delivered transit keeps who carried it (history).
	frappe.db.sql("""update `tabDelivery Transit` t join `tabDelivery Note` dn on dn.name = t.delivery_note
		set t.driver = %s, t.driver_name = %s where dn.dm_car = %s and dn.docstatus = 0
		and t.status in ('On the way', 'Coming back')""", (driver, name, car))
	frappe.db.sql("""update `tabIssue` set sm_driver = %s where sm_car = %s
		and sm_step in ('Pickup', 'Return', 'Out for Return')""", (driver, car))
	frappe.db.sql("""update `tabReturn Request` set driver = %s, driver_name = %s where car = %s
		and status in ('Booked', 'Assigned')""", (driver, name, car))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

CAR_FIELDS = ["name", "car_name", "is_active", "color", "shift_start", "shift_end", "max_units", "main_driver",
	"main_driver_name"]


def cars(active_only: bool = True) -> list[frappe._dict]:
	return frappe.get_all(CAR, filters={"is_active": 1} if active_only else {}, fields=CAR_FIELDS,
		order_by="car_name asc")


def max_units(car) -> int:
	return cint(car.max_units) or get_settings().default_car_units


def staff_of(car: str) -> set[str]:
	return set(frappe.get_all("Delivery Car Staff", filters={"parent": car, "parenttype": CAR}, pluck="user"))


def cars_of(user: str | None = None) -> list[str]:
	return frappe.get_all("Delivery Car Staff", filters={"user": user or frappe.session.user, "parenttype": CAR},
		pluck="parent", distinct=True)


def is_manager(user: str | None = None) -> bool:
	user = user or frappe.session.user
	return user == "Administrator" or bool(set(MANAGER_ROLES) & set(frappe.get_roles(user)))


def can_act(car: str | None, user: str | None = None) -> bool:
	"""Staff of the car, or a manager."""
	user = user or frappe.session.user
	return is_manager(user) or bool(car and user in staff_of(car))


def require_act(car: str | None) -> None:
	if not can_act(car):
		frappe.throw(_("Only the staff of {0} (or a Delivery Manager) can do this.").format(car or _("the car")),
			frappe.PermissionError)


def main_driver(car: str) -> str | None:
	"""The car's main driver (the money holder), as committed now: a locking read. Callers have the
	car locked already (``engine.commit``); a plain read could return this transaction's older
	snapshot, from before a main-driver change."""
	return frappe.db.get_value(CAR, car, "main_driver", for_update=True)
