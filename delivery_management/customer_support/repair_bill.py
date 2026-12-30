"""The customer pays for a TV repair (never for an AC, never under warranty).

* **Workshop finishes the repair** (``flow.finish_repair``) as *Repaired*: a Sales Invoice
  to the customer for the **cost** of the repair (spare parts + Repair Cost), one
  non-stock line "TV Repair" (the parts already left stock with their Spare Part Request)
  into **Repair Income**, no VAT. It is submitted and unpaid: the ticket keeps it
  (``sm_repair_invoice``).
* **Driver, on the return trip** (Delivery Schedule, Maintenance tab): he takes the money
  like on a normal order (``collect``): cash stays with him (Cash With Drivers) until the
  office receives it, other modes go to their account. If the customer does not pay he
  still hands the item over: the invoice stays as the customer's debt.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt, now_datetime
from frappe.utils import get_fullname

from delivery_management.customer_support import tickets as t

ITEM = "TV Repair"
INCOME_NAME = "Repair Income"
INCOME_NUMBER = "4120"


def is_billed(ticket) -> bool:
	"""A TV (not AC), repaired, out of warranty, that cost something."""
	from delivery_management.slots.cart import is_ac_item

	return bool(ticket.get("customer")) and ticket.get("sm_repair_result") == "Repaired" \
		and not t.under_warranty(ticket) and flt(ticket.get("sm_total_cost")) > 0 \
		and not (ticket.get("sm_item_code") and is_ac_item(ticket.sm_item_code))


def income_account(company: str) -> str:
	account = frappe.db.get_value("Account", {"account_name": INCOME_NAME, "company": company, "is_group": 0})
	if not account:
		frappe.throw(_("The {0} account of {1} is missing. Run bench migrate to create it.").format(INCOME_NAME, company))
	return account


def make_invoice(ticket) -> str | None:
	"""Called by ``finish_repair``: the repair invoice, when the customer pays for it."""
	if ticket.get("sm_repair_invoice") or not is_billed(ticket):
		return None
	from delivery_management.api.drivers import _with_full_rights

	with _with_full_rights():
		name = _invoice(ticket, t.company_of(ticket))
	ticket.sm_repair_invoice = name
	return name


def _price_list(currency: str) -> str | None:
	"""An enabled selling price list in the company's currency (never a foreign one)."""
	default = frappe.db.get_single_value("Selling Settings", "selling_price_list")
	if default and frappe.db.get_value("Price List", default, ["currency", "enabled"]) == (currency, 1):
		return default
	return frappe.db.get_value("Price List", {"selling": 1, "enabled": 1, "currency": currency}, "name")


def _invoice(ticket, company: str) -> str:
	# Always the company's own currency at rate 1: the cost is in that currency, and the
	# customer's debt and the driver's collection are too (a foreign price list made it 7 EGP = 0.05 BHD).
	currency = frappe.get_cached_value("Company", company, "default_currency")
	si = frappe.get_doc({
		"doctype": "Sales Invoice", "customer": ticket.customer, "company": company,
		"currency": currency, "conversion_rate": 1, "selling_price_list": _price_list(currency),
		"price_list_currency": currency, "plc_conversion_rate": 1, "ignore_pricing_rule": 1,
		"posting_date": frappe.utils.nowdate(), "due_date": frappe.utils.nowdate(),
		"dm_support_ticket": ticket.name, "update_stock": 0,
		"remarks": _("Repair of {0} (support ticket {1})").format(ticket.sm_item_code or "", ticket.name),
		"items": [{
			"item_code": ITEM, "qty": 1, "rate": flt(ticket.sm_total_cost), "income_account": income_account(company),
			"description": _("Repair of {0}, ticket {1}: spare parts {2} + repair {3}").format(
				ticket.sm_item_code or "", ticket.name, flt(ticket.get("sm_parts_cost")), flt(ticket.get("sm_repair_cost"))),
		}],
	})
	si.flags.dm_no_tax = True  # no VAT on repairs for now
	si.flags.ignore_permissions = True
	si.insert()
	if si.currency != currency or flt(si.conversion_rate) != 1 or flt(si.grand_total) != flt(ticket.sm_total_cost):
		frappe.throw(_("The repair invoice must be {0} {1}, it came out {2} {3}.").format(
			flt(ticket.sm_total_cost), currency, flt(si.grand_total), si.currency))
	si.submit()
	return si.name


