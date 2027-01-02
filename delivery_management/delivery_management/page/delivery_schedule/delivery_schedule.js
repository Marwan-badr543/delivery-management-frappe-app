// Delivery Schedule: the orders out with a car (TV / Non AC: its staff act on them) or an AC
// Tech (AC). Everyone sees every order ("Only mine" shows one's own); the map of the day comes
// first on every tab, and the buttons of an order follow ``can_act``. It lists the
// Delivery Notes whose goods the stock keeper sent out ("On the way", still drafts). At the
// customer the driver takes off the note what is not installed (credited on the sale), or
// brings the whole order back (customer not found); the customer signs what is left and the
// driver marks it Delivered (the note is submitted). He prints the invoice and Credit Notes.

frappe.pages["delivery-schedule"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Delivery Schedule"), single_column: true });
	wrapper.dm_page = new DeliverySchedulePage(page);
};

frappe.pages["delivery-schedule"].on_page_show = function (wrapper) {
	if (wrapper.dm_page) wrapper.dm_page.mapStale = true;
	wrapper.dm_page && wrapper.dm_page.load();
	// "Open in Support page" on a ticket whose visit is the drivers': its card opens here.
	const ticket = frappe.route_options && frappe.route_options.ticket;
	if (ticket && wrapper.dm_page) {
		frappe.route_options = null;
		window.dm_support.openTicket(ticket, () => wrapper.dm_page.reload(), "schedule");
	}
};

const DS_TYPES = { tv: "Non AC", ac: "AC" };

/** A maintenance visit in words: what the car does, and where the ticket is in its 8 steps. */
function dsVisitStep(r) {
	if (r.state === "delivered")
		return { pill: "dd-pill-green", text: r.visit === "pickup" ? __("Visit done") : __("Returned to customer"), step: "" };
	if (r.visit === "pickup") return { pill: "dd-pill-orange", text: __("Visit: pickup from customer"), step: __("Step {0} of {1}", [2, 8]) };
	if (r.state === "on_the_way") return { pill: "dd-pill-blue", text: __("On the way to customer"), step: __("Step {0} of {1}", [7, 8]) };
	return { pill: "dd-pill-gray", text: __("Return: waiting to load"), step: __("Step {0} of {1}", [6, 8]) };
}

