"""OSRM (Docker, ``docker/maps``): drive minutes between points and road lines for the maps.

The server runs on this machine (``127.0.0.1:5000``, as on the old website). A site that runs
it elsewhere sets ``dm_osrm_url`` in its site_config.json. When OSRM does not answer, nothing
is booked on guessed times: the caller gets :class:`RoutingUnavailable` (as the old website).
"""

from __future__ import annotations

import frappe
import requests
from frappe import _

DEFAULT_URL = "http://127.0.0.1:5000"
DEFAULT_NOMINATIM_URL = "http://127.0.0.1:8088"
TIMEOUT = 5  # seconds; OSRM answers a Bahrain table in milliseconds


class RoutingUnavailable(frappe.ValidationError):
	pass


def _url() -> str:
	return (frappe.conf.get("dm_osrm_url") or DEFAULT_URL).rstrip("/")


def _get(path: str, params: dict) -> dict:
	try:
		response = requests.get(f"{_url()}{path}", params=params, timeout=TIMEOUT)
		data = response.json()
	except Exception as e:  # connection refused, timeout, bad JSON
		frappe.log_error(f"OSRM request failed: {e}", "Car routes: OSRM")
		raise RoutingUnavailable(_("The map routing service is not answering, so no time can be suggested or "
			"booked now. Try again in a minute; if it stays down, tell the system admin (docker: osrm)."))
	if data.get("code") != "Ok":
		raise RoutingUnavailable(_("The map routing service could not plan this route ({0}).").format(data.get("code")))
	return data


def table(points: list[tuple[float, float]]) -> list[list[float]]:
	"""``points`` = [(lat, lng), ...]. Drive MINUTES between every pair: ``m[i][j]`` = i -> j."""
	if len(points) < 2:
		return [[0.0]]
	coords = ";".join(f"{lng},{lat}" for lat, lng in points)
	data = _get(f"/table/v1/driving/{coords}", {"annotations": "duration"})
	return [[(seconds or 0) / 60 for seconds in row] for row in data["durations"]]


def road_legs(points: list[tuple[float, float]]) -> list[list[list[float]]]:
	"""Road path of each leg through ``points`` (lat, lng): ``[[[lng, lat], ...], ...]``, one per
	leg (ONE OSRM call). A straight leg when OSRM fails: the map still shows the stops in order."""
	straight = [[[a[1], a[0]], [b[1], b[0]]] for a, b in zip(points, points[1:])]
	if len(points) < 2:
		return []
	try:
		coords = ";".join(f"{lng},{lat}" for lat, lng in points)
		data = _get(f"/route/v1/driving/{coords}", {"overview": "false", "steps": "true", "geometries": "geojson"})
		legs = []
		for leg, line in zip(data["routes"][0]["legs"], straight):
			path = [c for step in leg["steps"] for c in step["geometry"]["coordinates"]]
			legs.append([line[0], *path, line[1]] if path else line)
		return legs
	except Exception:
		return straight


def search_address(text: str, limit: int = 6) -> list[dict]:
	"""Address search for the pin map (Nominatim, Docker), limited to Bahrain."""
	url = (frappe.conf.get("dm_nominatim_url") or DEFAULT_NOMINATIM_URL).rstrip("/")
	try:
		response = requests.get(f"{url}/search", timeout=TIMEOUT, params={"q": text, "format": "json",
			"limit": limit, "countrycodes": "bh", "accept-language": "en"})
		rows = response.json()
	except Exception as e:
		frappe.log_error(f"Nominatim request failed: {e}", "Car routes: Nominatim")
		frappe.throw(_("The address search is not answering. Move the pin by hand."))
	return [{"label": r.get("display_name"), "lat": float(r["lat"]), "lng": float(r["lon"])} for r in rows or []]
