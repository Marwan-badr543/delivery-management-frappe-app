"""Treasury: every payment and receipt of money, made by the System Manager or the Accounts Manager.

* **Requests**: a return whose customer is not paid in cash at the POS leaves a Credit Note with
  open credit and a **Treasury Request**. The treasury pays it (a Payment Entry from the account of
  the Mode of Payment chosen; any mode, whatever the customer paid with) or rejects it (nothing
  else changes: the credit stays open on the Credit Note).
* **Driver cash**: the cash drivers collected (``transit.cash``) is received here only.
* **Vouchers**: free Payment Vouchers (pay), Receipt Vouchers (receive) and transfers between
  money accounts, for any party.
* The money ways are the system's Modes of Payment.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt, now_datetime, nowdate

from delivery_management.control import log

TR = "Treasury Request"
SI = "Sales Invoice"
ROLES = ("System Manager", "Accounts Manager")
PENDING, PAID, REJECTED = "Pending", "Paid", "Rejected"
EXPENSE_MARK = "Treasury expense: "
SOURCES = ("POS Return", "Customer Service", "Stock Keeper", "Not Delivered")


def can_use() -> bool:
	return frappe.session.user == "Administrator" or bool(set(ROLES) & set(frappe.get_roles()))


def require() -> None:
	if not can_use():
		frappe.throw(_("Only the System Manager or the Accounts Manager can use the Treasury."), frappe.PermissionError)


def account_of(mode: str, company: str) -> str:
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

	if not mode or not frappe.db.exists("Mode of Payment", {"name": mode, "enabled": 1}):
		frappe.throw(_("Choose a Mode of Payment."))
	return get_bank_cash_account(mode, company)["account"]


def modes() -> list[str]:
	return frappe.get_all("Mode of Payment", filters={"enabled": 1}, pluck="name", order_by="name")


# ---------------------------------------------------------------------------
# Requests (made by the return flows)
# ---------------------------------------------------------------------------


def request_refund(*, source: str, credit_note: str, note: str, customer_return: str | None = None,
		return_request: str | None = None, return_notes: list[str] | None = None, requested_by: str | None = None,
		requested_mode: str | None = None) -> str | None:
	"""A request to pay the customer the open credit of ``credit_note``. None when nothing is open."""
	if source not in SOURCES:
		frappe.throw(_("Unknown request source."))
	if not (note or "").strip():
		frappe.throw(_("Write a note for the treasury."), title=_("Note needed"))
	cn = frappe.db.get_value(SI, credit_note, ["company", "currency", "customer", "return_against",
		"outstanding_amount"], as_dict=True)
	amount = flt(-flt(cn.outstanding_amount), 3)
	if amount <= 0.0005:
		return None
	si = frappe.db.get_value(SI, cn.return_against, ["name"], as_dict=True)
	sales_order = frappe.db.get_value("Sales Invoice Item", {"parent": si.name, "sales_order": ["is", "set"]},
		"sales_order")
	phone = frappe.db.get_value("Customer", cn.customer, "mobile_no")
	doc = frappe.get_doc({
		"doctype": TR, "status": PENDING, "source": source, "amount": amount, "currency": cn.currency,
"company": cn.company,"requested_by": requested_by or frappe.flags.dm_requested_by or frappe.session.user, "requested_at": now_datetime(),
		"requested_mode": requested_mode or None,
		"note": note.strip(), "customer": cn.customer, "phone": phone, "sales_order": sales_order,
		"sales_invoice": si.name, "credit_note": credit_note, "customer_return": customer_return,
		"return_request": return_request, "return_delivery_notes": "\n".join(return_notes or []) or None,
	})
	doc.insert(ignore_permissions=True)
	log.add("Treasury request", sales_order=sales_order, sales_invoice=si.name, amount=amount,
		reference=(TR, doc.name), note=note)
	return doc.name


def pay(name: str, mode: str, note: str | None = None) -> str:
	"""Pay a request in full from the Mode of Payment's account."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	require()
	req = _lock(name)
	open_credit = flt(-flt(frappe.db.get_value(SI, req.credit_note, "outstanding_amount")), 3)
	if open_credit + 0.0005 < flt(req.amount):
		frappe.throw(_("The Credit Note {0} has only {1} open now (the credit was used). Reject this request.")
			.format(req.credit_note, open_credit))
	amount = flt(req.amount, 3)
	pe = get_payment_entry(SI, req.credit_note)
	pe.set("references", [])
	pe.append("references", {"reference_doctype": SI, "reference_name": req.credit_note, "allocated_amount": -amount})
	pe.mode_of_payment = mode
	pe.paid_from = account_of(mode, req.company)
	pe.paid_from_account_currency = frappe.get_cached_value("Account", pe.paid_from, "account_currency")
	pe.paid_amount = pe.received_amount = amount
	pe.update({"reference_no": req.name, "reference_date": nowdate(),
		"remarks": _("Refund of {0} ({1}): {2}").format(req.name, req.sales_invoice, req.note)})
	pe.flags.ignore_permissions = True
	pe.insert()
	pe.submit()
	req.db_set({"status": PAID, "mode_of_payment": mode, "paid_from": pe.paid_from, "payment_entry": pe.name,
		"done_by": frappe.session.user, "done_at": now_datetime(), "done_note": note})
	return pe.name  # the Payment Entry hook logs the "Refund" on the order


