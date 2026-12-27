"""Self-contained POS/stock fixtures, built on their own company (``_DM Test Company``),
so test data never mixes with the site's real companies.

The company itself is made once and kept; everything else is created inside the test
transaction and rolled back afterwards.
"""

import frappe
from frappe.utils import add_days, nowdate

TEST_COMPANY = "_DM Test Company"
TEST_ABBR = "DMT"


def ensure_test_company():
	"""Create (once, committed) the test company with the accounts the app needs.
	Call right after a rollback, so nothing else is committed with it."""
	if frappe.db.exists("Company", TEST_COMPANY):
		return
	from delivery_management import install

	# Like the real company: the site's default currency (BHD), never a leftover one.
	currency = frappe.db.get_default("currency")
	home = frappe.get_cached_doc("Company", frappe.db.get_value("Company", {"default_currency": currency}, "name")
		or frappe.get_all("Company", pluck="name", limit=1)[0])
	frappe.get_doc({"doctype": "Company", "company_name": TEST_COMPANY, "abbr": TEST_ABBR,
		"default_currency": home.default_currency, "country": home.country,
		"chart_of_accounts": "Standard"}).insert(ignore_permissions=True)
	install.ensure_ac_installation_account()
	install.ensure_drivers_cash_account()
	install.ensure_repair_billing()
	bank = frappe.db.get_value("Account", {"company": TEST_COMPANY, "account_type": "Bank", "is_group": 0}) or \
		frappe.get_doc({"doctype": "Account", "account_name": "_DM Bank", "company": TEST_COMPANY, "account_type": "Bank",
			"parent_account": frappe.db.get_value("Account", {"company": TEST_COMPANY, "account_type": "Bank",
				"is_group": 1})}).insert(ignore_permissions=True).name
	cash = frappe.db.get_value("Account", {"company": TEST_COMPANY, "account_name": "Cash", "is_group": 0})
	for mode in frappe.get_all("Mode of Payment", fields=["name", "type"]):
		doc = frappe.get_doc("Mode of Payment", mode.name)
		if not any(r.company == TEST_COMPANY for r in doc.accounts):
			doc.append("accounts", {"company": TEST_COMPANY, "default_account": cash if mode.type == "Cash" else bank})
			doc.save(ignore_permissions=True)
	frappe.db.commit()


def company():
	return frappe.get_cached_doc("Company", TEST_COMPANY)


def warehouse(label):
	comp = company()
	name = f"{label} - {comp.abbr}"
	if not frappe.db.exists("Warehouse", name):
		frappe.get_doc({"doctype": "Warehouse", "warehouse_name": label, "company": comp.name,
			"parent_warehouse": f"All Warehouses - {comp.abbr}"}).insert()
	return name


def item_group(name, parent="All Item Groups", is_group=0):
	if not frappe.db.exists("Item Group", name):
		frappe.get_doc({"doctype": "Item Group", "item_group_name": name, "parent_item_group": parent,
			"is_group": is_group}).insert()
	return name


def item(code, group, serial=0, stock=1):
	if not frappe.db.exists("Item", code):
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": group,
			"stock_uom": "Nos", "is_stock_item": stock, "has_serial_no": serial, "include_item_in_manufacturing": 0,
			"is_sales_item": 1}).insert()
	return code


def receive(item_code, wh, qty, serials=None, posting_date=None, rate=10):
	"""Material Receipt. ``serials`` are explicit names, so tests can assert them."""
	se = frappe.get_doc({
		"doctype": "Stock Entry", "stock_entry_type": "Material Receipt", "company": company().name,
		"posting_date": posting_date or nowdate(), "set_posting_time": 1,
		"items": [{"item_code": item_code, "qty": qty, "t_warehouse": wh, "basic_rate": rate,
			"serial_no": "\n".join(serials) if serials else None, "conversion_factor": 1, "uom": "Nos"}],
	})
	se.insert()
	se.submit()
	return se


