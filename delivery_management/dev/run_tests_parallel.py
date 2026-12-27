"""Run the app's tests on several test sites at once (one site = one worker).

    env/bin/python apps/delivery_management/delivery_management/dev/run_tests_parallel.py      (from the bench folder)

The test sites are made by ``make_test_site.sh`` (COUNT=4 makes dmtest1..4.localhost). Every worker
takes the next test module from one queue (the biggest files first), so a slow module never leaves
the other workers idle. Each site has its own database, so the workers never touch each other.

Options: ``--sites a b ...`` (default: every dmtestN.localhost folder), ``--module test_orders``
(repeat to run only some), ``--shard 2/4`` (only every 4th module from the 2nd: one CI machine of 4).
Exit code 1 if any module fails; the failing output is printed at the end.
"""

import argparse
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

BENCH = Path(__file__).resolve().parents[4]
APP = BENCH / "apps" / "delivery_management" / "delivery_management"


def modules() -> list[str]:
	"""Every test module of the app, the biggest file first (a rough measure of its time)."""
	files = sorted(APP.rglob("test_*.py"), key=lambda f: f.stat().st_size, reverse=True)
	return [".".join(f.relative_to(APP.parent).with_suffix("").parts) for f in files]


def default_sites() -> list[str]:
	return sorted(p.name for p in (BENCH / "sites").glob("dmtest*.localhost") if (p / "site_config.json").exists())


def main() -> int:
	parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument("--sites", nargs="+", default=None)
	parser.add_argument("--module", action="append", default=None, help="only these modules (e.g. test_orders)")
	parser.add_argument("--shard", default=None, help="N/M: this machine's share when M machines split the tests")
	args = parser.parse_args()
	sites = args.sites or default_sites()
	if not sites:
		print("No test sites. Make them first: COUNT=4 bash apps/delivery_management/delivery_management/dev/make_test_site.sh")
		return 2
	todo = modules()
	if args.module:
		todo = [m for m in todo if m.rsplit(".", 1)[-1] in args.module or m in args.module]
	if args.shard:
		# Dealt like cards, biggest first: every machine gets a similar share of the slow modules.
		n, total = (int(x) for x in args.shard.split("/"))
		todo = todo[n - 1::total]
	jobs: queue.Queue = queue.Queue()
	for m in todo:
		jobs.put(m)
	results: list[tuple[str, str, bool, float, str]] = []
	lock = threading.Lock()
	start = time.monotonic()

	def worker(site: str):
		while True:
			try:
				module = jobs.get_nowait()
			except queue.Empty:
				return
			began = time.monotonic()
			run = subprocess.run(["bench", "--site", site, "run-tests", "--module", module, "--skip-before-tests"],
				cwd=BENCH, capture_output=True, text=True)
			output = run.stdout + run.stderr
			ok = run.returncode == 0
			took = time.monotonic() - began
			with lock:
				results.append((module, site, ok, took, output))
				print(f"{'ok  ' if ok else 'FAIL'} {took:6.1f}s  {module.rsplit('.', 1)[-1]:32} {site}", flush=True)

	threads = [threading.Thread(target=worker, args=(s,)) for s in sites]
	for t in threads:
		t.start()
	for t in threads:
		t.join()
	failed = [r for r in results if not r[2]]
	for module, site, _ok, _took, output in failed:
		print(f"\n===== {module} on {site} =====\n{output[-6000:]}")
	print(f"\n{len(results) - len(failed)}/{len(results)} modules passed on {len(sites)} sites "
		f"in {time.monotonic() - start:.0f}s")
	return 1 if failed else 0


if __name__ == "__main__":
	sys.exit(main())
