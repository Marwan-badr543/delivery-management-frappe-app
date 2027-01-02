"""Customer returns and exchanges, made by the cashier from the POS.

One call does everything a return needs, in one transaction:

* **Stock comes back the way it left.** A branch sale (the invoice moved the stock) gets a
  Credit Note *with stock* into the receiving store. A delivery Order gets a Return
  Delivery Note for the goods the customer brings back (from the Delivery Notes they
  left on, at the cost they left with), and its draft Delivery Note loses the goods that
  never left (cancelled).
* **Money:** a Credit Note for the returned and cancelled lines (no stock for an Order).
  It first clears what the customer still owes on the sale; the rest is the customer's:
  refunded in cash on the Credit Note itself (a negative cash payment in the cashier's
  shift, so the closing counts it once) or kept as credit, which POS Awesome offers as
  Customer Credit on the next sale (exchange). An unpaid Order's invoice is owed in full,
  so its Credit Note only clears the debt.
* **The Sales Order is never cancelled; its lines are not to deliver any more.** The
  order line's ``returned_qty`` is what the customer gave back for good: the goods of
  the Return Delivery Notes made here ("Customer Return") and the goods cancelled
  before delivery (``dm_cancelled_qty``). With Selling Settings "Don't Reserve Sales
  Order Qty on Sales Return" (set by the app) the store stops reserving both.
* **Goods the driver brings back** are never returned on a Delivery Note: the note is a
  draft until it is installed (``transit.service``). Goods taken off it are cancelled on
  the order and credited (``cancel_not_installed``); a note that comes back whole is sent
  again later.
* **The order closes when it is done** (``settle_order``): nothing left to deliver,
  every Delivery Note of it delivered (or returned whole), and its invoices paid. Its
  delivery / AC bookings not used are freed as soon as nothing is left to deliver.
* **TV accounts** of the TVs given back are deleted (``orders.tv_accounts``).

Everything is recorded on a **Customer Return** that links the documents made.
"""

from __future__ import annotations

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime, nowdate, time_diff_in_hours

from delivery_management.control import log
from delivery_management.drivers import assignment as asg
from delivery_management.drivers.delivery_note import ON_THE_WAY, sales_order_of
from delivery_management.orders import reservation, tv_accounts
from delivery_management.slots.cart import profile_cart

CR = "Customer Return"
SI = "Sales Invoice"
SOI = "Sales Order Item"
DN = "Delivery Note"
SRE = "Stock Reservation Entry"
EPSILON = 1e-6
EPSILON_MONEY = 0.0005
PIN_FREE_HOURS = 48  # a return of Small Items within this needs no PIN


# ---------------------------------------------------------------------------
# What can be returned
# ---------------------------------------------------------------------------