def customer(name="_DM Customer"):
	if not frappe.db.exists("Customer", name):
		frappe.get_doc({"doctype": "Customer", "customer_name": name, "customer_type": "Individual",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups",
			"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"}).insert()
	return name


def pos_profile(branch_wh, name="_DM POS"):
	comp = company()
	if not frappe.db.exists("POS Profile", name):
		frappe.get_doc({
			"doctype": "POS Profile", "name": name, "company": comp.name, "warehouse": branch_wh,
			"currency": comp.default_currency, "selling_price_list": _price_list(), "update_stock": 1,
			"write_off_account": comp.write_off_account, "write_off_cost_center": comp.cost_center,
			"cost_center": comp.cost_center,
			"payments": [{"mode_of_payment": "Cash", "default": 1}],
			# Not the user's default: a site may already have one (tests pass the profile by name).
			"applicable_for_users": [{"user": frappe.session.user, "default": 0}],
		}).insert()
	return name


def unlock_terminal(profile, user=None):
	"""POS Awesome V15 only accepts sales from a terminal unlocked by a cashier PIN.
	Mark ``user`` as the verified cashier of this session (what the PIN dialog does)."""
	from posawesome.posawesome.api.terminal_state import activate_verified_cashier

	user = user or frappe.session.user
	doc = frappe.get_doc("POS Profile", profile)
	if not any(row.user == user for row in doc.applicable_for_users):
		doc.append("applicable_for_users", {"user": user})
		doc.save()
	activate_verified_cashier(doc, user)


def opening_shift(profile):
	"""POS Awesome V15 only accepts invoices made inside an open shift of the current user."""
	user = frappe.session.user
	name = frappe.db.get_value("POS Opening Shift",
		{"pos_profile": profile, "user": user, "status": "Open", "docstatus": 1}, "name")
	if name:
		return name
	doc = frappe.get_doc({
		"doctype": "POS Opening Shift", "period_start_date": frappe.utils.now_datetime(), "posting_date": nowdate(),
		"company": company().name, "pos_profile": profile, "user": user,
		"balance_details": [{"mode_of_payment": "Cash", "amount": 0}],
	})
	doc.insert()
	doc.submit()
	return doc.name


def _price_list():
	"""A selling price list in the company currency, so no exchange rate is ever needed."""
	currency = company().default_currency
	name = frappe.db.get_value("Price List", {"selling": 1, "enabled": 1, "currency": currency}, "name")
	if not name:
		name = frappe.get_doc({"doctype": "Price List", "price_list_name": f"_DM Selling {currency}",
			"currency": currency, "selling": 1, "enabled": 1}).insert().name
	return name


