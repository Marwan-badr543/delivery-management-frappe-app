// Car routes in the browser: one map and one time picker for every screen (Car Routes, Delivery
// Schedule, the Delivery Note form, Support, Return Requests, the POS).
//
//   dm_routes.DayMap      a map of Bahrain: the cars' routes and stops of a day, the stores, the
//                         workshop, and (optionally) a pin the user moves.
//   dm_routes.pick_time   a dialog: put the pin, choose a day, choose one of the suggested times.
//
// The map library (MapLibre, ~1 MB) and the tiles (bahrain.pmtiles, 6 MB, cached by the browser)
// load only when a map is first shown. Browsers never call OSRM / Nominatim: the server does.

frappe.provide("dm_routes");

const MAP_URL = "/assets/delivery_management/map";
const BAHRAIN = [[50.2, 25.5], [51.0, 26.7]];
const MAX_BOUNDS = [[49.9, 25.3], [51.3, 26.9]];
const LABEL_EN = ["coalesce", ["get", "name:en"], ["get", "name:latin"], ""];
const API = "delivery_management.api.routes.";
const esc = (s) => frappe.utils.escape_html(s == null ? "" : String(s));

// ---------------------------------------------------------------- library + style (once per page)

let ready = null;

dm_routes.load = function () {
	if (!ready) {
		ready = (async () => {
			await frappe.require([`${MAP_URL}/lib/maplibre-gl.css`, `${MAP_URL}/lib/maplibre-gl.js`, `${MAP_URL}/lib/pmtiles.js`]);
			// The whole tile file at once (cached by the browser): no HTTP Range needed.
			const res = await fetch(`${MAP_URL}/bahrain.pmtiles`);
			if (!res.ok) throw new Error(__("The map files are missing (docker/maps/copy_from_v2.sh)."));
			const file = new File([await res.blob()], "bahrain.pmtiles");
			const protocol = new pmtiles.Protocol();
			protocol.add(new pmtiles.PMTiles(new pmtiles.FileSource(file)));
			maplibregl.addProtocol("pmtiles", protocol.tile);
			return build_style(await (await fetch(`${MAP_URL}/style.json`)).json());
		})();
		ready.catch(() => (ready = null)); // try again next time
	}
	return ready;
};

function scale(size) {
	if (typeof size === "number") return size * 1.5;
	if (size && size.stops) return { ...size, stops: size.stops.map(([z, v]) => [z, v * 1.5]) };
	return 14;
}

// The old website's style, pointed at our own files, English labels, readable size.
function build_style(raw) {
	const base = window.location.origin + MAP_URL;
	const style = JSON.parse(JSON.stringify(raw));
	const src = Object.keys(style.sources)[0];
	style.sources[src] = { type: "vector", url: "pmtiles://bahrain.pmtiles", attribution: "© OpenStreetMap contributors" };
	style.glyphs = `${base}/fonts/{fontstack}/{range}.pbf`;
	style.sprite = `${base}/sprites/sprite`;
	for (const l of style.layers) {
		if (l.type !== "symbol" || !l.layout || !("text-field" in l.layout)) continue;
		const place = l["source-layer"] === "place";
		l.layout["text-font"] = [place ? "Noto Sans Bold" : "Noto Sans Regular"];
		l.layout["text-size"] = scale(l.layout["text-size"] ?? 10);
		l.layout["text-field"] = LABEL_EN;
		l.paint = { ...(l.paint || {}), "text-color": place ? "#111" : "#333", "text-halo-color": "#fff", "text-halo-width": 1.5 };
		if (l["source-layer"] === "transportation_name") l.minzoom = 13;
	}
	return style;
}

function arrow_image() {
	const c = document.createElement("canvas");
	c.width = c.height = 24;
	const g = c.getContext("2d");
	g.beginPath();
	g.moveTo(5, 4);
	g.lineTo(21, 12);
	g.lineTo(5, 20);
	g.lineTo(9, 12);
	g.closePath();
	g.fill();
	return g.getImageData(0, 0, 24, 24);
}

// ---------------------------------------------------------------- the map

