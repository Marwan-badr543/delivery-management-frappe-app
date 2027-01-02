"""``after_migrate``: the money ways (Modes of Payment) Cash, Bank, Benefit and Floos, with their
accounts, so a fresh site has them. The Treasury and the returns offer every enabled Mode of Payment.

What exists is kept as it is (names match without case);
only what is missing is made:
* the Mode of Payment;
* for each company with no account on it: Cash → the company's cash account; the others →
  a ledger "<Mode> - <abbr>" under the company's bank group (made if missing).
"""

from __future__ import annotations

import frappe

MODES = (("Cash", "Cash"), ("Bank", "Bank"), ("Benefit", "Bank"), ("Floos", "Bank"))


def ensure_refund_modes() -> None:
	companies = frappe.get_all("Company", fields=["name", "abbr", "default_cash_account"])
	for mode, kind in MODES:
		name = frappe.db.get_value("Mode of Payment", mode)  # the collation ignores case
		if not name:
			name = frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": mode, "type": kind,
				"enabled": 1}).insert(ignore_permissions=True).name
		doc = frappe.get_doc("Mode of Payment", name)
		have = {row.company for row in doc.accounts}
		added = False
		for company in companies:
			if company.name in have:
				continue
			account = _account(company, mode, kind)
			if account:
				doc.append("accounts", {"company": company.name, "default_account": account})
				added = True
		if added:
			doc.save(ignore_permissions=True)


def _account(company, mode: str, kind: str) -> str | None:
	if kind == "Cash":
		return company.default_cash_account or frappe.db.get_value("Account", {"company": company.name,
			"account_type": "Cash", "is_group": 0, "account_name": "Cash"})
	found = frappe.db.get_value("Account", {"company": company.name, "account_name": mode, "is_group": 0})
	if found:
		return found
	parent = frappe.db.get_value("Account", {"company": company.name, "account_type": "Bank", "is_group": 1},
		order_by="lft") or frappe.db.get_value("Account", {"company": company.name, "account_name": "Bank Accounts",
		"is_group": 1})
	if not parent:
		return None
	return frappe.get_doc({"doctype": "Account", "account_name": mode, "parent_account": parent,
		"company": company.name, "account_type": "Bank", "is_group": 0}).insert(ignore_permissions=True).name


def remove_old_page() -> None:
	"""The Return Requests page was replaced by the Returns tab of Support Tickets."""
	# Straight from the tables: delete_doc refuses Pages outside developer mode (production sites).
	if frappe.db.exists("Page", "return-requests"):
		frappe.db.delete("Has Role", {"parenttype": "Page", "parent": "return-requests"})
		frappe.db.delete("Page", {"name": "return-requests"})
