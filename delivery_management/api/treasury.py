"""Treasury page API (System Manager, Accounts Manager)."""

import frappe
from frappe.utils import flt

from delivery_management.treasury import service as t


@frappe.whitelist()
def get_setup():
	t.require()
	return {"modes": t.modes(), "companies": frappe.get_all("Company", pluck="name"),
		"company": frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company"),
		"party_types": ["Customer", "Supplier", "Employee", "Shareholder"]}


@frappe.whitelist()
def get_requests(status="Pending", search=None):
	t.require()
	filters = {"status": status} if status in (t.PENDING, t.PAID, t.REJECTED) else {}
	or_filters = None
	if search:
		q = f"%{search.strip()}%"
		or_filters = {f: ["like", q] for f in ("name", "customer", "customer_name", "phone", "sales_order",
			"sales_invoice", "credit_note", "requested_by")}
	rows = frappe.get_all(t.TR, filters=filters, or_filters=or_filters, fields=["*"], order_by="creation desc",
		limit=500)
	for r in rows:
		r.requested_by_name = frappe.utils.get_fullname(r.requested_by)
		r.done_by_name = frappe.utils.get_fullname(r.done_by) if r.done_by else None
		r.order_status = frappe.db.get_value("Sales Order", r.sales_order, "status") if r.sales_order else None
		r.open_credit = -flt(frappe.db.get_value("Sales Invoice", r.credit_note, "outstanding_amount"))
		r.invoice_status = frappe.db.get_value("Sales Invoice", r.sales_invoice, "status")
		r.credit_note_status = frappe.db.get_value("Sales Invoice", r.credit_note, "status")
		r.notes_status = [{"name": n, "status": frappe.db.get_value("Delivery Note", n, "status")}
			for n in (r.return_delivery_notes or "").split("\n") if n]
		r.items = frappe.get_all("Sales Invoice Item", filters={"parent": r.credit_note},
			fields=["item_name", "qty", "amount"], order_by="idx")
	return rows


@frappe.whitelist(methods=["POST"])
def pay(name, mode_of_payment, note=None):
	return {"payment_entry": t.pay(name, mode_of_payment, note)}


@frappe.whitelist(methods=["POST"])
def reject(name, note):
	t.reject(name, note)
	return {"ok": True}


@frappe.whitelist()
def get_driver_cash(search=None, driver=None):
	t.require()
	from delivery_management.api.stock_keeper import cash_rows

	return cash_rows(search, driver)


@frappe.whitelist(methods=["POST"])
def receive_driver_cash(names):
	from delivery_management.transit import cash

	names = frappe.parse_json(names) if isinstance(names, str) else names
	return {"journal_entries": cash.receive(names)}


@frappe.whitelist(methods=["POST"])
def make_voucher(kind, company, amount, mode_of_payment, note, party_type=None, party=None, to_mode=None,
		posting_date=None, expense_account=None):
	if kind == "Expense":
		return {"journal_entry": t.make_expense(company, amount, mode_of_payment, expense_account, note, posting_date)}
	return {"payment_entry": t.make_voucher(kind, company, amount, mode_of_payment, note, party_type, party,
		to_mode, posting_date)}


@frappe.whitelist()
def get_vouchers(limit=50):
	"""The latest money movements: Payment Entries and expense Journal Entries, newest first."""
	t.require()
	limit = min(int(limit or 50), 200)
	rows = frappe.get_all("Payment Entry", filters={"docstatus": 1}, fields=["name", "posting_date", "payment_type",
		"party_type", "party", "party_name", "mode_of_payment", "paid_amount", "paid_from", "paid_to", "remarks",
		"owner", "creation"], order_by="creation desc", limit=limit)
	for r in rows:
		r.doctype = "Payment Entry"
	for je in frappe.get_all("Journal Entry", filters={"docstatus": 1, "voucher_type": "Cash Entry",
			"user_remark": ["like", t.EXPENSE_MARK + "%"]}, fields=["name", "posting_date", "total_debit", "user_remark",
			"owner", "creation"], order_by="creation desc", limit=limit):
		rows.append(frappe._dict(doctype="Journal Entry", name=je.name, posting_date=je.posting_date,
			payment_type="Expense", paid_amount=je.total_debit, remarks=je.user_remark, owner=je.owner,
			creation=je.creation))
	return sorted(rows, key=lambda r: r.creation, reverse=True)[:limit]
