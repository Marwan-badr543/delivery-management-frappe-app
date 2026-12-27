"""Endpoints used by POS Awesome."""

import json

import frappe
from frappe import _

from delivery_management.orders import address as address_utils
from delivery_management.orders import serial_choice, service
from delivery_management.orders.stock import get_sellable_qty
from delivery_management.slots import engine, profile_cart
from delivery_management.slots.cart import KIND_AC as KIND_AC_ITEM, KIND_OTHER as KIND_OTHER_ITEM, classify_items
from delivery_management.slots.settings import get_settings


def _load(value, default=None):
	if value in (None, ""):
		return default
	return json.loads(value) if isinstance(value, str) else value


def _require_pos_user():
	if not frappe.has_permission("Sales Invoice", "create"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)


@frappe.whitelist()
def get_delivery_setup():
	"""Static data for the POS delivery panel."""
	settings = get_settings()
	return {
		"areas": frappe.get_all("Delivery Area", filters={"enabled": 1}, pluck="name", order_by="area_name asc"),
		"booking_window_days": settings.booking_window_days,
		"slot_lead_time_hours": settings.slot_lead_time_hours,
		"main_warehouse": settings.main_warehouse,
		# Drawn on the delivery map (the cashier can hide them).
		"stores": frappe.get_all("Delivery Store", filters={"is_active": 1},
			fields=["name", "store_name", "is_main", "latitude as lat", "longitude as lng"], order_by="is_main desc, store_name asc"),
	}


@frappe.whitelist()
def get_day_routes(date):
	"""Every car's routes and stops of a day, drawn under the order's pin (straight lines)."""
	_require_pos_user()
	from delivery_management.routes import engine

	data = engine.day_map(date)
	return {"cars": data["cars"], "routes": data["routes"], "stops": data["stops"]}


@frappe.whitelist()
def get_day_road_lines(date):
	"""The same routes along the roads (OSRM): the map's "Roads" view."""
	_require_pos_user()
	from delivery_management.routes import engine

	return engine.road_lines(date)


@frappe.whitelist()
def find_address(city=None, road_no=None, block_no=None):
	"""Where the typed address is (Nominatim, Bahrain): the delivery map pins the first answer."""
	_require_pos_user()
	from delivery_management.routes import osrm

	city, road, block = (city or "").strip(), (road_no or "").strip(), (block_no or "").strip()
	if not city or not road:
		return []
	text = ", ".join(p for p in (f"Road {road}", block and f"Block {block}", city, "Bahrain") if p)
	# Nominatim guesses: keep only answers inside the typed city, else the city's centre.
	found = [f for f in osrm.search_address(text, limit=5) if city.lower() in (f.get("label") or "").lower()]
	return found or osrm.search_address(f"{city}, Bahrain", limit=1)


@frappe.whitelist()
def get_cart_profile(items):
	return profile_cart(_load(items, [])).as_dict()


@frappe.whitelist()
def suggest_delivery(date, latitude, longitude, items):
	"""Suggested arrival times of the cars for the cart's TV / other goods (car routes)."""
	_require_pos_user()
	from delivery_management.api import routes

	return routes.delivery_options(date, latitude, longitude, _load(items, []))


@frappe.whitelist()
def get_ac_calendar(units=0, start_date=None, days=None):
	return engine.get_ac_calendar(start_date, days, units)


@frappe.whitelist()
def get_customer_delivery_address(customer):
	if not frappe.has_permission("Customer", "read", customer):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	return address_utils.get_customer_delivery_address(customer)


