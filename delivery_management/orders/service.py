"""Turn a POS Awesome payload into ERPNext documents.

``Invoice``: the customer takes the goods at the branch.
    One Sales Invoice with ``update_stock = 1`` from the branch warehouse.
    No delivery slot.

``Order``: delivery to the customer.
    1. A Sales Order from the main store (its stock quantity is reserved; the serials
       are scanned on the Delivery Note). On submit, ``orders.delivery_note`` creates
       the draft Delivery Note(s).
    2. The AC day booked against the Sales Order; the TV / other goods as a stop of the
       chosen car, held by the Non AC Delivery Note (``routes.orders``).
    3. The POS Sales Invoice (``update_stock = 0``), linked line by line to the
       Sales Order, then paid and submitted by POS
       Awesome's own ``submit_invoice``, so payments, credit and change behave
       exactly as before. An order placed without any payment ("Save/New") gets a
       submitted invoice that the customer owes (outstanding) until paid
       (``orders.payments``); a return makes a Credit Note against it, which clears the debt.

Everything runs in the request transaction. If any step fails (the time was just taken,
out of stock, payment error), none of the documents or bookings persist.
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from delivery_management.orders import address as address_utils
from delivery_management.orders import serial_choice, tv_accounts
from delivery_management.orders.stock import assert_in_stock, refresh_reserved_stock
from delivery_management.routes import orders as route_orders
from delivery_management.slots import profile_cart
from delivery_management.slots.settings import get_settings
from delivery_management.slots.timeutils import to_time_str

ORDER_TYPE_INVOICE = "Invoice"
ORDER_TYPE_ORDER = "Order"


def build_booking(items, delivery: dict | None) -> tuple[dict, dict]:
	"""Validate the chosen schedule against the cart.

	Returns ``(cart_profile_dict, reserve_kwargs)``. ``reserve_kwargs`` is empty
	when the cart needs no capacity (e.g. services only).
	"""
	delivery = delivery or {}
	profile = profile_cart(items)
	booking: dict = {}

	if profile.has_non_ac and delivery.get("delivery_date") and delivery.get("delivery_time"):
		# Shown on the order; the car stop itself is checked by routes.orders.prepare_pos.
		booking.update(delivery_date=getdate(delivery["delivery_date"]),
			delivery_time=to_time_str(delivery["delivery_time"]))
	if profile.has_ac:
		if not delivery.get("ac_date"):
			frappe.throw(_("Please choose the AC installation date."), title=_("AC Installation"))
		booking.update(ac_date=getdate(delivery["ac_date"]), ac_units=profile.ac_units)
	return profile.as_dict(), booking


# ---------------------------------------------------------------------------
# Invoice (branch pickup)
# ---------------------------------------------------------------------------


REPLAY_SAVEPOINT = "dm_pos_order"


def submit_pos_invoice(invoice: dict, data: dict, delivery: dict | None = None) -> dict:
	warehouse = frappe.db.get_value("POS Profile", invoice.get("pos_profile"), "warehouse")
	if not warehouse:
		frappe.throw(_("POS Profile {0} has no warehouse.").format(invoice.get("pos_profile")))

	if cint(invoice.get("is_return")):
		frappe.throw(_("Use Return / Exchange to give goods back."), title=_("Return"))

	items = invoice.get("items") or []
	assert_in_stock(items, warehouse)
	# Chosen serials (and, when any is chosen, all the others of the cart) go on the
	# invoice; otherwise ERPNext picks them.
	chosen = serial_choice.plan(items, warehouse)
	for row in items:
		row["warehouse"] = warehouse
		_set_client_serials(row, (chosen.get(row.get("posa_row_id")) or {}).get(row.get("item_code")))
	invoice.update(set_warehouse=warehouse, update_stock=1, posa_delivery_date=None, dm_order_type=ORDER_TYPE_INVOICE)

	_apply_address(invoice, delivery)
	invoice["sales_team"] = sales_team_of_current_user()
	frappe.flags.dm_bundle_serials = chosen  # read by serial_choice.apply_to_packed_items
	try:
		result = _submit_with_posawesome(invoice, data)
	finally:
		frappe.flags.dm_bundle_serials = None
	if not result.get("replayed"):  # a retried request: the first one made the TV accounts
		tv_accounts.add_to_pos_sale(result["name"])
	return result


# ---------------------------------------------------------------------------
# Order (delivery)
# ---------------------------------------------------------------------------


def submit_pos_order(invoice: dict, data: dict, delivery: dict | None, unpaid: bool = False) -> dict:
	"""``unpaid``: the POS "Save/New" button. The order is placed the same way, but no
	cash is taken: the invoice is submitted unpaid (the usual case: the customer pays on
	delivery). Customer Credit applied to it (an exchange) is a payment: then the
	invoice goes through POS Awesome, partly paid."""
	if cint(invoice.get("is_return")):
		frappe.throw(_("Returns cannot be placed as delivery Orders."))
	delivery = delivery or {}
	main_store = get_settings().main_warehouse
	if not main_store:
		frappe.throw(_("Set the Main Store in Delivery Settings first."))
	store_company = frappe.db.get_value("Warehouse", main_store, "company")
	if store_company != invoice.get("company"):
		frappe.throw(
			_("POS Profile {0} belongs to company {1}, but the main store {2} belongs to {3}. "
				"Use a POS Profile of {3} for delivery Orders.").format(
				invoice.get("pos_profile"), invoice.get("company"), main_store, store_company),
			title=_("Wrong POS Profile"),
		)

	items = invoice.get("items") or []
	if not items:
		frappe.throw(_("There are no items."))

	profile, booking = build_booking(items, delivery)
	# The car's drive times, asked before any lock (OSRM); booked under the car lock at the end.
	route = route_orders.prepare_pos(items, delivery)
	if profile.get("has_ac") and not (delivery.get("latitude") and delivery.get("longitude")):
		frappe.throw(_("Put the customer's location on the map first."), title=_("Location"))
	# The goods the car brings come from where it loads them (a branch for a same-day load); AC
	# units and anything else from the main store.
	warehouses = _line_warehouses(items, route, delivery, main_store, invoice.get("company"))
	# Locked and read fresh, one store after the other in name order (two sales never wait on
	# each other the other way round): two cashiers selling the last unit cannot both pass.
	for warehouse in sorted(set(warehouses)):
		assert_in_stock([r for r, w in zip(items, warehouses) if w == warehouse], warehouse, lock=True)
	address_name = _apply_address(invoice, delivery, required=bool(booking or route))

	invoice["sales_team"] = sales_team_of_current_user()
	# A retried request that POS Awesome answers with "already done" (below) undoes all of this.
	frappe.db.savepoint(REPLAY_SAVEPOINT)
	so = _make_sales_order(invoice, items, main_store, booking, profile, address_name, delivery, route, warehouses)
	so.insert(ignore_permissions=True)
	# The slot / AC day is booked last (below): its row stays locked until the request ends,
	# so other sales for the same day wait only for that, not for the whole sale. validate
	# already checked it is free; the booking re-checks under the lock.
	frappe.flags.dm_book_later = True
	try:
		with quiet_messages():
			so.submit()
	finally:
		frappe.flags.dm_book_later = False

	# so.items were built from ``items`` in the same order, so index i matches i.
	for warehouse in sorted(set(warehouses)):
		refresh_reserved_stock([r for r, w in zip(items, warehouses) if w == warehouse], warehouse)
	for row, so_item, warehouse in zip(items, so.items, warehouses):
		_set_client_serials(row, None)
		row.update(
			sales_order=so.name,
			so_detail=so_item.name,
			warehouse=warehouse,
		)
	invoice.update(
		update_stock=0,
		set_warehouse=_header_warehouse(warehouses),
		posa_delivery_date=None,
		dm_order_type=ORDER_TYPE_ORDER,
		**_schedule_fields(booking, profile),
	)
	if unpaid:
		_make_unpaid(invoice, data)
	if unpaid and not flt(data.get("redeemed_customer_credit")):
		result = _submit_unpaid(invoice)
	else:
		result = _submit_with_posawesome(invoice, data)
		if result.get("replayed"):
			# The same sale went through already (a retried request): drop the second order
			# and booking made above and answer with the first sale.
			frappe.db.rollback(save_point=REPLAY_SAVEPOINT)
			return already_submitted(invoice, data) or result
	result["sales_order"] = so.name
	tv_accounts.add_to_pos_sale(result["name"], so.name)
	from delivery_management.orders.sales_order import book

	# Last: an AC day just full, or a car time just taken, fails the request and rolls the sale back.
	# Lock order: the AC day first, then the car.
	book(so)
	route_orders.book_pos(so.name, route)
	return result


def _line_warehouses(items, route, delivery: dict, main_store: str, company: str) -> list[str]:
	"""The warehouse of each cart line: the car's goods from the store it loads them at, the rest
	from the main store."""
	if not route:
		return [main_store] * len(items)
	store = route_orders.goods_store(delivery)
	if store.warehouse != main_store and frappe.db.get_value("Warehouse", store.warehouse, "company") != company:
		frappe.throw(_("{0} belongs to another company. Choose another time.").format(store.store_name))
	goods = route_orders.goods_rows(items)
	return [store.warehouse if i in goods else main_store for i in range(len(items))]


def _header_warehouse(warehouses: list[str]) -> str | None:
	"""The header's default warehouse: the lines' one warehouse, none when they differ."""
	return warehouses[0] if len(set(warehouses)) == 1 else None


def _make_sales_order(invoice, items, warehouse, booking, profile, address_name, delivery, route=None,
		warehouses=None):
	dates = [d for d in (booking.get("delivery_date"), booking.get("ac_date")) if d]
	delivery_date = max(dates) if dates else getdate(nowdate())
	so = frappe.new_doc("Sales Order")
	so.update(
		{
			"customer": invoice.get("customer"),
			"company": invoice.get("company"),
			"transaction_date": invoice.get("posting_date") or nowdate(),
			"delivery_date": delivery_date,
			"order_type": "Sales",
			"currency": invoice.get("currency"),
			"selling_price_list": invoice.get("selling_price_list"),
			"set_warehouse": _header_warehouse(warehouses) if warehouses else warehouse,
			# Rates come from the POS screen; do not let pricing rules re-price them.
			"ignore_pricing_rule": 1,
			"taxes_and_charges": invoice.get("taxes_and_charges"),
			"apply_discount_on": invoice.get("apply_discount_on") or "Grand Total",
			"additional_discount_percentage": flt(invoice.get("additional_discount_percentage")),
			"discount_amount": flt(invoice.get("discount_amount")),
			"customer_address": address_name,
			"shipping_address_name": address_name,
			"posa_notes": invoice.get("posa_notes"),
			"dm_order_type": ORDER_TYPE_ORDER,
			**_address_fields(delivery),
			**_schedule_fields(booking, profile),
			"dm_car": route.car if route else None,
			"dm_pickup_store": route.load_at if route else None,
		}
	)
	for i, row in enumerate(items):
		so.append(
			"items",
			{
				"item_code": row.get("item_code"),
				"qty": flt(row.get("qty")),
				"uom": row.get("uom"),
				"conversion_factor": flt(row.get("conversion_factor")) or 1,
				"price_list_rate": flt(row.get("price_list_rate")),
				"discount_percentage": flt(row.get("discount_percentage")),
				"discount_amount": flt(row.get("discount_amount")),
				"rate": flt(row.get("rate")),
				"delivery_date": delivery_date,
				"warehouse": warehouses[i] if warehouses else warehouse,
				"posa_row_id": row.get("posa_row_id"),
				"posa_notes": row.get("posa_notes"),
			},
		)
	for row in invoice.get("sales_team") or []:
		so.append("sales_team", dict(row))
	for tax in invoice.get("taxes") or []:
		so.append(
			"taxes",
			{
				k: tax.get(k)
				for k in ("charge_type", "row_id", "account_head", "description", "rate", "cost_center",
					"included_in_print_rate", "tax_amount")
			},
		)
	return so


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def already_submitted(invoice: dict, data: dict | None = None) -> dict | None:
	"""A retried request (network drop, double click) for a sale that already went through.

	POS Awesome V15 replays a submitted invoice by its request id, but an Order would
	first get a second Sales Order and slot booking here. Return the first result instead.
	"""
	data = data or {}
	request_id = (invoice.get("posa_client_request_id") or data.get("client_request_id")
		or data.get("idempotency_key"))
	name = None
	# Sales Invoice mode, and POS Invoice mode (a profile that makes POS Invoices).
	for doctype in ("Sales Invoice", "POS Invoice"):
		if request_id and frappe.db.has_column(doctype, "posa_client_request_id"):
			name = frappe.db.get_value(doctype, {"posa_client_request_id": request_id, "docstatus": 1}, "name")
		if not name and invoice.get("name") and invoice.get("doctype", doctype) == doctype:
			name = frappe.db.get_value(doctype, {"name": invoice["name"], "docstatus": 1}, "name")
		if name:
			break
	if not name:
		return None
	sales_order = frappe.db.get_value(f"{doctype} Item", {"parent": name, "sales_order": ["is", "set"]},
		"sales_order")
	result = {"name": name, "status": 1, "docstatus": 1, "doctype": doctype, "replayed": True}
	if sales_order:
		result["sales_order"] = sales_order
	return result


def sales_team_of_current_user() -> list[dict]:
	"""The salesman is whoever places the sale in the POS (no manual choice).

	The logged-in user is always recorded as the document owner. When the user is
	linked to an Employee (Employee.user_id), and that Employee to a Sales Person,
	the Sales Person also gets 100% on the order and invoice, for sales reports.
	"""
	employee = frappe.db.get_value("Employee", {"user_id": frappe.session.user, "status": "Active"}, "name")
	sales_person = employee and frappe.db.get_value(
		"Sales Person", {"employee": employee, "enabled": 1, "is_group": 0}, "name"
	)
	return [{"sales_person": sales_person, "allocated_percentage": 100}] if sales_person else []


def _apply_address(invoice: dict, delivery: dict | None, required: bool = False) -> str | None:
	values = address_utils.normalise(delivery)
	if required and not address_utils.is_complete(values):
		frappe.throw(
			_("Area, Block No, Road No and Building No are required for delivery orders."),
			title=_("Delivery Address"),
		)
	if address_utils.is_empty(values):
		return None
	name = address_utils.upsert_customer_address(invoice.get("customer"), delivery)
	invoice.update(customer_address=name, shipping_address_name=name, **_address_fields(delivery))
	return name


class quiet_messages:
	"""Drop informational pop-ups raised during a POS submit.

	The automatic Delivery Note (``orders.delivery_note``, formerly the server script
	"Delivery Note From Sales Order") announces itself with ``frappe.msgprint``. In the
	POS a desk dialog fights POS Awesome V15 for keyboard focus and freezes the browser.
	Errors still raise as usual; only the informational messages are removed.
	"""

	def __enter__(self):
		self.start = len(frappe.local.message_log or [])

	def __exit__(self, exc_type, exc, tb):
		if exc_type is None and frappe.local.message_log:
			del frappe.local.message_log[self.start:]
		return False


def _set_client_serials(row: dict, serials: list[str] | None) -> None:
	"""Put the checked serials on the row, or none (ERPNext picks them, unreserved, FIFO)."""
	# Set to empty (not removed): the saved draft may already hold serials in the database.
	row.update(serial_no="\n".join(serials) if serials else None, serial_and_batch_bundle=None,
		use_serial_batch_fields=1)
	row.pop("serial_no_selected", None)
	row.pop(serial_choice.COMPONENT_SERIALS, None)


def _make_unpaid(invoice: dict, data: dict) -> None:
	"""No cash taken now: zero every payment row and drop change handling."""
	for payment in invoice.get("payments") or []:
		payment["amount"] = 0
		payment["base_amount"] = 0
	invoice.update(paid_amount=0, base_paid_amount=0, change_amount=0, base_change_amount=0,
		write_off_amount=0, base_write_off_amount=0)
	if not invoice.get("due_date") or getdate(invoice["due_date"]) < getdate(invoice.get("posting_date") or nowdate()):
		invoice["due_date"] = invoice.get("posting_date") or nowdate()
	# Customer Credit the cashier applied (an exchange) still pays part of it.
	data.pop("credit_change", None)


def _submit_unpaid(invoice: dict) -> dict:
	"""Submit the unpaid Order's invoice without payment: the customer owes it. Saved with
	POS Awesome's own save, then submitted outside the cashier's shift: no money came into
	the drawer, and the payment later is a Payment Entry (``orders.payments``)."""
	from posawesome.posawesome.api.invoice_processing.creation import update_invoice

	name = update_invoice(json.dumps(invoice, default=str))["name"]
	doc = frappe.get_doc("Sales Invoice", name)
	# A POS save takes Update Stock from the POS Profile: the order's Delivery Note moves the stock.
	doc.update({"is_pos": 0, "update_stock": 0, "posa_pos_opening_shift": None})
	doc.set("payments", [])
	doc.flags.ignore_permissions = True
	doc.submit()
	return {"name": name, "status": doc.status, "docstatus": 1, "doctype": "Sales Invoice"}


def _address_fields(delivery: dict | None) -> dict:
	values = address_utils.normalise(delivery)
	return {
		"dm_delivery_area": values["dm_delivery_area"],
		"dm_block_no": values["dm_block_no"],
		"dm_road_no": values["dm_road_no"],
		"dm_building_no": values["dm_building_no"],
		**address_utils.pin_of(delivery),
	}


def _schedule_fields(booking: dict, profile: dict) -> dict:
	"""The booked schedule (the area comes from the address, ``_address_fields``)."""
	return {
		"dm_delivery_date": booking.get("delivery_date"),
		"dm_delivery_time": booking.get("delivery_time"),
		"dm_ac_installation_date": booking.get("ac_date"),
		"dm_ac_units": cint(profile.get("ac_units")),
	}


def _submit_with_posawesome(invoice: dict, data: dict) -> dict:
	from posawesome.posawesome.api.invoice_processing.creation import submit_invoice

	# Always synchronous (submit_in_background=False): the picked serials and the booked
	# slot must commit together with a *submitted* invoice. In background mode the
	# invoice would stay a draft and another sale could take the same serial meanwhile.
	return submit_invoice(
		json.dumps(invoice, default=str), json.dumps(data or {}, default=str), submit_in_background=False
	)
