"""A fresh site for the tests (CI, Docker): finished once, like the real one (Bahrain, BHD).

Runs as the app's ``before_tests`` hook. A site that already has a company (a dev site) is left
alone, so it costs nothing there; ``--skip-before-tests`` skips it anyway."""

import frappe
from frappe.utils import now_datetime


def before_tests():
	if frappe.db.count("Company"):
		return
	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

	year = now_datetime().year
	setup_complete({
		"language": "english", "country": "Bahrain", "timezone": "Asia/Bahrain", "currency": "BHD",
		"full_name": "Test User", "email": "test@example.com", "password": "test",
		"company_name": "_DM CI Home", "company_abbr": "CIH", "chart_of_accounts": "Standard",
		"fy_start_date": f"{year}-01-01", "fy_end_date": f"{year}-12-31",
	})
	# The tests post up to 30 months back (commission months) and book years ahead.
	for y in range(year - 3, year + 2):
		if not frappe.db.exists("Fiscal Year", {"year_start_date": f"{y}-01-01"}):
			frappe.get_doc({"doctype": "Fiscal Year", "year": str(y), "year_start_date": f"{y}-01-01",
				"year_end_date": f"{y}-12-31"}).insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: the tests roll back everything else
