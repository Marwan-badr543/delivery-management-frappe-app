# Manual concurrency check (two real DB connections). Not part of run-tests.
# Usage (from the bench sites dir):
#   ../env/bin/python ../apps/delivery_management/delivery_management/tests/race_check.py <site> [car|ac]
"""Two real DB connections race for the same thing. Exactly one must win.

* ``car``: the same free time of the same car (both prepared before either commits, as two
  cashiers choosing the same suggestion).
* ``ac``: the last AC units of a day.

Creates its own _DM Race data and deletes it at the end."""
import datetime
import os
import sys
import threading
import time

import frappe

SITE = MODE = None  # set by main(): the site is always named, never a default
DATE = datetime.date(2031, 3, 4)
NOW = datetime.datetime(2031, 3, 3, 9, 0)
CAR, STORE, POINT = "_DM Race Car", "_DM Race Store", (26.2235, 50.5876)
results = {}
barrier = threading.Barrier(2)


def straight(points):
	return [[abs(a[0] - b[0]) * 200 + abs(a[1] - b[1]) * 200 for b in points] for a in points]


def setup():
	frappe.init(site=SITE)
	frappe.connect()
	frappe.set_user("Administrator")
	cleanup(commit=False)
	from delivery_management.slots import set_ac_day_capacity

	set_ac_day_capacity(DATE, 3)  # room for one 2-unit order, not two
	main = frappe.db.get_single_value("Delivery Settings", "main_warehouse")
	if not frappe.db.exists("Delivery Store", {"is_main": 1, "is_active": 1}):
		frappe.get_doc({"doctype": "Delivery Store", "store_name": STORE, "warehouse": main, "is_main": 1,
			"latitude": 26.21, "longitude": 50.58}).insert()
	frappe.get_doc({"doctype": "Delivery Car", "car_name": CAR, "shift_start": "08:00:00", "shift_end": "20:00:00",
		"max_units": 12, "main_driver": "Administrator"}).insert()
	refs = [frappe.get_doc({"doctype": "ToDo", "description": f"_DM race {i}"}).insert().name for i in range(2)]
	frappe.db.commit()
	frappe.destroy()
	return refs


def cleanup(commit=True):
	frappe.db.delete("Car Stop", {"car": CAR})
	frappe.db.delete("Car Route", {"car": CAR})
	frappe.db.delete("Delivery Car", {"name": CAR})
	frappe.db.delete("Delivery Store", {"name": STORE})
	frappe.db.delete("Delivery Slot Reservation", {"delivery_date": DATE, "slot_type": "AC"})
	frappe.db.delete("AC Day Capacity", {"delivery_date": DATE})
	frappe.db.delete("ToDo", {"description": ["like", "_DM race%"]})
	if commit:
		frappe.db.commit()


def worker(label, ref, hold):
	frappe.init(site=SITE)
	frappe.connect()
	frappe.set_user("Administrator")
	from unittest.mock import patch

	from delivery_management.routes import engine
	from delivery_management.slots import reserve

	try:
		if MODE == "car":
			with patch("delivery_management.routes.osrm.table", side_effect=straight):
				need = engine.Need(kind=engine.DELIVERY, lat=POINT[0], lng=POINT[1], minutes=30, units=1,
					stop_type=engine.TYPE_MANUAL)
				prep = engine.prepare(CAR, DATE, "11:00", need)
				barrier.wait()
				engine.commit(prep, reference=("ToDo", ref), info={"title": label}, now=NOW)
		else:
			barrier.wait()
			reserve("ToDo", ref, ac_date=DATE, ac_units=2, now=NOW)
		time.sleep(hold)  # keep the lock while the other one tries
		frappe.db.commit()
		results[label] = "WON"
	except Exception as e:
		frappe.db.rollback()
		results[label] = f"LOST: {type(e).__name__}: {e}"
	finally:
		frappe.destroy()


def main():
	global SITE, MODE
	if len(sys.argv) < 2:
		sys.exit("usage: race_check.py <site> [car|ac]")
	SITE, MODE = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "car")
	os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../../sites"))
	for round_ in range(3):
		run_round(round_)


def run_round(round_):
	refs = setup()
	threads = [threading.Thread(target=worker, args=(f"A{round_}", refs[0], 1.0)),
		threading.Thread(target=worker, args=(f"B{round_}", refs[1], 1.0))]
	[t.start() for t in threads]
	[t.join() for t in threads]
	frappe.init(site=SITE)
	frappe.connect()
	if MODE == "car":
		held = frappe.db.count("Car Stop", {"car": CAR, "state": "Planned", "stop_type": ["!=", "Depot"]})
	else:
		held = frappe.db.count("Delivery Slot Reservation", {"delivery_date": DATE, "slot_type": "AC",
			"status": "Reserved"})
	won = sum(v == "WON" for k, v in results.items() if k.endswith(str(round_)))
	print(f"round {round_}: {results}  held={held}")
	print("  ->", "PASS" if held == 1 and won == 1 else "FAIL")
	cleanup()
	frappe.destroy()


if __name__ == "__main__":
	main()
