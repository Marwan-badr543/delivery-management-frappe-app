// Car Routes (System Manager / Delivery Manager): every car's day on the map and as a list,
// the orders and trips that still need a time, manual stops, and blocked times.
// The rules live on the server (delivery_management/routes); this page only shows and asks.

const CR_API = "delivery_management.api.routes.";
const cr_esc = (s) => frappe.utils.escape_html(s == null ? "" : String(s));
const CR_TYPE = {
	Delivery: ["blue", __("Delivery")], Pickup: ["orange", __("Pickup")], "Store Pickup": ["gray", __("Load")],
	Workshop: ["purple", __("Workshop")], Manual: ["gray", __("Manual")],
};

frappe.pages["car-routes"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Car Routes"), single_column: true });
	wrapper.car_routes = new CarRoutesPage(page);
};

frappe.pages["car-routes"].on_page_show = function (wrapper) {
	wrapper.car_routes && wrapper.car_routes.refresh();
};

class CarRoutesPage {
	constructor(page) {
		this.page = page;
		this.date = frappe.datetime.get_today();
		this.hidden = new Set(); // cars hidden on the map / list
		this.$body = $(`
			<div class="dd-page cr-page">
				<div class="dd-panel cr-bar">
					<div class="cr-date">
						<button class="btn btn-default btn-sm" data-go="-1" title="${__("Previous day")}">‹</button>
						<input type="date" class="form-control input-sm">
						<button class="btn btn-default btn-sm" data-go="1" title="${__("Next day")}">›</button>
						<button class="btn btn-default btn-sm" data-go="0">${__("Today")}</button>
					</div>
					<div class="cr-cars"></div>
				</div>
				<div class="cr-map"></div>
				<div class="cr-grid">
					<div class="cr-days"></div>
					<div class="dd-panel cr-needs">
						<div class="dd-panel-head"><div><h4>${__("Needs a time")} <span class="dd-count cr-needs-count">0</span></h4>
							<p>${__("Orders, tickets and returns with no car yet. Give each a time, or (desk orders) submit them as they are.")}</p></div></div>
						<div class="cr-needs-list"></div>
					</div>
				</div>
			</div>`).appendTo(page.main);

		this.$date = this.$body.find(".cr-date input").val(this.date).on("change", () => this.go_to(this.$date.val()));
		this.$body.find("[data-go]").on("click", (e) => {
			const step = cint($(e.currentTarget).data("go"));
			this.go_to(step ? frappe.datetime.add_days(this.date, step) : frappe.datetime.get_today());
		});
		this.map = new dm_routes.DayMap(this.$body.find(".cr-map"), { height: 560 });

		page.set_primary_action(__("Add a stop"), () => this.manual_stop(), "add");
		page.set_secondary_action(__("Refresh"), () => this.refresh(), "refresh");
		page.add_inner_button(__("Block a time"), () => this.block_time());
		page.add_menu_item(__("Cars"), () => frappe.set_route("List", "Delivery Car"));
		page.add_menu_item(__("Stores"), () => frappe.set_route("List", "Delivery Store"));
		page.add_menu_item(__("Delivery Settings"), () => frappe.set_route("Form", "Delivery Settings"));
	}

	go_to(date) {
		if (!date) return;
		this.date = date;
		this.$date.val(date);
		this.refresh();
	}

	async refresh() {
		this.$body.find(".cr-days").addClass("dd-loading");
		try {
			// load_day resolves with the day's data at once; the map draws when it is ready.
			const date = this.date;
			const [data, blocks, cars] = await Promise.all([
				dm_routes.load_day(this.map, date),
				frappe.xcall(CR_API + "get_blocks", { date: this.date }),
				frappe.xcall(CR_API + "get_cars"),
			]);
			if (date !== this.date) return; // another day was chosen meanwhile
			this.data = data;
			this.blocks = blocks || [];
			this.cars = cars || [];
			this.render_cars();
			this.render_days();
		} finally {
			this.$body.find(".cr-days").removeClass("dd-loading");
		}
		this.load_needs();
	}

