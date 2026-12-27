// AC Days: the AC installation days (units booked / daily capacity), close a day, set a
// day's capacity, reserve units by hand and move a booking (public/js/slot_move.bundle.js).
// Every action goes through delivery_management.api.admin -> the slot engine.
// TV / other orders, tickets and goods returns go with the cars instead (Car Routes).

const API = "delivery_management.api.admin.";

const { REASON_LABELS } = window.dm_slots;

frappe.pages["ac-days"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("AC Days"), single_column: true });
	const $body = $('<div class="dm-page"></div>').appendTo(page.main);
	wrapper.ac_days = new AcTab($body);
	page.set_secondary_action(__("Refresh"), () => wrapper.ac_days.refresh(), "refresh");
	page.add_menu_item(__("Driver Assignment (AC Techs)"), () => frappe.set_route("driver-assignment"));
	page.add_menu_item(__("Car Routes (TV / other)"), () => frappe.set_route("car-routes"));
	page.add_menu_item(__("Delivery Settings"), () => frappe.set_route("Form", "Delivery Settings"));
	page.add_menu_item(__("Reservation Ledger"), () => frappe.set_route("List", "Delivery Slot Reservation"));
};

frappe.pages["ac-days"].on_page_show = function (wrapper) {
	wrapper.ac_days && wrapper.ac_days.refresh();
};

// ---------------------------------------------------------------- helpers

function call(method, args) {
	return frappe.call({ method: API + method, args, freeze: true }).then((r) => r.message);
}

function shiftDate(date, days) {
	return frappe.datetime.add_days(date, days);
}

const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));

function longDate(date) {
	const today = frappe.datetime.get_today();
	const label = moment(date).format("dddd, D MMM YYYY");
	if (date === today) return `${label} <span class="dm-today-tag">${__("Today")}</span>`;
	return label;
}

const STATE_LABELS = {
	free: __("Free"),
	partial: __("Partly booked"),
	full: __("Full"),
	closed: __("Closed"),
	past: __("Too soon / passed"),
};

function legend() {
	return `<div class="dm-legend">${Object.entries(STATE_LABELS)
		.map(([k, v]) => `<span><i class="dm-dot dm-dot-${k}"></i>${v}</span>`).join("")}</div>`;
}

function meter(used, total) {
	const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 100;
	const level = pct >= 100 ? "full" : pct >= 50 ? "partial" : "free";
	return `<div class="dm-meter dm-meter-${level}"><i style="width:${pct}%"></i></div>`;
}

function reasonBadges(reasons) {
	if (!reasons.length) return `<span class="indicator-pill green">${__("Available")}</span>`;
	return reasons
		.map((r) => `<span class="indicator-pill ${r === "full" ? "red" : "orange"}">${REASON_LABELS[r] || r}</span>`)
		.join(" ");
}

function referenceLink(row) {
	if (!row.reference_doctype) {
		return `<span class="indicator-pill gray">${__("Manual")}</span>${row.remarks ? ` <b>${esc(row.remarks)}</b>` : ""}`;
	}
	return `<a class="dm-ref" href="${frappe.utils.get_form_link(row.reference_doctype, row.reference_name)}">${esc(row.reference_name)}</a>`;
}

/** Native date input: it reports every change at once (picker or typing), so the day reloads without Refresh. */
function dateControl($parent, label, value, onchange) {
	const $input = $(`<div class="frappe-control"><label class="control-label">${label}</label>
		<input type="date" class="form-control"></div>`).appendTo($parent).find("input").val(value);
	$input.on("change", () => $input.val() && onchange($input.val()));
	return {
		set_value(v) {
			$input.val(v);
			onchange(v);
		},
	};
}

function dayNav() {
	return `<div class="dm-nav btn-group">
		<button class="btn btn-default btn-sm" data-shift="-1" title="${__("Previous day")}">${frappe.utils.icon("left", "sm")}</button>
		<button class="btn btn-default btn-sm" data-shift="0">${__("Today")}</button>
		<button class="btn btn-default btn-sm" data-shift="1" title="${__("Next day")}">${frappe.utils.icon("right", "sm")}</button>
	</div>`;
}

function emptyState(icon, title, text) {
	return `<div class="dm-empty">${frappe.utils.icon(icon, "lg")}<b>${title}</b>${text ? `<span>${text}</span>` : ""}</div>`;
}

// ------------------------------------------------------------------ AC days