class PosWorld:
	"""A complete little shop: main store, branch, AC + TV + accessory + service items."""

	def __init__(self):
		self.company = company()
		self.main = warehouse("_DM Main")
		self.branch = warehouse("_DM Branch")
		item_group("_DM AC", is_group=1)
		item_group("_DM AC Units", parent="_DM AC")
		item_group("_DM AC Accessory", parent="_DM AC")
		item_group("_DM Goods")
		self.ac = item("_DM AC 1.5T", "_DM AC Units", serial=1)
		self.gas = item("_DM Gas Refill", "_DM AC Units", serial=0)
		item_group("_DM TV Group")
		frappe.db.set_value("Item Group", "_DM TV Group", "dm_car_units", "1")  # a TV takes one unit in a car
		self.tv = item("_DM TV", "_DM TV Group", serial=1)
		self.pipe = item("_DM Copper Pipe", "_DM AC Accessory", serial=0)
		self.service = item("_DM Install Fee", "_DM Goods", serial=0, stock=0)

		old = add_days(nowdate(), -30)
		receive(self.ac, self.main, 2, ["_DMAC-M-OLD1", "_DMAC-M-OLD2"], posting_date=old)
		receive(self.ac, self.main, 2, ["_DMAC-M-NEW1", "_DMAC-M-NEW2"])
		receive(self.ac, self.branch, 1, ["_DMAC-B-1"])
		receive(self.tv, self.main, 3, ["_DMTV-M-1", "_DMTV-M-2", "_DMTV-M-3"])
		receive(self.tv, self.branch, 2, ["_DMTV-B-1", "_DMTV-B-2"])
		receive(self.pipe, self.main, 50)
		receive(self.pipe, self.branch, 5)
		receive(self.gas, self.main, 10)

		self.customer = customer()
		self.pos_profile = pos_profile(self.branch)
		self.opening_shift = opening_shift(self.pos_profile)
		unlock_terminal(self.pos_profile)

		settings = frappe.get_single("Delivery Settings")
		settings.update({"main_warehouse": self.main,
			"global_ac_daily_capacity": 20, "slot_lead_time_hours": 2, "booking_window_days": 30})
		settings.set("ac_item_groups", [{"item_group": "_DM AC"}])
		settings.set("ac_excluded_item_groups", [{"item_group": "_DM AC Accessory"}])
		settings.set("ac_excluded_items", [{"item_code": self.gas}])
		settings.set("tv_items", [{"item_code": self.tv}])  # a TV takes one unit of space in a car
		settings.save()

	# --------------------------------------------------------------- POS payload

	def draft_invoice(self, lines, discount_percentage=0):
		"""Create the draft exactly like POS Awesome does (``update_invoice``)."""
		from posawesome.posawesome.api.invoice_processing.creation import update_invoice

		doc = {
			"doctype": "Sales Invoice", "is_pos": 1, "pos_profile": self.pos_profile, "company": self.company.name,
			"customer": self.customer, "currency": self.company.default_currency,
			"selling_price_list": _price_list(), "update_stock": 1, "posting_date": nowdate(),
			"additional_discount_percentage": discount_percentage,
			"posa_pos_opening_shift": self.opening_shift,
			"items": [
				{"item_code": code, "qty": qty, "rate": rate, "price_list_rate": rate, "uom": "Nos",
					"conversion_factor": 1, "warehouse": self.branch, "posa_row_id": f"row{i}"}
				for i, (code, qty, rate) in enumerate(lines)
			],
			"payments": [{"mode_of_payment": "Cash", "amount": 0, "default": 1}],
		}
		saved = update_invoice(frappe.as_json(doc))
		# V15 returns the saved invoice as a dict (v14 returned the document).
		invoice = frappe.parse_json(frappe.as_json(saved if isinstance(saved, dict) else saved.as_dict()))
		for p in invoice["payments"]:
			p["amount"] = invoice["rounded_total"] or invoice["grand_total"]
		return invoice


def send_out(delivery_note, serials=None):
	"""The stock keeper hands the note's goods to its driver (one is assigned when it has
	none). ``serials``: ``{item: [..]}`` to scan; otherwise the serials already on the note,
	or the oldest free ones in the store."""
	from delivery_management.drivers import assignment as asg
	from delivery_management.transit import service as transit

	if frappe.db.get_value("Delivery Note", delivery_note, "dm_delivery_type") != asg.TYPE_AC:
		ensure_car_time(delivery_note)
	dn = frappe.get_doc("Delivery Note", delivery_note)
	if not dn.dm_driver:
		role = asg.ROLE_AC
		email = f"_dm.transit.{role.split()[0].lower()}@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc({"doctype": "User", "email": email, "first_name": f"Transit {role}",
				"send_welcome_email": 0, "user_type": "System User"}).insert(ignore_permissions=True)
		frappe.get_doc("User", email).add_roles(role)
		frappe.db.set_value("Delivery Note", dn.name, "dm_driver", email)
		dn.reload()
	return transit.dispatch(dn.name, scans_for(dn, serials))


