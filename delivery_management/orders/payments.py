"""Customer money outside a sale: a payment on a sale that is still owed.

* ``collect``: the customer pays (part of) a sale still owed (an unpaid Order's invoice,
  ``orders.service``). A Payment Entry: from the POS its Reference No is the cashier's shift,
  so the shift closing counts it; on delivery (Delivery Schedule page) it is the Delivery Note.
* A return's credit is paid by the Treasury (``treasury.service``), never at the POS.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt, nowdate

SI = "Sales Invoice"
EPSILON = 0.0005


def collect(invoice: str, amount, mode_of_payment: str, reference_no: str, remarks: str, paid_to: str | None = None):
	"""Payment Entry of ``amount`` for the invoice, at most what it still owes, into the
	mode's account (or ``paid_to``: cash a driver keeps, ``transit.cash``)."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

	amount = flt(amount, 3)
	if amount <= 0:
		frappe.throw(_("Enter an amount greater than zero."))
	# Under a lock, so two payments cannot both pass the check.
	outstanding = flt(frappe.db.sql("select outstanding_amount from `tabSales Invoice` where name = %s for update",
		invoice)[0][0], 3)
	if outstanding <= 0:
		frappe.throw(_("{0} is already fully paid.").format(invoice))
	if amount > outstanding + EPSILON:
		frappe.throw(_("Amount paid ({0}) cannot be greater than the outstanding amount ({1}).").format(
			amount, outstanding))
	pe = get_payment_entry(SI, invoice, party_amount=amount)
	pe.mode_of_payment = mode_of_payment
	pe.paid_to = paid_to or get_bank_cash_account(mode_of_payment, pe.company)["account"]
	pe.paid_to_account_currency = frappe.get_cached_value("Account", pe.paid_to, "account_currency")
	pe.paid_amount = pe.received_amount = amount
	for ref in pe.references:
		ref.allocated_amount = amount if ref.reference_name == invoice else 0
	pe.update({"reference_no": reference_no, "reference_date": nowdate(), "remarks": remarks})
	pe.flags.ignore_permissions = True
	pe.insert()
	pe.submit()
	return pe


def open_credit_notes(customer: str, company: str, lock: bool = False) -> list:
	"""Returns of the customer whose value was not refunded or used yet, oldest first."""
	return frappe.db.sql(
		f"""select name, -outstanding_amount as credit from `tabSales Invoice`
		where customer = %s and company = %s and docstatus = 1 and is_return = 1 and outstanding_amount < 0
		order by posting_date, creation {"for update" if lock else ""}""",
		(customer, company),
		as_dict=True,
	)


def available_credit(customer: str, company: str) -> list[dict]:
	"""POS Awesome's Customer Credit. A return's credit is never spent on a new sale (no
	exchange): the Treasury pays it. Only advances (unallocated payments) are offered."""
	from posawesome.posawesome.api.payments import get_available_credit

	return [r for r in get_available_credit(customer, company) if r["type"] != "Invoice"]
