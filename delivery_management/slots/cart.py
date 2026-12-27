"""Classify order lines into AC installations and normal delivery goods.

Every line falls in one of three kinds:

``ac``
    The Item Group is one of the configured AC groups or any group under one, and the
    line is not excluded. Each unit (in stock UOM) uses one unit of the day's AC
    installation capacity.
``ac_accessory``
    Under the AC group but excluded, either by group (e.g. ``Air Conditioner
    Accessory``) or by item (e.g. gas refill). These never use AC capacity.
    They travel with the installation when the order has AC units, and need a
    normal delivery slot only when the order has none.
``other``
    Everything else. A stock item needs a normal delivery slot; a non-stock line
    (service, charge) needs nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import frappe
from frappe import _
from frappe.utils import cint, flt

from delivery_management.slots.settings import get_settings

KIND_AC = "ac"
KIND_ACCESSORY = "ac_accessory"
KIND_OTHER = "other"


@dataclass
class CartProfile:
	ac_units: int = 0
	ac_items: list[str] = field(default_factory=list)
	accessory_items: list[str] = field(default_factory=list)
	other_stock_items: list[str] = field(default_factory=list)

	@property
	def has_ac(self) -> bool:
		return self.ac_units > 0

	@property
	def non_ac_items(self) -> list[str]:
		"""Lines that need a normal delivery slot."""
		return self.other_stock_items + ([] if self.has_ac else self.accessory_items)

	@property
	def has_non_ac(self) -> bool:
		return bool(self.non_ac_items)

	def as_dict(self) -> dict:
		return {
			"ac_units": self.ac_units,
			"has_ac": self.has_ac,
			"has_non_ac": self.has_non_ac,
			"ac_items": self.ac_items,
			"accessory_items": self.accessory_items,
			"non_ac_items": self.non_ac_items,
		}


def _group_range(group: str):
	return frappe.db.get_value("Item Group", group, ["lft", "rgt"])


def classify_items(item_codes) -> dict[str, str]:
	"""Map each item code to ``ac``, ``ac_accessory`` or ``other``."""
	item_codes = list({c for c in item_codes if c})
	kinds = {code: KIND_OTHER for code in item_codes}
	settings = get_settings()
	roots = [r for r in (_group_range(g) for g in settings.ac_item_groups) if r]
	if not item_codes or not roots:
		return kinds

	excluded_ranges = [r for r in (_group_range(g) for g in settings.ac_excluded_item_groups) if r]
	excluded_items = set(settings.ac_excluded_items)
	rows = frappe.db.sql(
		"""select i.name, g.lft, g.rgt
		from `tabItem` i join `tabItem Group` g on g.name = i.item_group
		where i.name in %(codes)s""",
		{"codes": tuple(item_codes)},
		as_dict=True,
	)
	for r in rows:
		if not any(r.lft >= lft and r.rgt <= rgt for lft, rgt in roots):
			continue
		excluded = r.name in excluded_items or any(
			r.lft >= ex_lft and r.rgt <= ex_rgt for ex_lft, ex_rgt in excluded_ranges
		)
		kinds[r.name] = KIND_ACCESSORY if excluded else KIND_AC
	return kinds


def get_tv_item_codes(item_codes) -> set[str]:
	"""The subset of ``item_codes`` that are TVs: a TV Item, or an item in a TV Item Group (sub-groups
	included) that is not an Excluded Item (Delivery Settings, next to the AC Item Groups)."""
	settings = get_settings()
	codes = {c for c in item_codes if c}
	listed = codes & set(settings.tv_items)
	rest = codes - listed - set(settings.tv_excluded_items)
	roots = [r for r in (_group_range(g) for g in settings.tv_item_groups) if r]
	if not rest or not roots:
		return listed
	rows = frappe.db.sql(
		"""select i.name, g.lft, g.rgt
		from `tabItem` i join `tabItem Group` g on g.name = i.item_group
		where i.name in %(codes)s""",
		{"codes": tuple(rest)},
		as_dict=True,
	)
	return listed | {r.name for r in rows if any(r.lft >= lft and r.rgt <= rgt for lft, rgt in roots)}


def get_ac_item_codes(item_codes) -> set[str]:
	"""The subset of ``item_codes`` that consume AC installation capacity."""
	return {code for code, kind in classify_items(item_codes).items() if kind == KIND_AC}


def is_ac_item(item_code: str) -> bool:
	return item_code in get_ac_item_codes([item_code])


def stock_qty(line) -> float:
	"""Quantity of a line in stock UOM (POS rows may have only ``qty`` and ``conversion_factor``)."""
	if line.get("stock_qty"):
		return flt(line.get("stock_qty"))
	return flt(line.get("qty")) * flt(line.get("conversion_factor") or 1)


def expand_bundles(lines: list[tuple[str, float]]) -> list[tuple[str, float]]:
	"""Replace each Product Bundle line by its component items.

	A bundle parent is a non-stock item, so without this a bundle of a TV and a
	bracket would book no delivery slot and an AC bundle no AC capacity.
	"""
	return _expand(lines, bundle_components([code for code, _qty in lines]))


def bundle_components(codes) -> dict[str, list[tuple[str, float]]]:
	"""``{bundle item: [(component, qty)]}`` for the Product Bundles among ``codes``."""
	codes = list({c for c in codes if c})
	if not codes:
		return {}
	bundles = dict(frappe.get_all("Product Bundle", filters={"new_item_code": ["in", codes], "disabled": 0},
		fields=["new_item_code", "name"], as_list=True))
	if not bundles:
		return {}
	components: dict[str, list] = {}
	for row in frappe.get_all("Product Bundle Item", filters={"parent": ["in", list(bundles.values())],
			"parenttype": "Product Bundle"}, fields=["parent", "item_code", "qty"], order_by="idx asc"):
		components.setdefault(row.parent, []).append((row.item_code, flt(row.qty)))
	return {code: components.get(bundle, []) for code, bundle in bundles.items()}


def _expand(lines, components: dict) -> list[tuple[str, float]]:
	expanded = []
	for code, qty in lines:
		if code in components:
			expanded += [(child, qty * child_qty) for child, child_qty in components[code]]
		else:
			expanded.append((code, qty))
	return expanded


def component_rows(items) -> list[dict]:
	"""Order lines as ``{item_code, stock_qty}`` with every bundle replaced by its components
	(what actually leaves the warehouse)."""
	return [{"item_code": code, "stock_qty": qty}
		for code, qty in expand_bundles([(it.get("item_code"), stock_qty(it)) for it in items if it.get("item_code")])]


def profile_cart(items) -> CartProfile:
	"""Build a :class:`CartProfile` from order lines (dicts or child docs). Bundles count by their components."""
	return profile_lines([items])[0]


def profile_lines(groups: list) -> list[CartProfile]:
	"""One :class:`CartProfile` per group of lines, the items read once for all the groups
	(e.g. each line of an order on its own, ``orders.delivery_note.split_by_order_type``)."""
	groups = [[(it.get("item_code"), stock_qty(it)) for it in g if it.get("item_code")] for g in groups]
	components = bundle_components([code for g in groups for code, _qty in g])
	groups = [_expand(g, components) for g in groups]
	codes = list({code for g in groups for code, _qty in g})
	kinds = classify_items(codes)
	stock_codes = set(
		frappe.get_all("Item", filters={"name": ["in", codes or [""]], "is_stock_item": 1}, pluck="name")
	)
	return [_profile(g, kinds, stock_codes) for g in groups]


def _profile(lines, kinds: dict, stock_codes: set) -> CartProfile:
	profile = CartProfile()
	for code, qty in lines:
		kind = kinds.get(code, KIND_OTHER)
		if kind == KIND_AC:
			profile.ac_units += cint(round(qty))
			_add(profile.ac_items, code)
		elif code not in stock_codes:
			continue
		elif kind == KIND_ACCESSORY:
			_add(profile.accessory_items, code)
		else:
			_add(profile.other_stock_items, code)
	return profile


def _add(bucket: list, code: str) -> None:
	if code not in bucket:
		bucket.append(code)


def service_item_codes(item_codes) -> set[str]:
	"""Items whose Item Group is a service group (name contains "service", e.g. ``Services``,
	``auto services``) or any group under one."""
	codes = list({c for c in item_codes if c})
	if not codes:
		return set()
	return set(frappe.db.sql_list(
		"""select i.name from `tabItem` i join `tabItem Group` g on g.name = i.item_group
		where i.name in %(codes)s and exists (select 1 from `tabItem Group` s
			where s.name like '%%service%%' and g.lft >= s.lft and g.rgt <= s.rgt)""",
		{"codes": tuple(codes)},
	))


def unit_counts(items) -> tuple[int, float]:
	"""``(ac_units, non_ac_units)`` of order lines, bundles counted by their components.

	Non-AC units are the stock lines that need a normal delivery: AC accessories count
	only when there is no AC unit (otherwise they go with the installation). Non-stock
	lines (delivery charge) and items of a service Item Group are not units, AC or not.
	"""
	return unit_counts_many([items])[0]


def unit_counts_many(groups: list) -> list[tuple[int, float]]:
	""":func:`unit_counts` of each group of lines (e.g. one per note), the items read once for all."""
	groups = [[(it.get("item_code"), stock_qty(it)) for it in g if it.get("item_code")] for g in groups]
	components = bundle_components([code for g in groups for code, _qty in g])
	groups = [_expand(g, components) for g in groups]
	codes = list({code for g in groups for code, _qty in g})
	services = service_item_codes(codes)
	kinds = classify_items(codes)
	stock_codes = set(
		frappe.get_all("Item", filters={"name": ["in", codes or [""]], "is_stock_item": 1}, pluck="name")
	)
	out = []
	for lines in groups:
		lines = [(code, qty) for code, qty in lines if code not in services]
		ac = sum(qty for code, qty in lines if kinds.get(code) == KIND_AC)
		accessories = sum(qty for code, qty in lines if kinds.get(code) == KIND_ACCESSORY and code in stock_codes)
		other = sum(qty for code, qty in lines if kinds.get(code, KIND_OTHER) == KIND_OTHER and code in stock_codes)
		ac_units = cint(round(ac))
		out.append((ac_units, flt(other + (0 if ac_units else accessories))))
	return out


# ---------------------------------------------------------------------------
# Car routes: space in the car and minutes at the customer
# ---------------------------------------------------------------------------


def car_units(items) -> int:
	"""Units the lines take in a car: AC units + TVs (Delivery Settings lists). Nothing else
	takes space. Bundles count by their components."""
	return car_units_many([items])[0]


def car_units_many(groups: list) -> list[int]:
	groups = [[(it.get("item_code"), stock_qty(it)) for it in g if it.get("item_code")] for g in groups]
	components = bundle_components([code for g in groups for code, _qty in g])
	groups = [_expand(g, components) for g in groups]
	per_item = item_car_units(list({code for g in groups for code, _qty in g}))
	return [cint(round(sum(qty * per_item.get(code, 0) for code, qty in g))) for g in groups]


def item_car_units(item_codes) -> dict[str, int]:
	"""Units one of each item takes in a car: its Item Group's Car Capacity, or (empty there) the
	nearest parent group's. No number on the way up = 0."""
	codes = tuple({c for c in item_codes if c})
	if not codes:
		return {}
	rows = frappe.db.sql(
		"""select i.name, (
			select p.dm_car_units from `tabItem Group` p
			where p.lft <= g.lft and p.rgt >= g.rgt and ifnull(p.dm_car_units, '') != ''
			order by p.lft desc limit 1) as units
		from `tabItem` i join `tabItem Group` g on g.name = i.item_group
		where i.name in %(codes)s""",
		{"codes": codes},
		as_dict=True,
	)
	return {r.name: max(cint(r.units), 0) for r in rows}