def scans_for(dn, serials=None) -> dict:
	"""What the store scans to send a note out: ``serials`` ({item: [..]}), else the serials on the
	note, else the oldest free ones where its lines wait."""
	from delivery_management.orders.serial_choice import free_serials
	from delivery_management.transit import service as transit

	if isinstance(dn, str):
		dn = frappe.get_doc("Delivery Note", dn)
	pool = {code: list(sns) for code, sns in (serials or {}).items()}
	scans, taken = {}, set()
	for line in transit.stock_lines(dn):
		if not line.has_serial_no:
			continue
		need = int(line.qty)
		mine = pool.get(line.item_code) or line.serials or free_serials(line.item_code, line.warehouse, taken)
		scans[line.key] = mine[:need]
		taken.update(mine[:need])
		if line.item_code in pool:
			pool[line.item_code] = pool[line.item_code][need:]
	return scans


def ensure_car_time(delivery_note):
	"""A TV note made by hand gets the first suggested time of a car (one is made when the test has
	none), as the office would pick in Car Routes. OSRM is answered by straight lines."""
	from unittest.mock import patch

	from delivery_management.routes import cars as car_utils
	from delivery_management.routes import engine, stores
	from delivery_management.routes import orders as route_orders

	if frappe.db.get_value("Delivery Note", delivery_note, "dm_stop"):
		return
	main = frappe.db.get_single_value("Delivery Settings", "main_warehouse")
	if not frappe.db.exists("Delivery Store", {"is_main": 1, "is_active": 1, "warehouse": main}):
		# The test's own main store (the site's stores are off inside the test transaction).
		frappe.db.sql("update `tabDelivery Store` set is_active = 0, is_main = 0")
		frappe.db.delete("Delivery Store", {"warehouse": main})
		frappe.get_doc({"doctype": "Delivery Store", "store_name": "_DM Main Store", "warehouse": main, "is_main": 1,
			"latitude": MAIN_POINT[0], "longitude": MAIN_POINT[1]}).insert()
	if not car_utils.cars():
		RouteWorld._car("_DM Transit Car", tv_driver("_dm.transit.car@example.com"))
	day = add_days(nowdate(), 200)
	with patch("delivery_management.routes.osrm.table", side_effect=straight_minutes):
		dn = frappe.get_doc("Delivery Note", delivery_note)
		if not (dn.get("dm_latitude") and dn.get("dm_longitude")):
			frappe.db.set_value("Delivery Note", dn.name, {"dm_latitude": CUSTOMER_POINT[0],
				"dm_longitude": CUSTOMER_POINT[1]}, update_modified=False)
			dn.reload()
		options = engine.suggest(day, route_orders.note_need(dn))
		if not options:
			raise AssertionError(f"no car time for {dn.name} (stores: {stores.active_stores()})")
		o = options[0]
		route_orders.book_note(dn.name, o["car"], day, o["arrive"], o.get("load_at"))


def deliver_note(delivery_note, serials=None):
	"""Sent out, then delivered by the office: the note is submitted."""
	from delivery_management.api.drivers import mark_delivered_by_office

	send_out(delivery_note, serials)
	mark_delivered_by_office(delivery_note)


# ---------------------------------------------------------------------------
# Car routes
# ---------------------------------------------------------------------------

# Points in Bahrain (lat, lng). Straight-line minutes at 30 km/h stand in for OSRM.
MAIN_POINT = (26.2100, 50.5800)
BRANCH_POINT = (26.1300, 50.5550)
CUSTOMER_POINT = (26.2235, 50.5876)
FAR_POINT = (26.0500, 50.5100)


def straight_minutes(points):
	import math

	def km(a, b):
		dlat, dlng = math.radians(b[0] - a[0]), math.radians(b[1] - a[1])
		h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.sin(dlng / 2) ** 2
		return 6371 * 2 * math.asin(math.sqrt(h))

	return [[km(a, b) * 2 for b in points] for a in points]  # 30 km/h = 2 min per km


