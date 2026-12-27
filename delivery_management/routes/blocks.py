"""Car Blocked Time: a period a car takes no new stops (a break, a day off, a repair).

The same rules as the old website: it ends after it starts, it is not in the past, and it does
not overlap another block of the same car. Stops already booked in it stay (move them by hand).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import get_time, getdate, today


def validate_block(doc) -> None:
	if get_time(doc.to_time) <= get_time(doc.from_time):
		frappe.throw(_("The end time must be after the start time."), title=_("Blocked time"))
	if getdate(doc.block_date) < getdate(today()):
		frappe.throw(_("A day in the past cannot be blocked."), title=_("Blocked time"))
	# Locked: two people blocking the same car at the same moment cannot both pass the check.
	frappe.db.sql("select name from `tabDelivery Car` where name = %s for update", doc.car)
	other = frappe.db.sql("""select from_time, to_time from `tabCar Blocked Time` where car = %s and block_date = %s
		and name != %s and from_time < %s and to_time > %s limit 1 for update""",
		(doc.car, getdate(doc.block_date), doc.name or "", doc.to_time, doc.from_time), as_dict=True)
	if other:
		frappe.throw(_("It overlaps another blocked time of this car ({0} - {1}).").format(
			str(other[0].from_time)[:5], str(other[0].to_time)[:5]), title=_("Blocked time"))
