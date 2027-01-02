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
				<div class="dd-box dm-rt-cancel hidden"></div>
				<div class="dd-field"><label>${__("Reason")} *</label><input class="form-control" data-k="reason" list="dm-rt-reasons"
					placeholder="${__("Why the customer returns it")}"><datalist id="dm-rt-reasons">${["Defective", "Wrong item",
					"Customer changed mind", "Damaged in delivery"].map((x) => `<option value="${esc(__(x))}">`).join("")}</datalist></div>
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
			renderCancel();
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

		// Goods not delivered yet are cancelled now (no pickup): the order's documents are returned
		// and, if the customer paid, the Treasury pays him back. Goods on a car: the driver is told.
		function renderCancel() {
			const sale = state.sale;
			const $c = $b.find(".dm-rt-cancel");
			if (!sale.cancel_lines.length) return $c.addClass("hidden").empty();
			const paid = sale.grand_total - Math.max(sale.outstanding_amount, 0);
			$c.removeClass("hidden").html(`<h5>${__("Not delivered yet: cancel")}</h5>
				${sale.cancel_lines.map((l) => `<div class="dm-rt-line"><div class="dm-rt-line-head"><b>${esc(l.item_name || l.item_code)}</b>
					<span class="dd-muted small">${money(l.unit_value, sale.currency)} ${__("each")}</span></div>
					${l.max_cancel > 0 ? `<div class="dd-field" style="max-width:160px"><label>${__("Cancel (up to {0})", [l.max_cancel])}</label>
						<input type="number" class="form-control input-sm" min="0" max="${l.max_cancel}" step="1" data-cancel="${esc(l.si_detail)}"
						value="${state.cancel[l.si_detail] || 0}"></div>` : ""}
					${l.with_driver > 0 ? `<div class="dd-field" style="max-width:220px"><label>${__("On the car ({0}): customer cancels", [l.with_driver])}</label>
						<input type="number" class="form-control input-sm" min="0" max="${l.with_driver}" step="1" data-tellq="${esc(l.si_detail)}" value="0"></div>` : ""}
				</div>`).join("")}
				${sale.cancel_lines.some((l) => l.with_driver > 0) ? `<button class="btn btn-default btn-xs" data-tell>${__("Tell the driver to take them off")}</button>` : ""}
				${paid > 0 ? `<div class="dd-field"><label>${__("Customer wants it by")}</label><select class="form-control" data-k="treasury_mode">
					${sale.modes.map((m) => `<option>${esc(m)}</option>`).join("")}</select></div>
					<div class="dd-field"><label>${__("Note for the treasury (the customer paid {0})", [money(paid, sale.currency)])} *</label>
					<textarea class="form-control" rows="2" data-k="treasury_note"></textarea></div>` : ""}
				<button class="btn btn-danger btn-sm" data-cancel-go style="margin-top:6px">${__("Cancel these goods")}</button>`);
			$c.find("[data-cancel]").on("change", (e) => {
				const l = sale.cancel_lines.find((x) => x.si_detail === e.currentTarget.dataset.cancel);
				state.cancel[l.si_detail] = Math.min(Math.max(0, flt(e.currentTarget.value)), l.max_cancel);
				e.currentTarget.value = state.cancel[l.si_detail];
			});
			$c.find("[data-tell]").on("click", async () => {
				const lines = sale.cancel_lines.map((l) => ({ so_detail: l.so_detail,
					qty: Math.min(flt($c.find(`[data-tellq="${CSS.escape(l.si_detail)}"]`).val()), l.with_driver) })).filter((l) => l.qty > 0);
				if (!lines.length) return frappe.msgprint(__("Enter how many the customer cancels."));
				const r = await call("tell_driver", { sales_order: sale.sales_order, note: val("reason"), lines: JSON.stringify(lines) }, true);
				frappe.show_alert({ message: __("Told on Telegram: {0}", [r.told.join(", ")]), indicator: "green" });
			});
			$c.find("[data-cancel-go]").on("click", async () => {
				const lines = Object.entries(state.cancel).filter(([, q]) => q > 0).map(([si_detail, qty]) => ({ si_detail, qty }));
				if (!lines.length) return frappe.msgprint(__("Choose what to cancel."));
				if (!val("reason")) return frappe.msgprint(__("Write the reason."));
				if (paid > 0 && !val("treasury_note")) return frappe.msgprint(__("Write a note for the treasury."));
				frappe.confirm(__("Cancel these goods of {0}?", [esc(sale.name)]), async () => {
					const r = await call("cancel_order", { data: JSON.stringify({ sales_invoice: sale.name, lines, reason: val("reason"),
notes: val("notes"), treasury_note: val("treasury_note"), refund_mode: val("treasury_mode"), request_id: state.requestId }) }, true);
					d.hide();
					frappe.msgprint(r.treasury_request
						? __("Cancelled ({0}). The Treasury will pay the customer {1} (request {2}).", [esc(r.name), money(r.credit_amount, r.currency), esc(r.treasury_request)])
						: __("Cancelled ({0}).", [esc(r.name)]));
					onDone && onDone();
				});
			});
		}

		async function pickSale(name) {
			$b.find(".dm-rt-sale").removeClass("active").filter(`[data-sale="${CSS.escape(name)}"]`).addClass("active");
			const sale = await call("get_sale", { invoice: name });
			state.sale = sale;
			state.picked = Object.fromEntries(sale.lines.map((l) => [l.si_detail, { qty: 0, serials: new Set() }]));
			state.cancel = {};
			state.requestId = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`;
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
${i.refused ? `<span class="dd-pill dd-pill-red">${__("Left with the customer")}: ${esc(i.refuse_reason)}</span>` : ""}
						${i.decision ? `<span class="dd-pill dd-pill-blue">${__("Stock keeper")}: ${esc(i.decision)}${i.decision_reason ? " · " + esc(i.decision_reason) : ""}</span>` : ""}</div>`).join("")}</div></div>
					<div class="dd-box"><h5>${__("Money")}</h5>${kv([[__("Value coming back"), money(r.return_value)],
						[__("Customer owes now"), flt(r.owed) > 0 ? money(r.owed) : ""],
						[__("Treasury"), (r.treasury_requests || "").split("\n").filter(Boolean).map((n) => link("Treasury Request", n)).join(", ")
							|| (r.status === "Done" ? "" : `<span class="dd-muted">${__("Paid by the Treasury after the stock keeper accepts the goods")}</span>`)]])}</div>
					<div class="dd-box"><h5>${__("Documents")}</h5>${kv([[__("Sales Invoice"), link("Sales Invoice", r.sales_invoice)],
						[__("Sales Order"), link("Sales Order", r.sales_order)], [__("Credit Note"), (r.credit_note || "").split("\n").filter(Boolean).map((n) => link("Sales Invoice", n)).join(", ")],
						[__("Return Delivery Note"), (r.return_notes || "").split("\n").filter(Boolean).map((n) => link("Delivery Note", n)).join(", ")],
						[__("Give-back tickets"), (r.support_tickets || "").split("\n").filter(Boolean).map((n) => link("Issue", n)).join(", ")],
						[__("Into Transit (zero value)"), link("Stock Entry", r.transit_entry)]])}</div>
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
		act("receive", () => receive(r, () => done(__("Checked by the stock keeper"), false)));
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
		const taken = () => r.items.filter((i) => !state[i.si_detail].left);
		$b.html(`<div class="dm-rt-lines"></div>
			<p class="small dd-muted" style="margin-top:10px">${__("No money at the door: the stock keeper checks the goods, then the Treasury pays the customer.")}</p>`);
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
			const msg = !taken().length ? __("Nothing is taken: the return goes back to customer service.") : __("Take the items?");
			if (!(await sure(msg))) return;
			const res = await call("collect", { name: r.name, lines: JSON.stringify(lines) }, true);
			d.hide();
			frappe.msgprint({ title: __("Done"), indicator: "green", message: res.status === "New"
				? __("Nothing taken: customer service will call the customer.")
				: __("Collected. Bring the goods to the stock keeper.") });
						done();
		});
		render();
		d.show();
	}

	// ------------------------------------------------------------------ receive (stock keeper)