class AcTab {
	constructor($wrapper) {
		this.$w = $wrapper;
		this.date = frappe.datetime.get_today();
		this.$w.html(`
			<section class="dm-panel dm-toolbar">
				<div class="dm-date"></div>
				${dayNav()}
				<div class="dm-day-title"></div>
			</section>
			<section class="dm-panel">
				<header class="dm-panel-head">
					<div><h4>${__("Next 14 days")}</h4><p>${__("Units booked / daily capacity. Click a day to manage it.")}</p></div>
					${legend().replace(/<span><i class="dm-dot dm-dot-past"><\/i>[^<]*<\/span>/, "")}
				</header>
				<div class="dm-strip"></div>
			</section>
			<div class="dm-split">
				<section class="dm-panel dm-ac-day"></section>
				<section class="dm-panel dm-ac-orders"></section>
			</div>`);
		this.dateControl = dateControl(this.$w.find(".dm-date"), __("Installation date"), this.date, (v) => {
			if (v && v !== this.date) { this.date = v; this.refresh(); }
		});
		this.$w.on("click", "[data-shift]", (e) => {
			const shift = cint($(e.currentTarget).data("shift"));
			this.dateControl.set_value(shift ? shiftDate(this.date, shift) : frappe.datetime.get_today());
		});
		this.$w.on("click", ".dm-chip", (e) => this.dateControl.set_value($(e.currentTarget).data("date")));
	}

	async refresh() {
		this.$w.find(".dm-day-title").html(longDate(this.date));
		const [overview, day] = await Promise.all([
			call("get_ac_overview", { start_date: frappe.datetime.get_today(), days: 14 }),
			call("get_ac_day", { date: this.date }),
		]);
		this.render_strip(overview);
		this.render_day(day);
		this.render_orders(day.reservations);
	}

	render_strip(days) {
		this.$w.find(".dm-strip").html(days.map((d) => {
			const state = d.manually_disabled ? "closed" : d.remaining <= 0 ? "full" : d.reserved > 0 ? "partial" : "free";
			return `
			<button class="dm-chip dm-chip-${state} ${d.date === this.date ? "selected" : ""}" data-date="${d.date}">
				<span class="dm-chip-day">${moment(d.date).format("ddd")}</span>
				<span class="dm-chip-date">${moment(d.date).format("D MMM")}</span>
				<b>${d.reserved}<small>/${d.capacity}</small></b>
				${meter(d.reserved, d.capacity)}
				${d.manually_disabled ? `<span class="dm-chip-note">${__("Closed")}</span>` : ""}
			</button>`;
		}).join(""));
	}

	render_day(day) {
		const $d = this.$w.find(".dm-ac-day");
		$d.html(`
			<header class="dm-panel-head">
				<div><h4>${frappe.datetime.str_to_user(this.date)}</h4><p>${reasonBadges(day.reasons)}</p></div>
				<button class="btn btn-sm btn-primary" data-reserve>${frappe.utils.icon("add", "xs")} ${__("Reserve units")}</button>
			</header>
			<div class="dm-summary dm-summary-tight">
				<div class="dm-stat"><span>${__("Booked units")}</span><b>${day.reserved}</b></div>
				<div class="dm-stat"><span>${__("Capacity")}</span><b>${day.capacity}</b>
					<small>${day.has_capacity_override ? __("set for this date") : __("default (Delivery Settings)")}</small></div>
				<div class="dm-stat ${day.remaining > 0 ? "dm-stat-green" : "dm-stat-red"}"><span>${__("Free")}</span><b>${day.remaining}</b></div>
			</div>
			${meter(day.reserved, day.capacity)}
			<div class="dm-ac-settings">
				<label>${__("Capacity for this date only")}</label>
				<div class="dm-inline">
					<input type="number" min="0" class="form-control input-sm" data-capacity placeholder="${day.capacity}"
						value="${day.has_capacity_override ? day.capacity : ""}">
					<button class="btn btn-sm btn-default" data-set-capacity>${__("Save")}</button>
					${day.has_capacity_override ? `<button class="btn btn-sm btn-link" data-clear-capacity>${__("Back to default")}</button>` : ""}
				</div>
				<div class="dm-ac-close">
					${day.manually_disabled
						? `<button class="btn btn-sm btn-default" data-block="0">${frappe.utils.icon("unlock", "xs")} ${__("Reopen this day")}</button>`
						: `<button class="btn btn-sm btn-default text-danger" data-block="1">${frappe.utils.icon("lock", "xs")} ${__("Close this day")}</button>`}
				</div>
			</div>`);
		$d.find("[data-block]").on("click", (e) => {
			const blocked = cint($(e.currentTarget).data("block"));
			const apply = async () => {
				await call("set_ac_day_blocked", { date: this.date, blocked });
				frappe.show_alert({ message: blocked ? __("AC day closed") : __("AC day reopened"), indicator: "green" });
				this.refresh();
			};
			if (blocked) {
				frappe.confirm(__("Close {0} for AC installations? Existing bookings stay; no new ones are taken.",
					[frappe.datetime.str_to_user(this.date)]), apply);
			} else apply();
		});
		$d.find("[data-set-capacity]").on("click", async () => {
			const value = $d.find("[data-capacity]").val();
			if (value === "" || cint(value) < 0) {
				frappe.msgprint(__("Enter a capacity of 0 or more."));
				return;
			}
			await call("set_ac_day_capacity", { date: this.date, capacity: cint(value) });
			frappe.show_alert({ message: __("Capacity updated"), indicator: "green" });
			this.refresh();
		});
		$d.find("[data-clear-capacity]").on("click", async () => {
			await call("set_ac_day_capacity", { date: this.date, capacity: "" });
			this.refresh();
		});
		$d.find("[data-reserve]").on("click", () => this.reserve_units());
	}

