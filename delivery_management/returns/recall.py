"""Goods out with a driver that the customer returned or cancelled: the driver is told on
Telegram (the bot of the Telegram app, ``notification_management``) to bring them back.

* Part of a note taken off by the driver (``transit.service.take_off_note``) is cancelled on the
  order at once and the Treasury pays the customer back (``service.cancel_not_installed``).
* A whole note brought back ("Customer not found") returns to the store as a draft: then the
  POS or Customer Service cancels it like any goods not delivered."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from delivery_management.control import log


def out_with_drivers(sales_order: str) -> list[dict]:
	"""Draft notes of the order sent out with a driver: what is on the car."""
	return frappe.db.sql(
		"""select dn.name as delivery_note, dn.dm_driver as driver, dn.customer_name, dni.name as dn_detail,
			dni.so_detail, dni.item_name, dni.qty, dni.dm_take_off_qty
		from `tabDelivery Note` dn join `tabDelivery Note Item` dni on dni.parent = dn.name
		where dni.against_sales_order = %s and dn.docstatus = 0 and dn.is_return = 0
		and ifnull(dn.dm_delivery_status, '') != '' order by dn.name, dni.idx""",
		sales_order, as_dict=True)


def tell_driver(sales_order: str, lines: list, note: str | None = None) -> list[str]:
	"""``lines``: ``[{so_detail, qty}]`` the customer cancelled of goods on a car. Each note row is
	marked (``dm_take_off_qty``: the driver's screen shows it) and its driver gets a Telegram
	message. Returns the drivers told."""
	rows = out_with_drivers(sales_order)
	if not rows:
		frappe.throw(_("Nothing of {0} is out with a driver.").format(sales_order))
	marked: dict[str, list] = {}
	for line in lines or []:
		line = frappe._dict(line)
		left = flt(line.qty)
		if left <= 0:
			continue
		for r in [r for r in rows if r.so_detail == line.so_detail]:
			take = min(flt(r.qty) - flt(r.dm_take_off_qty), left)
			if take <= 0:
				continue
			r.dm_take_off_qty = flt(r.dm_take_off_qty) + take
			marked.setdefault(r.driver, []).append(frappe._dict(r, take=take))
			left -= take
		if left > 1e-6:
			frappe.throw(_("Only {0} of this item is on the car to cancel.").format(flt(line.qty) - left))
	if not marked:
		frappe.throw(_("Choose what the customer cancels."))
	for items in marked.values():
		for i in items:
			frappe.db.set_value("Delivery Note Item", i.dn_detail, "dm_take_off_qty", i.dm_take_off_qty, update_modified=False)
	told = []
	for driver, items in marked.items():
		chat = _chat_id(driver)
		if not chat:
			frappe.throw(_("{0} has no Telegram in Delivery Settings (Drivers tab), or never wrote to the bot. "
				"Call him.").format(frappe.utils.get_fullname(driver)), title=_("Driver not on Telegram"))
		text = "\n".join([
			_("The customer cancelled these goods: take them off the note (Items not delivered) and bring them back."),
			_("Customer: {0}").format(items[0].customer_name),
			*[f"• {i.delivery_note}: {i.item_name} × {flt(i.take):g}" for i in items],
			*([_("Note: {0}").format(note)] if note else []),
			_("Sent by {0}").format(frappe.utils.get_fullname(frappe.session.user)),
		])
		frappe.enqueue(_send, queue="short", enqueue_after_commit=True, chat_id=chat, text=text)
		log.add("Return requested", sales_order=sales_order, driver=driver,
			note=_("Driver told on Telegram to take off: {0}").format(", ".join(f"{i.item_name} × {flt(i.take):g}" for i in items))
			+ (f" ({note})" if note else ""))
		told.append(frappe.utils.get_fullname(driver))
	return told


def _chat_id(driver: str) -> str | None:
	if "notification_management" not in frappe.get_installed_apps():
		frappe.throw(_("Install the Telegram app (notification_management) to tell drivers."))
	username = next((r.telegram_username for r in frappe.get_cached_doc("Delivery Settings").get("driver_telegram") or []
		if r.driver == driver), None)
	if not username:
		return None
	return frappe.db.get_value("Telegram Users IDs", {"username": username.strip().lstrip("@")}, "chat_id")


def _send(chat_id: str, text: str) -> None:
	from notification_management.api.send_notification import BotToken, send_telegram_notification

	token = BotToken.get_bot_token()
	if token:
		send_telegram_notification(token, {"chat_id": chat_id, "text": text})