const STATE_ICON = { Done: "✓", Missed: "✕" };
const TYPE_LABEL = {
	Delivery: __("Delivery"), Pickup: __("Pickup"), "Store Pickup": __("Load"), Workshop: __("Workshop"),
	Manual: __("Manual stop"), Depot: __("Main store"),
};

/** The stores and the workshop (``api.routes.get_map_points``), read once per page. */
let places_promise = null;
dm_routes.load_places = function () {
	if (!places_promise) {
		places_promise = frappe.xcall(API + "get_map_points").catch(() => {
			places_promise = null;
			return {};
		});
	}
	return places_promise;
};

dm_routes.DayMap = class DayMap {
	/**
	 * opts: { height, pin: bool, on_pin(lat, lng), on_stop(stop),
	 *         filters: false (no bar above the map), places: false (the caller gives the stores) }
	 * The bar above every map: each store and each car can be hidden, and the routes drawn
	 * straight or along the roads (the same on every screen, the POS too).
	 */
	constructor(wrapper, opts = {}) {
		this.opts = opts;
		this.markers = [];
		this.seq = 0; // bumped by every new drawing: a late answer of an older one is dropped
		this.hidden_stores = new Set();
		this.hidden_cars = new Set();
		this.road_mode = false;
		this.places = null; // {stores, workshop}
		this.data = { cars: [], routes: [], stops: [] }; // the day (show_day)
		this.points = null; // plain pins (show_points)
		this.roads = null; // road paths of the day, read on the first "Roads"
		this.road_loader = null; // () -> Promise<lines>, set by whoever shows the day
		const $wrap = $(wrapper).empty();
		this.$bar = opts.filters === false ? null : $(`<div class="dm-map-bar"></div>`).appendTo($wrap).hide();
		this.$el = $(`<div class="dm-map" style="height:${opts.height || 460}px"></div>`).appendTo($wrap);
		this.$el.html(`<div class="dm-map-msg">${__("Loading the map…")}</div>`);
		this.ready = dm_routes.load().then((style) => this._make(style)).catch((e) => {
			this.$el.html(`<div class="dm-map-msg text-danger">${esc(e.message || e)}</div>`);
			throw e;
		});
		if (opts.places !== false) {
			this.ready.then(() => dm_routes.load_places()).then((p) => !this.places && this.show_places(p)).catch(() => {});
		}
	}

	_make(style) {
		this.$el.empty();
		const map = (this.map = new maplibregl.Map({
			container: this.$el[0], style, bounds: BAHRAIN, maxBounds: MAX_BOUNDS, attributionControl: { compact: true },
		}));
		map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
		return new Promise((resolve) => map.on("load", () => {
			map.addImage("dm_arrow", arrow_image(), { sdf: true });
			map.addSource("dm_routes", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
			map.addLayer({ id: "dm_routes_line", type: "line", source: "dm_routes",
				layout: { "line-join": "round", "line-cap": "round" },
				paint: { "line-color": ["get", "color"], "line-width": 4, "line-opacity": 0.85 } });
			map.addLayer({ id: "dm_routes_arrow", type: "symbol", source: "dm_routes",
				layout: { "symbol-placement": "line-center", "icon-image": "dm_arrow", "icon-allow-overlap": true,
					"icon-ignore-placement": true, "icon-rotation-alignment": "map" },
				paint: { "icon-color": ["get", "color"], "icon-halo-color": "#fff", "icon-halo-width": 1.5 } });
			map.addLayer({ id: "dm_routes_units", type: "symbol", source: "dm_routes",
				layout: { "symbol-placement": "line-center", "text-field": ["get", "units"], "text-font": ["Noto Sans Bold"],
					"text-size": 12, "text-offset": [0, -1.3], "text-rotation-alignment": "viewport",
					"text-allow-overlap": true, "text-ignore-placement": true },
				paint: { "text-color": ["get", "color"], "text-halo-color": "#fff", "text-halo-width": 2 } });
			if (this.opts.pin) map.on("click", (e) => this.set_pin(e.lngLat.lat, e.lngLat.lng, true));
			resolve(map);
		}));
	}

	/** The pin (the customer's place). ``moved``: the user moved it (on_pin is called). */
	clear_pin() {
		if (this.pin) this.pin.remove();
		this.pin = null;
	}

	set_pin(lat, lng, moved = false, fly = false) {
		if (!this.map || !lat || !lng) return; // before the map is ready: the caller sets it on ready
		if (!this.pin) {
			this.pin = new maplibregl.Marker({ color: "#e3120b", draggable: !!this.opts.pin }).setLngLat([lng, lat]).addTo(this.map);
			this.pin.on("dragend", () => {
				const p = this.pin.getLngLat();
				this.opts.on_pin && this.opts.on_pin(p.lat, p.lng);
			});
		} else {
			this.pin.setLngLat([lng, lat]);
		}
		if (fly) this.map.flyTo({ center: [lng, lat], zoom: Math.max(this.map.getZoom(), 15) });
		if (moved && this.opts.on_pin) this.opts.on_pin(lat, lng);
	}

	_marker(lat, lng, el, popup) {
		const m = new maplibregl.Marker({ element: el }).setLngLat([lng, lat]).addTo(this.map);
		if (popup) m.setPopup(new maplibregl.Popup({ offset: 14, maxWidth: "280px" }).setHTML(popup));
		this.markers.push(m);
		return m;
	}

	/** The fixed places: stores (the main store bigger) and the workshop. */
	show_places(data) {
		this.places = { stores: (data && data.stores) || [], workshop: (data && data.workshop) || null };
		this._render();
	}

	/** Plain pins (AC jobs have no car route): ``[{lat, lng, label, title, color, on_click}]``. */
	show_points(points) {
		this.seq += 1; // drops a day still loading
		this.data = { cars: [], routes: [], stops: [] };
		this.roads = null;
		this.road_loader = null;
		this.points = points || [];
		this._render();
		this.fit(this.points.map((p) => [p.lat, p.lng]));
	}

	/** A day of ``api.routes.get_day_map``: routes (straight, or the roads with "Roads"), numbered stops. */
	show_day(data) {
		this.data = { cars: data.cars || [], routes: data.routes || [], stops: data.stops || [] };
		this.points = null;
		this.roads = null;
		if (data.stores) this.places = { stores: data.stores, workshop: data.workshop || null };
		this.colors = Object.fromEntries(this.data.cars.map((c) => [c.name, c.color || "#2e6f8e"]));
		this.max_units = Object.fromEntries(this.data.cars.map((c) => [c.name, c.max_units]));
		this.stops = Object.fromEntries(this.data.stops.map((s) => [s.name, s]));
		this._render();
		if (this.road_mode) this._load_roads();
	}

	/** Road paths (``get_road_lines``): drawn in place of the straight lines while "Roads" is on. */
	show_roads(lines) {
		this.roads = lines || [];
		this._draw_lines();
	}

	set_road_mode(on) {
		this.road_mode = !!on;
		if (on && !this.roads) this._load_roads();
		this._draw_lines();
		this._render_bar();
	}

	_load_roads() {
		if (!this.road_loader) return;
		const seq = this.seq;
		Promise.resolve(this.road_loader()).then((lines) => seq === this.seq && this.show_roads(lines)).catch(() => {});
	}

	_shown(car) {
		return !this.hidden_cars.has(car);
	}

	_render() {
		if (!this.map) return;
		for (const m of this.markers) m.remove();
		this.markers = [];
		const places = this.places || {};
		for (const s of places.stores || []) {
			if (this.hidden_stores.has(s.name) || !s.lat || !s.lng) continue;
			const el = $(`<div class="dm-place ${s.is_main ? "main" : ""}"><span></span><b>${esc(s.store_name)}</b></div>`)[0];
			this._marker(s.lat, s.lng, el);
		}
		if (places.workshop && !this.hidden_stores.has("__workshop")) {
			const el = $(`<div class="dm-place workshop"><span></span><b>${__("Workshop")}</b></div>`)[0];
			this._marker(places.workshop.lat, places.workshop.lng, el);
		}
		for (const p of this.points || []) {
			if (!p.lat || !p.lng) continue;
			const el = $(`<div class="dm-stop" style="--c:${p.color || "#2e6f8e"}">${esc(p.label || "")}</div>`)[0];
			el.title = p.title || "";
			if (p.on_click) el.addEventListener("click", p.on_click);
			this._marker(p.lat, p.lng, el);
		}
		const count = {};
		for (const s of this.data.stops) {
			if (s.type === "Depot") continue;
			const partner = ["Store Pickup", "Workshop"].includes(s.type);
			if (!partner) count[s.car] = (count[s.car] || 0) + 1; // customers numbered in the car's order (as the lists)
			if (!this._shown(s.car)) continue;
			const color = (this.colors || {})[s.car] || "#555";
			const label = STATE_ICON[s.state] || (partner ? "⇅" : count[s.car]);
			// The arrival time in small print under the stop (it must not cover the map).
			const el = $(`<div class="dm-stop ${(s.state || "").toLowerCase()}" style="--c:${color}">${label}`
				+ `<span class="dm-stop-time">${esc(String(s.start || "").slice(0, 5))}</span></div>`)[0];
			el.title = `${s.start} ${s.title || TYPE_LABEL[s.type] || ""}`;
			const m = this._marker(s.lat, s.lng, el, this._popup(s));
			if (this.opts.on_stop) el.addEventListener("click", () => this.opts.on_stop(s, m));
		}
		this._draw_lines();
		this._render_bar();
	}

	_draw_lines() {
		if (this.road_mode && this.roads) {
			return this._draw_routes(this.roads.filter((r) => this._shown(r.car)));
		}
		this._draw_routes(this.data.routes.filter((r) => this._shown(r.car)).map((r) => {
			const a = this.stops[r.from], b = this.stops[r.to];
			return a && b ? { ...r, path: [[a.lng, a.lat], [b.lng, b.lat]] } : null;
		}).filter(Boolean));
	}

	/** The bar above the map: stores, cars, straight / roads. */
	_render_bar() {
		if (!this.$bar) return;
		const stores = ((this.places && this.places.stores) || []).filter((s) => s.lat && s.lng);
		const cars = this.data.cars || [];
		const chip = (key, on, label, extra = "") =>
			`<button type="button" class="dm-chip ${on ? "" : "off"}" data-key="${esc(key)}" aria-pressed="${on}">${extra}${esc(label)}</button>`;
		let html = "";
		if (stores.length) {
			html += `<div class="dm-bar-group"><span class="dm-bar-label">${__("Stores")}</span>`
				+ stores.map((s) => chip("s:" + s.name, !this.hidden_stores.has(s.name), s.store_name)).join("")
				+ (this.places.workshop ? chip("s:__workshop", !this.hidden_stores.has("__workshop"), __("Workshop")) : "")
				+ `<button type="button" class="dm-chip all" data-key="stores">${this.hidden_stores.size ? __("Show all") : __("Hide all")}</button></div>`;
		}
		if (cars.length) {
			html += `<div class="dm-bar-group"><span class="dm-bar-label">${__("Cars")}</span>`
				+ cars.map((c) => chip("c:" + c.name, this._shown(c.name), c.car_name || c.name,
					`<i class="dm-chip-dot" style="background:${esc(c.color || "#2e6f8e")}"></i>`)).join("")
				+ (cars.length > 1 ? `<button type="button" class="dm-chip all" data-key="cars">${this.hidden_cars.size ? __("Show all") : __("Hide all")}</button>` : "")
				+ `</div><div class="dm-line-mode" role="group" aria-label="${__("Route lines")}">
					<button type="button" class="${this.road_mode ? "" : "active"}" data-key="straight">${__("Straight")}</button>
					<button type="button" class="${this.road_mode ? "active" : ""}" data-key="roads">${__("Roads")}</button></div>`;
		}
		this.$bar.html(html).toggle(!!html);
		this.$bar.find("button").on("click", (e) => this._bar_click($(e.currentTarget).data("key")));
	}

	_bar_click(key) {
		const toggle = (set, value) => (set.has(value) ? set.delete(value) : set.add(value));
		if (key === "straight" || key === "roads") return this.set_road_mode(key === "roads");
		if (key === "stores") {
			const names = [...((this.places && this.places.stores) || []).map((s) => s.name), "__workshop"];
			if (this.hidden_stores.size) this.hidden_stores.clear();
			else names.forEach((n) => this.hidden_stores.add(n));
		} else if (key === "cars") {
			if (this.hidden_cars.size) this.hidden_cars.clear();
			else this.data.cars.forEach((c) => this.hidden_cars.add(c.name));
		} else if (key.startsWith("s:")) {
			toggle(this.hidden_stores, key.slice(2));
		} else if (key.startsWith("c:")) {
			toggle(this.hidden_cars, key.slice(2));
		}
		this._render();
	}

	_popup(s) {
		const ref = s.reference_name
			? `<a href="/app/${frappe.router.slug(s.reference_doctype)}/${encodeURIComponent(s.reference_name)}" target="_blank">${esc(s.reference_name)}</a>`
			: "";
		const car = (this.data.cars || []).find((c) => c.name === s.car);
		return `<div class="dm-pop"><b>${esc(s.start)}–${esc(s.end)}</b> · ${esc(TYPE_LABEL[s.type] || s.type)}
			${s.state !== "Planned" ? `<span class="dm-pop-state ${esc(s.state)}">${esc(__(s.state))}</span>` : ""}
			<div>${esc(s.title || s.purpose || "")}</div>
			${s.address ? `<div class="text-muted">${esc(s.address)}</div>` : ""}
			${s.units ? `<div class="text-muted">${__("{0} unit(s)", [s.units])}</div>` : ""}
			<div class="text-muted">${esc(car ? car.car_name : s.car)} ${ref ? "· " + ref : ""}</div></div>`;
	}

	_draw_routes(routes) {
		const src = this.map && this.map.getSource("dm_routes");
		if (!src) return;
		const units = Object.fromEntries((this.data.routes || []).map((r) => [`${r.from}>${r.to}`, r.units]));
		src.setData({ type: "FeatureCollection", features: routes.map((r) => ({
			type: "Feature", geometry: { type: "LineString", coordinates: r.path },
			// What the car carries on this leg, of what it can carry (as in v2): "3/12".
			properties: { color: (this.colors || {})[r.car] || "#2e6f8e", units: `${units[`${r.from}>${r.to}`] ?? r.units ?? 0}/${(this.max_units || {})[r.car] || "?"}` },
		})) });
	}

	fit(points) {
		const pts = (points || []).filter((p) => p && p[0] && p[1]);
		if (!this.map || !pts.length) return;
		if (pts.length === 1) return this.map.flyTo({ center: [pts[0][1], pts[0][0]], zoom: 14 });
		const b = new maplibregl.LngLatBounds();
		pts.forEach(([lat, lng]) => b.extend([lng, lat]));
		this.map.fitBounds(b, { padding: 50, maxZoom: 15, duration: 0 });
	}

	fit_day() {
		this.fit((this.data && this.data.stops || []).map((s) => [s.lat, s.lng]));
	}

	resize() {
		this.map && this.map.resize();
	}
};

/** A day on a map. Resolves with the day's data as soon as it is read (the list never waits
 * for the map); the map draws when it is ready: straight lines first, road lines after. */
dm_routes.load_day = async function (day_map, date, cars, fit = true) {
	const seq = ++day_map.seq;
	const args = { date, cars: cars ? JSON.stringify(cars) : null };
	const data = await frappe.xcall(API + "get_day_map", args);
	day_map.ready.then(() => {
		if (seq !== day_map.seq) return; // another day / filter was asked meanwhile
		// The road lines are read only when "Roads" is on (one OSRM call per car).
		day_map.road_loader = () => frappe.xcall(API + "get_road_lines", args);
		day_map.show_day(data);
		if (fit) day_map.fit_day();
	}).catch(() => {});
	return data;
};

// ---------------------------------------------------------------- address search (under a map)

dm_routes.search_box = function ($wrapper, on_found) {
	const $box = $(`<div class="dm-search">
		<input type="search" class="form-control" placeholder="${__("Search a place (area, road, building)…")}">
		<div class="dm-search-results"></div></div>`).appendTo($wrapper);
	const $in = $box.find("input"), $res = $box.find(".dm-search-results");
	const run = frappe.utils.debounce(async () => {
		const text = $in.val().trim();
		if (text.length < 3) return $res.empty();
		try {
			const r = await frappe.call({ method: API + "search_address", args: { text }, freeze: false });
			const rows = r.message || [];
			$res.html(rows.length ? rows.map((p, i) => `<a data-i="${i}">${esc(p.label)}</a>`).join("")
				: `<div class="text-muted">${__("Nothing found. Move the pin by hand.")}</div>`);
			$res.find("a").on("click", (e) => {
				const p = rows[$(e.currentTarget).data("i")];
				$res.empty();
				on_found(p.lat, p.lng);
			});
		} catch (e) {
			$res.empty();
		}
	}, 400);
	$in.on("input", run);
	return $box;
};

// ---------------------------------------------------------------- the time picker

const DAYS_AHEAD = 21;

/**
 * Put the pin, choose a day, choose a suggested time.
 * opts: {
 *   title, lat, lng, date,
 *   what: short text of what the car does ("Delivery of 2 TVs"),
 *   suggest(date, lat, lng) -> Promise<{options, minutes, units}>   (api.routes.suggest_*)
 *   book(choice) -> Promise   choice = {car, car_name, delivery_date, delivery_time, load_at, latitude, longitude, window}
 *   book_label, note: true to ask for a note (passed as choice.note)
 * }
 */
dm_routes.pick_time = function (opts) {
	const pick = { lat: opts.lat || null, lng: opts.lng || null, date: opts.date || frappe.datetime.get_today(), option: null };
	const d = new frappe.ui.Dialog({
		title: opts.title || __("Choose the time"),
		size: "extra-large",
		fields: [
			...(opts.fields || []), // the caller's own fields above the map (the Car Routes stop)
			...(opts.fields ? [{ fieldtype: "Section Break" }] : []),
			{ fieldname: "body", fieldtype: "HTML" },
			...(opts.note ? [{ fieldname: "note", fieldtype: "Small Text", label: __("Your note (what you did and why)"), reqd: 1 }] : []),
		],
		primary_action_label: opts.book_label || __("Book this time"),
		async primary_action(values) {
			if (!pick.option) return frappe.msgprint(__("Choose one of the suggested times first."));
			const o = pick.option;
			const choice = { car: o.car, car_name: o.car_name, delivery_date: pick.date, delivery_time: o.arrive,
				load_at: o.load_at, latitude: pick.lat, longitude: pick.lng, window: o.window, note: values.note, values };
			d.get_primary_btn().prop("disabled", true);
			try {
				await opts.book(choice);
				d.hide();
			} catch (e) {
				load(); // the time may be gone: show the fresh list
			} finally {
				d.get_primary_btn().prop("disabled", false);
			}
		},
	});
	const $body = d.fields_dict.body.$wrapper.html(`
		<div class="dm-pick">
			<div class="dm-pick-steps">
				<span class="${pick.lat ? "done" : ""}" data-step="pin">1. ${__("Put the pin on the customer's place")}</span>
				<span data-step="day">2. ${__("Choose the day")}</span>
				<span data-step="time">3. ${__("Choose a time")}</span>
			</div>
			<div class="dm-pick-grid">
				<div class="dm-pick-map"><div class="dm-pick-addr">
						<input class="form-control input-sm" data-addr="city" placeholder="${__("City (e.g. Isa Town)")}">
						<input class="form-control input-sm" data-addr="road" placeholder="${__("Road No")}" inputmode="numeric">
						<span class="dm-pick-geo text-muted small"></span></div>
					<div class="dm-pick-mapbox"></div>
					<div class="text-muted small">${__("Click the map or drag the red pin to the exact building.")}</div></div>
				<div class="dm-pick-right">
					${opts.what ? `<div class="dm-pick-what">${esc(opts.what)}</div>` : ""}
					<div class="dm-pick-days"></div>
					<div class="dm-pick-list"></div>
					${opts.check ? `<div class="dm-own">
						<div class="dm-own-title">${__("Or your own time")}</div>
						<div class="dm-own-row"><select class="form-control input-sm" data-own="car"></select>
							<input type="time" class="form-control input-sm" data-own="time">
							<button type="button" class="btn btn-default btn-sm" data-own="check">${__("Check")}</button></div>
						<div class="dm-own-result"></div></div>` : ""}
				</div>
			</div>
		</div>`);
	const map = new dm_routes.DayMap($body.find(".dm-pick-mapbox"), {
		height: 460, pin: true,
		on_pin(lat, lng) {
			pick.lat = lat;
			pick.lng = lng;
			$body.find('[data-step="pin"]').addClass("done");
			load();
		},
	});
	// City + Road No -> the pin (the server asks Nominatim); the pin can still be moved by hand.
	let geo_seq = 0;
	const find_place = frappe.utils.debounce(async () => {
		const city = $body.find('[data-addr="city"]').val().trim();
		const road = $body.find('[data-addr="road"]').val().trim();
		const $geo = $body.find(".dm-pick-geo");
		if (!city) return $geo.text("");
		const mine = ++geo_seq;
		$geo.text(__("Looking for it…"));
		const found = await frappe.xcall(API + "find_address", { city, road_no: road }).catch(() => []);
		if (mine !== geo_seq) return;
		if (!found || !found.length) return $geo.text(__("Not found: click the map to put the pin."));
		map.set_pin(found[0].lat, found[0].lng, true, true);
		$geo.text(__("Pinned. Drag the pin to the exact building."));
	}, 700);
	$body.find("[data-addr]").on("input", find_place);
	map.ready.then(() => {
		if (pick.lat) {
			map.set_pin(pick.lat, pick.lng, false);
			map.fit([[pick.lat, pick.lng]]);
		}
	});

	/** The cars' routes of the chosen day under the pin (as on the POS); the view stays on the pin. */
	function show_routes() {
		dm_routes.load_day(map, pick.date, null, !pick.lat).catch(() => {});
	}

	function render_days() {
		const today = frappe.datetime.get_today();
		const $days = $body.find(".dm-pick-days").empty();
		for (let i = 0; i < DAYS_AHEAD; i++) {
			const date = frappe.datetime.add_days(today, i);
			const label = i === 0 ? __("Today") : i === 1 ? __("Tomorrow") : moment(date).format("ddd");
			$(`<button type="button" class="dm-day ${date === pick.date ? "on" : ""}"><small>${label}</small><b>${moment(date).format("D MMM")}</b></button>`)
				.appendTo($days)
				.on("click", () => {
					pick.date = date;
					$body.find('[data-step="day"]').addClass("done");
					render_days();
					show_routes();
					load();
				});
		}
	}

	let seq = 0;
	async function load() {
		const $list = $body.find(".dm-pick-list");
		pick.option = null;
		$body.find('[data-step="time"]').removeClass("done");
		if (!pick.lat) return $list.html(`<div class="dm-note">${__("Put the pin on the map first: the times depend on where the customer is.")}</div>`);
		const mine = ++seq;
		$list.html(`<div class="dm-note">${__("Finding the best times…")}</div>`);
		let res;
		try {
			res = await opts.suggest(pick.date, pick.lat, pick.lng);
		} catch (e) {
			const msg = e instanceof Error && e.message ? e.message : __("No time could be suggested. Look at the message, then try again.");
			if (mine === seq) $list.html(`<div class="dm-note warn">${esc(msg)}</div>`);
			return;
		}
		if (mine !== seq) return; // an older answer
		const options = (res && res.options) || [];
		const head = res && res.minutes ? `<div class="text-muted small">${__("At the customer: {0} min · Space in the car: {1} unit(s)", [res.minutes, res.units || 0])}</div>` : "";
		if (!options.length) return $list.html(head + `<div class="dm-note warn">${frappe.utils.escape_html(res.reason || __("No car can come on this day. Choose another day."))}</div>`);
		$list.html(head);
		pick.units = res.units || 0;
		options.forEach((o, i) => {
			const extra = [o.load_at_name && __("loads at {0}", [o.load_at_name]), o.drop_at_name && __("then to the {0}", [o.drop_at_name])].filter(Boolean).join(" · ");
			$(`<button type="button" class="dm-option">
					<span class="dm-dot" style="background:${esc(o.color || "#2e6f8e")}"></span>
					<span class="dm-option-main"><b>${esc(o.window)}</b><small>${esc(o.car_name)}${extra ? " · " + esc(extra) : ""}</small></span>
					<span class="dm-option-cost" title="${__("Extra driving for the car")}">${i === 0 ? `<span class="dm-best">${__("Best")}</span>` : ""}${o.added_minutes > 0 ? __("+{0} min drive", [o.added_minutes]) : __("on the way")}</span>
				</button>`)
				.appendTo($list)
				.on("click", (e) => {
					pick.option = o;
					$body.find(".dm-option").removeClass("on");
					$body.find(".dm-own-result").empty();
					$(e.currentTarget).addClass("on");
					$body.find('[data-step="time"]').addClass("done");
				});
		});
	}

	// A manager's own car + time: checked by the server (every booking rule), then bookable.
	if (opts.check) {
		frappe.xcall(API + "get_cars").then((cars) => $body.find('[data-own="car"]').html(
			(cars || []).map((c) => `<option value="${esc(c.name)}">${esc(c.car_name)}</option>`).join("")));
		$body.find('[data-own="check"]').on("click", async () => {
			const car = $body.find('[data-own="car"]').val();
			const time = $body.find('[data-own="time"]').val();
			const $r = $body.find(".dm-own-result");
			pick.option = null;
			$body.find(".dm-option").removeClass("on");
			$body.find('[data-step="time"]').removeClass("done");
			if (!pick.lat || !car || !time) return $r.html(`<div class="dm-note warn">${__("Put the pin, choose the car and the time first.")}</div>`);
			const r = await opts.check(car, pick.date, time, pick.lat, pick.lng);
			if (!r.ok) return $r.html(`<div class="dm-note warn">${esc(r.reason)}</div>`);
			const car_name = $body.find('[data-own="car"] option:selected').text();
			pick.option = { car, car_name, arrive: time, window: time };
			$body.find('[data-step="time"]').addClass("done");
			$r.html(`<div class="dm-note">${__("Yes, {0} can be there at {1} ({2} unit(s)). Press \"{3}\" to book it.",
				[esc(car_name), esc(time), r.units || 0, esc(opts.book_label || __("Book this time"))])}</div>`);
		});
	}

	// The caller's fields change the need (another note, more units): the times are asked again.
	d.reload_times = frappe.utils.debounce(() => load(), 500);
	d.set_pin = (lat, lng) => map.ready.then(() => { map.set_pin(lat, lng, true, true); });
	d.show();
	d.$wrapper.on("shown.bs.modal", () => map.resize());
	render_days();
	map.ready.then(show_routes).catch(() => {});
	load();
	return d;
};

/** A time picker for a document that needs a car stop (an order note, a ticket, a return). */
dm_routes.pick_for = function (doctype, name, opts = {}) {
	return dm_routes.pick_time({
		...opts,
		check: opts.own_time ? (car, date, time, lat, lng) => frappe.xcall(API + "check_time", { car, date, time,
			latitude: lat, longitude: lng, reference_doctype: doctype, reference_name: name }) : null,
		suggest: (date, lat, lng) => frappe.xcall(API + "suggest_for", { reference_doctype: doctype, reference_name: name,
			date, latitude: lat, longitude: lng }),
		book: opts.book || ((c) => frappe.xcall(API + "book_stop", { reference_doctype: doctype, reference_name: name,
			car: c.car, date: c.delivery_date, time: c.delivery_time, load_at: c.load_at, latitude: c.latitude,
			longitude: c.longitude }).then((r) => {
			frappe.show_alert({ message: __("Booked: {0}, {1}", [c.car_name, c.window]), indicator: "green" });
			opts.after && opts.after(r, c);
		})),
	});
};