	render_cars() {
		const $c = this.$body.find(".cr-cars").empty();
		for (const car of this.cars) {
			$(`<button class="cr-car-chip ${this.hidden.has(car.name) ? "off" : ""}" title="${__("Show / hide on the list")}">
				<span class="dm-dot" style="background:${cr_esc(car.color)}"></span>${cr_esc(car.car_name)}</button>`)
				.appendTo($c)
				.on("click", () => {
					this.hidden.has(car.name) ? this.hidden.delete(car.name) : this.hidden.add(car.name);
					this.render_cars();
					this.render_days();
				});
		}
	}

	render_days() {
		const $d = this.$body.find(".cr-days").empty();
		const stops = (this.data && this.data.stops) || [];
		const routes = (this.data && this.data.routes) || [];
		if (!this.cars.length) {
			$d.html(`<div class="dd-panel dd-empty"><b>${__("No car yet")}</b>
				<span>${__("Add the cars, their main driver and staff first.")}</span>
				<a class="btn btn-primary btn-sm" href="/app/delivery-car/new">${__("Add a car")}</a></div>`);
			return;
		}
		for (const car of this.cars.filter((c) => !this.hidden.has(c.name))) {
			const mine = stops.filter((s) => s.car === car.name && s.type !== "Depot");
			const legs = routes.filter((r) => r.car === car.name);
			const max_units = Math.max(0, ...legs.map((r) => r.units));
			const blocks = this.blocks.filter((b) => b.car === car.name);
			const $card = $(`<div class="dd-panel cr-car">
				<div class="dd-panel-head"><div>
					<h4><span class="dm-dot" style="background:${cr_esc(car.color)}"></span>${cr_esc(car.car_name)}
						<span class="dd-pill dd-pill-gray">${mine.filter((s) => !s.serves_stop).length} ${__("stops")}</span>
						${max_units ? `<span class="dd-pill dd-pill-blue" title="${__("Most units in the car at once")}">${max_units} ${__("units max")}</span>` : ""}</h4>
					<p>${__("Main driver")}: ${cr_esc(car.main_driver_name || car.main_driver)} · ${__("Shift")} ${cr_esc(String(car.shift_start).slice(0, 5))}–${cr_esc(String(car.shift_end).slice(0, 5))}</p>
				</div></div>
				<div class="cr-blocks"></div>
				<div class="cr-stops"></div></div>`).appendTo($d);
			const $b = $card.find(".cr-blocks");
			for (const b of blocks) {
				$(`<span class="dd-pill dd-pill-red cr-block">${__("Blocked")} ${cr_esc(String(b.from_time).slice(0, 5))}–${cr_esc(String(b.to_time).slice(0, 5))}
					${b.reason ? "· " + cr_esc(b.reason) : ""} <a title="${__("Remove")}">✕</a></span>`)
					.appendTo($b)
					.find("a").on("click", () => frappe.confirm(__("Remove this blocked time?"), () =>
						frappe.xcall(CR_API + "remove_block", { name: b.name }).then(() => this.refresh())));
			}
			const $s = $card.find(".cr-stops");
			if (!mine.length) {
				$s.html(`<div class="dd-muted">${__("Free all day.")}</div>`);
				continue;
			}
			for (const s of mine) $s.append(this.stop_row(s));
		}
	}

