"""AC day engine: the single place that books and frees AC installation capacity.

AC installations are booked per day, counted in units (an order with 3 AC items uses 3).
Capacity is the date override, or the global value in Delivery Settings. (TV orders, tickets
and goods returns are planned on the cars' routes: ``delivery_management.routes``.)

Data model and invariants
-------------------------
``Delivery Slot Reservation`` is the ledger and the source of truth. Each booking is one
row that records exactly what was taken. Releasing reads the ledger and never recomputes
from the current items, so a later change to an item or item group cannot make the
counters drift.

``AC Day Capacity`` rows are running totals of the ledger (``rebuild_from_ledger`` can
always regenerate them). They are named by date, so two concurrent first bookings of the
same day hit the primary key instead of creating duplicates, and every change happens
under ``SELECT ... FOR UPDATE``.

The engine never commits. Callers (a request, a doc event, a test) own the transaction, so
an order and its booking succeed or fail together.

Days are always locked in date order, which avoids deadlocks between concurrent changes.
"""

from __future__ import annotations

import datetime

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from delivery_management.slots.settings import get_settings
from delivery_management.slots.timeutils import resolve_now, to_date

SLOT_AC = "AC"
STATUS_RESERVED = "Reserved"
STATUS_RELEASED = "Released"

AC_DAY = "AC Day Capacity"
LEDGER = "Delivery Slot Reservation"

# Machine-readable reasons, shared by the POS, the admin page and the tests.
REASON_PAST = "past_date"
REASON_MANUAL = "manually_disabled"
REASON_FULL = "full"
REASON_NOT_ENOUGH = "not_enough_capacity"


class SlotUnavailableError(frappe.ValidationError):
	"""Raised when a booking would break a capacity or availability rule."""


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def ac_day_key(date) -> str:
	return to_date(date).isoformat()


# ---------------------------------------------------------------------------
# Read side
# ---------------------------------------------------------------------------


_AC_DAY_FIELDS = ["reserved_units", "manually_disabled", "has_capacity_override", "capacity_override"]


def get_ac_day_status(date, units: int = 0, now=None, row=None) -> dict:
	"""AC capacity of one day. ``units`` is what the caller wants to book. ``row``: the day's
	row already read (``get_ac_calendar``), ``{}`` when it has none."""
	date = to_date(date)
	units = max(cint(units), 0)
	if row is None:
		row = frappe.db.get_value(AC_DAY, ac_day_key(date), _AC_DAY_FIELDS, as_dict=True)
	row = row or frappe._dict()

	capacity = _ac_capacity(row)
	reserved = cint(row.reserved_units)
	reasons = []
	if date < resolve_now(now).date():
		reasons.append(REASON_PAST)
	if cint(row.manually_disabled):
		reasons.append(REASON_MANUAL)
	if reserved >= capacity:
		reasons.append(REASON_FULL)
	elif reserved + units > capacity:
		reasons.append(REASON_NOT_ENOUGH)

	return {
		"date": date.isoformat(),
		"reserved": reserved,
		"capacity": capacity,
		"remaining": max(capacity - reserved, 0),
		"has_capacity_override": bool(cint(row.has_capacity_override)),
		"manually_disabled": bool(cint(row.manually_disabled)),
		"available": not reasons,
		"reasons": reasons,
	}


def get_ac_calendar(start_date=None, days: int | None = None, units: int = 0, now=None) -> list[dict]:
	start = to_date(start_date) if start_date else resolve_now(now).date()
	days = cint(days) or get_settings().booking_window_days
	dates = [start + datetime.timedelta(days=i) for i in range(days)]
	# One query for the whole window, not one per day.
	rows = {to_date(r.delivery_date): r for r in frappe.get_all(AC_DAY, filters={"delivery_date":
		["between", [dates[0], dates[-1]]]}, fields=["delivery_date", *_AC_DAY_FIELDS])} if dates else {}
	return [get_ac_day_status(d, units, now, row=rows.get(d, {})) for d in dates]


def _ac_capacity(row) -> int:
	if cint(row.get("has_capacity_override")):
		return max(cint(row.get("capacity_override")), 0)
	return get_settings().global_ac_daily_capacity