async function receive(r, done) {
		// The stock keeper decides each UNIT: accepted (Main store), damaged (Damaged store) or refused
		// (back to the customer: Customer Items Store and a give-back ticket in Customer Service).
		// A serialised unit is known by its serials: each serial scanned goes to the next unit of its item.
		if (r.kind === "AC" && r.status === "Assigned") r.items.forEach((i) => { if (!flt(i.collected_qty)) i.collected_qty = i.qty; });
		const items = r.items.filter((i) => flt(i.collected_qty) > 0);
		const units = [];
		items.forEach((i) => {
			for (let n = 0; n < Math.round(flt(i.collected_qty)); n++)
				units.push({ item: i, n: n + 1, serials: [], decision: "", reason: "" });
		});
		const want = (i) => (i.serial_nos || "").split("\n").filter(Boolean);
		const per = (i) => (want(i).length ? i.serials_per_unit || 1 : 0);
		const d = new frappe.ui.Dialog({ title: __("Check return {0}", [r.name]), size: "large",
			fields: [{ fieldname: "scan", fieldtype: "Data", options: "Barcode", label: __("Scan serial number") }, { fieldname: "body", fieldtype: "HTML" }] });
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.remove());
		const ways = [["Accepted", __("Accept (Main store)"), "btn-success"], ["Damaged", __("Damaged (Damaged store)"), "btn-warning"],
			["Refused", __("Refuse (back to customer)"), "btn-danger"]];
		const render = () => {
			const $w = d.fields_dict.body.$wrapper.html(`<div class="dm-rt-lines">${units.map((u, k) => {
				const i = u.item;
				return `<div class="dm-rt-line"><div class="dm-rt-line-head"><b>${esc(i.item_name || i.item_code)}</b>
					<span>${__("Unit {0} of {1}", [u.n, Math.round(flt(i.collected_qty))])}</span></div>
					${per(i) ? `<div class="dm-rt-sn">${u.serials.length ? u.serials.map((sn) => `<span class="dd-pill dd-pill-green" data-unsn="${k}" data-sn="${esc(sn)}" style="cursor:pointer">✓ ${esc(sn)}</span>`).join("")
						: `<span class="dd-muted small">${__("Scan the serial(s) of this unit")} (${per(i)})</span>`}</div>` : ""}
					<div class="btn-group" style="margin-top:6px">${ways.map(([key, label, cls]) => `<button type="button" class="btn btn-xs ${u.decision === key ? cls : "btn-default"}"
						data-unit="${k}" data-k="${key}">${label}</button>`).join("")}</div>
					${u.decision === "Refused" || u.decision === "Damaged" ? `<input class="form-control input-sm" style="margin-top:6px" data-why="${k}"
						placeholder="${u.decision === "Refused" ? __("Why refused (required)") : __("What is damaged")}" value="${esc(u.reason)}">` : ""}
				</div>`;
			}).join("")}</div>`);
			$w.find("[data-unit]").on("click", (e) => { units[e.currentTarget.dataset.unit].decision = e.currentTarget.dataset.k; render(); });
			$w.find("[data-why]").on("input", (e) => { units[e.currentTarget.dataset.why].reason = e.currentTarget.value; });
			$w.find("[data-unsn]").on("click", (e) => {
				const u = units[e.currentTarget.dataset.unsn];
				u.serials = u.serials.filter((s) => s !== e.currentTarget.dataset.sn);
				render();
			});
		};
		d.fields_dict.scan.$input.on("change", () => {
			const sn = (d.get_value("scan") || "").trim();
			d.set_value("scan", "");
			if (!sn) return;
			if (units.some((u) => u.serials.includes(sn))) return frappe.show_alert({ message: __("{0} is scanned already.", [sn]), indicator: "orange" });
			// The next unit still missing this part (a bundle's unit holds one serial of each part).
			const part = (i, s) => (i.serial_items || {})[s];
			const u = units.find((x) => want(x.item).includes(sn) && x.serials.filter((s) => part(x.item, s) === part(x.item, sn)).length
				< ((x.item.unit_parts || {})[part(x.item, sn)] || 1));
			if (!u) return frappe.show_alert({ message: __("{0} is not on this return.", [sn]), indicator: "red" });
			u.serials.push(sn);
			render();
		});
		d.set_primary_action(__("Save"), async () => {
			for (const u of units) {
				const name = esc(u.item.item_name || u.item.item_code);
				if (u.serials.length < per(u.item)) return frappe.msgprint(__("Scan the serials of {0}, unit {1}.", [name, u.n]));
				if (!u.decision) return frappe.msgprint(__("Choose what happens to {0}, unit {1}.", [name, u.n]));
				if (u.decision === "Refused" && !u.reason.trim()) return frappe.msgprint(__("Write why {0}, unit {1} is refused.", [name, u.n]));
			}
			const decisions = units.map((u) => ({ si_detail: u.item.si_detail, decision: u.decision, serial_nos: u.serials, reason: u.reason.trim() }));
			const res = await call("receive", { name: r.name, decisions: JSON.stringify(decisions) }, true);
			d.hide();
			frappe.msgprint({ title: __("Done"), indicator: "green", message: [
				res.treasury_requests.length && __("Treasury request: {0}", [res.treasury_requests.join(", ")]),
				res.support_tickets.length && __("Give-back tickets in Customer Service: {0}", [res.support_tickets.join(", ")]),
			].filter(Boolean).join("<br>") || __("Saved.") });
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
				${assign ? `<td data-label="${__("Payment")}"><span class="dd-muted">${__("Value")}: ${money(r.return_value)}</span></td>
				<td data-label="${__("Driver")}"><button class="dd-driver-btn ${r.driver ? "assigned" : "unassigned"}" data-assign="${esc(r.name)}">
					<span>${r.driver ? esc(r.driver_name || r.driver) : (r.kind === "AC" ? __("Assign AC Tech") : __("Assign driver"))}</span>
					${frappe.utils.icon(r.driver ? "edit" : "add", "xs")}</button></td>`
				: `<td data-label="${__("Status")}">${statusPill(r.status)}</td>
				<td data-label="${__("Value")}"><span class="dd-muted">${money(r.return_value)}</span></td>`}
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