def validate_item_group(doc, method=None):
	"""Car Capacity: empty (as the parent group) or a whole number, 0 or more."""
	value = (doc.get("dm_car_units") or "").strip()
	if value and not (value.isdigit()):
		frappe.throw(_("Car Capacity must be a whole number (0 or more), or empty to use the parent group's."))
	doc.dm_car_units = value


def install_minutes(items) -> int:
	"""Minutes at the customer for these lines (as the old website): each stock item's Table
	Install Minutes, but Wall Install Minutes for as many TVs as the lines have Wall Installation
	Items (Delivery Settings). 0 = no item has minutes (the caller uses the default)."""
	settings = get_settings()
	lines = expand_bundles([(it.get("item_code"), stock_qty(it)) for it in items if it.get("item_code")])
	codes = list({code for code, _qty in lines})
	if not codes:
		return 0
	wall_items = set(settings.wall_installation_items)
	walls = sum(qty for code, qty in lines if code in wall_items)
	tvs = get_tv_item_codes(codes)
	times = {r.name: r for r in frappe.get_all("Item", filters={"name": ["in", codes], "is_stock_item": 1},
		fields=["name", "dm_table_minutes", "dm_wall_minutes"])}
	total = 0.0
	for code, qty in lines:
		row = times.get(code)
		if not row:
			continue
		wall = min(walls, qty) if code in tvs else 0
		walls -= wall
		total += wall * cint(row.dm_wall_minutes) + (qty - wall) * cint(row.dm_table_minutes)
	return cint(round(total))
