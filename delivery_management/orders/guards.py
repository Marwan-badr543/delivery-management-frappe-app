"""Cancel rules: nothing is cancelled once its goods left the store.

* **Goods in the store** (draft notes not sent out): an order may be cancelled or closed;
  its draft notes are deleted and its unused bookings freed.
* **Goods out** (On the way / coming back) or **delivered**: no cancel of the order, its
  notes or its invoices. Driver actions bring goods back; delivered goods come back by a
  return (Return Request or the POS Return / Exchange).
* **Documents made by a return** (credit notes, return notes, refunds) and driver cash the
  office already received cannot be cancelled on their own.

The app's own code may pass ``doc.flags.dm_force_cancel`` (never settable from a client).
"""

from __future__ import annotations

import frappe
from frappe import _

DN = "Delivery Note"
SO = "Sales Order"
SI = "Sales Invoice"


def _forced(doc) -> bool:
	return bool(doc.flags.get("dm_force_cancel"))


def order_notes(sales_order: str) -> list:
	"""The order's (non-return, not cancelled) Delivery Notes with their state."""
	return frappe.db.sql(
		"""select distinct dn.name, dn.docstatus, dn.dm_delivery_status from `tabDelivery Note Item` dni
		join `tabDelivery Note` dn on dn.name = dni.parent
		where dni.against_sales_order = %s and dn.is_return = 0 and dn.docstatus < 2""",
		sales_order, as_dict=True)


def out_notes(sales_order: str) -> list[str]:
	"""Draft notes whose goods are with a driver (On the way / coming back)."""
	return [n.name for n in order_notes(sales_order) if n.docstatus == 0 and n.dm_delivery_status]


def delivered_notes(sales_order: str) -> list[str]:
	return [n.name for n in order_notes(sales_order) if n.docstatus == 1]


def check_not_out(sales_order: str) -> None:
	if out := out_notes(sales_order):
		frappe.throw(_("The goods of {0} are out with the driver. The driver takes them off or brings them back "
			"and the stock keeper receives them first.").format(", ".join(out)), title=_("Goods are out"))


def check_nothing_left_store(sales_order: str) -> None:
	check_not_out(sales_order)
	if done := delivered_notes(sales_order):
		frappe.throw(_("{0} is delivered. It cannot be cancelled: make a return instead.").format(", ".join(done)),
			title=_("Already delivered"))


def delete_draft_notes(sales_order: str) -> None:
	"""The order's draft notes still in the store go; their own bookings are freed (on_trash)."""
	for n in order_notes(sales_order):
		if n.docstatus == 0 and not n.dm_delivery_status:
			frappe.delete_doc(DN, n.name, ignore_permissions=True, force=True)


# ---------------------------------------------------------------------------
# Sales Order
# ---------------------------------------------------------------------------


def sales_order_before_cancel(doc, method=None):
	if not _forced(doc):
		check_nothing_left_store(doc.name)


def sales_order_on_cancel(doc, method=None):
	delete_draft_notes(doc.name)


def before_close(sales_order: str) -> None:
	check_not_out(sales_order)


def after_close(sales_order: str) -> None:
	"""A closed order delivers nothing more: its draft notes go, its unused bookings and its
	reserved stock are freed."""
	from delivery_management.orders import reservation
	from delivery_management.returns.service import release_unused_bookings

	delete_draft_notes(sales_order)
	release_unused_bookings(sales_order, nothing_pending=True)
	reservation.release_undelivered(sales_order)


def before_reopen(sales_order: str) -> None:
	if frappe.db.get_value(SO, sales_order, "dm_order_type"):
		frappe.throw(_("A closed delivery order cannot be re-opened: its notes and bookings were freed. "
			"Make a new order."), title=_("Cannot re-open"))


# ---------------------------------------------------------------------------
# Delivery Note
# ---------------------------------------------------------------------------


def delivery_note_before_cancel(doc, method=None):
	if _forced(doc):
		return
	if doc.is_return:
		if doc.get("dm_customer_return"):
			frappe.throw(_("{0} was made by a customer return; it cannot be cancelled on its own.").format(doc.name),
				title=_("Made by a return"))
		return
	ordered = any(r.get("against_sales_order") for r in doc.items)
	if doc.get("dm_delivery_status") or ordered:
		frappe.throw(_("{0} is delivered. It cannot be cancelled: make a return instead.").format(doc.name),
			title=_("Already delivered"))


# ---------------------------------------------------------------------------
# Sales Invoice
# ---------------------------------------------------------------------------


def returns_only_by_the_app(doc, method=None):
	"""Sales Invoice ``before_submit``: a credit note is made only by the app's returns (POS
	Return / Exchange, a Return Request, a driver's take-off), never by POS Awesome's own
	Return or by hand, which would skip the stock, the order and the bookings."""
	if doc.is_return and not doc.flags.get("dm_return"):
		frappe.throw(_("Use Return / Exchange at the POS, or a Return Request, to give goods back."),
			title=_("Return"))


def sales_invoice_before_cancel(doc, method=None):
	if _forced(doc):
		return
	if doc.is_return:
		frappe.throw(_("{0} is a credit note of a return; it cannot be cancelled on its own.").format(doc.name),
			title=_("Made by a return"))
	if doc.update_stock and any(frappe.get_cached_value("Item", r.item_code, "is_stock_item") for r in doc.items
			if r.item_code):
		frappe.throw(_("The goods of {0} left the store with the customer. It cannot be cancelled: "
			"make a return instead.").format(doc.name), title=_("Goods left the store"))
	for sales_order in {r.sales_order for r in doc.items if r.get("sales_order")}:
		check_nothing_left_store(sales_order)


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------


def payment_entry_before_cancel(doc, method=None):
	if _forced(doc):
		return
	from delivery_management.transit import cash

	drivers = _drivers_account(doc.company)
	if drivers in (doc.paid_to, doc.paid_from) \
			and not frappe.db.exists(cash.CASH, {"payment_entry": doc.name}):
		frappe.throw(_("The office already received this cash from the driver; the payment cannot be cancelled. "
			"Correct it with a new entry."), title=_("Cash handed over"))
	for ref in doc.references:
		if ref.reference_doctype == SI and frappe.db.get_value(SI, ref.reference_name, "is_return"):
			frappe.throw(_("{0} paid back the credit of {1}; it cannot be cancelled on its own.").format(
				doc.name, ref.reference_name), title=_("Made by a return"))


def journal_entry_before_cancel(doc, method=None):
	if _forced(doc):
		return
	if frappe.db.exists("Order Log", {"event": "Cash handed over", "reference_doctype": "Journal Entry",
			"reference_name": doc.name}):
		frappe.throw(_("{0} records driver cash handed over to the office; it cannot be cancelled.").format(doc.name),
			title=_("Cash handed over"))


def _drivers_account(company: str) -> str | None:
	from delivery_management.transit.cash import ACCOUNT_NAME

	return frappe.db.get_value("Account", {"account_name": ACCOUNT_NAME, "company": company, "is_group": 0})
