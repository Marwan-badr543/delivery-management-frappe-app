"""Free items of an Order are billed like every other line.

POS Awesome strips pricing-rule free rows from the invoice it receives and ERPNext's pricing
rule adds them back without a link to the Sales Order. The order keeps its free line (it is
delivered like the rest), so the invoice's free row is linked back to that order line, or
added when the pricing rule did not add it: the order is then billed in full and a return
finds the line.
"""

from __future__ import annotations

import frappe
from frappe.utils import flt


def link_to_order(doc, method=None):
	"""Sales Invoice ``validate``: an Order's invoice bills every line of its order, free ones too."""
	if doc.is_return or doc.docstatus == 2:
		return
	orders = {r.sales_order for r in doc.items if r.get("sales_order")}
	if len(orders) != 1:
		return
	so = orders.pop()
	billed = {r.so_detail for r in doc.items if r.get("so_detail")}
	free_lines = [r for r in frappe.get_all("Sales Order Item", filters={"parent": so},
		fields=["name", "item_code", "item_name", "qty", "uom", "conversion_factor", "stock_uom", "warehouse",
			"is_free_item", "rate"], order_by="idx")
		if r.name not in billed and (r.is_free_item or not flt(r.rate))]
	for line in free_lines:
		row = next((r for r in doc.items if not r.get("so_detail") and r.item_code == line.item_code), None)
		if not row:
			row = doc.append("items", {"item_code": line.item_code, "item_name": line.item_name, "qty": line.qty,
				"uom": line.uom, "stock_uom": line.stock_uom, "conversion_factor": line.conversion_factor or 1,
				"rate": 0, "price_list_rate": 0, "is_free_item": 1, "warehouse": line.warehouse})
		row.update({"sales_order": so, "so_detail": line.name, "qty": line.qty, "warehouse": line.warehouse})