class DeliverySchedulePage {
	constructor(page) {
		const D = window.dm_drivers;
		this.D = D;
		this.page = page;
		this.isManager = frappe.user.has_role(["System Manager", "Delivery Manager"]) || frappe.session.user === "Administrator";
		const saved = D.prefs("schedule");
		// A driver with only one of the two roles starts on his own tab.
		const onlyAc = !this.isManager && frappe.user.has_role("AC Tech") && !frappe.user.has_role("Driver");
		// Maintenance visits (support tickets) go with the TV / Non AC orders (the old Maintenance tab).
		this.tab = saved.tab === "ac" || (!saved.tab && onlyAc) ? "ac" : "tv";
		this.pageSize = saved.pageSize || 20;
		this.pageNo = 0;
		const today = frappe.datetime.get_today();
		this.f = {
			start_date: today, end_date: today, // opens on today (Day buttons / dates to see more)
			status: "", search: "", driver: "", area: "", car: "", kind: "",
			mine: saved.mine === undefined ? (this.isManager ? 0 : 1) : saved.mine,
		};
		this.cars = [];
		this.rows = null;

		this.$root = $(`<div class="dd-page">
			${D.tabs([
				{ key: "tv", label: __("TV / Non AC + maintenance"), icon: "truck" },
				{ key: "ac", label: __("AC installations"), icon: "snowflake" },
			], this.tab)}
			<div class="dd-panel dd-filter-panel"></div>
			<div class="dd-panel ds-map-panel">
				<div class="dd-panel-head"><div><h4 class="ds-map-title"></h4>
					<p class="ds-map-hint">${__("Tap a stop on the map to open it.")}</p></div></div>
				<div class="ds-map"></div>
				<div class="ds-stops"></div>
			</div>
			<div class="dd-panel dd-table-panel">
				<div class="dd-scroll"><table class="dd-table dd-cards"><thead></thead><tbody></tbody></table></div>
			</div>
		</div>`).appendTo(page.main);

		this.$root.on("click", ".dd-tab-btn", (e) => {
			this.tab = $(e.currentTarget).data("tab");
			this.$root.find(".dd-tab-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.pageNo = 0;
			this.rows = null;
			this.savePrefs();
			this.renderFilters();
			this.load();
		});
		page.set_secondary_action(__("Refresh"), () => { this.mapStale = true; this.load(); }, "refresh");
		if (this.isManager) {
			page.add_menu_item(__("Car Routes"), () => frappe.set_route("car-routes"));
			page.add_menu_item(__("Driver Assignment (AC)"), () => frappe.set_route("driver-assignment"));
		}
		this.map = new dm_routes.DayMap(this.$root.find(".ds-map"), { height: 460, on_stop: (st) => this.openStop(st) });
		this.carsP = frappe.xcall("delivery_management.api.routes.get_cars").then((c) => (this.cars = c || []));
		page.add_menu_item(__("Installation Statistics"), () => frappe.set_route("installation-statistics"));
		this.renderFilters();
	}

	get type() {
		return DS_TYPES[this.tab];
	}

	savePrefs() {
		this.D.prefs("schedule", { tab: this.tab, pageSize: this.pageSize, mine: this.f.mine });
	}

	async renderFilters() {
		const D = this.D;
		const f = this.f;
		const ac = this.tab === "ac";
		const [areas, drivers] = await Promise.all([
			D.areas(),
			this.isManager && ac ? D.call("get_drivers", { order_type: this.type }) : Promise.resolve([]),
			this.carsP,
		]);
		const byCar = this.tab === "tv" && !f.mine;
		const chip = (attr, v, on, label, count) => `<button type="button" class="dd-day-chip ${on ? "active" : ""}" ${attr}="${v}">${
			D.esc(label)}${count ? ` <b data-status-count="${count}"></b>` : ""}</button>`;
		const today = frappe.datetime.get_today();
		this.$root.find(".dd-filter-panel").html(`
			<div class="ds-head">
				<div class="ds-head-row">
					<div class="ds-day dd-day-group">
						<input type="date" class="form-control" data-f="day" value="${f.start_date}" aria-label="${ac ? __("Installation day") : __("Delivery day")}">
						<div class="dd-day-chips">${chip("data-day", 0, f.start_date === today, __("Today"))}${
							chip("data-day", 1, f.start_date === frappe.datetime.add_days(today, 1), __("Tomorrow"))}</div>
					</div>
					<div class="ds-search">
						<span class="dd-search-icon">${frappe.utils.icon("search", "sm")}</span>
						<input class="form-control" data-f="search" placeholder="${__("Search: DN or ticket number, customer, phone")}" value="${D.esc(f.search)}">
					</div>
				</div>
				<div class="ds-head-row ds-head-filters">
					${ac ? "" : `<div class="dd-day-chips" role="group" aria-label="${__("Kind")}">${
						[["", __("Orders + maintenance")], ["order", __("Orders")], ["maintenance", __("Maintenance")]]
							.map(([v, label]) => chip("data-kind", v, (f.kind || "") === v, label)).join("")}</div>`}
					<div class="dd-day-chips" role="group" aria-label="${__("Show")}">${
						[[0, __("Everyone's")], [1, ac ? __("My jobs") : __("My cars")]].map(([v, label]) => chip("data-mine", v, cint(f.mine) === v, label)).join("")}</div>
					${byCar ? `<select class="form-control ds-select" data-f="car" aria-label="${__("Car")}">${D.select(
						[{ value: "", label: __("All cars") }, ...this.cars.map((c) => ({ value: c.name, label: c.car_name }))], f.car)}</select>` : ""}
					${this.isManager && ac && !f.mine ? `<select class="form-control ds-select" data-f="driver" aria-label="${__("AC Tech")}">${D.select(
						[{ value: "", label: __("All AC Techs") }, ...drivers.map((d) => ({ value: d.user, label: d.full_name }))], f.driver)}</select>` : ""}
					<select class="form-control ds-select" data-f="area" aria-label="${__("Area")}">${D.select(
						[{ value: "", label: __("All areas") }, ...areas.map((a) => ({ value: a, label: a }))], f.area)}</select>
				</div>
				<div class="ds-head-row ds-head-status">
					<div class="dd-day-chips dd-status-chips" role="group" aria-label="${__("Status")}">${[
						["", __("All")], ["booked", ac ? __("Pending install") : __("Pending delivery")], ["on_the_way", __("On the way")],
						["delivered", ac ? __("Installed") : __("Delivered")], ["returned", __("Coming back")],
					].map(([v, label]) => chip("data-status", v, (f.status || "") === v, label, v || "all")).join("")}</div>
					<div class="dd-actions">
						<span class="dd-count" data-count-label>–</span>
						<div class="dd-pager">
							<button class="btn btn-xs btn-default" data-prev>${frappe.utils.icon("left", "xs")}</button>
							<span data-page-label>–</span>
							<button class="btn btn-xs btn-default" data-next>${frappe.utils.icon("right", "xs")}</button>
						</div>
					</div>
				</div>
			</div>`);
		const $p = this.$root.find(".dd-filter-panel");
		const reload = frappe.utils.debounce(() => { this.pageNo = 0; this.load(); }, 300);
		$p.find("[data-f]").on("input change", (e) => {
			const key = $(e.currentTarget).data("f");
			const value = $(e.currentTarget).val();
			if (key === "day") { // one day: the list and the map show the same day
				if (!value) return;
				this.f.start_date = this.f.end_date = value;
			} else {
				this.f[key] = value;
			}
			reload();
		});
		D.markDayChips($p.find(".dd-day-group"));
		$p.find("[data-kind]").on("click", (e) => {
			this.f.kind = e.currentTarget.dataset.kind;
			$p.find("[data-kind]").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.pageNo = 0;
			this.renderRows();
			this.renderStops(this.mapData);
		});
		$p.find("[data-mine]").on("click", (e) => {
			this.f.mine = cint(e.currentTarget.dataset.mine);
			this.f.car = this.f.driver = "";
			this.pageNo = 0;
			this.savePrefs();
			this.renderFilters();
			this.load();
		});
		$p.find("[data-status]").on("click", (e) => {
			this.f.status = e.currentTarget.dataset.status;
			$p.find("[data-status]").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.pageNo = 0;
			this.load();
		});
		$p.find("[data-page-size]").on("change", (e) => {
			this.pageSize = cint($(e.currentTarget).val());
			this.pageNo = 0;
			this.savePrefs();
			this.renderRows();
		});
		$p.find("[data-prev]").on("click", () => { this.pageNo = Math.max(0, this.pageNo - 1); this.renderRows(); });
		$p.find("[data-next]").on("click", () => {
			if ((this.pageNo + 1) * this.pageSize < (this.rows || []).length) { this.pageNo += 1; this.renderRows(); }
		});
	}

	/** The map of the first day shown: the cars' routes (TV, Maintenance) or the AC jobs. */
	async loadMap() {
		const day = this.f.start_date || frappe.datetime.get_today();
		const ac = this.tab === "ac";
		const multi = false;
		this.$root.find(".ds-map-title").text(ac
			? __("AC jobs on the map") : multi ? __("Car routes of {0} (the first day shown)", [frappe.datetime.str_to_user(day)])
				: __("Car routes of {0}", [frappe.datetime.str_to_user(day)]));
		try {
			if (ac) {
				this.mapKey = null; // back on a car tab the routes draw again
				this.renderStops(null);
				await this.map.ready;
				return this.map.show_points((this.rows || []).filter((r) => r.latitude).map((r, i) => ({
					lat: r.latitude, lng: r.longitude, label: String(i + 1), color: "#0e7490",
					title: `${r.name} · ${r.customer_name || ""}`,
					on_click: () => (r.kind === "return" ? window.dm_returns.openReturn(r.name, () => this.reload(), "schedule")
						: this.openDetail(r.name)),
				})));
			}
			await this.carsP;
			const cars = this.f.mine ? this.cars.filter((c) => c.is_mine).map((c) => c.name)
				: this.f.car ? [this.f.car] : null;
			const key = JSON.stringify([day, cars]);
			if (key === this.mapKey && !this.mapStale) return this.renderStops(this.mapData); // another tab: its own list
			this.mapKey = key;
			this.mapStale = false;
			this.mapData = await dm_routes.load_day(this.map, day, cars && cars.length ? cars : cars ? ["-"] : null);
			this.renderStops(this.mapData);
		} catch (e) {
			// The list never depends on the map.
		}
	}

	/** After an action: the list and the map (a stop may be done or missed now). */
	reload() {
		this.mapStale = true;
		return this.load();
	}

	/** The map's stops as a list under it, per car in route order, numbered as on the map. The map
	 * shows every route; the list only this tab's: orders (and their loads, manual stops) or the
	 * maintenance tickets. */
	renderStops(data) {
		const $s = this.$root.find(".ds-stops").empty();
		const all = ((data && data.stops) || []).filter((s) => s.type !== "Depot");
		const byStop = Object.fromEntries(all.map((s) => [s.name, s]));
		const isTicket = (s) => (s.serves_stop ? (byStop[s.serves_stop] || {}).reference_doctype : s.reference_doctype) === "Issue";
		const kind = this.f.kind;
		const stops = all.filter((s) => !kind || (kind === "maintenance") === isTicket(s));
		// What the car carries when it leaves each stop (its next route), of what it can carry.
		const leaving = Object.fromEntries((data.routes || []).map((r) => [r.from, r.units]));
		const firstLeg = {};
		for (const r of data.routes || []) if (!(r.car in firstLeg) || r.start < firstLeg[r.car].start) firstLeg[r.car] = r;
		if (!data) return;
		if (!stops.length) return $s.html(`<div class="dd-muted ds-stops-empty">${__("No stop on this day.")}</div>`);
		const esc = this.D.esc;
		const LABEL = { Delivery: __("Delivery"), Pickup: __("Pickup"), "Store Pickup": __("Load"), Workshop: __("Workshop"),
			Manual: __("Manual stop") };
		for (const car of data.cars || []) {
			const mine = stops.filter((s) => s.car === car.name);
			if (!mine.length) continue;
			let n = 0;
			const max = car.max_units || 0;
			const start = firstLeg[car.name];
			const rows = mine.map((st) => {
				const partner = ["Store Pickup", "Workshop"].includes(st.type);
				if (!partner) n += 1; // the same numbers as the map (done / missed ones count too)
				const mark = st.state === "Done" ? "✓" : st.state === "Missed" ? "✕" : partner ? "⇅" : String(n);
				const opens = !!st.reference_doctype && !st.serves_stop;
				const load = leaving[st.name];
				const cap = load == null ? "" : `<span class="ds-cap ${load >= max ? "full" : ""}" title="${__("In the car after this stop")}">${load}/${max}</span>`;
				const visit = isTicket(st) && !partner ? `<span class="dd-pill dd-pill-orange ds-visit-pill">${__("Maintenance visit")}</span> ` : "";
				return `<div class="ds-stop ${opens ? "ds-stop-open" : ""} ${(st.state || "").toLowerCase()}" data-stop="${esc(st.name)}" ${opens ? 'tabindex="0"' : ""}>
					<span class="dm-stop ds-stop-mark" style="--c:${esc(car.color || "#2e6f8e")}">${mark}</span>
					<span class="ds-stop-time">${esc(st.start)}–${esc(st.end)}</span>
					<span class="ds-stop-what">${visit}<b>${esc(partner ? st.purpose || LABEL[st.type] : st.title || LABEL[st.type] || st.type)}</b>
						<small>${[partner ? "" : isTicket(st) ? (st.type === "Pickup" ? __("Pickup from customer") : __("Return to customer"))
							: LABEL[st.type] || st.type, st.reference_name && !partner ? esc(st.reference_name) : "",
							esc(st.address || ""), st.units && !partner ? __("{0} unit(s)", [st.units]) : ""].filter(Boolean).join(" · ")}</small></span>
					${cap}${st.state && st.state !== "Planned" ? `<span class="dd-pill ${st.state === "Done" ? "dd-pill-green" : "dd-pill-red"}">${__(st.state)}</span>` : ""}
				</div>`;
			}).join("");
			$s.append(`<div class="ds-stops-car"><div class="ds-stops-head"><span class="dm-dot" style="background:${esc(car.color || "#2e6f8e")}"></span>
				<b>${esc(car.car_name)}</b> <span class="dd-muted">${esc(car.main_driver || "")}</span>
				${start ? `<span class="ds-cap ds-cap-start" title="${__("Loaded at the main store in the morning")}">${__("Leaves with {0}/{1}", [start.units, max])}</span>` : ""}</div>${rows}</div>`);
		}
		const byName = Object.fromEntries(stops.map((s) => [s.name, s]));
		$s.find(".ds-stop-open").on("click keydown", (e) => {
			if (e.type === "keydown" && e.key !== "Enter") return;
			const st = byName[$(e.currentTarget).data("stop")];
			this.map.fit([[st.lat, st.lng]]);
			this.openStop(st);
		});
	}

	openStop(st) {
		if (st.reference_doctype === "Delivery Note") return this.openDetail(st.reference_name);
		if (st.reference_doctype === "Issue") return window.dm_support.openTicket(st.reference_name, () => this.reload(), "schedule");
		if (st.reference_doctype === "Return Request") return window.dm_returns.openReturn(st.reference_name, () => this.reload(), "schedule");
	}

	async load() {
		if (this.tab !== "ac") this.loadMap();
		const D = this.D;
		const ac = this.tab === "ac";
		this.$root.find(".dd-table thead").html(`<tr>
			<th>${__("Delivery Note")}</th><th>${__("Customer")}</th><th>${__("Address")}</th>
			<th>${ac ? __("Installation day") : __("Schedule")}</th><th>${ac ? __("AC Tech") : __("Car")}</th>
			<th>${__("Status")}</th><th>${__("Payment")}</th></tr>`);
		if (!this.rows) this.$root.find(".dd-table tbody").html(D.skeleton(7));
		this.$root.find(".dd-table-panel").addClass("dd-loading");
		const seq = (this.seq = (this.seq || 0) + 1);
		let res;
		try {
			res = await D.call("get_schedule", { order_type: this.type, ...this.f,
				car: ac ? "" : this.f.car, driver: ac ? this.f.driver : "" });
		} finally {
			this.$root.find(".dd-table-panel").removeClass("dd-loading");
		}
		if (seq !== this.seq) return;
		this.rows = res.rows;
		if (ac) this.loadMap();
		this.$root.find(`[data-count="${this.tab}"]`).text(res.counts ? res.counts.all : res.rows.length);
		Object.entries(res.counts || {}).forEach(([k, n]) => this.$root.find(`[data-status-count="${k}"]`).text(n));
		this.renderRows();
		const other = this.tab === "tv" ? "ac" : "tv";
		D.call("get_schedule", { order_type: DS_TYPES[other], ...this.f, driver: "", car: "" })
			.then((r) => this.$root.find(`[data-count="${other}"]`).text(r.counts ? r.counts.all : r.rows.length));
	}

	renderRows() {
		const D = this.D;
		const ac = this.tab === "ac";
		const kind = ac ? "" : this.f.kind;
		const rows = (this.rows || []).filter((r) => !kind || (kind === "maintenance") === (r.kind === "maintenance"));
		const pages = Math.max(1, Math.ceil(rows.length / this.pageSize));
		this.pageNo = Math.min(this.pageNo, pages - 1);
		const slice = rows.slice(this.pageNo * this.pageSize, (this.pageNo + 1) * this.pageSize);
		this.$root.find("[data-count-label]").text(__("{0} orders", [rows.length]));
		this.$root.find("[data-page-label]").text(rows.length ? __("Page {0} / {1}", [this.pageNo + 1, pages]) : "0 / 0");
		this.$root.find("[data-prev]").prop("disabled", this.pageNo === 0);
		this.$root.find("[data-next]").prop("disabled", this.pageNo >= pages - 1);
		const $tbody = this.$root.find(".dd-table tbody");
		if (!slice.length) {
			$tbody.html(D.emptyRow(7, __("Nothing here"), __("No order or maintenance visit is booked or out in this date range. Jobs appear here after a delivery day is booked and a driver is assigned.")));
			return;
		}
		const S = window.dm_support;
		// A maintenance visit (support ticket): pickup from / return to the customer.
		const visitRow = (r) => `
				<tr data-name="${D.esc(r.name)}" data-kind="maintenance" tabindex="0" class="ds-visit">
					<td data-label="${__("Ticket")}"><span class="dd-pill dd-pill-orange">${frappe.utils.icon("tool", "xs")} ${__("Maintenance visit")}</span>
						<span class="dd-dn">${D.esc(r.name)}</span><span class="dd-sub">${D.esc(r.subject || "")}</span></td>
					<td data-label="${__("Customer")}"><b>${D.esc(r.customer_name || "")}</b><span class="dd-sub">${D.phoneLink(r.customer_phone)}</span></td>
					<td data-label="${__("Address")}" class="dd-addr">${D.esc(r.address) || "—"}</td>
					<td data-label="${__("Schedule")}">${D.whenCell(r)}</td>
					<td data-label="${__("Car")}">${D.esc(r.car || "")}<span class="dd-sub">${D.esc(r.driver_name || r.driver || "")}</span></td>
					<td data-label="${__("Status")}">${(({ pill, text, step }) => `<span class="dd-pill ${pill}">${D.esc(text)}</span>${
						step ? `<span class="dd-sub">${D.esc(step)}</span>` : ""}`)(dsVisitStep(r))}</td>
					<td data-label="${__("Item")}">${D.esc(r.item_code || "")}${r.serial_no ? `<span class="dd-sub">${D.esc(r.serial_no)}</span>` : ""}
						<span class="dd-sub">${S ? S.warrantyPill(r) : ""}</span></td>
				</tr>`;
		$tbody.html(slice.map((r) => r.kind === "maintenance" ? visitRow(r) : r.kind === "return" ? window.dm_returns.orderRow(r) : `
			<tr data-name="${D.esc(r.name)}" tabindex="0">
				<td data-label="${__("Delivery Note")}"><span class="dd-dn">${D.esc(r.name)}</span></td>
				<td data-label="${__("Customer")}"><b>${D.esc(r.customer_name || r.customer)}</b>
					<span class="dd-sub">${D.phoneLink(r.phone)}</span></td>
				<td data-label="${__("Address")}" class="dd-addr">${D.esc(r.address) || "—"}</td>
				<td data-label="${ac ? __("Installation day") : __("Schedule")}">${D.whenCell(r)}</td>
				<td data-label="${ac ? __("AC Tech") : __("Car")}">${ac ? D.esc(r.driver_name || r.driver)
					: `${D.esc(r.car || "—")}<span class="dd-sub">${D.esc(r.driver_name || r.driver || "")}</span>`}</td>
				<td data-label="${__("Status")}">${D.statusPill(r)}${r.can_act ? "" : `<span class="dd-sub dd-muted">${__("view only")}</span>`}</td>
				<td data-label="${__("Payment")}">${D.paymentPill(r.payment)}</td>
			</tr>`).join(""));
		$tbody.find("tr[data-name]").on("click keydown", (e) => {
			if (e.type === "keydown" && e.key !== "Enter") return;
			if ($(e.target).closest("a").length) return;
			const row = rows.find((x) => x.name === $(e.currentTarget).data("name"));
			if (row && row.kind === "maintenance") return S.openTicket(row.name, () => this.reload(), "schedule");
			if (row && row.kind === "return") return window.dm_returns.openReturn(row.name, () => this.reload(), "schedule");
			this.openDetail($(e.currentTarget).data("name"));
		});
	}

	// ------------------------------------------------------------ order detail

	async openDetail(name) {
		const D = this.D;
		const d = new frappe.ui.Dialog({ title: __("Delivery {0}", [name]), size: "extra-large", fields: [{ fieldname: "body", fieldtype: "HTML" }] });
		const $b = d.fields_dict.body.$wrapper.html(`<div class="dd-empty">${__("Loading order…")}</div>`);
		d.show();
		d.$wrapper.on("hidden.bs.modal", () => { this.mapStale = true; d.$wrapper.remove(); });
		const o = await D.call("get_order_detail", { delivery_note: name });
		const ac = o.order_type === "AC";
		const pay = o.payment || {};
		const bundles = {};
		(o.packed_items || []).forEach((p) => (bundles[p.parent_item] = bundles[p.parent_item] || []).push(p));
		const files = o.attachments || [];
		const signed = files.some((f) => f.file_name.startsWith("signature_"));
		const hasMedia = files.some((f) => !f.file_name.startsWith("signature_")
			&& /\.(jpe?g|png|gif|webp|heic|heif|mp4|mov|webm|3gp|mkv)$/i.test(f.file_name));
		const pdfUrl = `/api/method/frappe.utils.print_format.download_pdf?doctype=Delivery%20Note&name=${encodeURIComponent(o.name)}&format=${encodeURIComponent(o.print_format)}&no_letterhead=0`;
		const act = !!o.can_act; // view only for anyone else
		const onTheWay = act && o.dm_delivery_status === "On the way";
		const draft = o.docstatus === 0;
		const stops = (o.stops || []).map((st) => `<span class="dd-pill dd-pill-${st.state === "Done" ? "green"
			: st.state === "Missed" ? "red" : "blue"}">${D.esc(st.car)} · ${D.date(st.date)} ${D.esc(st.time)} · ${D.esc(__(st.state))}</span>`).join(" ");
		const saleUrl = (inv) => `/api/method/delivery_management.api.drivers.print_sale_document?delivery_note=${encodeURIComponent(o.name)}&invoice=${encodeURIComponent(inv)}`;

		$b.html(`
			<div class="dd-detail">
				<div style="display:flex;flex-direction:column;gap:12px">
					<div class="dd-box"><h5>${__("Customer")}</h5>
						<div class="dd-big">${D.esc(o.customer_name || o.customer)}</div>
						<div>${D.phoneLink(o.phone) || `<span class="dd-muted">${__("No phone")}</span>`}</div></div>
					<div class="dd-box"><h5>${__("Delivery address")}</h5>
						<div>${D.esc(o.address) || `<span class="dd-muted">${__("No address")}</span>`}</div>
						${o.address ? `<a class="small" target="_blank" rel="noopener"
							href="https://www.google.com/maps/search/?api=1&query=${encodeURIComponent((o.address || "") + ", Bahrain")}">
							${frappe.utils.icon("map-pin", "xs")} ${__("Open in Google Maps")}</a>` : ""}</div>
					<div class="dd-box"><h5>${__("Schedule")}</h5>
						<div class="dd-kv">
							<span>${ac ? __("Installation day") : __("Delivery day")}</span><b>${D.relativeDay(o.work_date)} · ${D.date(o.work_date)}</b>
							${ac ? `<span>${__("AC units")}</span><b>${o.ac_units || 0}</b>` : `<span>${__("Time")}</span><b>${D.time(o.delivery_time) || "—"}</b>`}
							${ac ? "" : `<span>${__("Car")}</span><b>${D.esc(o.car || __("No car yet"))}</b>`}
							<span>${ac ? __("AC Tech") : __("Driver")}</span><b>${D.esc(o.driver_name || o.driver || __("Unassigned"))}</b>
							<span>${__("Status")}</span><span>${D.statusPill(o)}</span>
						</div>
						${stops ? `<div class="small" style="margin-top:6px">${stops}</div>` : ""}
						${o.notes ? `<div class="small"><span class="dd-muted">${__("Notes")}:</span> ${D.esc(o.notes)}</div>` : ""}</div>
				</div>
				<div style="display:flex;flex-direction:column;gap:12px">
					<div class="dd-box"><h5>${__("Items")}</h5><div class="dd-items">${o.items.map((i) => `
						<div class="dd-item"><div>${D.esc(i.item_name || i.item_code)}
							${i.serial_no ? `<small>${__("Serial")}: ${D.esc(i.serial_no.split("\n").join(", "))}</small>` : ""}
							${(bundles[i.item_code] || []).map((p) => `<small>• ${D.esc(p.item_name || p.item_code)} × ${p.qty}</small>`).join("")}
							${i.returned_qty > 0 ? `<small class="dd-no">${__("Returned")}: ${i.returned_qty} · ${__("Received")}: ${i.qty - i.returned_qty}</small>` : ""}
							${i.take_off_qty > 0 ? `<small class="dd-pill dd-pill-red">${__("Customer cancelled: take off {0}", [i.take_off_qty])}</small>` : ""}
						</div><b>× ${i.qty - (i.returned_qty || 0)}</b></div>`).join("")}</div></div>
					<div class="dd-box"><h5>${__("Payment")}</h5>
						<div class="dd-kv">
							<span>${__("Total")}</span><b>${D.money(pay.total, pay.currency)}</b>
							<span>${__("Paid")}</span><b class="dd-ok">${D.money(pay.paid, pay.currency)}</b>
							<span>${__("Outstanding")}</span><b class="${pay.outstanding > 0 ? "dd-no" : ""}">${D.money(pay.outstanding, pay.currency)}</b>
						</div>
						${pay.outstanding > 0 && act ? `
							<div class="dd-pay-row">
								<input type="number" min="0" step="0.001" class="form-control" data-amount
									placeholder="${__("Amount")}" value="${pay.outstanding}">
								<select class="form-control" data-mop>${D.select((o.modes_of_payment || []).map((m) => ({ value: m, label: m })), "Cash")}</select>
								<button class="btn btn-primary btn-sm" data-pay>${frappe.utils.icon("money-coins-1", "xs")} ${__("Record payment")}</button>
							</div>` : pay.outstanding > 0 ? "" : `<span class="dd-pill dd-pill-green">${pay.invoices && pay.invoices.length ? __("Fully paid") : __("No invoice")}</span>`}
					</div>
				</div>
			</div>
			<div class="dd-box" style="margin-top:12px"><h5>${__("Actions")}</h5>
				<div class="dd-btn-row">
					<a class="btn btn-default" href="/desk/delivery-note/${encodeURIComponent(o.name)}">${frappe.utils.icon("file", "sm")} ${__("Open Delivery Note")}</a>
					<a class="btn btn-default" href="${pdfUrl}" target="_blank" rel="noopener">${frappe.utils.icon("printer", "sm")} ${__("Download DN PDF")}</a>
					${act ? `<button class="btn btn-default" data-upload>${frappe.utils.icon("upload", "sm")} ${__("Upload photo / video")}</button>` : ""}
					${(o.documents || []).map((doc) => `<a class="btn btn-default" href="${saleUrl(doc.name)}" target="_blank" rel="noopener">
						${frappe.utils.icon("printer", "sm")} ${doc.is_return ? __("Credit Note {0}", [D.esc(doc.name)]) : __("Invoice {0}", [D.esc(doc.name)])}</a>`).join("")}
				</div>
				${onTheWay && draft ? `<div class="dd-btn-row" style="margin-top:8px">
					<button class="btn btn-danger" data-take-off>${frappe.utils.icon("undo", "sm")} ${ac ? __("Items not installed") : __("Items not delivered")}</button>
					<button class="btn btn-warning" data-not-found>${frappe.utils.icon("calendar", "sm")} ${__("Customer not available: deliver later")}</button>
				</div>` : ""}
				<input type="file" accept="image/*,video/*,.pdf,.doc,.docx" data-file hidden>
				<div class="dd-files small">${(o.attachments || []).length
					? `<span class="dd-muted">${__("Attached to this delivery")}:</span>` + o.attachments.map((f) =>
						`<a href="${D.esc(f.file_url)}" target="_blank" rel="noopener">${D.esc(f.file_name)}</a>`).join("")
					: ""}</div>
				${act ? "" : `<div class="small dd-muted" style="margin-top:8px">${ac
					? __("Only its AC Tech or the delivery office can act on this order.")
					: __("Only the staff of car {0} or the delivery office can act on this order.", [D.esc(o.car || "—")])}</div>`}
			</div>
			${act ? `<div class="dd-box" style="margin-top:12px"><h5>${__("Customer signature")}</h5>
				<div class="dd-sign"></div>
				<div class="dd-actions" style="justify-content:flex-end">
					<button class="btn btn-primary btn-sm" data-save-sign>${frappe.utils.icon("upload", "xs")} ${__("Upload signature")}</button>
				</div>
			</div>` : ""}
			${onTheWay ? `<div class="dd-box" style="margin-top:12px"><h5>${ac ? __("Installed") : __("Delivered")}</h5>
				<div class="dd-kv">
					<span>${__("Photo / video")}</span><b class="${hasMedia ? "dd-ok" : "dd-no"}">${hasMedia ? __("Uploaded") : __("Missing")}</b>
					<span>${__("Customer signature")}</span><b class="${signed ? "dd-ok" : "dd-no"}">${signed ? __("Uploaded") : __("Missing")}</b>
				</div>
				<div class="dd-actions" style="justify-content:flex-end">
					<button class="btn btn-success" data-deliver ${hasMedia && signed ? "" : "disabled"}>${frappe.utils.icon("check", "sm")} ${__("Mark as delivered")}</button>
				</div>
			</div>` : ""}`);

		$b.find("[data-not-found]").on("click", () => {
			// Not a cancellation: the order is kept and sent again, so say it plainly.
			const ask = new frappe.ui.Dialog({
				title: __("Deliver {0} on another day?", [o.name]),
				primary_action_label: __("Yes, bring it back for later"),
				primary_action: async () => {
					await D.call("bring_back_all", { delivery_note: o.name }, { post: true, freeze: true });
					ask.hide();
					frappe.show_alert({ message: __("{0} is coming back to the store and will be sent again", [o.name]),
						indicator: "orange" });
					d.hide();
					this.load();
				},
				secondary_action_label: __("Go back"),
			});
			ask.$body.html(`<div class="dd-later">
				<p>${__("Use this when you could not hand over the order: the customer is not at home, does not answer or asks for another day.")}</p>
				<ul>
					<li>${frappe.utils.icon("check", "sm")} ${__("The order is <b>not cancelled</b> and nothing is refunded.")}</li>
					<li>${frappe.utils.icon("check", "sm")} ${__("Bring all its goods back to the store; they stay <b>reserved for this order</b>.")}</li>
					<li>${frappe.utils.icon("check", "sm")} ${__("The office plans a new day and the order is sent out again.")}</li>
				</ul>
				<p class="dd-muted">${__("If the customer refuses some items, go back and use <b>{0}</b> instead.", [ac ? __("Items not installed") : __("Items not delivered")])}</p>
			</div>`);
			ask.show();
		});

		$b.find("[data-take-off]").on("click", () => this.takeOff(o, () => { d.hide(); this.load(); this.openDetail(name); }));

		$b.find("[data-deliver]").on("click", () => {
			frappe.confirm(__("Mark {0} as delivered?", [o.name]), async () => {
				await D.call("mark_delivered", { delivery_note: o.name }, { post: true, freeze: true });
				frappe.show_alert({ message: __("{0} delivered", [o.name]), indicator: "green" });
				d.hide();
				this.load();
			});
		});

		$b.find("[data-pay]").on("click", () => {
			const amount = flt($b.find("[data-amount]").val(), 3);
			const mop = $b.find("[data-mop]").val();
			if (!(amount > 0) || amount > flt(pay.outstanding, 3) + 0.0005) {
				frappe.msgprint(__("Enter an amount between 0 and {0}.", [D.money(pay.outstanding, pay.currency)]));
				return;
			}
			if (!mop) return frappe.msgprint(__("No Mode of Payment has an account for this company."));
			frappe.confirm(__("Record a payment of {0} ({1}) from {2}?", [D.money(amount, pay.currency), mop, D.esc(o.customer_name)]), async () => {
				const r = await D.call("record_payment", { delivery_note: o.name, amount, mode_of_payment: mop }, { post: true, freeze: true });
				frappe.show_alert({ message: r.held_by_driver
					? __("Payment {0} recorded. You hold {1} in cash: hand it to the office.", [r.payment_entry, D.money(amount, pay.currency)])
					: __("Payment {0} recorded", [r.payment_entry]), indicator: "green" }, r.held_by_driver ? 8 : 5);
				d.hide();
				this.load();
				this.openDetail(name);
			});
		});

		// Files and the signature are attached to the Delivery Note; the order is reloaded to list them.
		const upload = async (filename, filedata) => {
			const r = await D.call("upload_attachment", { delivery_note: o.name, filename, filedata }, { post: true, freeze: true });
			frappe.show_alert({ message: __("Attached to {0}", [r.attached_to]), indicator: "green" });
			d.hide();
			this.openDetail(name);
		};
		$b.find("[data-upload]").on("click", () => $b.find("[data-file]").trigger("click"));
		$b.find("[data-file]").on("change", (e) => {
			const file = e.target.files[0];
			e.target.value = "";
			if (!file) return;
			if (file.size > 25 * 1024 * 1024) return frappe.msgprint(__("The file is too large (max 25 MB)."));
			const reader = new FileReader();
			reader.onload = () => upload(file.name, reader.result);
			reader.readAsDataURL(file);
		});

		if (!act) return;
		const sign = frappe.ui.form.make_control({
			parent: $b.find(".dd-sign"),
			df: { fieldtype: "Signature", fieldname: "signature", label: __("Sign here") },
			render_input: true,
		});
		$b.find("[data-save-sign]").on("click", () => {
			const data = sign.get_value();
			if (!data) return frappe.msgprint(__("Ask the customer to sign first."));
			const safe = String(o.customer_name || "customer").replace(/[^\w\u0600-\u06FF-]+/g, "_");
			upload(`signature_${safe}_${Date.now()}.png`, data);
		});
	}

	/** The driver chooses what the customer does not get: a quantity per line, and for serialised
	 * goods (a bundle's components too) which serials come back. It is credited on the sale. */
	takeOff(o, done) {
		const D = this.D;
		const d = new frappe.ui.Dialog({
			title: __("Not delivered: {0}", [o.name]), size: "large",
			fields: [{ fieldname: "body", fieldtype: "HTML" }],
			primary_action_label: __("Take off the note"),
			primary_action: () => {
				const lines = o.items.map((i) => ({
					dn_detail: i.name,
					qty: flt(d.$wrapper.find(`[data-back-qty="${i.name}"]`).val()),
					serials: d.$wrapper.find(`[data-back-sn="${i.name}"]:checked`).map((_k, el) => el.value).get(),
				})).filter((l) => l.qty > 0);
				if (!lines.length) return frappe.msgprint(__("Enter what comes back."));
				frappe.confirm(__("These goods come back to the store and are credited to the customer. Continue?"), async () => {
					const r = await D.call("take_off_note", { delivery_note: o.name, lines: JSON.stringify(lines) }, { post: true, freeze: true });
					frappe.show_alert({ message: __("Credit Note {0} made", [(r.credit_notes || []).join(", ")]), indicator: "green" });
					d.hide();
					done();
				});
			},
		});
		// A line with serials comes back by the serials ticked; only a line without serials takes a quantity.
		const hasSn = (i) => (i.serials || []).some((g) => g.serials.length);
		const $body = d.fields_dict.body.$wrapper.html(`<p class="text-muted small">${__("The customer signs only for what stays. Tick the serials that come back; enter a quantity only for items without serials.")}</p>
			<div class="dd-items">${o.items.map((i) => `<div class="dd-item"><div><b>${D.esc(i.item_name || i.item_code)}</b> × ${i.qty}
				${i.take_off_qty > 0 ? `<small class="dd-pill dd-pill-red">${__("Customer cancelled: take off {0}", [i.take_off_qty])}</small>` : ""}
				${(i.serials || []).map((g) => `<small>${D.esc(g.item_code)}: ${g.serials.map((sn) => `<label style="margin-right:10px;font-weight:normal">
					<input type="checkbox" data-back-sn="${D.esc(i.name)}" value="${D.esc(sn)}"> ${D.esc(sn)}</label>`).join("")}</small>`).join("")}</div>
				<input type="number" class="form-control input-xs" style="width:90px" min="0" max="${i.qty}" step="1"
data-back-qty="${D.esc(i.name)}" value="${hasSn(i) ? 0 : (i.take_off_qty || 0)}" ${hasSn(i) ? `readonly tabindex="-1" title="${__("Set by the serials ticked")}"` : ""}></div>`).join("")}</div>`);
		$body.on("change", "[data-back-sn]", (e) => {
			const row = o.items.find((i) => i.name === e.currentTarget.dataset.backSn);
			// A bundle has one serial per component per unit: the units back are the most ticked in one component.
			const qty = Math.max(0, ...row.serials.map((g) => g.serials.filter((sn) =>
				$body.find(`[data-back-sn="${row.name}"][value="${sn}"]`).prop("checked")).length));
			$body.find(`[data-back-qty="${row.name}"]`).val(Math.min(qty, row.qty));
		});
		d.show();
	}
}