	stop_row(s) {
		const [color, label] = CR_TYPE[s.type] || ["gray", s.type];
		const ref = s.reference_name
			? `<a href="/app/${frappe.router.slug(s.reference_doctype)}/${encodeURIComponent(s.reference_name)}">${cr_esc(s.reference_name)}</a>` : "";
		const state = s.state !== "Planned" ? `<span class="dd-pill ${s.state === "Done" ? "dd-pill-green" : "dd-pill-red"}">${__(s.state)}</span>` : "";
		const $row = $(`<div class="cr-stop ${s.serves_stop ? "partner" : ""} ${(s.state || "").toLowerCase()}">
			<span class="cr-time">${cr_esc(s.start)}</span>
			<span class="dd-pill dd-pill-${color}">${cr_esc(label)}</span>
			<span class="cr-what"><b>${cr_esc(s.title || s.purpose || "")}</b>
				<small>${[cr_esc(s.serves_stop ? s.purpose : s.address), ref, s.units ? __("{0} unit(s)", [s.units]) : ""].filter(Boolean).join(" · ")}</small></span>
			${state}
			<span class="cr-acts"></span></div>`);
		if (s.state === "Planned" && !s.serves_stop) {
			$(`<button class="btn btn-xs btn-default">${__("Remove")}</button>`).appendTo($row.find(".cr-acts")).on("click", () => {
				const back = s.reference_name ? __("{0} goes back to \"Needs a time\".", [s.reference_name]) : "";
				frappe.confirm(__("Remove the stop at {0}? {1}", [s.start, back]), () =>
					frappe.xcall(CR_API + "remove_stop", { stop: s.name }).then(() => this.refresh()));
			});
		}
		$row.on("click", ".cr-what", () => this.map.fit([[s.lat, s.lng]]));
		return $row;
	}

	async load_needs() {
		const rows = await frappe.xcall(CR_API + "needs_a_time");
		this.$body.find(".cr-needs-count").text(rows.length);
		const $l = this.$body.find(".cr-needs-list").empty();
		if (!rows.length) return $l.html(`<div class="dd-empty"><b>${__("All set")}</b><span>${__("Everything has a time.")}</span></div>`);
		for (const r of rows) {
			const $row = $(`<div class="cr-need">
				<div><span class="dd-pill dd-pill-${r.doctype === "Delivery Note" ? "blue" : "orange"}">${cr_esc(r.kind)}</span>
					<a href="/app/${frappe.router.slug(r.doctype)}/${encodeURIComponent(r.name)}">${cr_esc(r.name)}</a>
					${r.status ? `<span class="dd-pill dd-pill-gray">${cr_esc(__(r.status))}</span>` : ""}</div>
				<b>${cr_esc(r.customer)}</b>
				<small>${cr_esc(r.address || "")}${r.date ? " · " + __("wanted {0}", [frappe.datetime.str_to_user(r.date)]) : ""}</small>
				${r.lat ? "" : `<small class="text-danger">${__("No location yet: put the pin when giving the time.")}</small>`}
				<button class="btn btn-xs btn-primary">${__("Give a time")}</button></div>`).appendTo($l);
			$row.find("button").on("click", () => dm_routes.pick_for(r.doctype, r.name, {
				title: __("Give {0} a time", [r.name]), what: `${r.kind}: ${r.customer}`, lat: r.lat, lng: r.lng,
				date: r.date && r.date >= frappe.datetime.get_today() ? r.date : this.date, own_time: true,
				after: (res, c) => this.go_to(c.delivery_date), // the booked day: the new stop is seen at once
			}));
		}
	}

