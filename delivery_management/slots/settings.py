"""Typed access to the ``Delivery Settings`` single doctype."""

from dataclasses import dataclass

import frappe
from frappe.utils import cint, flt


@dataclass(frozen=True)
class SlotSettings:
	global_ac_daily_capacity: int
	slot_lead_time_hours: float
	booking_window_days: int
	ac_item_groups: tuple[str, ...]
	ac_excluded_item_groups: tuple[str, ...]
	ac_excluded_items: tuple[str, ...]
	main_warehouse: str | None
	transit_warehouse: str | None = None
	ac_tech_max_orders_per_day: int = 0
	delivery_charge_item: str | None = None
	auto_create_delivery_note: bool = True
	auto_delivery_note_company: str | None = None
	support_workshop_warehouse: str | None = None
	support_maint_service_person: str | None = None
	tv_items: tuple[str, ...] = ()
	tv_item_groups: tuple[str, ...] = ()
	tv_excluded_items: tuple[str, ...] = ()
	# Car routes
	default_car_units: int = 12
	far_order_minutes: int = 40
	store_loading_minutes: int = 10
	suggestions_count: int = 10
	no_install_minutes: int = 30
	ticket_pickup_minutes: int = 15
	goods_return_minutes: int = 15
	wall_installation_items: tuple[str, ...] = ()
	workshop_point: tuple[float, float] | None = None  # (lat, lng)


def get_settings() -> SlotSettings:
	doc = frappe.get_cached_doc("Delivery Settings")
	return SlotSettings(
		global_ac_daily_capacity=max(cint(doc.global_ac_daily_capacity), 0),
		slot_lead_time_hours=max(flt(doc.slot_lead_time_hours), 0.0),
		booking_window_days=cint(doc.booking_window_days) or 30,
		ac_item_groups=tuple(row.item_group for row in (doc.ac_item_groups or []) if row.item_group),
		ac_excluded_item_groups=tuple(row.item_group for row in (doc.ac_excluded_item_groups or [])),
		ac_excluded_items=tuple(row.item_code for row in (doc.ac_excluded_items or [])),
		main_warehouse=doc.main_warehouse or None,
		transit_warehouse=doc.get("transit_warehouse") or None,
		ac_tech_max_orders_per_day=max(cint(doc.get("ac_tech_max_orders_per_day")), 0),
		delivery_charge_item=doc.get("delivery_charge_item") or None,
		auto_create_delivery_note=bool(cint(doc.get("auto_create_delivery_note"))),
		auto_delivery_note_company=doc.get("auto_delivery_note_company") or None,
		support_workshop_warehouse=doc.get("support_workshop_warehouse") or None,
		support_maint_service_person=doc.get("support_maint_service_person") or None,
		tv_items=tuple(row.item_code for row in (doc.get("tv_items") or [])),
		tv_item_groups=tuple(row.item_group for row in (doc.get("tv_item_groups") or [])),
		tv_excluded_items=tuple(row.item_code for row in (doc.get("tv_excluded_items") or [])),
		default_car_units=_int(doc.get("default_car_units"), 12),
		far_order_minutes=_int(doc.get("far_order_minutes"), 40),
		store_loading_minutes=_int(doc.get("store_loading_minutes"), 10),
		suggestions_count=_int(doc.get("suggestions_count"), 10) or 10,
		no_install_minutes=_int(doc.get("no_install_minutes"), 30),
		ticket_pickup_minutes=_int(doc.get("ticket_pickup_minutes"), 15),
		goods_return_minutes=_int(doc.get("goods_return_minutes"), 15),
		wall_installation_items=tuple(row.item_code for row in (doc.get("wall_installation_items") or [])),
		workshop_point=_point(doc.get("workshop_latitude"), doc.get("workshop_longitude")),
	)


def _int(value, default: int) -> int:
	"""An Int setting; empty (never saved since the field was added) means the default."""
	return default if value is None or value == "" else max(cint(value), 0)


def _point(lat, lng) -> tuple[float, float] | None:
	return (flt(lat), flt(lng)) if flt(lat) and flt(lng) else None
