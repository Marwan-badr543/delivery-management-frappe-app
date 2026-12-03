"""TV (Xtream) accounts for POS sales.

A POS sale, Invoice or Order, gets one account per TV unit (stock UOM). An item is a
TV when it is one of the TV Items of Delivery Settings, or when its Item Group is one
of the TV Item Groups (or under one) and it is not an Excluded Item. Desk orders get
no accounts: only the POS submit (``orders.service``) calls ``add_to_pos_sale``.
They are made in a background job once the sale is saved (``add_to_pos_sale``).

The accounts live in the external accounts database (table ``lines``), not in ERPNext.
Usernames continue the member's ``ERP-<n>`` series, which the website orders also use,
so the next number is read from that database. The password is the customer's mobile.
The credentials go in ``posa_notes``, so they show on the invoice and the order.

A return or cancellation of TVs (``returns.service``) deletes as many accounts, the last
ones of the sale, once the return is saved.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import cint

from delivery_management.slots.cart import _group_range, bundle_components, stock_qty
from delivery_management.slots.settings import get_settings

USERNAME_PREFIX = "ERP-"
CREDENTIAL = re.compile(r"^(?:Username|Password) \((\d+)\): (.*)$")

_INSERT = """insert into `lines` (
	member_id, username, password, exp_date, admin_enabled, enabled, admin_notes, reseller_notes,
	bouquet, allowed_outputs, max_connections, is_restreamer, allowed_ips, allowed_ua, is_trial,
	created_at, created_by, is_mag, force_server_id, is_isplock, pin, pool
) values (%s, %s, %s, %s, 1, 1, '', '', '[2]', '[1,2]', 1, 0, '', '', 0, %s, 1, 0, 0, 0, '', '')"""


@dataclass(frozen=True)
class AccountsDB:
	host: str
	port: int
	database: str
	user: str
	password: str
	member_id: int
	valid_days: int

	def connect(self):
		import pymysql

		return pymysql.connect(host=self.host, port=self.port, user=self.user, password=self.password,
			database=self.database, autocommit=False, connect_timeout=10)


def get_accounts_db() -> AccountsDB | None:
	"""The accounts database, or None when Delivery Settings has no host (no accounts made)."""
	doc = frappe.get_cached_doc("Delivery Settings")
	if not doc.get("tv_account_host"):
		return None
	return AccountsDB(
		host=doc.tv_account_host,
		port=cint(doc.tv_account_port) or 3306,
		database=doc.tv_account_database,
		user=doc.tv_account_user,
		password=doc.get_password("tv_account_password", raise_exception=False) or "",
		member_id=cint(doc.tv_account_member_id),
		valid_days=cint(doc.tv_account_valid_days) or 365,
	)


def get_tv_item_codes(item_codes) -> set[str]:
	"""The subset of ``item_codes`` that are TVs."""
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


def tv_units(items) -> int:
	"""TV units in ``items``; a Product Bundle counts the TVs inside it (a bundle that is
	itself a TV item counts as one TV)."""
	lines = [(row.get("item_code"), stock_qty(row)) for row in items]
	components = bundle_components([code for code, _qty in lines])
	codes = get_tv_item_codes([code for code, _qty in lines]
		+ [part for parts in components.values() for part, _qty in parts])
	units = 0
	for code, qty in lines:
		if code in codes:
			units += cint(qty)
		elif code in components:
			units += sum(cint(qty * per) for part, per in components[code] if part in codes)
	return units


def add_to_pos_sale(invoice: str, sales_order: str | None = None) -> None:
	"""Queue the TV accounts of a POS sale, made once the sale is saved: the accounts server
	(up to a 10 s connect timeout and a row lock there) never holds up the POS request.
	The receipt printed right after the sale does not show them yet: reprint it."""
	if not get_accounts_db():
		return
	frappe.enqueue("delivery_management.orders.tv_accounts.make_for_pos_sale", queue="short",
		invoice=invoice, sales_order=sales_order, enqueue_after_commit=True,
		now=frappe.in_test)  # tests run it in the same transaction


def make_for_pos_sale(invoice: str, sales_order: str | None = None) -> None:
	"""Create the accounts for the TV units of a submitted POS sale and append them to
	the notes of its invoice and order.

	The last step of the POS submit, so a sale that fails makes no accounts. If the
	request still fails afterwards, the accounts are deleted again. If the accounts
	database is down, the sale stays without accounts (as in the old system) and an
	Error Log says why.
	"""
	db = get_accounts_db()
	if not db:
		return
	doc = frappe.get_doc("Sales Invoice", invoice)
	units = tv_units([row.as_dict() for row in doc.items])
	if not units:
		return
	password = doc.contact_mobile or frappe.db.get_value("Customer", doc.customer, "mobile_no")
	if not password:
		frappe.log_error(_("TV accounts not created"),
			_("Customer {0} has no mobile number, which is the account password.").format(doc.customer),
			reference_doctype="Sales Invoice", reference_name=invoice)
		return
	try:
		usernames = _insert_accounts(db, units, password)
	except Exception:
		frappe.log_error(_("TV accounts not created"), reference_doctype="Sales Invoice", reference_name=invoice)
		return
	frappe.db.after_rollback.add(lambda: _delete_accounts(db, usernames))
	credentials = [f"Username ({n}): {u}\nPassword ({n}): {password}" for n, u in enumerate(usernames, 1)]
	for doctype, name in (("Sales Invoice", invoice), ("Sales Order", sales_order)):
		if name:
			notes = frappe.db.get_value(doctype, name, "posa_notes")
			frappe.db.set_value(doctype, name, "posa_notes", "\n".join(filter(None, [notes, *credentials])),
				update_modified=False)


def remove_from_sale(invoice: str, sales_order: str | None, units: int) -> list[str]:
	"""``units`` TVs of the sale came back: delete that many of its accounts, the last
	ones listed in the invoice notes, and take their credentials off the invoice and
	order notes. The accounts database is changed only once the return is committed, so
	a return that fails deletes nothing. Returns the usernames deleted."""
	db = get_accounts_db()
	if not db or units <= 0:
		return []
	accounts = [(m.group(1), m.group(2)) for line in (frappe.db.get_value("Sales Invoice", invoice, "posa_notes") or "")
		.split("\n") if (m := CREDENTIAL.match(line)) and line.startswith("Username")]
	gone = accounts[-units:]
	if not gone:
		return []
	numbers = {n for n, _u in gone}
	for doctype, name in (("Sales Invoice", invoice), ("Sales Order", sales_order)):
		notes = name and frappe.db.get_value(doctype, name, "posa_notes")
		if notes:
			kept = [line for line in notes.split("\n") if not ((m := CREDENTIAL.match(line)) and m.group(1) in numbers)]
			frappe.db.set_value(doctype, name, "posa_notes", "\n".join(kept), update_modified=False)
	usernames = [u for _n, u in gone]
	frappe.db.after_commit.add(lambda: _delete_accounts(db, usernames))
	return usernames


def _insert_accounts(db: AccountsDB, units: int, password: str) -> list[str]:
	conn = db.connect()
	try:
		with conn.cursor() as cursor:
			cursor.execute(
				"select username from `lines` where member_id = %s and username like %s order by id desc limit 1 for update",
				(db.member_id, USERNAME_PREFIX + "%"),
			)
			row = cursor.fetchone()
			last = cint(row[0][len(USERNAME_PREFIX):]) if row else 0
			usernames = [f"{USERNAME_PREFIX}{str(last + n).zfill(2)}" for n in range(1, units + 1)]
			now = int(time.time())
			expires = now + db.valid_days * 86400
			cursor.executemany(_INSERT, [(db.member_id, u, password, expires, now) for u in usernames])
		conn.commit()
		return usernames
	except Exception:
		conn.rollback()
		raise
	finally:
		conn.close()


def _delete_accounts(db: AccountsDB, usernames: list[str]) -> None:
	"""Remove accounts: of a sale that failed after they were made, or of returned TVs."""
	try:
		conn = db.connect()
		try:
			with conn.cursor() as cursor:
				cursor.execute("delete from `lines` where member_id = %s and username in %s",
					(db.member_id, tuple(usernames)))
			conn.commit()
		finally:
			conn.close()
	except Exception:
		frappe.log_error(_("TV accounts not deleted: {0}").format(", ".join(usernames)))