@frappe.whitelist()
def get_items_availability(item_codes, pos_profile, rules=1):
	"""Sellable quantity of each item for both POS types: branch (Invoice), and for an Order the
	best single store a car can load it at (main store or a branch on the Delivery Store list),
	plus the POS rules of each item (see :func:`item_rules`)."""
	item_codes = _load(item_codes, [])
	branch = frappe.db.get_value("POS Profile", pos_profile, "warehouse")
	settings = get_settings()
	return {
		"invoice": with_bundles(item_codes, branch),
		"order": _order_availability(item_codes, settings.main_warehouse),
		# Rules do not change with stock: the refresh after a sale skips them (rules=0).
		"rules": item_rules(item_codes) if frappe.utils.cint(rules) else {},
		"delivery_charge_item": settings.delivery_charge_item,
	}


def _order_availability(item_codes, main: str | None) -> dict:
	"""An order loads at one store: the most any single store can sell (None = no limit). AC
	units and AC accessories always leave from the main store (with the AC Tech): main only."""
	from delivery_management.routes.stores import active_stores
	from delivery_management.slots.cart import profile_lines

	best = with_bundles(item_codes, main) if main else {}
	profiles = profile_lines([[{"item_code": c, "qty": 1}] for c in item_codes])  # bundles by their parts
	by_car = [c for c, p in zip(item_codes, profiles) if not (p.has_ac or p.accessory_items)]
	for warehouse in sorted({s.warehouse for s in active_stores()} - {main, None, ""}):
		if not by_car:
			break
		for code, qty in with_bundles(by_car, warehouse).items():
			if qty is None or best.get(code, 0) is None:
				best[code] = None
			else:
				best[code] = max(frappe.utils.flt(best.get(code)), frappe.utils.flt(qty))
	return best


@frappe.whitelist()
def check_scanned_serial(serial_no, pos_profile):
	"""Invoice scan: ``{"problem": message}`` when the serial cannot be sold from the branch."""
	_require_pos_user()
	warehouse = frappe.db.get_value("POS Profile", pos_profile, "warehouse")
	return {"problem": serial_choice.scan_problem(serial_no, warehouse)}


@frappe.whitelist()
def get_free_serials(item_code, pos_profile):
	"""Serials of the branch the cashier can choose for an Invoice line: ``{item: [serials]}``
	for the item, or for each serialised component of a bundle."""
	_require_pos_user()
	warehouse = frappe.db.get_value("POS Profile", pos_profile, "warehouse")
	bundle = frappe.db.get_value("Product Bundle", {"new_item_code": item_code, "disabled": 0})
	codes = frappe.get_all("Product Bundle Item", filters={"parent": bundle, "parenttype": "Product Bundle"},
		pluck="item_code", order_by="idx asc") if bundle else [item_code]
	serialised = frappe.get_all("Item", filters={"name": ["in", codes], "has_serial_no": 1}, pluck="name")
	return {code: serial_choice.free_serials(code, warehouse) for code in codes if code in serialised}


def with_bundles(item_codes, warehouse) -> dict:
	"""Sellable qty per item; a Product Bundle can be sold as many times as its scarcest
	stock component allows (non-stock components do not limit it)."""
	qty = get_sellable_qty(item_codes, warehouse)
	bundles = dict(frappe.get_all("Product Bundle", filters={"new_item_code": ["in", list(item_codes) or [""]],
		"disabled": 0}, fields=["new_item_code", "name"], as_list=True))
	if not bundles:
		return qty
	rows = frappe.get_all("Product Bundle Item", filters={"parent": ["in", list(bundles.values())],
		"parenttype": "Product Bundle"}, fields=["parent", "item_code", "qty"])
	comp_qty = get_sellable_qty([r.item_code for r in rows], warehouse)
	for code, bundle in bundles.items():
		limits = [frappe.utils.flt(comp_qty.get(r.item_code)) // frappe.utils.flt(r.qty)
			for r in rows if r.parent == bundle and comp_qty.get(r.item_code) is not None and frappe.utils.flt(r.qty) > 0]
		qty[code] = int(min(limits)) if limits else None
	return qty


# Delivery kind of one item for the POS guard. Bundles take the kind of their components.
KIND_AC, KIND_OTHER, KIND_MIXED, KIND_NEUTRAL = "ac", "other", "mixed", "neutral"