def get_reservations(reference_doctype: str, reference_name: str, status: str | None = STATUS_RESERVED):
	filters = {"reference_doctype": reference_doctype, "reference_name": reference_name, "slot_type": SLOT_AC}
	if status:
		filters["status"] = status
	return frappe.get_all(
		LEDGER,
		filters=filters,
		fields=["name", "slot_type", "status", "area", "delivery_date", "delivery_time", "qty", "forced"],
		order_by="creation asc",
	)


# ---------------------------------------------------------------------------
# Write side
# ---------------------------------------------------------------------------


def reserve(
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	*,
	ac_date=None,
	ac_units: int = 0,
	force: bool = False,
	now=None,
	customer: str | None = None,
	contact_phone: str | None = None,
	remarks: str | None = None,
	add_to_existing: bool = False,
) -> list[str]:
	"""Book AC installation capacity for one document. Returns the ledger row names.

	The booking is all-or-nothing within the caller's transaction. ``force`` (admin only)
	skips the availability rules and may exceed capacity; the row is flagged ``forced``.
	Booking a document that already holds a day is refused; use :func:`reschedule` to move
	it. ``add_to_existing`` books one more (a moved booking is replaced by a new row).
	"""
	if not (ac_date or cint(ac_units)):
		frappe.throw(_("Nothing to reserve: no AC day given."))
	if bool(reference_doctype) != bool(reference_name):
		frappe.throw(_("Reference DocType and Reference Name must be given together."))
	if reference_doctype and not add_to_existing and get_reservations(reference_doctype, reference_name):
		frappe.throw(_("{0} {1} already has an AC day. Reschedule it instead.").format(
			_(reference_doctype), reference_name), SlotUnavailableError)
	common = dict(reference_doctype=reference_doctype, reference_name=reference_name, customer=customer,
		contact_phone=contact_phone, remarks=remarks, forced=1 if force else 0)
	return [_reserve_ac(ac_date, ac_units, force, now, common)]


def _reserve_ac(ac_date, ac_units, force, now, common) -> str:
	date = to_date(ac_date)
	units = cint(ac_units)
	if units <= 0:
		frappe.throw(_("AC units to reserve must be greater than zero."))

	row = _lock_ac_day(date)
	capacity = _ac_capacity(row)
	reserved = cint(row.reserved_units)

	if not force:
		if date < resolve_now(now).date():
			_unavailable(_("AC installation date {0} is in the past.").format(date))
		if cint(row.manually_disabled):
			_unavailable(_("AC installations are closed on {0}.").format(date))
		if reserved + units > capacity:
			_unavailable(
				_("Not enough AC installation capacity on {0}: {1} of {2} units booked, {3} requested.").format(
					date, reserved, capacity, units
				)
			)

	_write_ac_day(row.name, reserved + units, capacity)
	return _insert_ledger(SLOT_AC, delivery_date=date, qty=units, **common)


def release(reference_doctype: str, reference_name: str) -> int:
	"""Free every active booking of a document. Safe to call twice (returns 0)."""
	names = frappe.get_all(
		LEDGER,
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"status": STATUS_RESERVED,
		},
		pluck="name",
	)
	return _release_rows(names)


def release_reservation(reservation: str) -> bool:
	"""Free one ledger row (used for manual admin bookings)."""
	return bool(_release_rows([reservation]))


def lock_in_order(rows=(), ac_dates=()) -> None:
	"""Lock every AC day in date order before a change that touches several (move,
	reschedule, split, merge). Everyone locks in the same order, so two such changes wait
	for each other instead of deadlocking. ``rows``: bookings (``get_reservations``)."""
	days = {to_date(d) for d in ac_dates if d} | {to_date(r.delivery_date) for r in rows if r.delivery_date}
	for date in sorted(days):
		_lock_ac_day(date)


def reschedule(reference_doctype: str, reference_name: str, **booking) -> list[str]:
	"""Move a document's booking. Old capacity is freed before the new one is checked,
	so moving within the same full slot works; if the new booking fails, the
	caller's transaction rolls the release back too."""
	lock_in_order(get_reservations(reference_doctype, reference_name), ac_dates=[booking.get("ac_date")])
	release(reference_doctype, reference_name)
	return reserve(reference_doctype, reference_name, **booking)


