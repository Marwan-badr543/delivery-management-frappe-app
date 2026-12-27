// Branch Send Out: a car already out for the day loads an order at this branch (car routes,
// "loads at"). The branch scans the serials and hands the goods to the car; they move from the
// branch's store to the Transit Store (api/branch.py -> transit.service.dispatch).

frappe.pages["branch-send-out"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Branch Send Out"), single_column: true });
	wrapper.dm_page = new BranchSendOutPage(page);
};

frappe.pages["branch-send-out"].on_page_show = function (wrapper) {
	wrapper.dm_page && wrapper.dm_page.load();
};

const BS_API = "delivery_management.api.branch.";
const bs_call = (method, args, post) =>
	frappe.call({ method: BS_API + method, args, type: post ? "POST" : "GET", freeze: !!post }).then((r) => r.message);

class BranchSendOutPage {
	constructor(page) {
		this.D = window.dm_drivers;
		this.page = page;
		this.f = { warehouse: "", work_date: frappe.datetime.get_today() };
		this.$root = $(`<div class="dd-page">
			<div class="dd-panel dd-filter-panel"></div>
			<div class="dd-panel dd-table-panel">
				<div class="dd-scroll"><table class="dd-table dd-cards"><thead></thead><tbody></tbody></table></div>
			</div>
		</div>`).appendTo(page.main);
		page.set_secondary_action(__("Refresh"), () => this.load(), "refresh");
		this.branchesP = bs_call("get_branches").then((b) => (this.branches = b || []));
		this.renderFilters();
	}

	async renderFilters() {
		const D = this.D;
		await this.branchesP;
		if (!this.f.warehouse && this.branches.length === 1) this.f.warehouse = this.branches[0].warehouse;
		const $p = this.$root.find(".dd-filter-panel").html(`
			<div class="dd-filters">
				${this.branches.length > 1 ? `<div class="dd-field"><label>${__("Branch")}</label>
					<select class="form-control" data-f="warehouse">${D.select([{ value: "", label: __("All my branches") },
						...this.branches.map((b) => ({ value: b.warehouse, label: b.store_name }))], this.f.warehouse)}</select></div>` : ""}
				<div class="dd-field dd-day-group"><label>${__("Day")}</label>
					<input type="date" class="form-control" data-f="work_date" value="${this.f.work_date}">${D.dayChips()}</div>
			</div>
			<div class="dd-filter-foot"><span class="dd-hint">${this.branches.length
				? __("Orders a car loads here today. When the car arrives: open the order, scan every serial and send it out.")
				: __("Your POS Profile's store is not on the Delivery Store list, so nothing is sent out from here.")}</span>
				<span class="dd-count" data-count-label>–</span></div>`);
		D.markDayChips($p.find(".dd-day-group"));
		$p.find("[data-f]").on("input change", (e) => {
			this.f[$(e.currentTarget).data("f")] = $(e.currentTarget).val();
			this.load();
		});
	}

	async load() {
		const D = this.D;
		await this.branchesP;
		this.$root.find(".dd-table thead").html(`<tr><th>${__("Delivery Note")}</th><th>${__("Customer")}</th>
			<th>${__("Car")}</th><th>${__("Arrives at the customer")}</th><th>${__("Qty")}</th></tr>`);
		const $tbody = this.$root.find(".dd-table tbody");
		if (!this.branches.length) return $tbody.html(D.emptyRow(5, __("No branch"), __("Ask the delivery office to add your store.")));
		$tbody.html(D.skeleton(5));
		const rows = (this.rows = await bs_call("get_to_send", this.f));
		this.$root.find("[data-count-label]").text(__("{0} orders", [rows.length]));
		if (!rows.length) return $tbody.html(D.emptyRowDated(5, __("Nothing to hand over"),
			__("No car loads an order here."), !!this.f.work_date));
		$tbody.html(rows.map((r) => `<tr data-name="${D.esc(r.name)}" tabindex="0">
			<td data-label="${__("Delivery Note")}"><span class="dd-dn">${D.esc(r.name)}</span></td>
			<td data-label="${__("Customer")}"><b>${D.esc(r.customer_name)}</b><span class="dd-sub">${D.esc(r.address || "")}</span></td>
			<td data-label="${__("Car")}"><b>${D.esc(r.car || "—")}</b><span class="dd-sub">${D.esc(r.driver_name || "")}</span></td>
			<td data-label="${__("Arrives at the customer")}">${D.relativeDay(r.work_date)} · ${D.time(r.delivery_time)}</td>
			<td data-label="${__("Qty")}">${flt(r.total_qty)}</td></tr>`).join(""));
		$tbody.find("[data-clear-date]").on("click", () => { this.f.work_date = ""; this.renderFilters(); this.load(); });
		$tbody.find("tr[data-name]").on("click keydown", (e) => {
			if (e.type === "keydown" && e.key !== "Enter") return;
			this.openSend($(e.currentTarget).data("name"));
		});
	}

	async openSend(name) {
		const D = this.D;
		const note = await bs_call("get_note_to_send", { delivery_note: name });
		const warehouse = (note.lines[0] || {}).warehouse;
		D.scanDialog({
			title: __("Hand {0} to car {1}", [name, note.car || ""]),
			lines: note.lines.map((l) => ({ ...l, need: flt(l.qty) })),
			warehouse,
			action: __("Send out"),
			scan: (serial_no, wh) => bs_call("scan_serial", { serial_no, warehouse: wh }),
			intro: `<p>${__("Customer")}: <b>${D.esc(note.customer_name)}</b> · ${__("Car")}: <b>${D.esc(note.car || "—")}</b>
				(${D.esc(note.driver_name || note.driver || "")})</p>
				<p class="text-muted small">${__("Scan every serial. The goods leave {0} with the car.", [D.esc(warehouse || "")])}</p>`,
			onSubmit: ({ scanned, missing }, d) => {
				if (missing.length) return frappe.msgprint(__("Scan the serials of {0} first.", [missing.map((l) => l.item_code).join(", ")]));
				frappe.confirm(__("Hand the goods of {0} to car {1}?", [name, note.car || ""]), async () => {
					await bs_call("send_out", { delivery_note: name, scans: JSON.stringify(scanned) }, true);
					frappe.show_alert({ message: __("{0} is on the way", [name]), indicator: "green" });
					d.hide();
					this.load();
				});
			},
		});
	}
}