def item_rules(item_codes) -> dict:
	"""``{item_code: {"kind", "delivery_charge"}}``.

	kind: ``ac`` (AC unit), ``other`` (TV / other stock goods), ``mixed`` (a bundle with
	both), ``neutral`` (AC accessory, service, charge: fits any order). Same rule as
	``profile_cart``, done in a few queries for the whole list.
	"""
	codes = [c for c in dict.fromkeys(item_codes or []) if c]
	if not codes:
		return {}
	flagged = set(frappe.get_all("Item", filters={"name": ["in", codes], "dm_has_delivery_charge": 1}, pluck="name"))
	bundles = dict(frappe.get_all("Product Bundle", filters={"new_item_code": ["in", codes], "disabled": 0},
		fields=["new_item_code", "name"], as_list=True))
	components: dict[str, list[str]] = {}
	if bundles:
		for row in frappe.get_all("Product Bundle Item", filters={"parent": ["in", list(bundles.values())],
				"parenttype": "Product Bundle"}, fields=["parent", "item_code"]):
			components.setdefault(row.parent, []).append(row.item_code)
	parts = {code: components.get(bundles[code], []) if code in bundles else [code] for code in codes}
	all_codes = list({c for lst in parts.values() for c in lst})
	kinds = classify_items(all_codes)
	stock = set(frappe.get_all("Item", filters={"name": ["in", all_codes or [""]], "is_stock_item": 1}, pluck="name"))
	rules = {}
	for code in codes:
		has_ac = any(kinds.get(c) == KIND_AC_ITEM for c in parts[code])
		has_other = any(kinds.get(c) == KIND_OTHER_ITEM and c in stock for c in parts[code])
		kind = KIND_MIXED if has_ac and has_other else KIND_AC if has_ac else KIND_OTHER if has_other else KIND_NEUTRAL
		rules[code] = {"kind": kind, "delivery_charge": code in flagged}
	return rules


def check_pos_order_rules(items) -> None:
	"""POS Orders only: the delivery charge item at most once, qty 1 (one order pays
	one delivery). AC and TV / other goods may share an order: it gets one Delivery
	Note per team (``orders.delivery_note.split_by_order_type``).
	"""
	charge = get_settings().delivery_charge_item
	if charge:
		rows = [i for i in items if i.get("item_code") == charge]
		if len(rows) > 1 or sum(frappe.utils.flt(i.get("qty")) for i in rows) > 1:
			frappe.throw(_("The delivery charge ({0}) can be in an order only once, with qty 1.").format(charge),
				title=_("Delivery charge"))


@frappe.whitelist(methods=["POST"])
def submit(invoice, data, order_type="Invoice", delivery=None, unpaid=0):
	"""Single submit endpoint for POS Awesome, replacing ``posapp.submit_invoice``.

	``unpaid=1`` (Save/New on an Order): submit the order and invoice without payment.
	"""
	_require_pos_user()
	invoice, data, delivery = _load(invoice, {}), _load(data, {}), _load(delivery, {})
	done = service.already_submitted(invoice, data)
	if done:
		return done
	# No desk pop-ups in the POS: an informational msgprint (e.g. a server script's
	# "Delivery Note created") fights POS Awesome V15 for focus and freezes it.
	with service.quiet_messages():
		if order_type == service.ORDER_TYPE_ORDER:
			check_pos_order_rules(invoice.get("items") or [])
			return service.submit_pos_order(invoice, data, delivery, unpaid=bool(frappe.utils.cint(unpaid)))
		return service.submit_pos_invoice(invoice, data, delivery)


def extend_bootinfo(bootinfo):
	"""Tells POS Awesome that delivery_management handles Orders (see the POS contract in DELIVERY_SYSTEM.md)."""
	bootinfo.delivery_management = {"enabled": 1}
