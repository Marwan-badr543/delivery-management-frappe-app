// delivery_management: "Return" in the POS Awesome header.
// 1. Find the sale (invoice / order number, customer name or mobile).
// 2. Tap what comes back: goods the customer brings (serials by tapping them) and, on a
//    delivery order, goods not delivered yet to cancel. They come back into this POS's
//    own branch store. Choose the reason, and how the customer is paid: cash from the drawer
//    (in the shift), or another way: a request to the Treasury, with a note.
// 3. The manager's PIN (POS Profile) is the last step, unless the return is only Small Items
//    on a sale less than 48 hours old (api.returns.check_return).
// 4. Done: the documents are made (api.returns.submit_return, see returns/service.py).
//
// "Customer money" tab: find the customer, then take a payment on what they owe (e.g. an
// unpaid order), in the cashier's shift (orders/payments.py).
(() => {
	const API = "delivery_management.api.returns.";
	const BTN_ID = "dm-return-btn";
	const REASONS = ["Defective", "Wrong item", "Customer changed mind", "Damaged in delivery", "Other"];
	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
	const round = (v) => Math.round((v || 0) * 1000) / 1000;
	const call = (method, args, post) =>
		frappe.call({ method: API + method, args, type: post ? "POST" : "GET", freeze: !!post }).then((r) => r.message);
	const profile = () => document.querySelector('[data-test="pos-navbar"]')?.dataset.posProfile;
	const newId = () => (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);

	let root = null;
	let state = null;
	let searchTimer = null;

	// ---------------------------------------------------------------- state

	function money(v) {
		return format_currency(v || 0, state.sale?.currency || state.cm?.currency);
	}

	function picked(line) {
		const p = state.picked[line.si_detail];
		// A bundle (indoor + outdoor) comes back with all its parts' serials.
		const returned = line.serial_nos.length ? p.serials.size / (line.serials_per_unit || 1) : p.returned;
		return { returned, cancelled: p.cancelled };
	}

	function totals() {
		let value = 0;
		for (const line of state.sale.lines) {
			const { returned, cancelled } = picked(line);
			value += line.unit_value * (returned + cancelled);
		}
		value = round(value);
		const clears = round(Math.min(Math.max(state.sale.outstanding_amount, 0), value));
		const most = round(value - clears);
		return { value, clears, most };
	}

	function anything() {
		return state.sale.lines.some((l) => {
			const { returned, cancelled } = picked(l);
			return returned + cancelled > 0;
		});
	}

	// ---------------------------------------------------------------- views

	function shell(title, body, footer) {
		return `<div class="dmr-modal" role="dialog" aria-modal="true" aria-label="${esc(title)}">
			<div class="dmr-head"><h3>${esc(title)}</h3>
				<button type="button" class="dmr-x" data-act="close" aria-label="${__("Close")}">&times;</button></div>
			<div class="dmr-body">${body}</div>
			${footer ? `<div class="dmr-foot">${footer}</div>` : ""}</div>`;
	}

	function tabs() {
		return `<div class="dmr-tabs" role="tablist">${[["sale", __("Return")], ["money", __("Customer money")]]
			.map(([k, label]) => `<button type="button" role="tab" aria-selected="${state.tab === k}"
				class="dmr-tab ${state.tab === k ? "on" : ""}" data-act="tab" data-tab="${k}">${label}</button>`).join("")}</div>`;
	}

	function findView() {
		if (state.tab === "money") return customersView();
		const rows = (state.results || []).map((r) => {
			const owed = r.outstanding_amount > 0
				? `<span class="dmr-pill dmr-red">${__("Owes")} ${format_currency(r.outstanding_amount, r.currency)}</span>`
				: `<span class="dmr-pill dmr-green">${__("Paid")}</span>`;
			const kind = r.sales_order
				? `<span class="dmr-pill dmr-blue">${__("Delivery")} · ${esc(r.sales_order)}</span>`
				: `<span class="dmr-pill">${__("Branch")}</span>`;
			return `<button type="button" class="dmr-sale" data-act="pick" data-name="${esc(r.name)}">
				<div class="dmr-sale-top"><b>${esc(r.customer_name || r.customer)}</b>
					<span>${format_currency(r.rounded_total || r.grand_total, r.currency)}</span></div>
				<div class="dmr-sale-sub">${esc(r.name)} · ${esc(frappe.datetime.str_to_user(r.posting_date))}
					${r.contact_mobile ? " · " + esc(r.contact_mobile) : ""}</div>
				<div class="dmr-sale-tags">${kind}${owed}</div></button>`;
		}).join("");
		const empty = state.results && !state.results.length
			? `<p class="dmr-muted">${__("No sale found. Try the invoice number, order number, customer name or mobile.")}</p>` : "";
		return shell(__("Return"), `${tabs()}
			<label class="dmr-label" for="dmr-q">${__("Find the sale")}</label>
			<input id="dmr-q" class="dmr-input" type="search" autocomplete="off" value="${esc(state.query || "")}"
				placeholder="${__("Invoice / order number, customer name or mobile")}">
			<div class="dmr-list">${rows}${empty}</div>`);
	}

	function stepper(line, field, max, label) {
		const value = state.picked[line.si_detail][field];
		return `<div class="dmr-step"><span class="dmr-step-label">${label}</span>
			<button type="button" data-act="dec" data-row="${esc(line.si_detail)}" data-field="${field}" ${value <= 0 ? "disabled" : ""}>−</button>
			<b>${value}</b>
			<button type="button" data-act="inc" data-row="${esc(line.si_detail)}" data-field="${field}" ${value >= max ? "disabled" : ""}>+</button>
			<span class="dmr-muted">${__("of {0}", [max])}</span></div>`;
	}

	// What happened to the sale so far: each delivery note (where its goods are, who took them,
	// when) and the credit notes already made, so the cashier knows before taking goods back.
	function historyView(h) {
		const date = (d, t) => d ? esc(frappe.datetime.str_to_user(d) + (t ? " " + t : "")) : "";
		const state_of = (n) => n.is_return ? ["dmr-blue", __("Return note")]
			: n.docstatus === 1 ? ["dmr-green", __("Delivered")]
			: n.status === "On the way" ? ["dmr-blue", __("On the way with the driver")]
			: n.status === "Returned" ? ["dmr-red", __("Coming back to the store")]
			: ["", __("In the store, not sent yet")];
		const note = (n) => {
			const [cls, label] = state_of(n);
			const facts = [
				n.order_type && [__("Type"), esc(n.order_type)],
				[__("Driver / AC Tech"), esc(n.driver_name || __("Not assigned"))],
				n.work_date && [__("Planned"), date(n.work_date, n.slot)],
				n.out_at && [__("Left the store"), `${esc(frappe.datetime.str_to_user(n.out_at))} · ${esc(n.out_by)}`],
				n.docstatus === 1 && [n.is_return ? __("Returned on") : __("Delivered on"), date(n.posting_date, n.posting_time)],
				[__("Store"), esc(n.warehouse || "")],
				[__("Made by"), esc(n.created_by)],
			].filter(Boolean);
			return `<div class="dmr-hist-note">
				<div class="dmr-line-top"><b>${esc(n.name)}</b><span class="dmr-pill ${cls}">${label}</span></div>
				<dl class="dmr-facts">${facts.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>
				<div class="dmr-muted">${n.items.map((i) => `${esc(i.item_name)} × ${i.qty}${i.serial_no
					? ` (${esc(i.serial_no.split("\n").join(", "))})` : ""}`).join(" · ")}</div></div>`;
		};
		const credit = (c) => `<div class="dmr-hist-note"><div class="dmr-line-top"><b>${esc(c.name)}</b>
			<b>${money(c.grand_total)}</b></div><div class="dmr-muted">${date(c.posting_date)} · ${esc(c.made_by)}
			${c.remarks ? " · " + esc(c.remarks) : ""}</div></div>`;
		const parts = [
			...h.notes.map(note),
			h.credit_notes.length ? `<div class="dmr-label">${__("Credit notes already made")}</div>` : "",
			...h.credit_notes.map(credit),
		].join("");
		return `<details class="dmr-history" open><summary>${__("Order details")}
			<span class="dmr-muted">${__("{0} delivery notes · {1} credit notes", [h.notes.length, h.credit_notes.length])}</span></summary>
			${parts || `<div class="dmr-muted">${__("Branch sale: nothing delivered by a driver.")}</div>`}</details>`;
	}

	function lineView(line) {
		const p = state.picked[line.si_detail];
		const parts = [];
		if (line.max_return > 0) {
			if (line.serial_nos.length) {
				parts.push(`<div class="dmr-step-label">${(line.serials_per_unit || 1) > 1
					? __("Tap the serials coming back (all {0} parts of each unit)", [line.serials_per_unit])
					: __("Tap the serials coming back")}</div><div class="dmr-chips">` +
					line.serial_nos.map((sn) => `<button type="button" class="dmr-chip ${p.serials.has(sn) ? "on" : ""}"
						data-act="serial" data-row="${esc(line.si_detail)}" data-sn="${esc(sn)}">${esc(sn)}</button>`).join("") + "</div>");
			} else {
				parts.push(stepper(line, "returned", line.max_return, __("Brought back")));
			}
		}
		if (line.max_cancel > 0) parts.push(stepper(line, "cancelled", line.max_cancel, __("Cancel (not delivered)")));
		if (line.with_driver > 0) {
			parts.push(`<div class="dmr-muted">${__("{0} out with the driver: it can be cancelled when he brings it back.", [line.with_driver])}
				<button type="button" class="dmr-link" data-act="telldriver" data-row="${esc(line.si_detail)}">${__("Customer cancels it: tell the driver")}</button></div>`);
		}
		if (!parts.length) {
			parts.push(`<span class="dmr-muted">${line.returned_before >= line.qty ? __("Already returned") : __("Nothing to return yet")}</span>`);
		}
		return `<div class="dmr-line"><div class="dmr-line-top"><b>${esc(line.item_name || line.item_code)}</b>
			<span>${line.qty} × ${money(line.unit_value)}</span></div>${parts.join("")}</div>`;
	}

	function returnView() {
		const s = state.sale;
		const t = totals();
		const reasons = REASONS.map((r) => `<option value="${esc(r)}" ${r === state.reason ? "selected" : ""}>${__(r)}</option>`).join("");
		const modes = [["cash", __("Cash from the drawer")], ["treasury", __("Another way (Treasury)")]]
			.map(([k, label]) => `<button type="button" class="dmr-mode ${state.payMode === k ? "on" : ""}" data-act="mode" data-mode="${k}">${label}</button>`).join("");
		const ok = anything() && state.reason && (t.most <= 0 || state.payMode === "cash" || (state.treasuryNote || "").trim());
		const body = `
			<div class="dmr-sale-head"><div><b>${esc(s.customer_name)}</b><div class="dmr-muted">${esc(s.name)}
				${s.sales_order ? " · " + __("Delivery order") + " " + esc(s.sales_order) : " · " + __("Branch sale")}</div></div>
				<button type="button" class="dmr-link" data-act="back">${__("Change sale")}</button></div>
			${historyView(s.history)}
			<div class="dmr-lines">${s.lines.map(lineView).join("")}</div>
			<div class="dmr-grid">
				<div><span class="dmr-label">${__("Received into store")}</span>
					<div class="dmr-input">${esc(s.store)}</div></div>
				<div><label class="dmr-label" for="dmr-reason">${__("Reason")}</label>
					<select id="dmr-reason" class="dmr-input"><option value=""></option>${reasons}</select></div>
			</div>
			<label class="dmr-label" for="dmr-notes">${__("Notes")}</label>
			<textarea id="dmr-notes" class="dmr-input" rows="2">${esc(state.notes || "")}</textarea>
			<div class="dmr-money">
				<div class="dmr-row"><span>${__("Return value")}</span><b>${money(t.value)}</b></div>
				${t.clears > 0 ? `<div class="dmr-row"><span>${__("Clears what the customer still owes")}</span><b>− ${money(t.clears)}</b></div>` : ""}
				<div class="dmr-row dmr-strong"><span>${__("Customer gets")}</span><b>${money(t.most)}</b></div>
				${t.most > 0 ? `<div class="dmr-modes">${modes}</div>` : ""}
				${t.most > 0 && state.payMode === "treasury" ? `<label class="dmr-label" for="dmr-tmode">${__("Customer wants it by")}</label>
					<select id="dmr-tmode" class="dmr-input">${s.modes.map((m) => `<option ${m === state.treasuryMode ? "selected" : ""}>${esc(m)}</option>`).join("")}</select>
					<label class="dmr-label" for="dmr-tnote">${__("Note for the treasury")}</label>
					<textarea id="dmr-tnote" class="dmr-input" rows="2">${esc(state.treasuryNote || "")}</textarea>` : ""}
			</div>
			${state.error ? `<div class="dmr-error">${state.error}</div>` : ""}`;
		const footer = `<button type="button" class="dmr-btn" data-act="close">${__("Cancel")}</button>
			<button type="button" class="dmr-btn dmr-primary" data-act="submit" ${ok ? "" : "disabled"}>${__("Confirm return")}</button>`;
		return shell(__("Return"), body, footer);
	}

	// The last step: the manager types the POS Profile's PIN.
	function pinView() {
		const body = `<p>${__("This return needs the manager's PIN:")}</p>
			<ul>${state.pinWhy.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>
			<label class="dmr-label" for="dmr-pin">${__("Manager PIN")}</label>
			<input id="dmr-pin" class="dmr-input" type="password" inputmode="numeric" autocomplete="off" value="">
			${state.error ? `<div class="dmr-error">${state.error}</div>` : ""}`;
		const footer = `<button type="button" class="dmr-btn" data-act="pinback">${__("Back")}</button>
			<button type="button" class="dmr-btn dmr-primary" data-act="pinok">${__("Allow and return")}</button>`;
		return shell(__("Manager permission"), body, footer);
	}

	function doneView() {
		const r = state.result;
		const cur = r.currency;
		const body = `<div class="dmr-done">
			<div class="dmr-tick" aria-hidden="true">✓</div>
			<h4>${__("Return saved")} · ${esc(r.name)}</h4>
			${r.refunded_amount > 0 ? `<p class="dmr-big">${__("Give the customer {0} from the drawer", [format_currency(r.refunded_amount, cur)])}</p>` : ""}
			${r.treasury_request ? `<p class="dmr-big">${__("{0} will be paid by the Treasury (request {1}).", [format_currency(r.credit_amount, cur), esc(r.treasury_request)])}</p>` : ""}
			${r.cleared_amount > 0 ? `<p class="dmr-muted">${__("{0} off what the customer owes.", [format_currency(r.cleared_amount, cur)])}</p>` : ""}
			${r.tv_accounts.length ? `<p class="dmr-muted">${__("TV accounts deleted: {0}", [r.tv_accounts.map(esc).join(", ")])}</p>` : ""}
			<p class="dmr-muted">${[r.credit_note && __("Credit Note") + " " + esc(r.credit_note),
				r.return_delivery_notes.length && __("Return Delivery Note") + " " + r.return_delivery_notes.map(esc).join(", ")]
				.filter(Boolean).join(" · ")}</p>
		</div>`;
		const footer = `${r.credit_note ? `<button type="button" class="dmr-btn" data-act="print">${__("Print credit note")}</button>` : ""}
			<button type="button" class="dmr-btn dmr-primary" data-act="close">${__("Close")}</button>`;
		return shell(__("Return"), body, footer);
	}

	function customersView() {
		const rows = (state.customers || []).map((c) => `<button type="button" class="dmr-sale" data-act="customer" data-name="${esc(c.name)}">
			<div class="dmr-sale-top"><b>${esc(c.customer_name || c.name)}</b><span class="dmr-muted">${esc(c.mobile_no || "")}</span></div>
			<div class="dmr-sale-tags">${c.due > 0 ? `<span class="dmr-pill dmr-red">${__("Owes")} ${money(c.due)}</span>` : ""}</div></button>`).join("");
		const empty = state.customers && !state.customers.length ? `<p class="dmr-muted">${__("No customer found.")}</p>` : "";
		return shell(__("Return"), `${tabs()}
			<label class="dmr-label" for="dmr-cq">${__("Find the customer")}</label>
			<input id="dmr-cq" class="dmr-input" type="search" autocomplete="off" value="${esc(state.cquery || "")}"
				placeholder="${__("Customer name or mobile")}">
			<div class="dmr-list">${rows}${empty}</div>`);
	}

	function modeSelect(id, value) {
		return `<select id="${id}" class="dmr-input">${state.cm.modes.map((m) =>
			`<option ${m === value ? "selected" : ""}>${esc(m)}</option>`).join("")}</select>`;
	}

	function moneyView() {
		const c = state.cm;
		const due = c.due.map((d) => `<label class="dmr-due ${state.dueInvoice === d.name ? "on" : ""}">
			<input type="radio" name="dmr-due" value="${esc(d.name)}" ${state.dueInvoice === d.name ? "checked" : ""}>
			<span><b>${esc(d.sales_order || d.name)}</b> · ${esc(frappe.datetime.str_to_user(d.posting_date))}</span>
			<b>${money(d.outstanding_amount)}</b></label>`).join("");
		const body = `<div class="dmr-sale-head"><div><b>${esc(c.customer_name)}</b></div>
				<button type="button" class="dmr-link" data-act="back">${__("Change customer")}</button></div>
			<section class="dmr-money">
				<div class="dmr-row dmr-strong"><span>${__("Owes")}</span><b>${money(c.due.reduce((a, d) => a + d.outstanding_amount, 0))}</b></div>
				${c.due.length ? `<div class="dmr-dues">${due}</div>
					<div class="dmr-grid"><div><label class="dmr-label" for="dmr-pay">${__("Amount received")}</label>
						<input id="dmr-pay" class="dmr-input" type="number" min="0" step="0.001" value="${esc(state.payAmount ?? "")}"></div>
					<div><label class="dmr-label" for="dmr-paymode">${__("Paid by")}</label>${modeSelect("dmr-paymode", state.payWith)}</div></div>
					<button type="button" class="dmr-btn dmr-primary dmr-wide" data-act="collect" ${+state.payAmount > 0 ? "" : "disabled"}>${__("Take payment")}</button>`
				: `<p class="dmr-muted">${__("Nothing to pay.")}</p>`}
			</section>
			${state.error ? `<div class="dmr-error">${state.error}</div>` : ""}`;
		return shell(__("Customer money"), body);
	}

	function moneyDoneView() {
		const r = state.result;
		const text = r.payment_type === "Pay" ? __("Give the customer {0} from the drawer", [money(r.amount)])
			: __("Put {0} into the drawer", [money(r.amount)]);
		const body = `<div class="dmr-done"><div class="dmr-tick" aria-hidden="true">✓</div>
			<h4>${__("Saved")} · ${esc(r.payment_entry)}</h4>
			<p class="dmr-big">${r.mode_of_payment === state.cm.modes[0] ? text : `${text} (${esc(r.mode_of_payment)})`}</p></div>`;
		const footer = `<button type="button" class="dmr-btn" data-act="close">${__("Close")}</button>
			<button type="button" class="dmr-btn dmr-primary" data-act="customer" data-name="${esc(r.party)}">${__("Back to the customer")}</button>`;
		return shell(__("Customer money"), body, footer);
	}

	function render() {
		if (!root) {
			root = document.createElement("div");
			root.className = "dmr-overlay";
			root.addEventListener("click", onClick);
			root.addEventListener("input", onInput);
			root.addEventListener("change", onInput);
			root.addEventListener("keydown", (e) => e.key === "Escape" && close());
			document.body.appendChild(root);
		}
		const focus = document.activeElement?.id;
		root.innerHTML = { find: findView, return: returnView, pin: pinView, done: doneView, money: moneyView,
			moneyDone: moneyDoneView }[state.step]();
		if (state.busy) {
			// The documents take a few seconds: show it, and keep a second tap from sending it twice.
			root.querySelector(".dmr-modal")?.insertAdjacentHTML("beforeend",
				`<div class="dmr-busy"><span class="dmr-spin"></span><b>${__("Saving, please wait…")}</b></div>`);
		}
		const el = focus && root.querySelector("#" + focus);
		if (el) {
			el.focus();
			if (el.setSelectionRange && el.type !== "number") el.setSelectionRange(el.value.length, el.value.length);
		} else if (state.step === "find") root.querySelector(state.tab === "money" ? "#dmr-cq" : "#dmr-q")?.focus();
	}

	// ---------------------------------------------------------------- actions

	function open() {
		if (!profile()) return frappe.show_alert({ message: __("Open the POS first."), indicator: "orange" });
		state = { step: "find", tab: "sale", query: "", results: null, cquery: "", customers: null };
		render();
		search();
	}

	function close() {
		root?.remove();
		root = null;
		state = null;
	}

	function search() {
		clearTimeout(searchTimer);
		searchTimer = setTimeout(async () => {
			const money = state.tab === "money";
			const query = money ? state.cquery : state.query;
			const results = await call(money ? "search_customers" : "search_sales", { pos_profile: profile(), query });
			if (state?.step === "find" && (money ? state.cquery : state.query) === query) {
				state[money ? "customers" : "results"] = results;
				render();
			}
		}, 250);
	}

	async function openCustomer(customer) {
		const cm = await call("get_customer_money", { pos_profile: profile(), customer });
		const first = cm.due[0];
		Object.assign(state, { step: "money", cm, error: null, dueInvoice: first?.name, payAmount: first?.outstanding_amount,
			payWith: cm.modes[0], requestId: newId() });
		render();
	}

	async function moneyAction(method, data) {
		if (state.busy) return;
		state.busy = true;
		render();
		try {
			state.result = await call(method, { data: JSON.stringify({ pos_profile: profile(), request_id: state.requestId, ...data }) }, true);
			state.step = "moneyDone";
		} catch (e) {
			state.error = __("Not saved. Check the message and try again.");
		}
		state.busy = false;
		render();
	}

	async function pick(invoice) {
		const sale = await call("get_sale", { pos_profile: profile(), invoice });
		const picked = {};
		for (const line of sale.lines) picked[line.si_detail] = { returned: 0, cancelled: 0, serials: new Set() };
		Object.assign(state, { step: "return", sale, picked, reason: "", notes: "",
payMode: "cash", treasuryNote: "", treasuryMode: sale.modes[0], pin: "", error: null, requestId: newId() });
		render();
	}

	function returnLines() {
		return state.sale.lines.map((line) => {
			const { returned, cancelled } = picked(line);
			return { si_detail: line.si_detail, returned_qty: returned, cancelled_qty: cancelled,
				serial_nos: [...state.picked[line.si_detail].serials] };
		}).filter((l) => l.returned_qty + l.cancelled_qty > 0);
	}

	// The return is checked first: the PIN is asked only when it is needed.
	async function submit() {
		if (state.busy) return;
		state.error = null;
		const r = await call("check_return", { pos_profile: profile(),
			data: JSON.stringify({ sales_invoice: state.sale.name, lines: returnLines() }) }, true);
		if (r.needs_pin.length) {
			state.pinWhy = r.needs_pin;
			state.step = "pin";
			return render();
		}
		save();
	}

	async function save() {
		if (state.busy) return;
		const data = { sales_invoice: state.sale.name, pos_profile: profile(), lines: returnLines(),
			reason: state.reason, notes: state.notes, request_id: state.requestId,
refund_way: state.payMode, treasury_note: state.treasuryNote, refund_mode: state.payMode === "treasury" ? state.treasuryMode : null,
			pin: state.pin };
		state.busy = true;
		render();
		try {
			state.result = await call("submit_return", { data: JSON.stringify(data) }, true);
			state.step = "done";
		} catch (e) {
			state.error = __("The return was not saved. Check the message and try again.");
		}
		state.pin = "";
		state.busy = false;
		render();
	}

	function onClick(e) {
		if (e.target === root) return close();
		const btn = e.target.closest("[data-act]");
		if (!btn || btn.disabled) return;
		const act = btn.dataset.act;
		const row = btn.dataset.row && state.picked?.[btn.dataset.row];
		if (act === "close") close();
		else if (act === "pick") pick(btn.dataset.name);
		else if (act === "back") {
			state.step = "find";
			render();
			search();
		} else if (act === "tab") {
			state.tab = btn.dataset.tab;
			render();
			search();
		} else if (act === "customer") openCustomer(btn.dataset.name);
		else if (act === "collect") {
			moneyAction("collect_payment", { invoice: state.dueInvoice, amount: +state.payAmount, mode_of_payment: state.payWith });
		}
		else if (act === "telldriver") {
			const line = state.sale.lines.find((l) => l.si_detail === btn.dataset.row);
			frappe.prompt({ fieldname: "qty", fieldtype: "Int", label: __("How many does the customer cancel? (up to {0})", [line.with_driver]),
				default: line.with_driver, reqd: 1 }, (v) => {
				if (!(v.qty > 0 && v.qty <= line.with_driver)) return frappe.msgprint(__("Up to {0}.", [line.with_driver]));
				call("tell_driver", { pos_profile: profile(), sales_order: state.sale.sales_order, note: state.reason || "",
					lines: JSON.stringify([{ so_detail: line.so_detail, qty: v.qty }]) }, true)
					.then((r) => frappe.show_alert({ message: __("Told on Telegram: {0}", [r.told.join(", ")]), indicator: "green" }));
			}, __("Goods on the car"), __("Tell the driver"));
		}
		else if (act === "pinback") {
			state.step = "return";
			state.error = null;
			render();
		} else if (act === "pinok") {
			state.pin = root.querySelector("#dmr-pin")?.value || "";
			if (state.pin) save();
		}
		else if (act === "inc" || act === "dec") {
			row[btn.dataset.field] += act === "inc" ? 1 : -1;
			render();
		} else if (act === "serial") {
			row.serials.has(btn.dataset.sn) ? row.serials.delete(btn.dataset.sn) : row.serials.add(btn.dataset.sn);
			render();
		} else if (act === "mode") {
			state.payMode = btn.dataset.mode;
			render();
		} else if (act === "submit") submit();
		else if (act === "print") {
			window.open(`/printview?doctype=Sales%20Invoice&name=${encodeURIComponent(state.result.credit_note)}&trigger_print=1`);
		}
	}

	function onInput(e) {
		const id = e.target.id;
		if (id === "dmr-q") {
			state.query = e.target.value;
			search();
		} else if (id === "dmr-cq") {
			state.cquery = e.target.value;
			search();
		} else if (e.target.name === "dmr-due") {
			state.dueInvoice = e.target.value;
			state.payAmount = state.cm.due.find((d) => d.name === e.target.value)?.outstanding_amount;
			render();
		} else if (id === "dmr-pay") {
			state.payAmount = e.target.value;
			const btn = root.querySelector('[data-act="collect"]');
			if (btn) btn.disabled = !(+state.payAmount > 0);
		} else if (id === "dmr-paymode") state.payWith = e.target.value;
		else if (id === "dmr-reason") {
			state.reason = e.target.value;
			render();
		} else if (id === "dmr-notes") state.notes = e.target.value;
else if (id === "dmr-tmode") state.treasuryMode = e.target.value;
		else if (id === "dmr-tnote") {
			state.treasuryNote = e.target.value;
			const btn = root.querySelector('[data-act="submit"]');
			if (btn) btn.disabled = !(anything() && state.reason && state.treasuryNote.trim());
		}
	}

	// ---------------------------------------------------------------- header button

	function inject() {
		const nav = document.querySelector('[data-test="pos-navbar"]');
		if (!nav || nav.querySelector("#" + BTN_ID)) return;
		const anchor = nav.querySelector(".status-entry-surface");
		if (!anchor) return;
		const btn = document.createElement("button");
		btn.id = BTN_ID;
		btn.type = "button";
		btn.className = "dmr-open";
		btn.title = __("Return goods of a sale, or take a customer's payment");
		btn.innerHTML = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2"
			stroke-linecap="round" stroke-linejoin="round"><path d="M9 14 4 9l5-5"/><path d="M4 9h11a5 5 0 0 1 0 10h-4"/></svg>
			<span>${__("Return")}</span>`;
		btn.addEventListener("click", open);
		anchor.parentElement.insertBefore(btn, anchor);
	}

	// Watch the page only while the POS is open (it redraws its header), at most once per frame.
	let observer = null;
	let queued = false;
	const onChange = () => {
		if (queued) return;
		queued = true;
		requestAnimationFrame(() => { queued = false; inject(); });
	};
	const follow = () => {
		const onPos = location.pathname.includes("posapp");
		if (onPos && !observer) {
			observer = new MutationObserver(onChange);
			observer.observe(document.documentElement, { childList: true, subtree: true });
			onChange();
		} else if (!onPos && observer) {
			observer.disconnect();
			observer = null;
		}
	};
	$(document).on("page-change", () => { follow(); setTimeout(follow, 300); });
	window.addEventListener("popstate", follow);
	follow();
})();