class RouteWorld:
	"""The main store and the branch as Delivery Stores, the workshop point, and one car with its
	main driver. OSRM is answered by straight lines, so no map server is needed. Call
	``stop()`` in tearDown (or use ``case.addCleanup``)."""

	def __init__(self, case, main: str, branch: str | None = None, cars: int = 1):
		from unittest.mock import patch

		for target in ("delivery_management.routes.osrm.table",):
			p = patch(target, side_effect=straight_minutes)
			p.start()
			case.addCleanup(p.stop)
		p = patch("delivery_management.routes.osrm.road_legs",
			side_effect=lambda pts: [[[a[1], a[0]], [b[1], b[0]]] for a, b in zip(pts, pts[1:])])
		p.start()
		case.addCleanup(p.stop)
		frappe.db.set_single_value("Delivery Settings", {"workshop_latitude": MAIN_POINT[0] + 0.01,
			"workshop_longitude": MAIN_POINT[1] + 0.01})
		frappe.clear_document_cache("Delivery Settings", "Delivery Settings")
		frappe.db.delete("Delivery Store", {"warehouse": ["in", [w for w in (main, branch) if w]]})
		self.main_store = self._store("_DM Main Store", main, 1, MAIN_POINT)
		self.branch_store = self._store("_DM Branch Store", branch, 0, BRANCH_POINT) if branch else None
		self.drivers = [tv_driver(f"_dm.car{n}@example.com") for n in range(1, cars + 1)]
		self.cars = [self._car(f"_DM Car {n}", d) for n, d in enumerate(self.drivers, 1)]
		self.car = self.cars[0]
		self.driver = self.drivers[0]
		# Only these stores and cars plan (the site's own are off inside the test transaction).
		frappe.db.sql("update `tabDelivery Car` set is_active = 0 where name not in %s", (tuple(self.cars),))
		frappe.db.sql("update `tabDelivery Store` set is_active = 0 where name not in %s",
			(tuple(s for s in (self.main_store, self.branch_store) if s),))

	@staticmethod
	def _store(name, wh, is_main, point):
		if frappe.db.exists("Delivery Store", name):
			frappe.delete_doc("Delivery Store", name, force=True)
		return frappe.get_doc({"doctype": "Delivery Store", "store_name": name, "warehouse": wh, "is_main": is_main,
			"latitude": point[0], "longitude": point[1]}).insert().name

	@staticmethod
	def _car(name, driver):
		if frappe.db.exists("Delivery Car", name):
			frappe.db.delete("Car Stop", {"car": name})
			frappe.db.delete("Car Route", {"car": name})
			frappe.db.delete("Car Blocked Time", {"car": name})
			frappe.delete_doc("Delivery Car", name, force=True)
		return frappe.get_doc({"doctype": "Delivery Car", "car_name": name, "shift_start": "08:00:00",
			"shift_end": "20:00:00", "max_units": 12, "main_driver": driver,
			"staff": [{"user": driver}]}).insert().name

	@staticmethod
	def best(answer: dict, **match) -> dict:
		"""The first suggestion (best first) that matches ``match`` (e.g. ``car=..``, ``load_at=..``)."""
		for o in answer["options"]:
			if all(o.get(k) == v for k, v in match.items()):
				return o
		raise AssertionError(f"no suggestion with {match}: {answer}")

	@staticmethod
	def pos_delivery(option: dict, day, point=CUSTOMER_POINT, **extra) -> dict:
		"""The POS payload's car-time fields for a chosen suggestion."""
		return {"car": option["car"], "delivery_date": str(day), "delivery_time": option["arrive"],
			"load_at": option.get("load_at"), "latitude": point[0], "longitude": point[1], **extra}


def tv_driver(email):
	if not frappe.db.exists("User", email):
		frappe.get_doc({"doctype": "User", "email": email, "first_name": email.split("@")[0],
			"send_welcome_email": 0, "user_type": "System User"}).insert(ignore_permissions=True)
	frappe.get_doc("User", email).add_roles("TV Driver")
	return email