def reject(name: str, note: str) -> None:
	require()
	if not (note or "").strip():
		frappe.throw(_("Write why it is rejected."))
	req = _lock(name)
	req.db_set({"status": REJECTED, "done_by": frappe.session.user, "done_at": now_datetime(), "done_note": note})


def _lock(name: str):
	frappe.db.sql(f"select name from `tab{TR}` where name = %s for update", name)
	req = frappe.get_doc(TR, name)
	if req.status != PENDING:
		frappe.throw(_("{0} is already {1}.").format(name, req.status), title=_("Done already"))
	return req


# ---------------------------------------------------------------------------
# Vouchers
# ---------------------------------------------------------------------------


def make_voucher(kind: str, company: str, amount, mode: str, note: str, party_type: str | None = None,
		party: str | None = None, to_mode: str | None = None, posting_date: str | None = None) -> str:
	"""``kind``: Pay (Payment Voucher), Receive (Receipt Voucher) or Transfer (from ``mode``'s
	account to ``to_mode``'s). Pay and Receive are with a party (Customer, Supplier, Employee...)."""
	from erpnext.accounts.party import get_party_account

	require()
	amount = flt(amount, 3)
	if amount <= 0:
		frappe.throw(_("The amount must be more than 0."))
	if not (note or "").strip():
		frappe.throw(_("Write a note."))
	account = account_of(mode, company)
	pe = frappe.new_doc("Payment Entry")
	pe.update({"company": company, "posting_date": posting_date or nowdate(), "mode_of_payment": mode,
		"paid_amount": amount, "received_amount": amount, "remarks": note.strip(), "reference_no": note.strip()[:140],
		"reference_date": posting_date or nowdate()})
	if kind == "Transfer":
		to_account = account_of(to_mode, company)
		if to_account == account:
			frappe.throw(_("Choose two different money accounts."))
		pe.update({"payment_type": "Internal Transfer", "paid_from": account, "paid_to": to_account})
	elif kind in ("Pay", "Receive"):
		if not (party_type and party):
			frappe.throw(_("Choose who is paid or who pays."))
		party_account = get_party_account(party_type, party, company)
		pe.update({"payment_type": kind, "party_type": party_type, "party": party})
		if kind == "Pay":
			pe.update({"paid_from": account, "paid_to": party_account})
		else:
			pe.update({"paid_from": party_account, "paid_to": account})
	else:
		frappe.throw(_("Unknown voucher."))
	pe.paid_from_account_currency = frappe.get_cached_value("Account", pe.paid_from, "account_currency")
	pe.paid_to_account_currency = frappe.get_cached_value("Account", pe.paid_to, "account_currency")
	pe.setup_party_account_field()
	pe.set_missing_values()
	pe.flags.ignore_permissions = True
	pe.insert()
	pe.submit()
	return pe.name


def make_expense(company: str, amount, mode: str, expense_account: str, note: str, posting_date: str | None = None) -> str:
	"""An expense paid from a money account: a Journal Entry (expense account ← the mode's account)."""
	require()
	amount = flt(amount, 3)
	if amount <= 0:
		frappe.throw(_("The amount must be more than 0."))
	if not (note or "").strip():
		frappe.throw(_("Write a note."))
	acc = frappe.db.get_value("Account", expense_account, ["company", "root_type", "is_group"], as_dict=True)
	if not acc or acc.company != company or acc.is_group or acc.root_type != "Expense":
		frappe.throw(_("Choose an expense account of {0}.").format(company))
	je = frappe.get_doc({
		"doctype": "Journal Entry", "voucher_type": "Cash Entry", "company": company,
		"posting_date": posting_date or nowdate(), "user_remark": EXPENSE_MARK + note.strip(),
		"accounts": [
			{"account": expense_account, "debit_in_account_currency": amount},
			{"account": account_of(mode, company), "credit_in_account_currency": amount},
		],
	})
	je.flags.ignore_permissions = True
	je.insert()
	je.submit()
	return je.name
