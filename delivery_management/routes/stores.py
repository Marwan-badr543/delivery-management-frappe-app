"""Stores a car loads at (Delivery Store: the main store and the branches) and the workshop point.

Every car starts and ends its day at the main store. A car already out today loads a new order
at the store with every item in stock that costs the least extra driving (v2 same-day pickup).
The workshop is not a store: it is one fixed point in Delivery Settings (Car Routes tab).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from delivery_management.slots.cart import component_rows, stock_qty
from delivery_management.slots.settings import get_settings

STORE = "Delivery Store"
# A wide box around Bahrain: a point outside it is a typo (lat / lng swapped, a missing digit).
LAT_RANGE, LNG_RANGE = (25.3, 26.9), (49.9, 51.3)


def check_point(lat, lng, what: str) -> tuple[float, float]:
	lat, lng = flt(lat), flt(lng)
	if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LNG_RANGE[0] <= lng <= LNG_RANGE[1]):
		frappe.throw(_("The location of {0} is not in Bahrain. Put the pin on the map again.").format(what),
			title=_("Location"))
	return lat, lng


class DeliveryStoreController(Document):
	def validate(self):
		self.store_name = (self.store_name or "").strip()
		check_point(self.latitude, self.longitude, self.store_name)
		if cint(frappe.db.get_value("Warehouse", self.warehouse, "is_group")):
			frappe.throw(_("Choose a ledger warehouse, not a group."))

	def on_update(self):
		if cint(self.is_main):  # only one main store
			frappe.db.sql("update `tabDelivery Store` set is_main = 0 where name != %s and is_main = 1", self.name)


def active_stores() -> list[frappe._dict]:
	return frappe.get_all(STORE, filters={"is_active": 1}, order_by="is_main desc, store_name asc",
		fields=["name", "store_name", "warehouse", "is_main", "latitude", "longitude"])


def main_store() -> frappe._dict:
	"""The main store: where every car starts and ends its day."""
	row = frappe.db.get_value(STORE, {"is_main": 1, "is_active": 1},
		["name", "store_name", "warehouse", "is_main", "latitude", "longitude"], as_dict=True)
	if not row:
		frappe.throw(_("Add the main store on the Delivery Store list (with its place on the map) first."),
			title=_("Main store missing"))
	return row


def store_of_warehouse(warehouse: str | None) -> frappe._dict | None:
	if not warehouse:
		return None
	return frappe.db.get_value(STORE, {"warehouse": warehouse, "is_active": 1},
		["name", "store_name", "warehouse", "is_main", "latitude", "longitude"], as_dict=True)


def workshop_point() -> tuple[float, float]:
	point = get_settings().workshop_point
	if not point:
		frappe.throw(_("Set the workshop location in Delivery Settings (Car Routes tab) first."),
			title=_("Workshop location missing"))
	return point


def stocked_stores(items, only: str | None = None) -> list[frappe._dict]:
	"""Active stores whose warehouse can still sell every stock item of ``items`` (bundles by their
	components). ``only``: just that store (an order whose goods are already reserved there)."""
	from delivery_management.orders.stock import get_sellable_qty

	stores = active_stores()
	if only:
		return [s for s in stores if s.name == only]
	needed: dict[str, float] = {}
	for row in component_rows(items):
		needed[row["item_code"]] = needed.get(row["item_code"], 0) + stock_qty(row)
	if not needed:
		return stores
	out = []
	for store in stores:
		available = get_sellable_qty(needed.keys(), store.warehouse)
		if all(available.get(code) is None or flt(available[code]) >= qty for code, qty in needed.items()):
			out.append(store)
	return out
