// Treasury (System Manager, Accounts Manager): every payment and receipt of money.
// * Requests: refunds asked by the POS, Customer Service and the stock keeper. Pay (any Mode of
//   Payment) or reject.
// * Driver cash: cash collected by drivers; receiving it moves it into the money account.
// * Vouchers: Payment Voucher, Receipt Voucher, transfer between money accounts.
// Server: delivery_management/treasury/service.py

frappe.pages["treasury"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Treasury"), single_column: true });
	wrapper.tr_page = new TreasuryPage(page);
};

frappe.pages["treasury"].on_page_show = function (wrapper) {
	wrapper.tr_page && wrapper.tr_page.load();
};

const TR_API = "delivery_management.api.treasury.";
const tr_esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
const tr_link = (dt, name) => name ? `<a href="/desk/${frappe.router.slug(dt)}/${encodeURIComponent(name)}">${tr_esc(name)}</a>` : "";

class TreasuryPage {
	constructor(page) {
		this.page = page;
		this.tab = "requests";
		this.status = "Pending";
		this.search = "";
		this.$root = $(`<div class="tr-page">
			<div class="tr-tabs btn-group" role="tablist">
				<button class="btn btn-default btn-sm active" data-tab="requests">${__("Requests")}</button>
				<button class="btn btn-default btn-sm" data-tab="cash">${__("Driver cash")}</button>
				<button class="btn btn-default btn-sm" data-tab="vouchers">${__("Vouchers")}</button>
			</div>
			<div class="tr-filters"></div>
			<div class="tr-body"></div>
		</div>`).appendTo(page.main);
		this.$root.on("click", "[data-tab]", (e) => {
			this.tab = e.currentTarget.dataset.tab;
			this.$root.find("[data-tab]").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.load();
		});
		page.set_secondary_action(__("Refresh"), () => this.load(), "refresh");
		page.set_primary_action(__("New voucher"), () => this.voucherDialog(), "add");
		this.ready = frappe.xcall(TR_API + "get_setup").then((s) => (this.setup = s));
	}

	money(v, cur) {
		return format_currency(v, cur || frappe.defaults.get_default("currency"));
	}

	async load() {
		await this.ready;
		this.renderFilters();
		if (this.tab === "requests") return this.loadRequests();
		if (this.tab === "cash") return this.loadCash();
		return this.loadVouchers();
	}

	renderFilters() {
		const $f = this.$root.find(".tr-filters").empty();
		if (this.tab !== "requests") return;
		$f.html(`<div class="tr-row">
			<select class="form-control input-sm tr-status">${["Pending", "Paid", "Rejected", "All"].map((s) =>
				`<option value="${s}" ${s === this.status ? "selected" : ""}>${__(s)}</option>`).join("")}</select>
			<input class="form-control input-sm tr-search" placeholder="${__("Customer, phone, order, invoice, user")}" value="${tr_esc(this.search)}">
		</div>`);
		$f.find(".tr-status").on("change", (e) => { this.status = e.target.value; this.loadRequests(); });
		$f.find(".tr-search").on("input", frappe.utils.debounce((e) => { this.search = e.target.value; this.loadRequests(); }, 400));
	}

	// ------------------------------------------------------------ requests
	async loadRequests() {
		const rows = await frappe.xcall(TR_API + "get_requests", { status: this.status, search: this.search });
		this.requests = rows;
		const $b = this.$root.find(".tr-body");
		if (!rows.length) return $b.html(`<div class="tr-empty">${__("No requests")}</div>`);
		$b.html(rows.map((r) => `<section class="tr-card">
			<header><b>${tr_link("Treasury Request", r.name)}</b>
				<span class="indicator-pill ${{ Pending: "orange", Paid: "green", Rejected: "red" }[r.status]}">${__(r.status)}</span>
				<span class="tr-amount">${this.money(r.amount, r.currency)}</span></header>
			<div class="tr-grid">
<div><label>${__("Customer")}</label><b>${tr_esc(r.customer_name || r.customer)}</b><div>${tr_esc(r.phone || "")}</div>
					${r.requested_mode ? `<div>${__("Wants it by")}: <b>${tr_esc(r.requested_mode)}</b></div>` : ""}
					<div class="text-muted">${(r.items || []).map((i) => `${tr_esc(i.item_name)} × ${Math.abs(i.qty)}`).join("<br>")}</div></div>
				<div><label>${__("Order")}</label>${tr_link("Sales Order", r.sales_order)} ${r.order_status ? `<span class="text-muted">(${__(r.order_status)})</span>` : ""}
					<div>${__("Invoice")}: ${tr_link("Sales Invoice", r.sales_invoice)} <span class="text-muted">(${__(r.invoice_status || "")})</span></div>
					<div>${__("Credit Note")}: ${tr_link("Sales Invoice", r.credit_note)} <span class="text-muted">(${__(r.credit_note_status || "")})</span> · ${__("open")} ${this.money(r.open_credit, r.currency)}</div>
					${(r.notes_status || []).length ? `<div>${__("Return notes")}: ${r.notes_status.map((n) => `${tr_link("Delivery Note", n.name)} <span class="text-muted">(${__(n.status || "")})</span>`).join(", ")}</div>` : ""}
					${r.return_request ? `<div>${__("Return pickup")}: ${tr_link("Return Request", r.return_request)}</div>` : ""}</div>
				<div><label>${__("Requested by")}</label><b>${tr_esc(r.requested_by_name)}</b> · ${tr_esc(__(r.source))}
					<div class="text-muted">${frappe.datetime.str_to_user(r.requested_at)}</div><div>${tr_esc(r.note || "")}</div></div>
				${r.status !== "Pending" ? `<div><label>${__(r.status)} ${__("by")}</label><b>${tr_esc(r.done_by_name || "")}</b>
					<div>${r.payment_entry ? tr_link("Payment Entry", r.payment_entry) + " · " + tr_esc(r.mode_of_payment) : ""}</div>
					<div>${tr_esc(r.done_note || "")}</div></div>` : ""}
			</div>
			${r.status === "Pending" ? `<footer>
				<button class="btn btn-primary btn-sm" data-pay="${tr_esc(r.name)}">${__("Pay")}</button>
				<button class="btn btn-default btn-sm" data-reject="${tr_esc(r.name)}">${__("Reject")}</button></footer>` : ""}
		</section>`).join(""));
		$b.find("[data-pay]").on("click", (e) => this.payDialog(rows.find((r) => r.name === e.currentTarget.dataset.pay)));
		$b.find("[data-reject]").on("click", (e) => this.rejectDialog(e.currentTarget.dataset.reject));
	}

