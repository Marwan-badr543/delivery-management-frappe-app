// delivery_management: return tickets (Return Request), shown where the work happens:
// * Support Tickets → Returns tab: Customer Service makes the ticket on the call (customer by
//   phone → his sales → the items → reason, address and time), moves or cancels it.
// * Goods: a car time (car routes), its main driver collects. AC: Driver Assignment → AC Tech.
// * Delivery Schedule: the driver opens it at the door → checks the items, gives the money
//   back (the customer signs) → Collect. Or Customer not home.
// * Goods in Transit / Stock Keeper: the goods coming back → the stock keeper scans them in.
// window.dm_returns. The rules are in returns/pickup.py.
(function () {
	const API = "delivery_management.api.return_requests.";
	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
	const money = (v, c) => format_currency(v || 0, c || frappe.defaults.get_default("currency"));
	const date = (d) => (d ? frappe.datetime.str_to_user(String(d).slice(0, 10)) : "");
	const time = (t) => (t ? moment(String(t).slice(0, 5), "HH:mm").format("h:mm A") : "");
	const when = (r) => (r.kind === "AC" ? (r.delivery_date ? `${date(r.delivery_date)} · ${__("AC uninstall")}` : "")
		: r.delivery_date ? `${date(r.delivery_date)} · ${time(r.delivery_time)}` : "");
	const link = (doctype, n) => (n ? `<a href="/desk/${frappe.router.slug(doctype)}/${encodeURIComponent(n)}" target="_blank">${esc(n)}</a>` : "");
	const sure = (msg) => new Promise((resolve) => frappe.confirm(msg, () => resolve(true), () => resolve(false)));

	function call(method, args, post) {
		return frappe.call({ method: API + method, args, type: post ? "POST" : "GET", freeze: !!post })
			.then((r) => r.message);
	}

	let setupP;
	const setup = () => (setupP = setupP || call("get_setup"));

	const STATUS = {
		New: ["red", __("Book a new time")], Booked: ["orange", __("Waiting for a driver")],
		Assigned: ["blue", __("Driver assigned")], Collected: ["purple", __("Coming back")],
		Done: ["green", __("In the store")], Cancelled: ["gray", __("Cancelled")],
	};
	const statusPill = (s) => `<span class="dd-pill dd-pill-${(STATUS[s] || ["gray"])[0]}">${esc((STATUS[s] || [0, s])[1])}</span>`;
	const kindPill = (r) => `<span class="dd-pill dd-pill-purple">${frappe.utils.icon("undo", "xs")} ${r.kind === "AC"
		? __("AC return") : __("Return pickup")}</span>`;
	const itemsText = (r) => (r.items || []).map((i) => `${esc(i.item_name || i.item_code)} × ${i.qty}`).join(", ");

	// ------------------------------------------------------------------ the journey

	const JOURNEY = [["Booked", __("Booked")], ["Assigned", __("Driver")], ["Collected", __("Collected")], ["Done", __("In store")]];
	function journey(status) {
		const at = status === "New" ? 0 : JOURNEY.findIndex(([s]) => s === status);
		return `<ol class="dm-journey">${JOURNEY.map(([, label], i) => `<li class="${status === "Cancelled" ? ""
			: i < at || status === "Done" ? "done" : i === at ? (status === "New" ? "now bad" : "now") : ""}">
			<span class="dot">${i < at || status === "Done" ? "✓" : i + 1}</span><span class="lbl">${esc(label)}</span></li>`).join("")}</ol>`;
	}
	function nextStep(r) {
		const drv = esc(r.driver_name || r.driver || "");
		switch (r.status) {
			case "New": return r.not_home_count
				? __("The customer was not home ({0}). Customer service: call him and book a new time.", [r.not_home_count])
				: __("Customer service: book a time.");
			case "Booked": return __("Delivery office: assign the AC Tech in Driver Assignment.");
			case "Assigned": return __("{0}: go to the customer, check the items, give the money back, then Collect.", [drv]);
			case "Collected": return __("{0} brings the goods back (Goods in Transit). Stock keeper: scan them in (Stock Keeper → Receive back).", [drv]);
			case "Done": return __("Done. The goods are in the store.");
			default: return __("Cancelled: {0}", [esc(r.cancel_reason || "")]);
		}
	}

	// ------------------------------------------------------------------ time picker

	/** The pickup time: a car's suggested time (goods: ``opts`` = {suggest, lat, lng, what}) or an
	 * AC day. ``box`` gets the inputs. */
	function timePicker($box, kind, units, opts = {}) {
		let picked = null;
		if (kind === "AC") {
			$box.html(`<div class="dd-field"><label>${__("Uninstall day")} *</label>
				<div class="dm-sup-slot-list dd-muted small">${__("Loading days…")}</div></div>`);
			call("ac_days", { units: units || 1 }).then((days) => {
				const $l = $box.find(".dm-sup-slot-list");
				$l.html(days.length ? days.map((d) => `<button class="btn btn-sm btn-default" data-day="${esc(d.date)}">${date(d.date)}
					<span class="dd-muted">· ${__("{0} free", [d.remaining ?? ""])}</span></button>`).join("")
					: __("No AC day has room in the booking window."));
				$l.find("[data-day]").on("click", (e) => {
					picked = { ac_date: e.currentTarget.dataset.day };
					$l.find("button").removeClass("btn-primary").addClass("btn-default");
					$(e.currentTarget).removeClass("btn-default").addClass("btn-primary");
				});
			});
			return { get: () => picked };
		}
		// Goods ride a car: the customer's pin, then one of the cars' suggested times (car routes).
		$box.html(`<div class="dd-btn-row"><button class="btn btn-default btn-sm" data-pick>${frappe.utils.icon("map-pin", "xs")}
			${__("Choose on the map")}</button><span class="dm-rt-chosen dd-muted small">${__("No time chosen yet.")}</span></div>`);
		$box.find("[data-pick]").on("click", () => window.dm_routes.pick_time({
			title: __("Pickup time"), what: opts.what, lat: picked ? picked.latitude : opts.lat,
			lng: picked ? picked.longitude : opts.lng, date: picked ? picked.delivery_date : null,
			suggest: opts.suggest, book_label: __("Use this time"),
			book: async (c) => {
				picked = { car: c.car, delivery_date: c.delivery_date, delivery_time: c.delivery_time,
					latitude: c.latitude, longitude: c.longitude };
				$box.find(".dm-rt-chosen").removeClass("dd-muted").html(`<b>${esc(c.car_name)}</b> · ${date(c.delivery_date)} · ${esc(c.window)}`);
			},
		}));
		return { get: () => picked };
	}

	/** Phone, area, block, road, building, full address. */
	function addressFields(areas, v = {}) {
		return `<div class="dm-sup-row">
				<div class="dd-field"><label>${__("Customer Phone")} *</label><input class="form-control" data-a="phone" inputmode="tel" value="${esc(v.phone)}"></div>
				<div class="dd-field"><label>${__("Area")} *</label><select class="form-control" data-a="area">
					<option value="">${__("-- Area --")}</option>${areas.map((a) => `<option ${a === v.area ? "selected" : ""}>${esc(a)}</option>`).join("")}</select></div>
			</div>
			<div class="dm-sup-row">
				<div class="dd-field"><label>${__("Block")} *</label><input class="form-control" data-a="block_no" value="${esc(v.block_no)}"></div>
				<div class="dd-field"><label>${__("Road")} *</label><input class="form-control" data-a="road_no" value="${esc(v.road_no)}"></div>
				<div class="dd-field"><label>${__("Building")} *</label><input class="form-control" data-a="building_no" value="${esc(v.building_no)}"></div>
			</div>
			<div class="dd-field"><label>${__("Full Address")}</label><input class="form-control" data-a="address"
				placeholder="${__("Flat, floor, landmark…")}" value="${esc(v.address)}"></div>`;
	}
	const readAddress = ($b) => {
		const out = {};
		$b.find("[data-a]").each((_i, el) => (out[el.dataset.a] = ($(el).val() || "").trim()));
		return out;
	};

	// ------------------------------------------------------------------ new return (on the call)

	async function newReturn(onDone) {
		const s = await setup();
		const d = new frappe.ui.Dialog({ title: __("New return"), size: "extra-large", fields: [{ fieldname: "body", fieldtype: "HTML" }] });
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.remove());
		const $b = d.fields_dict.body.$wrapper.html(`<div class="dd-detail">
			<div class="dm-sup-form">
				<div class="dd-field"><label>${__("Customer Phone")} *</label>
					<input class="form-control" data-k="lookup" inputmode="tel" placeholder="33XXXXXX"></div>
				<div class="dm-rt-who dd-hint"></div>
				<div class="dd-box dm-rt-picked"><h5>${__("What comes back")}</h5>
					<div class="dd-muted small">${__("Choose the sale on the right, then the items.")}</div></div>
				<div class="dd-field"><label>${__("Reason")} *</label><input class="form-control" data-k="reason" list="dm-rt-reasons"
					placeholder="${__("Why the customer returns it")}"><datalist id="dm-rt-reasons">${["Defective", "Wrong item",
					"Customer changed mind", "Damaged in delivery", "Exchange"].map((x) => `<option value="${esc(__(x))}">`).join("")}</datalist></div>
				<div class="dd-field"><label>${__("Notes")}</label><textarea class="form-control" rows="2" data-k="notes"></textarea></div>
				<div class="dd-box"><h5>${__("Address")}</h5><div class="dm-rt-address">${addressFields(s.areas)}</div></div>
				<div class="dd-box"><h5>${__("Pickup time")}</h5><div class="dm-rt-time dd-muted small">${__("Choose the items first.")}</div></div>
			</div>
			<div class="dd-box"><h5>${__("Customer sales")}</h5><div class="dm-rt-sales">
				<div class="dd-muted small">${__("Type the customer's phone (8 digits or more) to see his sales.")}</div></div></div>
		</div>`);
		const state = { customer: null, sale: null, picked: {}, pickers: null, sig: null };
		const val = (k) => ($b.find(`[data-k=${k}]`).val() || "").trim();

		// AC units are picked up on an AC day by an AC Tech, anything else by a car (its main driver):
		// a return of both shows both times (and makes two tickets).
		const renderTime = () => {
			const lines = chosenLines();
			const ac = lines.filter((l) => l.is_ac).reduce((n, l) => n + l.qty, 0);
			const goods = lines.filter((l) => !l.is_ac).reduce((n, l) => n + l.qty, 0);
			const sig = `${ac}|${goods}`;
			if (!lines.length) {
				state.pickers = null;
				state.sig = null;
				return $b.find(".dm-rt-time").addClass("dd-muted small").html(__("Choose the items first."));
			}
			if (state.sig === sig && state.pickers) return;
			state.sig = sig;
			const $t = $b.find(".dm-rt-time").removeClass("dd-muted small").empty();
			const both = ac && goods;
			state.pickers = {};
			if (goods) {
				const $g = $(`<div>${both ? `<h6>${__("TV / other goods: driver")}</h6>` : ""}<div></div></div>`).appendTo($t);
				state.pickers.goods = timePicker($g.children("div"), "Goods", 0, {
					what: __("Return pickup"), lat: state.pin && state.pin.lat, lng: state.pin && state.pin.lng,
					suggest: (day, lat, lng) => call("suggest_pickup", { date: day, latitude: lat, longitude: lng,
						lines: JSON.stringify(chosenLines().map(({ si_detail, qty }) => ({ si_detail, qty }))) }),
				});
			}
			if (ac) {
				const $a = $(`<div>${both ? `<h6 style="margin-top:12px">${__("AC: AC Tech")}</h6>` : ""}<div></div></div>`).appendTo($t);
				state.pickers.ac = timePicker($a.children("div"), "AC", ac);
			}
		};

		function chosenLines() {
			if (!state.sale) return [];
			return state.sale.lines.map((l) => {
				const p = state.picked[l.si_detail];
				const qty = l.serial_nos.length ? p.serials.size / (l.serials_per_unit || 1) : p.qty;
				return { si_detail: l.si_detail, qty, serial_nos: [...p.serials], is_ac: !!l.is_ac, value: qty * l.unit_value };
			}).filter((l) => l.qty > 0);
		}

		function renderSale() {
			const sale = state.sale;
			const $p = $b.find(".dm-rt-picked");
			if (!sale.lines.length)
				return $p.html(`<h5>${__("What comes back")}</h5><div class="dd-no">${__("Nothing of {0} is with the customer.", [esc(sale.name)])}</div>`);
			const total = chosenLines().reduce((n, l) => n + l.value, 0);
			$p.html(`<h5>${__("What comes back from {0}", [esc(sale.name)])}</h5><div class="dm-rt-lines">${sale.lines.map((l) => {
				const p = state.picked[l.si_detail];
				const body = l.serial_nos.length
					? `<div class="dd-muted small">${(l.serials_per_unit || 1) > 1
						? __("Tap the serials coming back (all {0} parts of each unit)", [l.serials_per_unit]) : __("Tap the serials coming back")}</div>
						<div class="dm-rt-sn">${l.serial_nos.map((sn) => `<button class="btn btn-xs ${p.serials.has(sn) ? "btn-primary" : "btn-default"}"
							data-row="${esc(l.si_detail)}" data-sn="${esc(sn)}">${esc(sn)}</button>`).join("")}</div>`
					: `<div class="dd-field" style="max-width:140px"><label>${__("Qty (up to {0})", [l.max_return])}</label>
						<input type="number" class="form-control input-sm" min="0" max="${l.max_return}" step="1" data-qty="${esc(l.si_detail)}" value="${p.qty}"></div>`;
				return `<div class="dm-rt-line"><div class="dm-rt-line-head"><b>${esc(l.item_name || l.item_code)}</b>
					<span class="dd-muted small">${__("up to {0}", [l.max_return])} · ${money(l.unit_value, sale.currency)} ${__("each")}</span></div>${body}</div>`;
			}).join("")}</div>
			<div class="dm-rt-total" style="margin-top:8px"><span>${__("Value coming back")}</span><b>${money(total, sale.currency)}</b></div>
			${sale.outstanding_amount > 0 ? `<div class="small dd-no">${__("The customer still owes {0} on this sale: it is taken from the value first.",
				[money(sale.outstanding_amount, sale.currency)])}</div>` : ""}`);
			$p.find("[data-sn]").on("click", (e) => {
				const set = state.picked[e.currentTarget.dataset.row].serials;
				set.has(e.currentTarget.dataset.sn) ? set.delete(e.currentTarget.dataset.sn) : set.add(e.currentTarget.dataset.sn);
				renderSale();
			});
			$p.find("[data-qty]").on("change", (e) => {
				const l = sale.lines.find((x) => x.si_detail === e.currentTarget.dataset.qty);
				state.picked[l.si_detail].qty = Math.min(Math.max(0, flt(e.currentTarget.value)), l.max_return);
				renderSale();
			});
			renderTime();
		}

		async function pickSale(name) {
			$b.find(".dm-rt-sale").removeClass("active").filter(`[data-sale="${CSS.escape(name)}"]`).addClass("active");
			const sale = await call("get_sale", { invoice: name });
			state.sale = sale;
			state.picked = Object.fromEntries(sale.lines.map((l) => [l.si_detail, { qty: 0, serials: new Set() }]));
			renderSale();
		}

		let timer;
		$b.find("[data-k=lookup]").on("input", () => {
			clearTimeout(timer);
			const phone = val("lookup");
			if (phone.length < 8) return;
			timer = setTimeout(async () => {
				const res = await call("find_customer", { phone });
				if (val("lookup") !== phone) return;
				state.customer = res.customer;
				state.sale = null;
				$b.find(".dm-rt-who").html(res.customer
					? `${frappe.utils.icon("users", "xs")} <b>${esc(res.customer_name)}</b> (${esc(res.customer)})`
					: `<span class="dd-no">${__("No customer with this phone.")}</span>`);
				const a = res.address || {};
				state.pin = a.latitude && a.longitude ? { lat: a.latitude, lng: a.longitude } : null;
				$b.find(".dm-rt-address").html(addressFields(s.areas, { phone, area: a.area, block_no: a.block_no,
					road_no: a.road_no, building_no: a.building_no, address: a.address }));
				const $s = $b.find(".dm-rt-sales");
				$s.html((res.orders || []).length ? res.orders.map((o) => `<div class="dm-rt-sale" data-sale="${esc(o.name)}" tabindex="0">
					<div class="dm-rt-line-head"><b>${esc(o.name)}</b><span>${date(o.posting_date)} · ${money(o.grand_total, o.currency)}</span></div>
					<div class="small dd-muted">${(o.items || []).filter((i) => !i.is_component).map((i) => `${esc(i.item_code)} × ${i.qty}`).join(", ")}</div>
				</div>`).join("") : `<div class="dd-muted small">${__("No sales for this phone.")}</div>`);
				$s.find("[data-sale]").on("click keydown", (e) => {
					if (e.type === "keydown" && e.key !== "Enter") return;
					pickSale(e.currentTarget.dataset.sale);
				});
			}, 350);
		});

		d.set_primary_action(__("Create & Book"), async () => {
			if (!state.sale) return frappe.msgprint(__("Choose the sale."));
			const lines = chosenLines();
			if (!lines.length) return frappe.msgprint(__("Choose what comes back."));
			if (!val("reason")) return frappe.msgprint(__("Write the reason."));
			const need = state.pickers || {};
			if (need.goods && !need.goods.get()) return frappe.msgprint(__("Choose the pickup day and time for the goods."));
			if (need.ac && !need.ac.get()) return frappe.msgprint(__("Choose the uninstall day for the AC."));
			const slot = { ...(need.goods && need.goods.get()), ...(need.ac && need.ac.get()) };
			const addr = readAddress($b);
			const missing = [["phone", __("Phone")], ["area", __("Area")], ["block_no", __("Block")], ["road_no", __("Road")],
				["building_no", __("Building")]].filter(([k]) => !addr[k]).map(([, l]) => l);
			if (missing.length) return frappe.msgprint(__("Please fill: {0}", [missing.join(", ")]));
			const names = await call("create", { data: JSON.stringify({ sales_invoice: state.sale.name, reason: val("reason"),
				notes: val("notes"), ...addr, ...slot, lines: lines.map(({ si_detail, qty, serial_nos }) => ({ si_detail, qty, serial_nos })) }) }, true);
			d.hide();
			frappe.show_alert({ message: need.ac
				? __("Return {0} booked: the delivery office assigns the AC Tech.", [names.join(", ")])
				: __("Return {0} booked with its car.", [names.join(", ")]), indicator: "green" }, 6);
			onDone && (await onDone());
			openReturn(names[0], onDone, "cs");
		});
		d.show();
	}

	// ------------------------------------------------------------------ the ticket

	async function openReturn(name, onChange, view) {
		const d = new frappe.ui.Dialog({ title: __("Return {0}", [name]), size: "extra-large", fields: [{ fieldname: "body", fieldtype: "HTML" }] });
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.remove());
		const $b = d.fields_dict.body.$wrapper.html(`<div class="dd-empty">${__("Loading…")}</div>`);
		d.show();
		const r = await call("get_detail", { name });
		const done = async (msg, reopen = true) => {
			if (msg) frappe.show_alert({ message: msg, indicator: "green" }, 6);
			d.hide();
			onChange && (await onChange());
			if (reopen) openReturn(name, onChange, view);
		};
		d.set_title(`${r.customer_name} · ${r.name}`);
		const kv = (pairs) => `<div class="dd-kv">${pairs.filter(([, v]) => v).map(([k, v]) => `<span>${esc(k)}</span><b>${v}</b>`).join("")}</div>`;
		const maps = r.full_address ? `<a class="small" target="_blank" rel="noopener"
			href="https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(r.full_address + ", Bahrain")}">
			${frappe.utils.icon("map-pin", "xs")} ${__("Open in Google Maps")}</a>` : "";
		const can = r.can;
		const buttons = [
			can.collect && view !== "cs" ? `<button class="btn btn-primary btn-sm" data-act="collect">${frappe.utils.icon("package", "xs")} ${__("Collect")}</button>` : "",
			can.collect ? `<button class="btn btn-danger btn-sm" data-act="not-home">${__("Customer not home")}</button>` : "",
			can.assign && view !== "schedule" ? `<button class="btn btn-default btn-sm" data-act="assign">${r.driver ? __("Change driver") : __("Assign driver")}</button>` : "",
			can.book ? `<button class="btn btn-${r.status === "New" ? "primary" : "default"} btn-sm" data-act="book">${r.status === "New" ? __("Book a time") : __("Change time / address")}</button>` : "",
			can.receive ? `<button class="btn btn-primary btn-sm" data-act="receive">${frappe.utils.icon("arrow-down-left", "xs")} ${__("Receive into store")}</button>` : "",
			can.cancel ? `<button class="btn btn-default btn-sm" data-act="cancel">${__("Cancel return")}</button>` : "",
		].filter(Boolean).join("");
		$b.html(`${journey(r.status)}
			<div class="dm-next">${frappe.utils.icon(r.status === "Done" ? "check" : "arrow-right", "sm")}<div><b>${__("Next")}:</b> ${nextStep(r)}</div></div>
			<div class="dm-sup-head">${kindPill(r)} ${statusPill(r.status)}
				<span class="dd-muted small">${__("Created")} ${frappe.datetime.str_to_user(r.creation)}</span></div>
			${buttons ? `<div class="dd-box"><div class="dd-btn-row" style="flex-wrap:wrap;gap:6px">${buttons}</div></div>` : ""}
			<div class="dd-detail">
				<div class="dm-sup-col">
					<div class="dd-box"><h5>${__("Customer")}</h5>${kv([[__("Name"), esc(r.customer_name)],
						[__("Phone"), window.dm_drivers.phoneLink(r.phone)], [__("Address"), esc(r.full_address)]])}${maps}</div>
					<div class="dd-box"><h5>${__("Pickup")}</h5>${kv([[__("When"), esc(when(r)) || `<span class="dd-no">${__("No time")}</span>`],
						[r.kind === "AC" ? __("AC Tech") : __("Driver"), r.driver ? esc(r.driver_name || r.driver) : `<span class="dd-no">${__("Not assigned yet")}</span>`],
						[__("AC units"), r.kind === "AC" ? String(r.ac_units) : ""],
						[__("Not home"), r.not_home_count ? __("{0} time(s)", [r.not_home_count]) : ""]])}</div>
					<div class="dd-box"><h5>${__("Reason")}</h5><div class="dm-sup-text">${esc(r.reason)}</div>
						${r.notes ? `<div class="dm-sup-text dd-muted">${esc(r.notes)}</div>` : ""}</div>
				</div>
				<div class="dm-sup-col">
					<div class="dd-box"><h5>${__("Items")}</h5><div class="dm-rt-lines">${r.items.map((i) => `<div class="dm-rt-line ${i.refused ? "left" : ""}">
						<div class="dm-rt-line-head"><b>${esc(i.item_name || i.item_code)} × ${i.qty}</b><span>${money(i.unit_value * i.qty)}</span></div>
						${i.serial_nos ? `<div class="dm-rt-sn">${i.serial_nos.split("\n").map((sn) => `<span class="dd-pill dd-pill-gray">${esc(sn)}</span>`).join("")}</div>` : ""}
						${i.refused ? `<span class="dd-pill dd-pill-red">${__("Left with the customer")}: ${esc(i.refuse_reason)}</span>` : ""}</div>`).join("")}</div></div>
					<div class="dd-box"><h5>${__("Money")}</h5>${kv([[__("Value coming back"), money(r.return_value)],
						[__("Customer owes now"), flt(r.owed) > 0 ? money(r.owed) : ""],
						[__("Money back"), r.refund_entry ? `${money(r.refund_amount)} · ${esc(r.refund_mode)} · ${link("Payment Entry", r.refund_entry)}`
							: r.status === "Collected" || r.status === "Done" ? `<span class="dd-no">${__("Not given at the door: kept as the customer's credit")}</span>` : ""],
						[__("Signature"), r.refund_signature ? `<a href="${esc(r.refund_signature)}" target="_blank">${__("View")}</a>` : ""]])}</div>
					<div class="dd-box"><h5>${__("Documents")}</h5>${kv([[__("Sales Invoice"), link("Sales Invoice", r.sales_invoice)],
						[__("Sales Order"), link("Sales Order", r.sales_order)], [__("Credit Note"), link("Sales Invoice", r.credit_note)],
						[__("Return Delivery Note"), (r.return_notes || "").split("\n").filter(Boolean).map((n) => link("Delivery Note", n)).join(", ")],
						[__("Received (Stock Entry)"), link("Stock Entry", r.receive_entries)]])}</div>
					${r.history.length ? `<div class="dd-box"><h5>${__("History")}</h5><div class="dm-rt-history">${r.history.map((h) =>
						`<div><time>${frappe.datetime.str_to_user(h.creation).slice(0, 16)}</time><span><b>${esc(__(h.event))}</b>${h.note ? ` · ${esc(h.note)}` : ""}
						${h.amount ? ` · ${money(h.amount)}` : ""}</span></div>`).join("")}</div></div>` : ""}
				</div>
			</div>`);
		const act = (a, fn) => $b.find(`[data-act=${a}]`).on("click", fn);
		act("collect", () => collect(r, () => done(null, false)));
		act("not-home", () => frappe.prompt({ fieldtype: "Small Text", fieldname: "note", reqd: 1, label: __("What happened at the door?") },
			async (v) => { await call("not_home", { name, note: v.note }, true); done(__("Back to customer service to book a new time"), false); },
			__("Customer not home"), __("Confirm")));
		act("assign", () => assignPicker(r, () => done(__("Driver assigned"))));
		act("book", () => bookDialog(r, () => done(__("Time booked"))));
		act("receive", () => receive(r, () => done(__("Received into the store"), false)));
		act("cancel", () => frappe.prompt({ fieldtype: "Small Text", fieldname: "reason", reqd: 1, label: __("Why is it cancelled?") },
			async (v) => { await call("cancel", { name, reason: v.reason }, true); done(__("Return cancelled: its time is free again")); },
			__("Cancel return {0}?", [name]), __("Cancel return")));
	}

	// ------------------------------------------------------------------ book again / move

	async function bookDialog(r, done) {
		const s = await setup();
		const d = new frappe.ui.Dialog({ title: __("Pickup time of {0}", [r.name]), size: "large", fields: [{ fieldname: "body", fieldtype: "HTML" }] });
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.remove());
		const $b = d.fields_dict.body.$wrapper.html(`<p class="small dd-muted">${r.kind === "AC"
				? __("The old day is freed. The delivery office assigns the AC Tech again.")
				: __("The old time is freed when the new one is booked.")}</p>
			${addressFields(s.areas, r)}<div class="dm-rt-time" style="margin-top:8px"></div>`);
		const picker = timePicker($b.find(".dm-rt-time"), r.kind, r.ac_units, {
			what: __("Return pickup"), lat: r.latitude, lng: r.longitude,
			suggest: (day, lat, lng) => frappe.xcall("delivery_management.api.routes.suggest_for", {
				reference_doctype: "Return Request", reference_name: r.name, date: day, latitude: lat, longitude: lng }),
		});
		d.set_primary_action(__("Book"), async () => {
			const slot = picker.get();
			if (!slot) return frappe.msgprint(__("Choose the time."));
			await call("book", { name: r.name, data: JSON.stringify({ ...readAddress($b), ...slot }) }, true);
			d.hide();
			done();
		});
		d.show();
	}

	// ------------------------------------------------------------------ assign (Driver Assignment)

	async function assignPicker(r, done) {
		const D = window.dm_drivers;
		const d = new frappe.ui.Dialog({ title: __("{0} for {1}", [r.kind === "AC" ? __("AC Tech") : __("Driver"), r.name]), size: "large",
			fields: [{ fieldname: "body", fieldtype: "HTML" }] });
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.remove());
		const $b = d.fields_dict.body.$wrapper.html(`<div class="dd-empty">${__("Checking availability…")}</div>`);
		d.show();
		const rows = await call("driver_options", { name: r.name });
		$b.html(`<div class="dd-pick-head"><span>${__("Customer")}: <b>${esc(r.customer_name)}</b></span>
				<span>${__("When")}: <b>${esc(when(r))}</b></span><span>${__("Area")}: <b>${esc(r.area || "—")}</b></span></div>
			<p class="small dd-muted">${__("Return pickup: {0}", [itemsText(r)])}</p>
			${rows.length ? `<div class="dd-pick-list">${rows.map((x) => `<button class="dd-pick ${x.user === r.driver ? "current" : ""}"
				data-user="${esc(x.user)}" ${x.available ? "" : "disabled"}>${D.avatar(x.full_name)}<span class="dd-pick-body"><b>${esc(x.full_name)}</b>
				<small class="${x.available ? "dd-ok" : "dd-no"}">${x.user === r.driver ? __("Assigned now") : x.available ? __("Available") : esc(x.label)}</small></span></button>`).join("")}</div>`
				: `<div class="dd-empty">${__("No one has the role yet.")}</div>`}`);
		$b.find("[data-user]:not([disabled])").on("click", async (e) => {
			await call("assign", { name: r.name, driver: e.currentTarget.dataset.user }, true);
			d.hide();
			done();
		});
	}

	// ------------------------------------------------------------------ collect (the driver at the door)

	function collect(r, done) {
		const state = Object.fromEntries(r.items.map((i) => [i.si_detail, { scanned: new Set(), left: false, reason: "" }]));
		const d = new frappe.ui.Dialog({ title: __("Collect from {0}", [r.customer_name]), size: "large",
			fields: [{ fieldname: "scan", fieldtype: "Data", options: "Barcode", label: __("Scan a serial") }, { fieldname: "body", fieldtype: "HTML" }] });
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.remove());
		const $b = d.fields_dict.body.$wrapper;
		let way = null;
		const taken = () => r.items.filter((i) => !state[i.si_detail].left);
		const refund = () => Math.max(0, taken().reduce((n, i) => n + i.unit_value * i.qty, 0) - Math.max(flt(r.owed), 0));
		$b.html(`<div class="dm-rt-lines"></div>
			<div class="dm-rt-money" style="margin-top:12px">
				<div class="dm-rt-total"><span>${__("Money back to the customer")}</span><b data-refund></b></div>
				<div class="small dd-muted" data-owed></div>
				<label style="display:flex;gap:8px;align-items:center;margin:0"><input type="checkbox" data-took>
					<b>${__("The customer took the money now")}</b></label>
				<div data-pay class="hidden">
					<div class="dd-field"><label>${__("Paid by")} *</label><div class="dm-rt-ways">${r.refund_modes.map((m) =>
						`<button type="button" class="btn btn-default btn-sm" data-way="${esc(m)}">${esc(__(m))}</button>`).join("")}</div></div>
					<div class="dd-field"><label>${__("Customer signs: I received the money")} *</label><div class="dd-sign"></div></div>
				</div>
				<div class="small dd-muted" data-credit>${__("Not ticked: the money stays as the customer's credit; management pays it later.")}</div>
			</div>`);
		const sign = frappe.ui.form.make_control({ parent: $b.find(".dd-sign"), render_input: true,
			df: { fieldtype: "Signature", fieldname: "signature", label: "" } });
		const render = () => {
			$b.find(".dm-rt-lines").html(r.items.map((i) => {
				const s = state[i.si_detail];
				const want = (i.serial_nos || "").split("\n").filter(Boolean);
				return `<div class="dm-rt-line ${s.left ? "left" : ""}">
					<div class="dm-rt-line-head"><b>${esc(i.item_name || i.item_code)} × ${i.qty}</b><span>${money(i.unit_value * i.qty)}</span></div>
					${want.length && !s.left ? `<div class="dm-rt-sn">${want.map((sn) => `<span class="dd-pill dd-pill-${s.scanned.has(sn) ? "green" : "gray"}">
						${s.scanned.has(sn) ? "✓ " : ""}${esc(sn)}</span>`).join("")}</div>
						<div class="small dd-muted">${__("Scan or tap each serial to check it is the right item.")}</div>` : ""}
					<label class="small" style="display:flex;gap:6px;align-items:center;margin:0"><input type="checkbox" data-left="${esc(i.si_detail)}" ${s.left ? "checked" : ""}>
						${__("Not taking it (wrong item, damaged…)")}</label>
					${s.left ? `<input class="form-control input-sm" data-reason="${esc(i.si_detail)}" placeholder="${__("Why")}" value="${esc(s.reason)}">` : ""}
				</div>`;
			}).join(""));
			$b.find("[data-refund]").text(money(refund()));
			$b.find("[data-owed]").text(flt(r.owed) > 0 ? __("The customer owed {0} on the sale: it is taken from the value first.", [money(r.owed)]) : "");
			$b.find("[data-left]").on("change", (e) => { state[e.currentTarget.dataset.left].left = e.currentTarget.checked; render(); });
			$b.find("[data-reason]").on("input", (e) => { state[e.currentTarget.dataset.reason].reason = e.currentTarget.value; });
			$b.find(".dm-rt-sn .dd-pill").css("cursor", "pointer").on("click", (e) => mark($(e.currentTarget).text().replace("✓", "").trim()));
		};
		const mark = (sn) => {
			const item = r.items.find((i) => (i.serial_nos || "").split("\n").includes(sn));
			if (!item) frappe.show_alert({ message: __("{0} is not on this return.", [sn]), indicator: "red" });
			else state[item.si_detail].scanned.add(sn);
			render();
		};
		d.fields_dict.scan.$input.on("change", () => {
			const sn = (d.get_value("scan") || "").trim();
			if (sn) mark(sn);
			d.set_value("scan", "");
		});
		$b.find("[data-took]").on("change", (e) => {
			$b.find("[data-pay]").toggleClass("hidden", !e.currentTarget.checked);
			$b.find("[data-credit]").toggleClass("hidden", e.currentTarget.checked);
		});
		$b.find("[data-way]").on("click", (e) => {
			way = e.currentTarget.dataset.way;
			$b.find("[data-way]").removeClass("active");
			$(e.currentTarget).addClass("active");
		});
		d.set_primary_action(__("Collect"), async () => {
			const lines = [];
			for (const i of r.items) {
				const s = state[i.si_detail];
				if (s.left) {
					if (!s.reason.trim()) return frappe.msgprint(__("Write why {0} is not taken.", [esc(i.item_name || i.item_code)]));
					lines.push({ si_detail: i.si_detail, refused: 1, refuse_reason: s.reason.trim() });
					continue;
				}
				const want = (i.serial_nos || "").split("\n").filter(Boolean);
				if (want.some((sn) => !s.scanned.has(sn)))
					return frappe.msgprint(__("Check every serial of {0} first.", [esc(i.item_name || i.item_code)]));
				lines.push({ si_detail: i.si_detail, serial_nos: want.length ? want : null });
			}
			const took = $b.find("[data-took]").is(":checked") && taken().length > 0;
			const signature = took ? sign.get_value() : null;
			if (took && !way) return frappe.msgprint(__("Choose how the customer got the money."));
			if (took && !signature) return frappe.msgprint(__("Ask the customer to sign first."));
			const msg = !taken().length ? __("Nothing is taken: the return goes back to customer service.")
				: took ? __("Take the items and give the customer {0} by {1}?", [money(refund()), __(way)])
				: __("Take the items? The money stays as the customer's credit.");
			if (!(await sure(msg))) return;
			const res = await call("collect", { name: r.name, lines: JSON.stringify(lines), took_money: took ? 1 : 0,
				refund_mode: took ? way : null, signature }, true);
			d.hide();
			frappe.msgprint({ title: __("Done"), indicator: "green", message: res.status === "New"
				? __("Nothing taken: customer service will call the customer.")
				: res.refund ? __("Collected. You paid {0} by {1}. Bring the goods to the stock keeper.", [money(res.refund), __(res.refund_mode)])
				: __("Collected. The customer's credit: {0}. Bring the goods to the stock keeper.", [money(res.credit)]) });
			done();
		});
		render();
		d.show();
	}

	// ------------------------------------------------------------------ receive (stock keeper)

	async function receive(r, done) {
		const lines = await call("receive_lines", { name: r.name });
		const scanned = Object.fromEntries(lines.map((l) => [l.item_code, new Set()]));
		const d = new frappe.ui.Dialog({ title: __("Receive return {0}", [r.name]), size: "large",
			fields: [{ fieldname: "scan", fieldtype: "Data", options: "Barcode", label: __("Scan serial number") }, { fieldname: "body", fieldtype: "HTML" }] });
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.remove());
		const render = () => d.fields_dict.body.$wrapper.html(`<p class="small dd-muted">${__("From the Transit store into the Main store. Scan every serial.")}</p>
			<div class="dm-rt-lines">${lines.map((l) => `<div class="dm-rt-line"><div class="dm-rt-line-head"><b>${esc(l.item_name || l.item_code)} × ${l.qty}</b>
				${l.has_serial_no ? `<span>${scanned[l.item_code].size} / ${l.serials.length}</span>` : ""}</div>
				${l.has_serial_no ? `<div class="dm-rt-sn">${l.serials.map((sn) => `<span class="dd-pill dd-pill-${scanned[l.item_code].has(sn) ? "green" : "gray"}">${esc(sn)}</span>`).join("")}</div>` : ""}
			</div>`).join("")}</div>`);
		d.fields_dict.scan.$input.on("change", () => {
			const sn = (d.get_value("scan") || "").trim();
			d.set_value("scan", "");
			if (!sn) return;
			const l = lines.find((x) => x.serials.includes(sn));
			if (!l) return frappe.show_alert({ message: __("{0} is not on this return.", [sn]), indicator: "red" });
			scanned[l.item_code].add(sn);
			render();
		});
		d.set_primary_action(__("Receive"), async () => {
			if (lines.some((l) => l.has_serial_no && scanned[l.item_code].size < l.serials.length))
				return frappe.msgprint(__("Scan every serial first."));
			await call("receive", { name: r.name, scans: JSON.stringify(Object.fromEntries(lines.map((l) => [l.item_code, [...scanned[l.item_code]]]))) }, true);
			d.hide();
			done();
		});
		render();
		d.show();
	}

	// ------------------------------------------------------------------ rows for the order tables

	/** A pickup row in Driver Assignment / Delivery Schedule (``cols``: the cells after customer/address/when). */
	function orderRow(r, { assign = false } = {}) {
		const D = window.dm_drivers;
		return `<tr data-name="${esc(r.name)}" tabindex="0" class="dd-return-row">
			<td data-label="${__("Return")}"><span class="dd-dn">${esc(r.name)}</span><span class="dd-sub">${link("Sales Invoice", r.sales_invoice)}</span></td>
			<td data-label="${__("Customer")}"><b>${esc(r.customer_name || "")}</b><span class="dd-sub">${D.phoneLink(r.phone)}</span></td>
			<td data-label="${__("Address")}" class="dd-addr">${esc(r.address) || "—"}</td>
			<td data-label="${__("When")}">${D.whenCell({ ...r, order_type: r.kind === "AC" ? "AC" : "" })}
				${r.kind === "AC" && r.ac_units ? `<span class="dd-sub">${__("{0} AC unit(s)", [r.ac_units])}</span>` : ""}</td>
			<td data-label="${__("Type")}">${kindPill(r)}<span class="dd-sub">${esc(itemsText(r))}</span></td>
			${assign ? `<td data-label="${__("Payment")}"><span class="dd-muted">${__("Money back")}: ${money(r.max_refund)}</span></td>
				<td data-label="${__("Driver")}"><button class="dd-driver-btn ${r.driver ? "assigned" : "unassigned"}" data-assign="${esc(r.name)}">
					<span>${r.driver ? esc(r.driver_name || r.driver) : (r.kind === "AC" ? __("Assign AC Tech") : __("Assign driver"))}</span>
					${frappe.utils.icon(r.driver ? "edit" : "add", "xs")}</button></td>`
				: `<td data-label="${__("Status")}">${statusPill(r.status)}</td>
				<td data-label="${__("Money")}">${r.refund_entry ? `${money(r.refund_amount)}<span class="dd-sub">${esc(r.refund_mode)}</span>`
					: r.status === "Assigned" ? `<span class="dd-muted">${__("Up to {0}", [money(r.max_refund)])}</span>` : `<span class="dd-muted">${__("Credit")}</span>`}</td>`}
		</tr>`;
	}

	// ------------------------------------------------------------------ Support Tickets → Returns tab

	const LIST_TABS = [["open", __("Open")], ["transit", __("Coming back")], ["done", __("Done / Cancelled")]];

	class ReturnsTab {
		constructor($host) {
			this.$host = $host;
			this.tab = "open";
			this.search = "";
			this.offset = 0;
			this.pageSize = 20;
		}

		async load(search) {
			if (search !== undefined && search !== this.search) { this.search = search; this.offset = 0; }
			const res = await call("get_list", { tab: this.tab, search: this.search, limit: this.pageSize, offset: this.offset });
			this.rows = res.rows;
			this.render(res);
			return res;
		}

		render(res) {
			const D = window.dm_drivers;
			const total = res.total;
			this.$host.html(`<div class="dd-panel"><div class="dd-btn-row" style="padding:8px 12px;gap:6px;flex-wrap:wrap">${LIST_TABS.map(([k, l]) =>
					`<button class="btn btn-xs ${k === this.tab ? "btn-primary" : "btn-default"}" data-rt-tab="${k}">${esc(l)}
						${res.counts[k] != null ? ` · ${res.counts[k]}` : ""}</button>`).join("")}</div>
				<div class="dd-scroll"><table class="dd-table dd-cards"><thead><tr><th>${__("Return")}</th><th>${__("Customer")}</th>
					<th>${__("Items")}</th><th>${__("Status")}</th><th>${__("Pickup")}</th><th>${__("Address")}</th></tr></thead>
				<tbody>${this.rows.length ? this.rows.map((r) => `<tr data-rt="${esc(r.name)}" tabindex="0" class="dd-return-row">
					<td data-label="${__("Return")}"><b>${esc(r.name)}</b><span class="dd-sub">${esc(r.sales_invoice)} · ${date(r.creation)}</span>
						<span class="dd-sub">${kindPill(r)}</span></td>
					<td data-label="${__("Customer")}">${esc(r.customer_name)}<span class="dd-sub">${D.phoneLink(r.phone)}</span></td>
					<td data-label="${__("Items")}" class="dd-long">${esc(itemsText(r))}<span class="dd-sub dd-muted">${esc(r.reason || "")}</span></td>
					<td data-label="${__("Status")}">${statusPill(r.status)}${r.not_home_count ? `<span class="dd-sub">${`<span class="dd-pill dd-pill-red">${__("Not home ({0})", [r.not_home_count])}</span>`}</span>` : ""}</td>
					<td data-label="${__("Pickup")}">${when(r) ? `<span class="dd-when">${esc(when(r))}</span>` : `<span class="dd-muted">—</span>`}
						<span class="dd-sub">${r.driver ? esc(r.driver_name || r.driver) : r.status === "Booked" ? __("No driver yet") : ""}</span></td>
					<td data-label="${__("Address")}" class="dd-addr">${esc(r.full_address)}</td></tr>`).join("")
					: window.dm_drivers.emptyRow(6, __("No returns here"), __("Use New Return while the customer is on the phone."))}</tbody></table></div>
				<div style="display:flex;align-items:center;justify-content:flex-end;gap:6px;padding:8px 12px">
					<span class="dd-muted small">${total ? __("{0}-{1} of {2}", [this.offset + 1, Math.min(this.offset + this.pageSize, total), total]) : ""}</span>
					<div class="btn-group"><button class="btn btn-default btn-xs" data-rt-prev ${this.offset ? "" : "disabled"}>${frappe.utils.icon("left", "xs")}</button>
					<button class="btn btn-default btn-xs" data-rt-next ${this.offset + this.pageSize >= total ? "disabled" : ""}>${frappe.utils.icon("right", "xs")}</button></div>
				</div></div>`);
			this.$host.find("[data-rt-tab]").on("click", (e) => { this.tab = e.currentTarget.dataset.rtTab; this.offset = 0; this.load(); });
			this.$host.find("[data-rt-prev]").on("click", () => { this.offset = Math.max(0, this.offset - this.pageSize); this.load(); });
			this.$host.find("[data-rt-next]").on("click", () => { this.offset += this.pageSize; this.load(); });
			this.$host.find("tr[data-rt]").on("click keydown", (e) => {
				if (e.type === "keydown" && e.key !== "Enter") return;
				if ($(e.target).closest("a").length) return;
				openReturn(e.currentTarget.dataset.rt, () => this.load(), "cs");
			});
		}
	}

	window.dm_returns = { call, newReturn, openReturn, assignPicker, collect, receive, orderRow, statusPill, kindPill, itemsText, when, ReturnsTab };
})();