	// A stop on a car: an order (its Delivery Note: units and minutes come from its items) or a
	// stop that is not an order (a bank, a visit, fuel). Then the time picker: suggested times,
	// or the manager's own car + time, checked before booking.
	manual_stop() {
		const after = (c) => this.go_to(c.delivery_date); // the booked day: the new stop is seen at once
		const ask = (method, args) => frappe.xcall(CR_API + method, args);
		// An order: its Delivery Note gives the minutes and the units (its items). Else the typed ones.
		const need = (v) => (v.delivery_note
			? { reference_doctype: "Delivery Note", reference_name: v.delivery_note }
			: { minutes: v.minutes || 15, units: v.units || 0 });
		const values = () => d.get_values(true) || {};
		const ready = (v) => v.delivery_note || (v.title || "").trim();
		const d = dm_routes.pick_time({
			title: __("Add a stop"), date: this.date, book_label: __("Book this stop"),
			fields: [
				{ fieldname: "delivery_note", fieldtype: "Link", options: "Delivery Note", label: __("Delivery Note (an order)"),
					description: __("Leave empty for a stop that is not an order. An order's space in the car comes from its items."),
					get_query: () => ({ filters: { docstatus: 0, is_return: 0, dm_delivery_type: ["!=", "AC"] } }),
					onchange: () => this.note_picked(d) },
				{ fieldname: "title", fieldtype: "Data", label: __("What is the stop for?"), depends_on: "eval:!doc.delivery_note",
					onchange: () => d.reload_times() },
				{ fieldtype: "Column Break" },
				{ fieldname: "minutes", fieldtype: "Int", label: __("Minutes there"), default: 15,
					depends_on: "eval:!doc.delivery_note", onchange: () => d.reload_times() },
				{ fieldname: "units", fieldtype: "Int", label: __("Space in the car (units)"), default: 0,
					depends_on: "eval:!doc.delivery_note", onchange: () => d.reload_times() },
				{ fieldtype: "Column Break" },
				{ fieldname: "note", fieldtype: "Small Text", label: __("Note"), depends_on: "eval:!doc.delivery_note" },
			],
			suggest: (date, lat, lng) => {
				const v = values();
				if (!ready(v)) return Promise.reject(new Error(__("Choose the Delivery Note, or write what the stop is for.")));
				return v.delivery_note
					? ask("suggest_for", { ...need(v), date, latitude: lat, longitude: lng })
					: ask("suggest_manual", { ...need(v), date, latitude: lat, longitude: lng });
			},
			check: (car, date, time, lat, lng) => ask("check_time", { ...need(values()), car, date, time, latitude: lat, longitude: lng }),
			book: async (c) => {
				const v = values();
				if (!ready(v)) return frappe.throw(__("Choose the Delivery Note, or write what the stop is for."));
				const at = { car: c.car, date: c.delivery_date, time: c.delivery_time, latitude: c.latitude, longitude: c.longitude };
				if (v.delivery_note) {
					await ask("book_stop", { ...at, reference_doctype: "Delivery Note", reference_name: v.delivery_note, load_at: c.load_at });
				} else {
					await ask("add_manual_stop", { ...at, ...need(v), title: v.title, note: v.note });
				}
				frappe.show_alert({ message: __("Booked: {0}, {1}", [c.car_name, c.window]), indicator: "green" });
				after(c);
			},
		});
	}

	/** A note was chosen: its place goes on the map (when it has one) and the times are asked again. */
	async note_picked(d) {
		const name = d.get_value("delivery_note");
		if (name) {
			const r = await frappe.db.get_value("Delivery Note", name, ["dm_latitude", "dm_longitude"]);
			const m = r.message || {};
			if (m.dm_latitude && m.dm_longitude) return d.set_pin(m.dm_latitude, m.dm_longitude); // asks again
		}
		d.reload_times();
	}

	block_time() {
		const d = new frappe.ui.Dialog({
			title: __("Block a time"),
			fields: [
				{ fieldname: "car", fieldtype: "Link", options: "Delivery Car", label: __("Car"), reqd: 1 },
				{ fieldname: "date", fieldtype: "Date", label: __("Date"), reqd: 1, default: this.date },
				{ fieldname: "whole_day", fieldtype: "Check", label: __("The whole day (day off)") },
				{ fieldname: "from_time", fieldtype: "Time", label: __("From"), depends_on: "eval:!doc.whole_day", mandatory_depends_on: "eval:!doc.whole_day" },
				{ fieldname: "to_time", fieldtype: "Time", label: __("To"), depends_on: "eval:!doc.whole_day", mandatory_depends_on: "eval:!doc.whole_day" },
				{ fieldname: "reason", fieldtype: "Data", label: __("Reason") },
				{ fieldname: "hint", fieldtype: "HTML", options: `<p class="text-muted small">${__("The car gets no new stops in this time. Stops already booked stay: move them yourself.")}</p>` },
			],
			primary_action_label: __("Block"),
			primary_action: async (v) => {
				await frappe.xcall(CR_API + "add_block", v);
				d.hide();
				this.go_to(v.date);
			},
		});
		d.show();
	}
}
