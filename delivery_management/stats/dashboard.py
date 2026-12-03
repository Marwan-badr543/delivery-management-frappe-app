"""Sales Dashboard: port of the old admin "Dashboard Summary" page.

* **Summary** (all time): orders = Sales Invoices not cancelled; active products =
  enabled sales Items; customers = customers with a submitted Sales Invoice; pending
  orders = draft Delivery Notes (goods not delivered yet).
* **Status** (period): every Sales Invoice by its status (drafts and cancelled included).
* **Area** (period) and **top products**: submitted sales of the Main Store's company (not
  cancelled, not fully returned), counted per POS Profile (branch); **Online** = no POS
  Profile and territory "All Territories". Top products subtract the returned units.
* The period is the Posting Date. Top products: 20 items by stock quantity (the
  delivery charge is not a product).

:func:`compute` builds the whole page at once (top products of every area included), so
it runs as one background job (``api.dashboard``).
"""

from __future__ import annotations

import frappe
from frappe.utils.caching import redis_cache
from frappe.utils import now_datetime

from delivery_management.slots.settings import get_settings

ONLINE = "online"
ONLINE_TERRITORY = "All Territories"
TOP = 20


def company() -> str | None:
	"""The dashboard shows one company: the Main Store's (Delivery Settings), else the default."""
	store = get_settings().main_warehouse
	return (store and frappe.db.get_value("Warehouse", store, "company")) or \
		frappe.db.get_single_value("Global Defaults", "default_company")


@redis_cache(ttl=600)
def summary() -> dict:
	"""All-time totals: counted again at most every 10 minutes."""
	co = {"company": company()}
	return {
		"orders": frappe.db.count("Sales Invoice", {"docstatus": ["<", 2], **co}),
		"products": frappe.db.count("Item", {"disabled": 0, "is_sales_item": 1}),
		"customers": frappe.db.sql("""select count(distinct customer) from `tabSales Invoice`
			where docstatus = 1 and company = %(company)s""", co)[0][0],
		"pending_orders": frappe.db.count("Delivery Note", {"docstatus": 0, "is_return": 0, **co}),
	}


def status_stats(start, end) -> list[dict]:
	return frappe.db.sql("""select status, count(*) as count from `tabSales Invoice`
		where company = %s and posting_date between %s and %s group by status order by count desc""",
		(company(), start, end), as_dict=True)


# Submitted sales of the period of the company, without credit notes. A sale with a
# credit note still counts unless everything was returned.
_SALES = """si.docstatus = 1 and si.is_return = 0 and si.company = %(company)s
	and si.posting_date between %(start)s and %(end)s"""
_NOT_ALL_RETURNED = """not (si.status = 'Credit Note Issued' and abs(si.base_grand_total + ifnull((select
	sum(r.base_grand_total) from `tabSales Invoice` r where r.return_against = si.name and r.docstatus = 1
	and r.is_return = 1), 0)) < 0.01)"""
# Online: the website's sales (no POS Profile) in the "All Territories" territory. A branch
# sale keeps its branch even when its territory is "All Territories": counted once.
_ONLINE = "si.territory = %(online)s and ifnull(si.pos_profile, '') = ''"


def _values(start, end, **extra) -> dict:
	return {"start": start, "end": end, "online": ONLINE_TERRITORY, "company": company(), **extra}


def area_stats(start, end) -> list[dict]:
	values = _values(start, end)
	where = f"{_SALES} and {_NOT_ALL_RETURNED}"
	rows = frappe.db.sql(f"""select si.pos_profile as area, count(*) as count from `tabSales Invoice` si
		where {where} and ifnull(si.pos_profile, '') != '' group by si.pos_profile order by si.pos_profile""",
		values, as_dict=True)
	online = frappe.db.sql(f"""select count(*) from `tabSales Invoice` si where {where} and {_ONLINE}""",
		values)[0][0]
	return [{"area": r.area, "label": r.area, "count": r.count} for r in rows] + \
		[{"area": ONLINE, "label": "Online", "count": online}]


def top_products(start, end, area: str | None = None) -> list[dict]:
	"""Sold quantity less what came back: a credit note's lines (negative) count with the sale
	they return (its date and branch)."""
	values = _values(start, end, area=area, top=TOP, charge=get_settings().delivery_charge_item or "")
	where = _SALES + " and item.item_code != %(charge)s"
	if area == ONLINE:
		where += " and " + _ONLINE
	elif area:
		where += " and si.pos_profile = %(area)s"
	return frappe.db.sql(f"""select item.item_code, item.item_name, sum(item.stock_qty) as qty
		from `tabSales Invoice Item` item
		join `tabSales Invoice` doc on doc.name = item.parent and doc.docstatus = 1
		join `tabSales Invoice` si on si.name = if(doc.is_return = 1, doc.return_against, doc.name)
		where {where} group by item.item_code, item.item_name having qty > 0
		order by qty desc, item.item_code limit %(top)s""",
		values, as_dict=True)


def compute(start, end) -> dict:
	areas = area_stats(start, end)
	return {
		"summary": summary(),
		"status": status_stats(start, end),
		"areas": areas,
		"top_products": {area: top_products(start, end, area or None) for area in [""] + [a["area"] for a in areas]},
		"filters": {"start_date": str(start), "end_date": str(end)},
		"generated_at": str(now_datetime()),
	}