	payDialog(r) {
		const d = new frappe.ui.Dialog({
			title: __("Pay {0} to {1}", [this.money(r.amount, r.currency), r.customer_name || r.customer]),
			fields: [
				{ fieldname: "mode_of_payment", fieldtype: "Select", label: __("Pay with"), reqd: 1, options: this.setup.modes },
				{ fieldname: "note", fieldtype: "Small Text", label: __("Note") },
			],
			primary_action_label: __("Pay"),
			primary_action: async (v) => {
				const res = await frappe.xcall(TR_API + "pay", { name: r.name, mode_of_payment: v.mode_of_payment, note: v.note });
				d.hide();
				frappe.show_alert({ message: __("Paid: {0}", [res.payment_entry]), indicator: "green" });
				this.loadRequests();
			},
		});
		d.show();
	}

	rejectDialog(name) {
		const d = new frappe.ui.Dialog({
			title: __("Reject {0}", [name]),
			fields: [{ fieldname: "note", fieldtype: "Small Text", label: __("Why"), reqd: 1 }],
			primary_action_label: __("Reject"),
			primary_action: async (v) => {
				await frappe.xcall(TR_API + "reject", { name, note: v.note });
				d.hide();
				this.loadRequests();
			},
		});
		d.show();
	}

	// ------------------------------------------------------------ driver cash
	async loadCash() {
		const rows = await frappe.xcall(TR_API + "get_driver_cash", {});
		const $b = this.$root.find(".tr-body");
		if (!rows.length) return $b.html(`<div class="tr-empty">${__("No cash with the drivers")}</div>`);
		const by = {};
		rows.forEach((r) => (by[r.driver] = by[r.driver] || []).push(r));
		$b.html(Object.values(by).map((list) => {
			const sum = list.reduce((s, r) => s + flt(r.amount), 0);
			return `<section class="tr-card">
				<header><b>${tr_esc(list[0].driver_name || list[0].driver)}</b><span class="tr-amount">${this.money(sum, list[0].currency)}</span></header>
				<table class="table table-sm"><thead><tr><th></th><th>${__("Order")}</th><th>${__("Customer")}</th><th>${__("Collected")}</th><th class="text-right">${__("Amount")}</th></tr></thead>
				<tbody>${list.map((r) => `<tr>
					<td><input type="checkbox" data-cash="${tr_esc(r.name)}" data-amount="${flt(r.amount)}" checked></td>
					<td>${r.delivery_note ? tr_link("Delivery Note", r.delivery_note) : r.support_ticket ? tr_link("Issue", r.support_ticket) : tr_esc(r.sales_invoice || r.name)}</td>
					<td>${tr_esc(r.customer_name || "")}</td>
					<td>${frappe.datetime.comment_when(r.collected_at)}</td>
					<td class="text-right">${this.money(r.amount, r.currency)} <span class="text-muted">${tr_esc(r.mode_of_payment)}</span></td></tr>`).join("")}</tbody></table>
				<footer><button class="btn btn-primary btn-sm" data-receive="${tr_esc(list[0].driver)}">${__("Receive checked")}</button></footer>
			</section>`;
		}).join(""));
		$b.find("[data-receive]").on("click", (e) => {
			const $card = $(e.currentTarget).closest(".tr-card");
			const names = $card.find("[data-cash]:checked").map((i, el) => el.dataset.cash).get();
			const sum = $card.find("[data-cash]:checked").get().reduce((s, el) => s + flt(el.dataset.amount), 0);
			if (!names.length) return;
			frappe.confirm(__("Count the money first. Receive {0}?", [this.money(sum)]), async () => {
				const res = await frappe.xcall(TR_API + "receive_driver_cash", { names });
				frappe.show_alert({ message: __("Received: {0}", [res.journal_entries.join(", ")]), indicator: "green" });
				this.loadCash();
			});
		});
	}