def summary(ticket) -> dict | None:
	"""What the customer owes for the repair, for the ticket window."""
	name = ticket.get("sm_repair_invoice")
	if not name:
		return None
	row = frappe.db.get_value("Sales Invoice", name, ["grand_total", "outstanding_amount", "company", "docstatus"], as_dict=True)
	if not row or row.docstatus != 1:
		return None
	from delivery_management.api.drivers import modes_of_payment

	return {"invoice": name, "total": flt(row.grand_total), "outstanding": flt(row.outstanding_amount),
		"modes_of_payment": modes_of_payment(row.company)}


def collect(ticket, amount, mode_of_payment: str) -> dict:
	"""The driver takes the repair money at the door (as ``api.drivers.record_payment``)."""
	from delivery_management.orders import payments
	from delivery_management.transit import cash

	invoice = ticket.get("sm_repair_invoice")
	if not invoice:
		frappe.throw(_("This repair has nothing to pay."))
	if not mode_of_payment:
		frappe.throw(_("Choose how the customer pays."))
	from delivery_management.api.drivers import _with_full_rights

	driver = ticket.sm_driver
	held = bool(driver) and cash.is_cash(mode_of_payment)
	company = frappe.db.get_value("Sales Invoice", invoice, "company")
	# A driver has no desk rights on invoices; his access to this ticket was checked by the caller.
	with _with_full_rights() as user:
		pe = payments.collect(invoice, amount, mode_of_payment, ticket.name,
			_("Repair paid on the return of ticket {0}, taken by {1}").format(ticket.name, user),
			paid_to=cash.drivers_account(company) if held else None)
		frappe.db.set_value("Payment Entry", pe.name, {"owner": user, "modified_by": user}, update_modified=False)
		if held:
			frappe.get_doc({
				"doctype": "Driver Cash", "driver": driver, "driver_name": get_fullname(driver),
				"amount": flt(pe.paid_amount), "currency": pe.paid_to_account_currency, "collected_at": now_datetime(),
				"support_ticket": ticket.name, "sales_invoice": invoice, "customer": ticket.customer,
				"customer_name": frappe.db.get_value("Customer", ticket.customer, "customer_name"),
				"company": company, "mode_of_payment": mode_of_payment, "payment_entry": pe.name,
			}).insert(ignore_permissions=True)
	t.add_note(ticket, _("Repair paid: {0} by {1}").format(flt(pe.paid_amount), mode_of_payment))
	return {"payment_entry": pe.name, "held_by_driver": held}


def ensure_setup():
	"""``after_migrate``: the non-stock item "TV Repair" and a Repair Income account
	(4120, under Direct Income) in each company."""
	# A new site has no "Nos" until the setup wizard is done; the next migrate adds the item.
	if not frappe.db.exists("Item", ITEM) and frappe.db.exists("UOM", "Nos"):
		group = "Services" if frappe.db.exists("Item Group", "Services") else \
			frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["in", ["", None]]})
		frappe.get_doc({"doctype": "Item", "item_code": ITEM, "item_name": ITEM, "item_group": group,
			"stock_uom": "Nos", "is_stock_item": 0, "include_item_in_manufacturing": 0,
			"description": "Repair of a customer's TV (support tickets)."}).insert(ignore_permissions=True)
	for company in frappe.get_all("Company", pluck="name"):
		if frappe.db.exists("Account", {"account_name": INCOME_NAME, "company": company}):
			continue
		parent = frappe.db.get_value("Account", {"account_name": "Direct Income", "company": company, "is_group": 1})
		if not parent:
			continue
		number = INCOME_NUMBER if not frappe.db.exists("Account",
			{"account_number": INCOME_NUMBER, "company": company}) else None
		frappe.get_doc({"doctype": "Account", "account_name": INCOME_NAME, "account_number": number,
			"parent_account": parent, "company": company, "account_type": "Income Account"}).insert(ignore_permissions=True)