def get_sale(invoice: str, lock: bool = False, exclude_request: str | None = None) -> dict:
	"""The sale as the return screen shows it: each line with what can still be given
	back (``max_return``: with the customer) or cancelled (``max_cancel``: never left
	the store), and the serials still with the customer."""
	si = frappe.get_doc(SI, invoice)
	_check_returnable(si)
	if lock:
		# Read fresh after the invoice lock: a plain read could show the sale as it was before
		# another cashier's return of it was saved.
		si.outstanding_amount = frappe.db.sql("select outstanding_amount from `tabSales Invoice` where name = %s "
			"for update", si.name)[0][0]
	credited = _credited_qty(si.name, lock)
	so_items = _sales_order_items(si, lock)
	held = held_by_requests(si.name, exclude_request, lock)
	# What one unit is worth with tax and invoice discount, to show the money on screen.
	ratio = flt(si.rounded_total or si.grand_total) / flt(si.net_total) if flt(si.net_total) else 1
	lines = []
	for row in si.items:
		open_qty = flt(row.qty) - credited.get(row.name, 0)
		soi = so_items.get(row.so_detail)
		if soi:
			with_customer = max(flt(soi.delivered_qty), 0)
			# Goods out with a driver are not in the store to cancel: they come back first.
			not_delivered = max(flt(soi.qty) - flt(soi.delivered_qty) - flt(soi.returned_qty) - out_qty(row.so_detail), 0)
			max_return, max_cancel = min(open_qty, with_customer), min(open_qty, not_delivered)
			delivered = _delivered_rows(row.so_detail)
			parts = _bundle_parts(row.item_code)
			source = (_packed_rows([r.name for r in delivered]) if parts else delivered) if (parts or soi.has_serial_no) else []
			serials = _serials_out(source, delivered) if source else []
		else:
			max_return, max_cancel = (open_qty if cint(si.update_stock) else 0), 0
			parts = _bundle_parts(row.item_code)
			source = _packed_rows([row.name], "Sales Invoice") if parts else ([row] if _has_serial(row.item_code) else [])
			serials = _serials_out(source, [frappe._dict(parent=si.name)]) if source else []
		# A unit refused by the stock keeper waits in a customer store until it is given back:
		# not returnable meanwhile (it is not with the customer).
		if source:
			per = sum(q for c, q in parts.items() if _has_serial(c)) if parts else 1
			parked = len(_in_customer_stores([s for r in source for s in _row_serials(r)]))
			max_return -= -(-parked // max(int(per), 1))
		# Units on an open pickup (Return Request) wait for the driver: not returnable twice.
		on_request = held.get(row.name)
		if on_request:
			max_return -= on_request["qty"]
			serials = [sn for sn in serials if sn not in on_request["serials"]]
		lines.append({
			"si_detail": row.name, "so_detail": row.so_detail, "item_code": row.item_code,
			"item_name": row.item_name, "uom": row.uom, "conversion_factor": flt(row.conversion_factor) or 1,
			"qty": flt(row.qty), "rate": flt(row.net_rate),
			"unit_value": flt(row.net_amount) / flt(row.qty) * ratio if flt(row.qty) else 0,
			"returned_before": credited.get(row.name, 0), "max_return": max(max_return, 0),
			"max_cancel": max(max_cancel, 0), "serial_nos": serials,
			"with_driver": out_qty(row.so_detail) if soi else 0,
			# A bundle comes back with the serials of each of its serialised parts (indoor + outdoor).
			"serial_parts": {c: q for c, q in parts.items() if _has_serial(c)} if parts else {},
			"serials_per_unit": sum(q for c, q in parts.items() if _has_serial(c)) if parts else 1,
		})
	return {
		"name": si.name, "customer": si.customer, "customer_name": si.customer_name,
		"posting_date": str(si.posting_date), "company": si.company, "currency": si.currency,
		"grand_total": flt(si.rounded_total or si.grand_total),
		"outstanding_amount": flt(si.outstanding_amount),
		"is_order": bool(so_items), "update_stock": cint(si.update_stock),
		"sales_order": next((s.parent for s in so_items.values()), None), "lines": lines,
	}


OPEN_REQUESTS = ("New", "Booked", "Assigned", "Collected")  # until the stock keeper decides


def held_by_requests(invoice: str, exclude: str | None = None, lock: bool = False) -> dict:
	"""``{invoice row: {qty, serials}}`` on open Return Requests of the sale."""
	if not frappe.db.table_exists("Return Request"):
		return {}
	rows = frappe.db.sql("""select i.si_detail, i.qty, i.serial_nos from `tabReturn Request Item` i
		join `tabReturn Request` r on r.name = i.parent
		where r.sales_invoice = %s and r.status in %s and r.name != %s""" + (" lock in share mode" if lock else ""),
		(invoice, OPEN_REQUESTS, exclude or ""), as_dict=True)
	held: dict = {}
	for r in rows:
		h = held.setdefault(r.si_detail, {"qty": 0, "serials": set()})
		h["qty"] += flt(r.qty)
		h["serials"].update((r.serial_nos or "").split())
	return held


def _check_returnable(si) -> None:
	if si.docstatus != 1:
		frappe.throw(_("Invoice {0} is not submitted.").format(si.name))
	if cint(si.is_return):
		frappe.throw(_("{0} is already a return; open the original sale instead.").format(si.name))


def _credited_qty(invoice: str, lock: bool = False) -> dict[str, float]:
	"""``{original invoice row: qty already credited}`` by submitted Credit Notes."""
	rows = frappe.db.sql(
		"""select item.sales_invoice_item, sum(-item.qty) as qty
		from `tabSales Invoice Item` item join `tabSales Invoice` cn on cn.name = item.parent
		where cn.docstatus = 1 and cn.is_return = 1 and cn.return_against = %s
		group by item.sales_invoice_item""" + (" lock in share mode" if lock else ""),
		invoice,
		as_dict=True,
	)
	return {r.sales_invoice_item: flt(r.qty) for r in rows}


def _sales_order_items(si, lock: bool = False) -> dict:
	details = [r.so_detail for r in si.items if r.get("so_detail")]
	if not details:
		return {}
	rows = frappe.db.sql(
		"""select soi.name, soi.parent, soi.item_code, soi.qty, soi.delivered_qty, soi.returned_qty,
			soi.conversion_factor, item.has_serial_no
		from `tabSales Order Item` soi join `tabItem` item on item.name = soi.item_code
		where soi.name in %(names)s""" + (" for update" if lock else ""),
		{"names": tuple(details)},
		as_dict=True,
	)
	return {r.name: r for r in rows}


def _has_serial(item_code: str) -> bool:
	return bool(frappe.get_cached_value("Item", item_code, "has_serial_no"))


def _row_serials(row) -> list[str]:
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
	from erpnext.stock.serial_batch_bundle import get_serial_nos as bundle_serials

	if row.get("serial_and_batch_bundle"):
		return bundle_serials(row.serial_and_batch_bundle)
	return get_serial_nos(row.get("serial_no") or "")


def _serials_out(rows, vouchers) -> list[str]:
	"""Serials sold on ``rows`` that are still with this customer: not back in a store, and their
	last movement is this sale's (``vouchers``' parents). A serial returned and sold again to
	someone else is never offered."""
	serials = list(dict.fromkeys(s for row in rows for s in _row_serials(row)))
	if not serials:
		return []
	out = set(frappe.get_all("Serial No", filters={"name": ["in", serials], "warehouse": ["is", "not set"]},
		pluck="name"))
	mine = {v.parent for v in vouchers}
	last = _last_vouchers([s for s in serials if s in out])
	return [s for s in serials if s in out and last.get(s, next(iter(mine), None)) in mine]


def _customer_stores() -> tuple:
	settings = frappe.get_cached_doc("Delivery Settings")
	return tuple(filter(None, [settings.get("support_transit_warehouse"), settings.get("support_store_warehouse"),
		settings.get("support_workshop_warehouse")])) or ("",)


def _in_customer_stores(serials: list[str]) -> list[str]:
	if not serials:
		return []
	return frappe.get_all("Serial No", filters={"name": ["in", list(set(serials))],
		"warehouse": ["in", list(_customer_stores())]}, pluck="name")


def _last_vouchers(serials: list[str]) -> dict[str, str]:
	"""``{serial: voucher of its latest stock movement}``. Moves in the customer stores (a pickup
	or a support ticket holding the customer's own unit, at zero value) are not ours: skipped."""
	if not serials:
		return {}
	customer_stores = _customer_stores()
	rows = frappe.db.sql("""select sbe.serial_no, sbb.voucher_no from `tabSerial and Batch Entry` sbe
		join `tabSerial and Batch Bundle` sbb on sbb.name = sbe.parent
		where sbe.serial_no in %s and sbb.docstatus = 1 and sbb.is_cancelled = 0
		and ifnull(sbb.warehouse, '') not in %s
		order by sbb.posting_datetime, sbb.creation""", (tuple(serials), customer_stores), as_dict=True)
	return {r.serial_no: r.voucher_no for r in rows}


def _bundle_parts(item_code: str) -> dict[str, float]:
	"""``{component: qty per bundle}`` of an active Product Bundle, else ``{}``."""
	if not frappe.db.exists("Product Bundle", {"new_item_code": item_code, "disabled": 0}):
		return {}
	name = frappe.db.get_value("Product Bundle", {"new_item_code": item_code, "disabled": 0}, "name")
	parts: dict[str, float] = {}
	for c in frappe.get_all("Product Bundle Item", filters={"parent": name, "parenttype": "Product Bundle"},
			fields=["item_code", "qty"]):
		parts[c.item_code] = parts.get(c.item_code, 0) + flt(c.qty)
	return parts


def _packed_rows(parent_details: list[str], parenttype: str = DN) -> list:
	"""Packed Item rows (bundle parts) of the given document rows, with their serials."""
	if not parent_details:
		return []
	return frappe.db.sql("""select name, parent, parent_detail_docname, item_code, qty, serial_no,
		serial_and_batch_bundle from `tabPacked Item` where parenttype = %s and parent_detail_docname in %s""",
		(parenttype, tuple(parent_details)), as_dict=True)


def _delivered_rows(so_detail: str) -> list:
	"""Submitted (not return) Delivery Note rows of an order line, oldest first."""
	return frappe.db.sql(
		"""select dni.name, dni.parent, dni.qty, dni.serial_no, dni.serial_and_batch_bundle
		from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
		where dn.docstatus = 1 and dn.is_return = 0 and dni.so_detail = %s
		order by dn.posting_date, dn.creation""",
		so_detail,
		as_dict=True,
	)


def out_qty(so_detail: str) -> float:
	"""Quantity of an order line out of the store with a driver (draft notes sent out)."""
	return flt(frappe.db.sql(
		"""select ifnull(sum(dni.qty), 0) from `tabDelivery Note Item` dni
		join `tabDelivery Note` dn on dn.name = dni.parent
		where dn.docstatus = 0 and dn.is_return = 0 and ifnull(dn.dm_delivery_status, '') != ''
		and dni.so_detail = %s""",
		so_detail,
	)[0][0])


# ---------------------------------------------------------------------------
# The return
# ---------------------------------------------------------------------------


def needs_pin(sale: dict, lines: list) -> list[str]:
	"""Why the return needs the manager's PIN; empty when the cashier may do it alone: only
	Small Items, on a sale made less than 48 hours ago."""
	why = []
	created = frappe.db.get_value(SI, sale["name"], "creation")
	if time_diff_in_hours(now_datetime(), created) > PIN_FREE_HOURS:
		why.append(_("the sale is more than {0} hours old").format(PIN_FREE_HOURS))
	by_detail = {line["si_detail"]: line for line in sale["lines"]}
	big = [by_detail[r["si_detail"]]["item_name"] for r in lines
		if r.get("si_detail") in by_detail and (flt(r.get("returned_qty")) or flt(r.get("cancelled_qty")))
		and not frappe.get_cached_value("Item", by_detail[r["si_detail"]]["item_code"], "dm_small_item")]
	if big:
		why.append(_("not small items: {0}").format(", ".join(dict.fromkeys(big))))
	return why


def check_pin(profile: str, pin: str | None) -> None:
	from frappe.utils.password import get_decrypted_password

	right = get_decrypted_password("POS Profile", profile, "dm_return_pin", raise_exception=False)
	if not right:
		frappe.throw(_("No return PIN is set on POS Profile {0}. Ask the manager to set it.").format(profile),
			title=_("PIN needed"))
	if (pin or "").strip() != right:
		frappe.throw(_("Wrong PIN."), title=_("PIN needed"))


def make_return(data: dict, source: str = "POS Return") -> dict:
	"""``data``: ``sales_invoice``, ``pos_profile`` (POS only), ``lines`` (``si_detail``,
	``returned_qty``, ``cancelled_qty``, ``serial_nos``), ``refund_way`` (``cash``: from the
	cashier's drawer, in the shift; ``treasury``: a Treasury Request pays it), ``treasury_note``,
	``pin`` (the POS Profile's PIN when ``needs_pin``), ``reason``, ``notes``, ``request_id``
	(a retried request returns the first result).

	``source`` "Customer Service": a cancel of goods not delivered yet, from the support page:
	no POS, no PIN, no drawer; the money (if paid) goes to the treasury."""
	data = frappe._dict(data)
	if data.request_id and (done := frappe.db.get_value(CR, {"request_id": data.request_id})):
		return summary(done)
	pos = source == "POS Return"

	# Two cashiers (or a double click) returning from the same sale wait for each other.
	frappe.db.sql("select name from `tabSales Invoice` where name = %s for update", data.sales_invoice)
	si = frappe.get_doc(SI, data.sales_invoice)
	sale = get_sale(si.name, lock=True)
	plan = _plan(sale, data.lines or [])
	if pos:
		profile = frappe.get_cached_doc("POS Profile", data.pos_profile)
		if profile.company != si.company:
			frappe.throw(_("Invoice {0} belongs to company {1}, not to this POS ({2}).").format(
				si.name, si.company, profile.company))
		if needs_pin(sale, data.lines or []):
			check_pin(profile.name, data.pin)
		# Goods come back into the cashier's own branch store, never another branch's.
		warehouse = _receiving_warehouse(profile.warehouse, si.company)
		shift = open_shift(profile.name)
	else:
		if any(p.returned_qty for p in plan):
			frappe.throw(_("Goods the customer has are returned by a pickup (Returns tab), not cancelled here."))
		profile = frappe._dict(name=si.pos_profile, posa_cash_mode_of_payment=None, warehouse=None)
		warehouse, shift = None, None
		if cint(si.update_stock):
			frappe.throw(_("{0} is a branch sale: the customer returns it at a branch.").format(si.name))
	cash = pos and data.refund_way == "cash"
	if not cash and not (data.treasury_note or "").strip() and flt(sale["outstanding_amount"]) < flt(sale["grand_total"]):
		frappe.throw(_("Write a note for the treasury."), title=_("Note needed"))

	# The Credit Note is drafted first: it checks the refund before any stock moves.
	owed = sale["outstanding_amount"]
	cn = _credit_note(si, plan, warehouse, shift, profile, None if cash else 0, owed)
	accounts = tv_accounts.remove_from_sale(si.name, sale["sales_order"], tv_accounts.tv_units(
		[{"item_code": p.item_code, "qty": p.returned_qty + p.cancelled_qty, "conversion_factor": p.conversion_factor}
			for p in plan]))
	return_notes = []
	if not cint(si.update_stock):
		return_notes = _return_delivered(plan, warehouse) if warehouse else []
		# A note left with no goods is deleted: its delivery charge is refunded too, on the same
		# Credit Note (one refund: the drawer or one Treasury Request).
		extra = _leftover_plan(si, _cancel_undelivered(plan))
		if extra:
			frappe.delete_doc(SI, cn.name, force=1, ignore_permissions=True)
			plan = plan + extra
			cn = _credit_note(si, plan, warehouse, shift, profile, None if cash else 0, owed)
	cn.submit()
	_clear_debt(si.name, cn.name)
	value = -flt(cn.rounded_total or cn.grand_total)
	cleared = owed - max(flt(frappe.db.get_value(SI, si.name, "outstanding_amount")), 0)
	refund = -flt(cn.paid_amount)
	credit = -flt(frappe.db.get_value(SI, cn.name, "outstanding_amount"))

	if sale["sales_order"]:
		settle_order(sale["sales_order"])

	doc = frappe.get_doc({
		"doctype": CR, "sales_invoice": si.name, "sales_order": sale["sales_order"], "customer": si.customer,
		"posting_date": nowdate(), "company": si.company, "currency": si.currency, "pos_profile": profile.name,
		"pos_opening_shift": shift, "warehouse": warehouse, "reason": data.reason, "notes": data.notes,
		"return_amount": value, "cleared_amount": cleared,
		"refunded_amount": refund, "mode_of_payment": cn.payments[0].mode_of_payment if refund else None,
		"credit_amount": max(credit, 0), "credit_note": cn.name,
		"return_delivery_notes": "\n".join(return_notes) or None, "tv_accounts": "\n".join(accounts) or None,
		"request_id": data.request_id or None,
		"items": [{"item_code": p.item_code, "item_name": p.item_name, "returned_qty": p.returned_qty,
			"cancelled_qty": p.cancelled_qty, "rate": p.rate, "amount": p.rate * (p.returned_qty + p.cancelled_qty),
			"serial_no": "\n".join(p.serial_nos) or None, "si_detail": p.si_detail, "so_detail": p.so_detail}
			for p in plan],
	})
	doc.insert(ignore_permissions=True)
	if credit > EPSILON_MONEY:
		from delivery_management.treasury.service import request_refund

		doc.db_set("treasury_request", request_refund(source=source, credit_note=cn.name,
			note=data.treasury_note or data.reason, customer_return=doc.name, return_notes=return_notes,
			requested_by=data.requested_by, requested_mode=data.refund_mode))
	log.add("POS return" if pos else "Order cancelled", sales_order=sale["sales_order"], sales_invoice=si.name,
		amount=value,
		items=[{"item_name": p.item_name, "qty": p.returned_qty + p.cancelled_qty, "serials": p.serial_nos} for p in plan],
		reference=(CR, doc.name), note=" · ".join(filter(None, [data.reason, data.notes, profile.get("warehouse")])))
	return summary(doc.name)


def summary(name: str) -> dict:
	doc = frappe.get_doc(CR, name)
	return {
		"name": doc.name, "customer": doc.customer, "customer_name": doc.customer_name,
		"credit_note": doc.credit_note,
		"return_delivery_notes": (doc.return_delivery_notes or "").split("\n") if doc.return_delivery_notes else [],
		"tv_accounts": (doc.tv_accounts or "").split("\n") if doc.tv_accounts else [],
		"return_amount": flt(doc.return_amount), "cleared_amount": flt(doc.cleared_amount),
		"refunded_amount": flt(doc.refunded_amount), "credit_amount": flt(doc.credit_amount),
		"currency": doc.currency, "treasury_request": doc.get("treasury_request"),
	}


def _receiving_warehouse(warehouse: str | None, company: str) -> str:
	values = warehouse and frappe.db.get_value("Warehouse", warehouse, ["company", "is_group", "disabled"], as_dict=True)
	if not values or values.company != company or values.is_group or values.disabled:
		frappe.throw(_("The POS Profile's store must be a store of {0}.").format(company))
	return warehouse


def open_shift(profile: str) -> str:
	shift = frappe.db.get_value("POS Opening Shift", {"pos_profile": profile, "user": frappe.session.user,
		"status": "Open", "docstatus": 1}, "name")
	if not shift:
		frappe.throw(_("Open a POS shift first: the money goes in the cashier's shift."), title=_("No open shift"))
	return shift


def _plan(sale: dict, lines: list) -> list:
	"""The requested lines, checked against what the sale allows."""
	by_detail = {line["si_detail"]: line for line in sale["lines"]}
	plan = []
	seen = [frappe._dict(r).si_detail for r in lines]
	if len(seen) != len(set(seen)):
		frappe.throw(_("A line is in the return twice."))
	for req in lines:
		req = frappe._dict(req)
		line = by_detail.get(req.si_detail)
		if not line:
			frappe.throw(_("That line is not on invoice {0}.").format(sale["name"]))
		returned, cancelled = flt(req.returned_qty), flt(req.cancelled_qty)
		if returned < 0 or cancelled < 0:
			frappe.throw(_("Quantities cannot be negative."))
		if not returned and not cancelled:
			continue
		label = f"{line['item_code']}: "
		if returned > line["max_return"] + EPSILON:
			frappe.throw(label + _("only {0} can be returned (sold {1}, already returned {2}).").format(
				_qty(line["max_return"]), _qty(line["qty"]), _qty(line["returned_before"])), title=_("Too many returned"))
		if cancelled > line["max_cancel"] + EPSILON:
			frappe.throw(label + _("only {0} can be cancelled (not delivered yet).").format(_qty(line["max_cancel"])),
				title=_("Too many cancelled"))
		serials = _check_serials(line, returned, req.serial_nos)
		plan.append(frappe._dict(line, returned_qty=returned, cancelled_qty=cancelled, serial_nos=serials))
	if not plan:
		frappe.throw(_("Choose at least one item to return or cancel."))
	return plan


def _qty(value: float) -> str:
	return f"{flt(value):g}"


def _check_serials(line: dict, returned: float, chosen) -> list[str]:
	if not line["serial_nos"] and not chosen:
		return []
	if isinstance(chosen, str):
		chosen = [s.strip() for s in chosen.replace(",", "\n").split("\n") if s.strip()]
	chosen = list(dict.fromkeys(chosen or []))
	per_unit = cint(line.get("serials_per_unit")) or 1
	need = cint(round(returned * per_unit))
	if not chosen and len(line["serial_nos"]) == need:
		chosen = list(line["serial_nos"])
	if len(chosen) != need:
		frappe.throw(_("{0}: choose the {1} serial number(s) coming back ({2} chosen).").format(
			line["item_code"], need, len(chosen)), title=_("Serial numbers"))
	foreign = [s for s in chosen if s not in line["serial_nos"]]
	if foreign:
		frappe.throw(_("{0}: serial {1} was not sold on this sale, or is already back.").format(
			line["item_code"], ", ".join(foreign)), title=_("Serial numbers"))
	if line.get("serial_parts"):
		# A bundle comes back whole: each part's serials, as many as the units returned.
		items = dict(frappe.get_all("Serial No", filters={"name": ["in", chosen]}, fields=["name", "item_code"],
			as_list=True))
		for code, qty in line["serial_parts"].items():
			got = sum(1 for s in chosen if items.get(s) == code)
			if got != cint(round(returned * qty)):
				frappe.throw(_("{0}: choose {1} serial(s) of {2} ({3} chosen).").format(
					line["item_code"], cint(round(returned * qty)), code, got), title=_("Serial numbers"))
	return chosen


# ---------------------------------------------------------------------------
# Stock: delivered goods come back, undelivered goods are cancelled
# ---------------------------------------------------------------------------


def _return_delivered(plan, warehouse: str) -> list[str]:
	"""Return Delivery Notes (one per original note) for the goods brought back."""
	per_note: dict[str, dict] = defaultdict(dict)  # {dn: {dn_detail: (qty, serials)}}
	for p in plan:
		qty, wanted = p.returned_qty, set(p.serial_nos)
		per_unit = cint(p.get("serials_per_unit")) or 1
		rows = _delivered_rows(p.so_detail)
		returned = _returned_per_row([r.name for r in rows])
		packed = defaultdict(list)
		for pr in _packed_rows([r.name for r in rows]) if p.get("serial_parts") else []:
			packed[pr.parent_detail_docname].extend(_row_serials(pr))
		# Rows holding the chosen serials first.
		rows.sort(key=lambda r: not wanted.intersection(packed.get(r.name) or _row_serials(r)))
		for row in rows:
			if qty <= EPSILON:
				break
			take = min(flt(row.qty) - returned.get(row.name, 0), qty)
			serials = []
			if wanted:
				# Only the chosen serials that left on this very row: serials split over two
				# notes come back from each of them.
				serials = [s for s in (packed.get(row.name) or _row_serials(row)) if s in wanted]
				take = min(take, len(serials) / per_unit)
			if take <= EPSILON:
				continue
			wanted -= set(serials)
			per_note[row.parent][row.name] = (take, serials)
			qty -= take
		if qty > EPSILON:
			frappe.throw(_("{0}: the chosen serials were not delivered on this order.").format(p.item_code),
				title=_("Serial numbers"))
	names = []
	for note, rows in per_note.items():
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		ret = make_sales_return(note)
		ret.set("items", [r for r in ret.items if r.dn_detail in rows])
		bundle_serials = {}
		for r in ret.items:
			take, serials = rows[r.dn_detail]
			r.qty, r.stock_qty = -take, -take * flt(r.conversion_factor or 1)
			r.warehouse = warehouse
			if serials and _bundle_parts(r.item_code):
				bundle_serials[r.dn_detail] = serials
			elif serials:
				r.update({"serial_no": "\n".join(serials), "use_serial_batch_fields": 1, "serial_and_batch_bundle": None})
		ret.set_warehouse = warehouse
		ret.dm_customer_return = 1
		ret.set("packed_items", [])  # rebuilt from the kept rows
		ret.flags.ignore_permissions = True
		ret.insert()
		if bundle_serials:
			_set_packed_serials(ret, {r.name: bundle_serials[r.dn_detail] for r in ret.items
				if r.dn_detail in bundle_serials}, warehouse)
		# Reloaded: ERPNext sets up the order's returned_qty update only for a return loaded as one.
		ret = frappe.get_doc(DN, ret.name)
		ret.flags.ignore_permissions = True
		ret.submit()
		names.append(ret.name)
	return names


def _set_packed_serials(doc, serials_by_row: dict, warehouse: str | None = None) -> None:
	"""Put the chosen serials on the bundle parts (Packed Items) of a return, part by part."""
	items = dict(frappe.get_all("Serial No", filters={"name": ["in", [s for v in serials_by_row.values() for s in v]]},
		fields=["name", "item_code"], as_list=True))
	for pr in doc.packed_items:
		chosen = [s for s in serials_by_row.get(pr.parent_detail_docname, []) if items.get(s) == pr.item_code]
		if chosen:
			pr.update({"serial_no": "\n".join(chosen), "use_serial_batch_fields": 1, "serial_and_batch_bundle": None})
		if warehouse:
			pr.warehouse = warehouse
	doc.save()


def _returned_per_row(dn_details: list[str]) -> dict[str, float]:
	if not dn_details:
		return {}
	rows = frappe.db.sql(
		"""select dni.dn_detail, sum(-dni.qty) as qty
		from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
		where dn.docstatus = 1 and dn.is_return = 1 and dni.dn_detail in %(rows)s group by dni.dn_detail""",
		{"rows": tuple(dn_details)},
		as_dict=True,
	)
	return {r.dn_detail: flt(r.qty) for r in rows}


def _cancel_undelivered(plan) -> list:
	"""Take the cancelled goods off the order's draft Delivery Notes still in the store (a
	note left empty is deleted), release their stock reservation and count them as returned
	on the order. Returns the non-stock lines of notes deleted for having no goods left."""
	leftovers = []
	for p in plan:
		qty = p.cancelled_qty
		if qty <= EPSILON:
			continue
		unreserve(p.so_detail, qty)
		cancelled = frappe.db.get_value(SOI, p.so_detail, "dm_cancelled_qty")
		frappe.db.set_value(SOI, p.so_detail, "dm_cancelled_qty", flt(cancelled) + qty, update_modified=False)
		frappe.db.set_value(SOI, p.so_detail, "returned_qty", returned_for_good(p.so_detail), update_modified=False)
		drafts = frappe.db.sql(
			"""select dni.parent from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
			where dn.docstatus = 0 and dn.is_return = 0 and ifnull(dn.dm_delivery_status, '') = ''
			and dni.so_detail = %s order by dn.creation""",
			p.so_detail,
			pluck=True,
		)
		for name in dict.fromkeys(drafts):
			if qty <= EPSILON:
				break
			dn = frappe.get_doc(DN, name)
			for row in [r for r in dn.items if r.so_detail == p.so_detail]:
				take = min(flt(row.qty), qty)
				row.qty = flt(row.qty) - take
				row.stock_qty = flt(row.qty) * (flt(row.conversion_factor) or 1)
				qty -= take
			leftovers.extend(_shrink_note(dn))
	# A note left with only non-stock lines (a delivery charge) was deleted: those lines are
	# cancelled on the order too, and credited by the caller.
	for so_detail, qty in leftovers:
		cancelled = frappe.db.get_value(SOI, so_detail, "dm_cancelled_qty")
		frappe.db.set_value(SOI, so_detail, "dm_cancelled_qty", flt(cancelled) + qty, update_modified=False)
		frappe.db.set_value(SOI, so_detail, "returned_qty", returned_for_good(so_detail), update_modified=False)
	return leftovers


def _shrink_note(dn) -> list:
	"""Save a draft note that lost goods: its AC units and AC booking follow; a note left
	with no stock goods (only a delivery charge, say) is deleted with its own booking."""
	from delivery_management.orders.split import _change_ac_booking, own_booking_notes

	before = cint(dn.get("dm_ac_units"))
	dn.set("items", [r for r in dn.items if flt(r.qty) > EPSILON])
	dn.flags.ignore_permissions = True
	stock = [r for r in dn.items if frappe.get_cached_value("Item", r.item_code, "is_stock_item")]
	if not stock:
		if before and dn.name not in own_booking_notes([dn.name]):
			_change_ac_booking(dn, -before)  # the order's booking held this note's units
		left = [(r.so_detail, flt(r.qty)) for r in dn.items if r.get("so_detail")]
		frappe.delete_doc(DN, dn.name, ignore_permissions=True)
		return left
	for i, r in enumerate(dn.items, 1):
		r.idx = i
	after = profile_cart(dn.items).ac_units if before else 0
	if before:
		dn.dm_ac_units = after
	dn.save()
	if before and after != before:
		_change_ac_booking(dn, after - before)
	return []


def unreserve(so_detail: str, qty: float) -> None:
	"""Release ``qty`` (order line UOM) of the line's stock reservation, components of a
	bundle in proportion. Reserved stock that is not delivered is what gets released."""
	order_qty = flt(frappe.db.get_value(SOI, so_detail, "qty"))
	left: dict[str, float] = {}  # per item (a bundle reserves each component)
	for sre in frappe.get_all(SRE, filters={"voucher_type": "Sales Order", "voucher_detail_no": so_detail,
			"docstatus": 1}, fields=["name", "item_code", "voucher_qty"], order_by="creation desc"):
		left.setdefault(sre.item_code, qty * flt(sre.voucher_qty) / order_qty)
		doc = frappe.get_doc(SRE, sre.name)
		qty_off = min(flt(doc.reserved_qty) - flt(doc.delivered_qty), left[sre.item_code])
		if qty_off <= EPSILON:
			continue
		left[sre.item_code] -= qty_off
		reservation.release(doc, qty_off)


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------


def _credit_note(si, plan, warehouse: str, shift: str, profile, refund: float | None, owed: float):
	"""The draft Credit Note. The cash given back is a (negative) cash payment on the note itself,
	in the cashier's shift: the shift closing counts it once, and what is not refunded
	stays open on the note as the customer's credit."""
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

	qty = {p.si_detail: p for p in plan}
	cn = make_sales_return(si.name)
	cn.flags.dm_return = True
	cn.set("items", [r for r in cn.items if r.sales_invoice_item in qty])
	for r in cn.items:
		p = qty[r.sales_invoice_item]
		total = p.returned_qty + p.cancelled_qty
		r.qty, r.stock_qty = -total, -total * flt(r.conversion_factor or 1)
		if cint(cn.update_stock):
			r.warehouse = warehouse
			r.serial_and_batch_bundle = None
			if p.serial_nos and not p.get("serial_parts"):
				r.update({"serial_no": "\n".join(p.serial_nos), "use_serial_batch_fields": 1})
	if cint(cn.update_stock):
		cn.set_warehouse = warehouse
		cn.set("packed_items", [])
	cn.update({"posa_pos_opening_shift": shift, "pos_profile": profile.name, "update_outstanding_for_self": 1,
		"update_billed_amount_in_sales_order": 1, "is_pos": 0})
	cn.set("payments", [])
	_share_discount(cn, si)
	cn.flags.ignore_permissions = True
	cn.insert()
	bundles = {r.name: qty[r.sales_invoice_item].serial_nos for r in cn.items
		if qty[r.sales_invoice_item].get("serial_parts") and qty[r.sales_invoice_item].serial_nos}
	if cint(cn.update_stock) and bundles:
		_set_packed_serials(cn, bundles, warehouse)

	value = -flt(cn.rounded_total or cn.grand_total)
	most = max(value - max(owed, 0), 0)  # the debt on the sale is cleared first
	if refund is None:
		refund = most
	if refund < 0 or refund > most + EPSILON:
		frappe.throw(_("The refund can be at most {0}: the rest of the return value clears what the customer owed.")
			.format(frappe.format_value(most, {"fieldtype": "Currency", "options": si.currency})),
			title=_("Refund too large"))
	if refund > 0:
		mode = profile.get("posa_cash_mode_of_payment") or "Cash"
		cn.is_pos = 1
		cn.append("payments", {"mode_of_payment": mode, "amount": -refund, "default": 1})
		cn.save()
	return cn


def cancel_not_installed(dn, taken) -> list[str]:
	"""Goods the driver took off a note On the way (``transit.service.take_off_note``): the
	order no longer delivers them (``dm_cancelled_qty``) and they are credited on the sale.
	The Credit Note moves no stock (the stock keeper receives the goods) and first clears
	what the customer owes; the rest is paid back by the Treasury (a Treasury Request). Their
	TV accounts are deleted. ``taken``: ``[{so_detail, item_code, qty, conversion_factor}]``.
	Returns the Credit Notes."""
	per_line: dict[str, float] = defaultdict(float)
	for t in taken:
		if t.get("so_detail"):
			per_line[t.so_detail] += flt(t.qty)
	if not per_line:
		return []
	for so_detail, qty in per_line.items():
		cancelled = flt(frappe.db.get_value(SOI, so_detail, "dm_cancelled_qty")) + qty
		frappe.db.set_value(SOI, so_detail, "dm_cancelled_qty", cancelled, update_modified=False)
		frappe.db.set_value(SOI, so_detail, "returned_qty", returned_for_good(so_detail), update_modified=False)

	invoice_rows = frappe.db.sql(
		"""select sii.parent, sii.name, sii.so_detail, sii.qty from `tabSales Invoice Item` sii
		join `tabSales Invoice` si on si.name = sii.parent
		where si.docstatus = 1 and si.is_return = 0 and sii.so_detail in %(lines)s
		order by si.posting_date, si.creation, sii.idx""",
		{"lines": tuple(per_line)},
		as_dict=True,
	)
	to_credit: dict[str, dict[str, float]] = defaultdict(dict)  # {invoice: {invoice row: qty}}
	credited: dict[str, dict[str, float]] = {}
	left = dict(per_line)
	for r in invoice_rows:
		done = credited.setdefault(r.parent, _credited_qty(r.parent))
		take = min(flt(r.qty) - done.get(r.name, 0), left[r.so_detail])
		if take > EPSILON:
			to_credit[r.parent][r.name] = take
			left[r.so_detail] -= take
	sales_order = sales_order_of(dn)
	notes = []
	row_info = {r.name: r for r in frappe.get_all("Sales Invoice Item", filters={"name": ["in",
		[n for rows in to_credit.values() for n in rows] or [""]]}, fields=["name", "item_code", "conversion_factor"])}
	for invoice, rows in to_credit.items():
		notes.append(_credit_not_installed(invoice, rows, dn.name))
		# Only the TVs credited on this invoice lose their accounts.
		tv_accounts.remove_from_sale(invoice, sales_order, tv_accounts.tv_units(
			[{"item_code": row_info[n].item_code, "qty": q, "conversion_factor": row_info[n].conversion_factor}
				for n, q in rows.items()]))
	if sales_order:
		settle_order(sales_order)
	return notes


def _credit_not_installed(invoice: str, rows: dict[str, float], delivery_note: str, remarks: str | None = None) -> str:
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

	cn = make_sales_return(invoice)
	cn.flags.dm_return = True
	cn.set("items", [r for r in cn.items if r.sales_invoice_item in rows])
	for r in cn.items:
		qty = rows[r.sales_invoice_item]
		r.qty, r.stock_qty = -qty, -qty * flt(r.conversion_factor or 1)
	cn.update({"update_stock": 0, "is_pos": 0, "update_outstanding_for_self": 1,
		"update_billed_amount_in_sales_order": 1,
		"remarks": remarks or _("Not delivered: taken off {0} by the driver.").format(delivery_note)})
	cn.set("payments", [])
	_share_discount(cn, frappe.get_doc(SI, invoice))
	cn.flags.ignore_permissions = True
	cn.insert()
	cn.submit()
	_clear_debt(invoice, cn.name)
	if -flt(frappe.db.get_value(SI, cn.name, "outstanding_amount")) > EPSILON_MONEY:
		from delivery_management.treasury.service import request_refund

		# The customer had paid for goods that were never delivered: the treasury pays it back.
		request_refund(source="Not Delivered", credit_note=cn.name, note=cn.remarks)
	return cn.name


def _leftover_plan(si, leftovers) -> list:
	"""Plan lines for the delivery charge (non-stock lines) of notes deleted because all their
	goods were cancelled: the customer does not pay for a trip that will never happen. Only when
	nothing of the order's goods was delivered or is still to deliver (a split order keeps its
	charge while another note still goes, or went)."""
	if not leftovers:
		return []
	orders = {r.sales_order for r in si.items if r.get("sales_order")}
	for r in frappe.get_all(SOI, filters={"parent": ["in", list(orders) or [""]]},
			fields=["item_code", "qty", "delivered_qty", "returned_qty"]):
		if frappe.get_cached_value("Item", r.item_code, "is_stock_item") and (
				flt(r.delivered_qty) > EPSILON or flt(r.qty) - flt(r.returned_qty) > EPSILON):
			return []
	credited = _credited_qty(si.name)
	plan = []
	for so_detail, qty in leftovers or []:
		row = next((r for r in si.items if r.get("so_detail") == so_detail), None)
		take = min(qty, flt(row.qty) - credited.get(row.name, 0)) if row else 0
		if take > EPSILON:
			plan.append(frappe._dict(si_detail=row.name, so_detail=so_detail, item_code=row.item_code,
				item_name=row.item_name, rate=flt(row.net_rate), conversion_factor=flt(row.conversion_factor) or 1,
				returned_qty=0, cancelled_qty=take, serial_nos=[]))
	return plan


def _share_discount(cn, si) -> None:
	"""A credit note takes only the returned lines' share of the sale's invoice discount (ERPNext
	copies the whole discount onto every credit note). 2 × 100 with 20 off: one back is 90, not 80."""
	if not flt(si.discount_amount):
		return
	base = sum(flt(r.qty) * flt(r.rate) for r in si.items)  # before the invoice discount
	back = sum(abs(flt(r.qty)) * flt(r.rate) for r in cn.items)
	cn.additional_discount_percentage = 0
	cn.discount_amount = -flt(si.discount_amount) * back / base if base else 0


def _clear_debt(invoice: str, credit_note: str) -> None:
	"""Use the Credit Note for what the customer still owes on the sale (Payment
	Reconciliation). ERPNext already does it when the note is not bigger than the debt."""
	owed = flt(frappe.db.get_value(SI, invoice, "outstanding_amount"))
	credit = -flt(frappe.db.get_value(SI, credit_note, "outstanding_amount"))
	if min(owed, credit) <= EPSILON:
		return
	si = frappe.db.get_value(SI, invoice, ["company", "customer", "debit_to"], as_dict=True)
	pr = frappe.get_doc({"doctype": "Payment Reconciliation", "company": si.company, "party_type": "Customer",
		"party": si.customer, "receivable_payable_account": si.debit_to,
		# Only these two: else ERPNext reads the customer's whole ledger and keeps 50 rows,
		# which may not hold them (a walk-in customer).
		"invoice_name": invoice, "payment_name": credit_note})
	pr.get_unreconciled_entries()
	payment = next(p for p in pr.payments if p.reference_name == credit_note)
	debt = next(i for i in pr.invoices if i.invoice_number == invoice)
	pr.allocate_entries(frappe._dict(payments=[payment.as_dict()], invoices=[debt.as_dict()]))
	pr.reconcile()


# ---------------------------------------------------------------------------
# The Sales Order
# ---------------------------------------------------------------------------


def pending_by_type(sales_order: str) -> dict[str, float]:
	"""Quantity still to deliver per delivery type (AC / Non AC)."""
	pending: dict[str, float] = defaultdict(float)
	for row in frappe.get_all(SOI, filters={"parent": sales_order},
			fields=["name", "item_code", "qty", "delivered_qty", "returned_qty"]):
		left = flt(row.qty) - flt(row.delivered_qty) - flt(row.returned_qty)
		if left > EPSILON:
			pending[_line_type(row)] += left
	return pending


def _line_type(row) -> str:
	note_type = frappe.db.sql(
		"""select dn.dm_delivery_type from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
		where dni.so_detail = %s and dn.docstatus < 2 and ifnull(dn.dm_delivery_type, '') != '' limit 1""",
		row.name,
	)
	if note_type:
		return note_type[0][0]
	profile = profile_cart([{"item_code": row.item_code, "qty": row.qty}])
	return asg.TYPE_AC if profile.has_ac or profile.accessory_items else asg.TYPE_NON_AC


def settle_order(sales_order: str) -> None:
	"""After a return, a delivery or a payment of an order that had a return: recount the
	store's reservation, free the bookings of a delivery type with nothing left to deliver
	that was never delivered, and close the order once it is done (``order_done``).
	ERPNext completes by itself an order delivered and billed in full."""
	returned = frappe.get_all(SOI, filters={"parent": sales_order, "returned_qty": [">", 0]}, pluck="name")
	if not returned:
		return
	frappe.get_doc("Sales Order", sales_order).update_reserved_qty(returned)
	pending = pending_by_type(sales_order)
	release_unused_bookings(sales_order, pending=pending)
	if not pending and order_done(sales_order) \
			and frappe.db.get_value("Sales Order", sales_order, "status") not in ("Closed", "Completed"):
		so = frappe.get_doc("Sales Order", sales_order)
		so.flags.ignore_permissions = True
		so.update_status("Closed")
		reservation.release_undelivered(sales_order)


def release_unused_bookings(sales_order: str, pending: dict | None = None, nothing_pending: bool = False) -> None:
	"""Free the order's bookings (its own and its split parts') of a delivery type with nothing left
	to deliver that was never delivered (a delivered type's trip was used)."""
	from delivery_management.orders.split import own_booking_notes
	from delivery_management.slots import get_reservations, release_reservation
	from delivery_management.slots.engine import SLOT_AC

	pending = {} if nothing_pending else (pending if pending is not None else pending_by_type(sales_order))
	delivered_types = set(frappe.db.sql(
		"""select distinct dn.dm_delivery_type from `tabDelivery Note Item` dni
		join `tabDelivery Note` dn on dn.name = dni.parent
		where dni.against_sales_order = %s and dn.docstatus = 1 and dn.is_return = 0""",
		sales_order,
		pluck=True,
	))
	notes = frappe.get_all("Delivery Note Item", filters={"against_sales_order": sales_order, "docstatus": 0},
		pluck="parent", distinct=True)
	owners = [("Sales Order", sales_order)] + [(DN, n) for n in own_booking_notes(notes)]
	for doctype, name in owners:
		for booking in get_reservations(doctype, name):
			kind = asg.TYPE_AC if booking.slot_type == SLOT_AC else asg.TYPE_NON_AC
			if pending.get(kind, 0) <= EPSILON and kind not in delivered_types:
				release_reservation(booking.name)


def order_done(sales_order: str) -> bool:
	"""No Delivery Note of the order is waiting or On the way, and its invoices are paid
	(the Credit Notes of its returns cleared their part)."""
	open_notes = frappe.db.sql(
		"""select 1 from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
		where dni.against_sales_order = %s and dn.is_return = 0
		and (dn.docstatus = 0 or (dn.docstatus = 1 and dn.dm_delivery_status = %s)) limit 1""",
		(sales_order, ON_THE_WAY),
	)
	owed = frappe.db.sql(
		"""select 1 from `tabSales Invoice` si where si.docstatus = 1 and si.is_return = 0
		and si.outstanding_amount > %s and exists (select 1 from `tabSales Invoice Item` sii
			where sii.parent = si.name and sii.sales_order = %s) limit 1""",
		(EPSILON_MONEY, sales_order),
	)
	return not open_notes and not owed


def settle_orders_of(delivery_note: str) -> None:
	for sales_order in frappe.get_all("Delivery Note Item", filters={"parent": delivery_note,
			"against_sales_order": ["is", "set"]}, pluck="against_sales_order", distinct=True):
		settle_order(sales_order)


# ---------------------------------------------------------------------------
# Delivery Note and Payment Entry hooks
# ---------------------------------------------------------------------------


def check_not_returned(dn, method=None):
	"""Delivery Note ``before_submit``: goods given back or cancelled through a Customer
	Return are never delivered again."""
	if cint(dn.get("is_return")):
		return
	asked: dict[str, float] = defaultdict(float)
	for row in dn.items:
		if row.get("so_detail"):
			asked[row.so_detail] += flt(row.qty)
	for so_detail, qty in asked.items():
		soi = frappe.db.get_value(SOI, so_detail, ["item_code", "qty", "delivered_qty", "returned_qty"], as_dict=True)
		if not soi or not flt(soi.returned_qty):
			continue
		left = flt(soi.qty) - flt(soi.delivered_qty) - flt(soi.returned_qty)
		if qty > left + EPSILON:
			frappe.throw(_("{0}: only {1} left to deliver on the order; {2} was returned or cancelled.").format(
				soi.item_code, _qty(max(left, 0)), _qty(soi.returned_qty)), title=_("Returned goods"))


def flag_before_delivery(dn, method=None):
	"""Return Delivery Note ``before_submit``: goods back from a note still On the way were
	never delivered or installed (Installation Statistics leave them out)."""
	if cint(dn.get("is_return")) and dn.get("return_against"):
		dn.dm_returned_before_delivery = frappe.db.get_value(DN, dn.return_against, "dm_delivery_status") == ON_THE_WAY


def settle_after_delivery(dn, method=None):
	"""Delivery Note ``on_submit``: an order with returned goods closes after its last delivery."""
	if not cint(dn.get("is_return")):
		settle_orders_of(dn.name)


def after_return(dn, method=None):
	"""Return Delivery Note ``on_submit`` / ``on_cancel``.

	* The order lines' ``returned_qty`` is set again to what the customer gave back for good
	  (ERPNext counts every Return Delivery Note in it): the Customer Return notes' goods
	  and the goods cancelled before delivery. The store's reservation is recounted with it.
	* The note it returns shows its AC Units net of the returned units.
	"""
	if not cint(dn.get("is_return")):
		return
	lines: dict[str, set] = defaultdict(set)
	for r in dn.items:
		if r.get("so_detail") and r.get("against_sales_order"):
			lines[r.against_sales_order].add(r.so_detail)
	for sales_order, so_details in lines.items():
		for so_detail in so_details:
			frappe.db.set_value(SOI, so_detail, "returned_qty", returned_for_good(so_detail), update_modified=False)
		# ERPNext counted the store's reservation with its own returned_qty.
		frappe.get_doc("Sales Order", sales_order).update_reserved_qty(list(so_details))
	if dn.get("return_against"):
		update_returned_note(dn.return_against)
	for sales_order in lines:
		settle_order(sales_order)


def returned_for_good(so_detail: str) -> float:
	"""Order line quantity the customer gave back or cancelled through Customer Returns."""
	given_back = frappe.db.sql(
		"""select ifnull(sum(-dni.qty), 0) from `tabDelivery Note Item` dni
		join `tabDelivery Note` dn on dn.name = dni.parent
		where dn.docstatus = 1 and dn.is_return = 1 and dn.dm_customer_return = 1 and dni.so_detail = %s""",
		so_detail,
	)[0][0]
	return flt(given_back) + flt(frappe.db.get_value(SOI, so_detail, "dm_cancelled_qty"))


def update_returned_note(delivery_note: str) -> None:
	dn = frappe.get_doc(DN, delivery_note)
	if dn.dm_delivery_type == asg.TYPE_AC:
		left = [{"item_code": r.item_code, "qty": net_qty(r)} for r in dn.items]
		dn.db_set("dm_ac_units", profile_cart([r for r in left if r["qty"] > EPSILON]).ac_units, update_modified=False)


def net_qty(row) -> float:
	"""Quantity of a Delivery Note row that was not brought back (row UOM)."""
	return flt(row.qty) - flt(row.returned_qty) / (flt(row.conversion_factor) or 1)


def settle_after_payment(pe, method=None):
	"""Payment Entry ``on_submit``: an order paid in full after a return can close."""
	invoices = [r.reference_name for r in pe.get("references") or [] if r.reference_doctype == SI]
	if not invoices:
		return
	for sales_order in frappe.get_all("Sales Invoice Item", filters={"parent": ["in", invoices],
			"sales_order": ["is", "set"]}, pluck="sales_order", distinct=True):
		settle_order(sales_order)