def move_reservation(reservation: str, *, ac_date=None, force=False, now=None) -> str:
	"""Move one booking to another day. The same owner, customer and units are kept. Returns
	the new ledger row."""
	row = frappe.db.get_value(LEDGER, reservation, ["name", "status", "qty", "delivery_date", "reference_doctype",
		"reference_name", "customer", "contact_phone", "remarks"], as_dict=True)
	if not row or row.status != STATUS_RESERVED:
		frappe.throw(_("Reservation {0} is not active.").format(reservation))
	lock_in_order([row], ac_dates=[ac_date])
	if not _release_rows([row.name]):
		frappe.throw(_("Reservation {0} was just freed. Refresh the page.").format(reservation))
	return reserve(row.reference_doctype, row.reference_name, ac_date=ac_date, ac_units=row.qty,
		customer=row.customer, contact_phone=row.contact_phone, remarks=row.remarks, force=force, now=now,
		add_to_existing=True)[0]


def set_ac_units(reservation: str, units: int) -> None:
	"""Change how many AC units an AC booking holds on its day (a split order moved some to
	another note, or merged them back). Fewer units always fit, more must fit the day's
	capacity; 0 frees the booking."""
	units = cint(units)
	if units <= 0:
		_release_rows([reservation])
		return
	row = frappe.db.sql(f"select name, status, slot_type, delivery_date, qty from `tab{LEDGER}` where name = %s for update",
		reservation, as_dict=True)
	if not row or row[0].status != STATUS_RESERVED or row[0].slot_type != SLOT_AC:
		frappe.throw(_("Reservation {0} is not an active AC booking.").format(reservation))
	row = row[0]
	day = _lock_ac_day(row.delivery_date)
	reserved, capacity = cint(day.reserved_units) - cint(row.qty) + units, _ac_capacity(day)
	if units > cint(row.qty) and reserved > capacity:
		_unavailable(_("Not enough AC installation capacity on {0} for {1} more units.").format(
			row.delivery_date, units - cint(row.qty)))
	_write_ac_day(day.name, max(reserved, 0), capacity)
	frappe.db.set_value(LEDGER, row.name, "qty", units)


def _release_rows(names: list[str]) -> int:
	if not names:
		return 0
	rows = frappe.db.sql(f"""select name, status, delivery_date, qty from `tab{LEDGER}`
		where name in %(names)s for update""", {"names": tuple(names)}, as_dict=True)
	# Same lock order as lock_in_order: by date.
	rows = sorted((r for r in rows if r.status == STATUS_RESERVED), key=lambda r: str(r.delivery_date))
	for r in rows:
		day = _lock_ac_day(r.delivery_date)
		_write_ac_day(day.name, max(cint(day.reserved_units) - cint(r.qty), 0), _ac_capacity(day))
		frappe.db.set_value(LEDGER, r.name,
			{"status": STATUS_RELEASED, "released_on": now_datetime(), "released_by": frappe.session.user})
	return len(rows)


# ---------------------------------------------------------------------------
# Admin operations
# ---------------------------------------------------------------------------


def set_ac_day_manual_block(date, blocked: bool) -> None:
	row = _lock_ac_day(date)
	frappe.db.set_value(AC_DAY, row.name, "manually_disabled", 1 if blocked else 0)


def set_ac_day_capacity(date, capacity: int | None) -> None:
	"""Set a date-specific AC capacity, or ``None`` to fall back to the global value."""
	if capacity is not None and cint(capacity) < 0:
		frappe.throw(_("AC capacity cannot be negative."))
	row = _lock_ac_day(date)
	has_override = capacity is not None
	frappe.db.set_value(
		AC_DAY,
		row.name,
		{"has_capacity_override": 1 if has_override else 0, "capacity_override": cint(capacity) if has_override else 0},
	)
	row.update(has_capacity_override=has_override, capacity_override=cint(capacity))
	_write_ac_day(row.name, cint(row.reserved_units), _ac_capacity(row))


def resync_ac_days(from_date=None) -> None:
	"""Recompute 'full' state after the global AC capacity changed."""
	from_date = to_date(from_date) if from_date else now_datetime().date()
	for date in frappe.get_all(
		AC_DAY, filters={"delivery_date": [">=", from_date]}, pluck="delivery_date", order_by="delivery_date asc"
	):
		row = _lock_ac_day(date)
		_write_ac_day(row.name, cint(row.reserved_units), _ac_capacity(row))