	render_orders(rows) {
		const $o = this.$w.find(".dm-ac-orders");
		const head = `<header class="dm-panel-head"><div><h4>${__("AC bookings")}</h4>
			<p>${__("{0} booking(s) on this day", [rows.length])}</p></div></header>`;
		if (!rows.length) {
			$o.html(head + emptyState("snowflake", __("No AC installations booked"), __("Orders with AC units book this day automatically.")));
			return;
		}
		$o.html(`${head}
			<div class="dm-scroll"><table class="dm-table">
				<thead><tr>
					<th>${__("Order")}</th><th>${__("Customer")}</th><th>${__("AC items")}</th>
					<th class="text-right">${__("Units")}</th><th></th>
				</tr></thead>
				<tbody>${rows.map((r) => `
					<tr>
						<td>${referenceLink(r)} ${r.forced ? `<span class="indicator-pill orange">${__("Over capacity")}</span>` : ""}</td>
						<td>${esc((r.order && r.order.customer_name) || r.customer || "")}
							${r.contact_phone ? `<div class="small text-muted">${esc(r.contact_phone)}</div>` : ""}</td>
						<td>${(r.ac_items || []).map((i) => `<div class="small">${esc(i.item_code)} × ${i.stock_qty}</div>`).join("") || "-"}</td>
						<td class="text-right"><b>${r.qty}</b></td>
						<td class="text-right text-nowrap">
							<button class="btn btn-xs btn-default" data-move="${r.name}">${__("Move")}</button>
							${r.reference_doctype ? "" : `<button class="btn btn-xs btn-default text-danger" data-release="${r.name}">${__("Release")}</button>`}
						</td>
					</tr>`).join("")}
				</tbody>
			</table></div>`);
		$o.find("[data-move]").on("click", (e) => window.dm_slots.moveBooking({ reservation: $(e.currentTarget).data("move"),
			slot_type: "AC", date: this.date }, () => this.refresh()));
		$o.find("[data-release]").on("click", (e) => {
			const reservation = $(e.currentTarget).data("release");
			frappe.confirm(__("Release this manual booking? The units become free for other orders."), async () => {
				await call("release_reservation", { reservation });
				frappe.show_alert({ message: __("Booking released"), indicator: "green" });
				this.refresh();
			});
		});
	}

	reserve_units() {
		const d = new frappe.ui.Dialog({
			title: __("Reserve AC units · {0}", [frappe.datetime.str_to_user(this.date)]),
			fields: [
				{ fieldname: "units", fieldtype: "Int", label: __("Units"), reqd: 1, default: 1 },
				{ fieldname: "remarks", fieldtype: "Data", label: __("Reference / Reason"), reqd: 1 },
				{ fieldname: "contact_phone", fieldtype: "Data", label: __("Customer Phone"), options: "Phone" },
				{ fieldname: "customer", fieldtype: "Link", options: "Customer", label: __("Customer") },
				{ fieldname: "force", fieldtype: "Check", label: __("Allow over capacity / closed day") },
			],
			primary_action_label: __("Reserve"),
			primary_action: async (v) => {
				await call("add_ac_reservation", { date: this.date, ...v });
				d.hide();
				frappe.show_alert({ message: __("Units reserved"), indicator: "green" });
				this.refresh();
			},
		});
		d.show();
	}
}
