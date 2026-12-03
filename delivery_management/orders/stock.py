"""Stock the POS can sell: Invoice from the branch warehouse, Order from the main store.

Serials are left to ERPNext (Stock Reservation reserves them for the Sales Order and
picks them on outward documents).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from delivery_management.slots.cart import component_rows, stock_qty


def get_sellable_qty(item_codes, warehouse: str, lock: bool = False) -> dict[str, float | None]:
	"""Quantity that can still be sold from ``warehouse``: ``actual_qty - reserved_stock``
	(Stock Reservation). Non-stock items: ``None`` (no limit).

	``lock``: the Bin rows are locked (two orders of the same item wait for each other) and the
	numbers are read fresh, with the reserved stock summed from the reservations themselves:
	a plain read could see the data from before the other order was saved."""
	item_codes = sorted({c for c in item_codes if c})
	if not item_codes or not warehouse:
		return {}
	stock_items = set(frappe.get_all("Item", filters={"name": ["in", item_codes], "is_stock_item": 1}, pluck="name"))
	held = held_for_split_notes(item_codes, warehouse)
	if lock:
		rows = frappe.db.sql("""select item_code, actual_qty from `tabBin` where warehouse = %(w)s
			and item_code in %(codes)s order by item_code for update""", {"w": warehouse, "codes": tuple(item_codes)},
			as_dict=True)
		reserved = fresh_reserved_stock(item_codes, warehouse)
		for r in rows:
			r.reserved_stock = reserved.get(r.item_code, 0)
	else:
		rows = frappe.get_all("Bin", filters={"item_code": ["in", item_codes], "warehouse": warehouse},
			fields=["item_code", "actual_qty", "reserved_stock"])
	bins = {b.item_code: max(flt(b.actual_qty) - flt(b.reserved_stock) - held.get(b.item_code, 0), 0) for b in rows}
	return {code: bins.get(code, 0) if code in stock_items else None for code in item_codes}


# A draft note still in the store whose order line has another note out with a driver: ERPNext
# keeps no reservation on that line while part of it is out (transit.service.dispatch), so the
# POS holds the waiting part itself. Bundles are held by their components (packed items).
_SPLIT_WAITING = """dn.docstatus = 0 and dn.is_return = 0 and ifnull(dn.dm_delivery_status, '') = ''
	and exists (select 1 from `tabDelivery Note Item` o join `tabDelivery Note` od on od.name = o.parent
		where o.so_detail = dni.so_detail and od.docstatus = 0 and od.is_return = 0
		and ifnull(od.dm_delivery_status, '') != '')"""


def held_for_split_notes(item_codes, warehouse: str) -> dict[str, float]:
	"""``{item: stock qty}`` waiting in ``warehouse`` on such notes."""
	rows = frappe.db.sql(
		f"""select dni.item_code, sum(dni.stock_qty) as qty from `tabDelivery Note Item` dni
			join `tabDelivery Note` dn on dn.name = dni.parent
			where {_SPLIT_WAITING} and dni.warehouse = %(warehouse)s and dni.item_code in %(codes)s
			and not exists (select 1 from `tabPacked Item` p where p.parent = dn.name and p.parent_detail_docname = dni.name)
			group by dni.item_code
		union all
		select p.item_code, sum(p.qty) as qty from `tabPacked Item` p
			join `tabDelivery Note Item` dni on dni.name = p.parent_detail_docname
			join `tabDelivery Note` dn on dn.name = dni.parent
			where p.parenttype = 'Delivery Note' and {_SPLIT_WAITING} and p.warehouse = %(warehouse)s
			and p.item_code in %(codes)s
			group by p.item_code""",
		{"warehouse": warehouse, "codes": tuple(item_codes)},
		as_dict=True,
	)
	held: dict[str, float] = {}
	for r in rows:
		held[r.item_code] = held.get(r.item_code, 0) + flt(r.qty)
	return held


def fresh_reserved_stock(item_codes, warehouse: str) -> dict[str, float]:
	"""``{item: reserved stock}`` summed from the submitted reservations, read fresh (locking read)."""
	if not item_codes:
		return {}
	return {r[0]: flt(r[1]) for r in frappe.db.sql(
		"""select item_code, sum(reserved_qty - delivered_qty - transferred_qty - consumed_qty)
		from `tabStock Reservation Entry` where docstatus = 1 and warehouse = %(w)s and item_code in %(codes)s
		and delivered_qty < reserved_qty group by item_code lock in share mode""",
		{"w": warehouse, "codes": tuple(item_codes)})}


def refresh_reserved_stock(rows, warehouse: str) -> None:
	"""After an order reserved its stock: set each Bin's reserved stock from a fresh sum. ERPNext's
	own update sums with a plain read, which can miss an order saved at the same moment."""
	codes = sorted({r.get("item_code") for r in component_rows(rows) if r.get("item_code")})
	reserved = fresh_reserved_stock(codes, warehouse)
	for code in codes:
		frappe.db.sql("update `tabBin` set reserved_stock = %s where item_code = %s and warehouse = %s",
			(reserved.get(code, 0), code, warehouse))


def assert_in_stock(rows, warehouse: str, lock: bool = False) -> None:
	"""Server-side twin of the POS out-of-stock check (never trust the UI).
	A Product Bundle is checked by its components."""
	needed: dict[str, float] = {}
	for row in component_rows(rows):
		qty = stock_qty(row)
		needed[row.get("item_code")] = needed.get(row.get("item_code"), 0) + flt(qty)

	available = get_sellable_qty(needed.keys(), warehouse, lock=lock)
	short = [
		_("{0}: {1} available, {2} required").format(code, available.get(code) or 0, qty)
		for code, qty in needed.items()
		if available.get(code) is not None and flt(available[code]) < qty
	]
	if short:
		frappe.throw(
			_("Out of stock in {0}:").format(frappe.bold(warehouse)) + "<br>" + "<br>".join(short),
			title=_("Out of Stock"),
		)