	// ------------------------------------------------------------ vouchers
	async loadVouchers() {
		const rows = await frappe.xcall(TR_API + "get_vouchers", { limit: 50 });
const kind = { Pay: __("Payment Voucher"), Receive: __("Receipt Voucher"), "Internal Transfer": __("Transfer"), Expense: __("Expense") };
		this.$root.find(".tr-body").html(`<section class="tr-card"><table class="table table-sm">
			<thead><tr><th>${__("Entry")}</th><th>${__("Date")}</th><th>${__("Kind")}</th><th>${__("Party")}</th><th>${__("Way")}</th><th class="text-right">${__("Amount")}</th><th>${__("Note")}</th><th>${__("By")}</th></tr></thead>
<tbody>${rows.map((r) => `<tr><td>${tr_link(r.doctype, r.name)}</td><td>${frappe.datetime.str_to_user(r.posting_date)}</td>
				<td>${kind[r.payment_type] || tr_esc(r.payment_type)}</td><td>${tr_esc(r.party_name || r.party || "")}</td>
				<td>${tr_esc(r.mode_of_payment || "")}</td><td class="text-right">${this.money(r.paid_amount)}</td>
				<td>${tr_esc(r.remarks || "")}</td><td>${tr_esc(frappe.user.full_name(r.owner))}</td></tr>`).join("")}</tbody></table></section>`);
	}

	voucherDialog() {
		const s = this.setup;
		const d = new frappe.ui.Dialog({
			title: __("New voucher"),
			fields: [
				{ fieldname: "kind", fieldtype: "Select", label: __("Kind"), reqd: 1, default: "Pay",
					options: [{ value: "Pay", label: __("Payment Voucher (pay out)") }, { value: "Receive", label: __("Receipt Voucher (receive)") },
						{ value: "Transfer", label: __("Transfer between money accounts") }, { value: "Expense", label: __("Expense (pay out)") }] },
				{ fieldname: "company", fieldtype: "Link", options: "Company", label: __("Company"), reqd: 1, default: s.company },
				{ fieldname: "posting_date", fieldtype: "Date", label: __("Date"), default: frappe.datetime.get_today() },
				{ fieldname: "party_type", fieldtype: "Select", label: __("Party type"), options: s.party_types, default: "Supplier",
					depends_on: "eval:doc.kind=='Pay'||doc.kind=='Receive'", mandatory_depends_on: "eval:doc.kind=='Pay'||doc.kind=='Receive'" },
				{ fieldname: "party", fieldtype: "Dynamic Link", options: "party_type", label: __("Party"),
					depends_on: "eval:doc.kind=='Pay'||doc.kind=='Receive'", mandatory_depends_on: "eval:doc.kind=='Pay'||doc.kind=='Receive'" },
				{ fieldname: "expense_account", fieldtype: "Link", options: "Account", label: __("Expense account"),
					get_query: () => ({ filters: { root_type: "Expense", is_group: 0, company: d.get_value("company") } }),
					depends_on: "eval:doc.kind=='Expense'", mandatory_depends_on: "eval:doc.kind=='Expense'" },
				{ fieldname: "mode_of_payment", fieldtype: "Select", label: __("Money way (from / into)"), reqd: 1, options: s.modes },
				{ fieldname: "to_mode", fieldtype: "Select", label: __("Into"), options: s.modes,
					depends_on: "eval:doc.kind=='Transfer'", mandatory_depends_on: "eval:doc.kind=='Transfer'" },
				{ fieldname: "amount", fieldtype: "Currency", label: __("Amount"), reqd: 1 },
				{ fieldname: "note", fieldtype: "Small Text", label: __("Note"), reqd: 1 },
			],
			primary_action_label: __("Save and submit"),
			primary_action: async (v) => {
				const res = await frappe.xcall(TR_API + "make_voucher", v);
				d.hide();
				frappe.show_alert({ message: __("Made {0}", [res.payment_entry || res.journal_entry]), indicator: "green" });
				if (this.tab === "vouchers") this.loadVouchers();
			},
		});
		d.show();
	}
}

frappe.dom.set_style(`
.tr-page{padding:12px 0}
.tr-tabs{margin-bottom:12px}
.tr-row{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}.tr-row>*{max-width:320px}
.tr-card{background:var(--card-bg);border:1px solid var(--border-color);border-radius:8px;padding:12px 14px;margin-bottom:12px}
.tr-card header{display:flex;gap:10px;align-items:center;margin-bottom:8px}
.tr-amount{margin-inline-start:auto;font-weight:600;font-size:16px}
.tr-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.tr-grid label{display:block;color:var(--text-muted);font-size:12px;margin:0}
.tr-card footer{display:flex;gap:8px;margin-top:10px}
.tr-empty{padding:40px;text-align:center;color:var(--text-muted)}
`);
