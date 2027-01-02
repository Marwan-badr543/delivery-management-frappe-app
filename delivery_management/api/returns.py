"""Endpoints of the POS Return screen (``public/js/pos_returns.bundle.js``).

The cashier must be a user of the POS Profile; the documents are then made for them:
a return by ``returns.service`` (Credit Note, Return Delivery Note), a customer's
payment by ``orders.payments`` (Payment Entry in the cashier's shift).
"""

import json

import frappe
from frappe import _
from frappe.utils import flt

from delivery_management.orders import payments
from delivery_management.orders.service import quiet_messages
from delivery_management.returns import service

# A sale the return screen can open.
_RETURNABLE = "si.is_return = 0 and si.docstatus = 1"


def _profile(pos_profile):
	if not frappe.has_permission("Sales Invoice", "create"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	doc = frappe.get_cached_doc("POS Profile", pos_profile)
	if frappe.session.user != "Administrator" and not any(
			row.user == frappe.session.user for row in doc.applicable_for_users):
		frappe.throw(_("You are not a user of POS Profile {0}.").format(pos_profile), frappe.PermissionError)
	return doc


@frappe.whitelist()
def search_sales(pos_profile, query=""):
	"""The latest sales matching an invoice / order number, customer name or mobile."""
	profile = _profile(pos_profile)
	query = (query or "").strip()
	like = f"{query}%"
	# Each match from an index, from the start of the text: invoice number, order number
	# (Sales Invoice Item), or a customer found by name / mobile. Not a scan of every sale.
	match = """and si.name in (
				select name from `tabSales Invoice` where name like %(q)s
				union select parent from `tabSales Invoice Item` where sales_order like %(q)s
				union select s.name from `tabSales Invoice` s where s.customer in (select c.name from `tabCustomer` c
					where c.name like %(q)s or c.customer_name like %(q)s or c.mobile_no like %(q)s))""" if query else ""
	return frappe.db.sql(
		f"""select si.name, si.docstatus, si.customer, si.customer_name, si.contact_mobile, si.posting_date,
			si.rounded_total, si.grand_total, si.currency, si.update_stock, si.outstanding_amount,
			(select soi.sales_order from `tabSales Invoice Item` soi where soi.parent = si.name
				and ifnull(soi.sales_order, '') != '' limit 1) as sales_order
		from `tabSales Invoice` si
		where {_RETURNABLE} and si.company = %(company)s {match}
		order by si.posting_date desc, si.creation desc
		limit 20""",
		{"company": profile.company, "q": like},
		as_dict=True,
	)


@frappe.whitelist()
def get_sale(pos_profile, invoice):
	profile = _profile(pos_profile)
	sale = service.get_sale(invoice)
	if sale["company"] != profile.company:
		frappe.throw(_("Invoice {0} belongs to another company.").format(invoice))
	sale["store"] = profile.warehouse  # goods come back into this branch only
	sale["modes"] = frappe.get_all("Mode of Payment", filters={"enabled": 1}, pluck="name", order_by="name")
	sale["history"] = _history(sale)
	return sale


def _history(sale) -> dict:
	"""What happened to the sale so far, for the cashier: its delivery notes (with whom, when,
	where they are now), the goods out with a driver and the credit notes already made."""
	notes = frappe.db.sql(
		"""select distinct dn.name, dn.docstatus, dn.is_return, dn.dm_delivery_status as status,
			dn.dm_delivery_type as order_type, dn.dm_driver as driver, dn.posting_date, dn.posting_time,
			coalesce(dn.dm_ac_installation_date, dn.dm_delivery_date) as work_date, dn.dm_delivery_time as slot,
			dn.set_warehouse as warehouse, dn.owner, dn.creation
		from `tabDelivery Note` dn join `tabDelivery Note Item` dni on dni.parent = dn.name
		where dni.against_sales_order = %s and dn.docstatus < 2
		order by dn.creation""",
		sale["sales_order"],
		as_dict=True,
	) if sale["sales_order"] else []
	for n in notes:
		n.driver_name = frappe.utils.get_fullname(n.driver) if n.driver else None
		n.created_by = frappe.utils.get_fullname(n.owner)
		n.slot = n.slot and str(n.slot)[:5]
		n.posting_time = n.posting_time and str(n.posting_time)[:5]
		n.items = frappe.get_all("Delivery Note Item", filters={"parent": n.name},
			fields=["item_name", "qty", "serial_no"], order_by="idx")
		transit = frappe.db.get_value("Delivery Transit", n.name, ["out_at", "out_by"], as_dict=True)
		if transit:
			n.out_at, n.out_by = transit.out_at, frappe.utils.get_fullname(transit.out_by)
		for f in ("owner", "creation", "driver"):
			n.pop(f)
	credits = frappe.get_all("Sales Invoice", filters={"return_against": sale["name"], "docstatus": 1},
		fields=["name", "posting_date", "grand_total", "remarks", "owner"], order_by="creation")
	for c in credits:
		c.made_by = frappe.utils.get_fullname(c.pop("owner"))
	return {"notes": notes, "credit_notes": credits}


@frappe.whitelist(methods=["POST"])
def check_return(pos_profile, data):
	"""Before the last step: does this return need the manager's PIN, and why."""
	data = frappe._dict(json.loads(data) if isinstance(data, str) else data)
	_profile(pos_profile)
	sale = service.get_sale(data.sales_invoice)
	service._plan(sale, data.lines or [])
	return {"needs_pin": service.needs_pin(sale, data.lines or [])}


@frappe.whitelist(methods=["POST"])
def tell_driver(pos_profile, sales_order, lines, note=None):
	"""Goods on a car the customer cancels (``lines``: ``[{so_detail, qty}]``): the driver takes
	them off the note; he is told on Telegram."""
	from delivery_management.returns import recall

	_profile(pos_profile)
	return {"told": recall.tell_driver(sales_order, frappe.parse_json(lines) if isinstance(lines, str) else lines, note)}


@frappe.whitelist(methods=["POST"])
def submit_return(data):
	data = json.loads(data) if isinstance(data, str) else data
	_profile(data.get("pos_profile"))
	# ERPNext's informational pop-ups (e.g. "Credit Note is made against ...") would open a
	# desk dialog over the POS; errors still raise.
	with quiet_messages():
		return service.make_return(data)


# ---------------------------------------------------------------- customer money


@frappe.whitelist()
def search_customers(pos_profile, query=""):
	"""Customers matching a name or mobile, with their credit and what they still owe."""
	profile = _profile(pos_profile)
	like = f"{(query or '').strip()}%"  # from the start of the name / mobile
	return frappe.db.sql(
		f"""select c.name, c.customer_name, c.mobile_no,
			(select -ifnull(sum(si.outstanding_amount), 0) from `tabSales Invoice` si where si.customer = c.name
				and si.company = %(company)s and si.docstatus = 1 and si.is_return = 1 and si.outstanding_amount < 0)
				as credit,
			(select ifnull(sum(si.outstanding_amount), 0)
				from `tabSales Invoice` si where si.customer = c.name and si.company = %(company)s and {_RETURNABLE}
				and si.outstanding_amount > 0) as due
		from `tabCustomer` c
		where c.disabled = 0 and (c.name like %(q)s or c.customer_name like %(q)s or c.mobile_no like %(q)s)
		order by c.modified desc
		limit 20""",
		{"company": profile.company, "q": like},
		as_dict=True,
	)


@frappe.whitelist()
def get_customer_money(pos_profile, customer):
	"""The customer's credit (Credit Notes still open) and the sales they still owe on."""
	profile = _profile(pos_profile)
	due = frappe.db.sql(
		f"""select si.name, si.docstatus, si.posting_date, si.outstanding_amount,
			if(si.rounded_total = 0, si.grand_total, si.rounded_total) as total,
			(select soi.sales_order from `tabSales Invoice Item` soi where soi.parent = si.name
				and ifnull(soi.sales_order, '') != '' limit 1) as sales_order
		from `tabSales Invoice` si
		where si.customer = %(customer)s and si.company = %(company)s and {_RETURNABLE}
			and si.outstanding_amount > 0
		order by si.posting_date, si.creation""",
		{"customer": customer, "company": profile.company},
		as_dict=True,
	)
	return {
		"customer": customer,
		"customer_name": frappe.db.get_value("Customer", customer, "customer_name"),
		"currency": frappe.get_cached_value("Company", profile.company, "default_currency"),
		"credit": flt(sum(n.credit for n in payments.open_credit_notes(customer, profile.company)), 3),
		"due": due,
		"modes": _modes(profile),
	}


@frappe.whitelist(methods=["POST"])
def collect_payment(data):
	"""The customer pays (part of) a sale at the till: in the cashier's shift."""
	data = frappe._dict(json.loads(data) if isinstance(data, str) else data)
	profile = _profile(data.pos_profile)
	si = frappe.db.get_value("Sales Invoice", data.invoice, ["customer", "company"], as_dict=True)
	if not si or si.company != profile.company:
		frappe.throw(_("Invoice {0} is not a sale of this company.").format(data.invoice))
	return _once(data.request_id, lambda: payments.collect(data.invoice, data.amount, _mode(profile, data),
		service.open_shift(profile.name), _("Paid at the POS ({0})").format(data.notes or data.invoice)))


@frappe.whitelist()
def get_available_credit(customer, company):
	"""Replaces POS Awesome's Customer Credit (``override_whitelisted_methods``): see
	``orders.payments.available_credit``."""
	return payments.available_credit(customer, company)


def _modes(profile) -> list[str]:
	cash = profile.get("posa_cash_mode_of_payment") or "Cash"
	return list(dict.fromkeys([cash, *(row.mode_of_payment for row in profile.payments)]))


def _mode(profile, data) -> str:
	mode = data.mode_of_payment or _modes(profile)[0]
	if mode not in _modes(profile):
		frappe.throw(_("{0} is not a payment method of this POS.").format(mode))
	return mode


def _once(request_id, make) -> dict:
	"""Runs ``make`` (a Payment Entry) once per request id: a retried request (double
	click, network drop) gets the first entry back."""
	key = f"dm_pos_money:{request_id}"
	done = request_id and frappe.cache.get_value(key)
	pe = frappe.get_doc("Payment Entry", done) if done else make()
	if request_id and not done:
		frappe.db.after_commit.add(lambda: frappe.cache.set_value(key, pe.name, expires_in_sec=86400))
	return {"payment_entry": pe.name, "amount": flt(pe.paid_amount), "mode_of_payment": pe.mode_of_payment,
		"party": pe.party, "payment_type": pe.payment_type}