def rebuild_from_ledger(from_date=None) -> dict:
	"""Repair tool: regenerate every AC day from the ledger.

	Safe while people book: each day is locked first (in date order, as everywhere) and only
	then its bookings are counted with a locking read. Run with
	``bench --site <site> execute delivery_management.slots.engine.rebuild_from_ledger``.
	"""
	from_date = to_date(from_date) if from_date else now_datetime().date()
	days = {to_date(d) for d in frappe.db.sql_list(f"""select distinct delivery_date from `tab{LEDGER}`
		where status = %s and slot_type = %s and delivery_date >= %s""", (STATUS_RESERVED, SLOT_AC, from_date))}
	days |= {to_date(d) for d in frappe.get_all(AC_DAY, filters={"delivery_date": [">=", from_date]},
		pluck="delivery_date")}
	for date in sorted(days):
		day = _lock_ac_day(date)
		total = cint(frappe.db.sql(f"""select coalesce(sum(qty), 0) from `tab{LEDGER}` where status = %s
			and slot_type = %s and delivery_date = %s lock in share mode""", (STATUS_RESERVED, SLOT_AC, date))[0][0])
		_write_ac_day(day.name, total, _ac_capacity(day))
	return {"ac_days": len(days)}


# ---------------------------------------------------------------------------
# Internals: locked rows and state writes
# ---------------------------------------------------------------------------


def _unavailable(message: str):
	frappe.throw(message, SlotUnavailableError, title=_("Slot Unavailable"))


def _lock_ac_day(date) -> frappe._dict:
	date = to_date(date)
	return _lock_or_create(
		AC_DAY,
		ac_day_key(date),
		"name, delivery_date, reserved_units, manually_disabled, has_capacity_override, capacity_override",
		dict(delivery_date=date, reserved_units=0),
	)


def _lock_or_create(doctype: str, name: str, columns: str, values: dict) -> frappe._dict:
	"""Return the row locked ``FOR UPDATE``, creating it first if needed.

	A missing row is inserted *before* it is locked: ``SELECT ... FOR UPDATE`` on a
	missing key takes a gap lock, and two such gap locks followed by two inserts
	is a deadlock. Inserting first makes the second transaction wait on the
	duplicate key until the first commits. It then gets a duplicate-key error
	inside a savepoint, undoes only that insert, and locks the winner's row.
	"""
	if not _row_exists(doctype, name):
		_insert_if_missing(doctype, name, **values)
	row = _select_for_update(doctype, name, columns)
	if not row:
		frappe.throw(_("Could not lock {0} {1}.").format(doctype, name))
	return row


def _row_exists(doctype: str, name: str) -> bool:
	"""Non-locking (snapshot) read; may be stale, callers must tolerate that."""
	return bool(frappe.db.exists(doctype, name))


def _select_for_update(doctype: str, name: str, columns: str):
	rows = frappe.db.sql(
		f"select {columns} from `tab{doctype}` where name = %s for update", (name,), as_dict=True
	)
	return rows[0] if rows else None


def _insert_if_missing(doctype: str, name: str, **values) -> None:
	"""Insert, treating "another transaction just inserted it" as success. One
	``INSERT ... ON DUPLICATE KEY UPDATE`` takes the row's exclusive lock at once: no
	"already exists" message for the user, and no deadlock when three bookings create the
	same new row together (a plain insert that waits on a duplicate key only gets a shared lock)."""
	doc = frappe.get_doc({"doctype": doctype, **values})
	doc.name = name
	now = frappe.utils.now()
	doc.creation = doc.modified = now
	doc.owner = doc.modified_by = frappe.session.user
	doc.docstatus = 0
	row = doc.get_valid_dict(convert_dates_to_str=True, ignore_nulls=True)
	columns = ", ".join(f"`{c}`" for c in row)
	frappe.db.sql(f"insert into `tab{doctype}` ({columns}) values ({', '.join(['%s'] * len(row))}) "
		"on duplicate key update `name` = `name`", list(row.values()))


def _write_ac_day(name, reserved: int, capacity: int) -> None:
	frappe.db.set_value(
		AC_DAY,
		name,
		{"reserved_units": reserved, "effective_capacity": capacity, "is_full": 1 if reserved >= capacity else 0},
	)


def _insert_ledger(slot_type: str, **values) -> str:
	doc = frappe.get_doc({"doctype": LEDGER, "slot_type": slot_type, "status": STATUS_RESERVED, **values})
	doc.insert(ignore_permissions=True)
	return doc.name
