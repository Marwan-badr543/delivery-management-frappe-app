// "Start here": a visual guide of the app for a new user. Pictures and links only, no logic.
frappe.pages["start-here"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Start Here"), single_column: true });

	// [icon, title, short line, link route, link label, color]
	const steps = [
		["🛒", __("Sell"), __("Salesman sells in POS and picks the delivery day"), "posapp", __("POS"), "#2563eb"],
		["📅", __("Book the day"), __("TV on a car, AC on an AC day"), "car-routes", __("Car Routes"), "#7c3aed"],
		["👷", __("Assign"), __("Give the job to a driver or AC Tech"), "driver-assignment", __("Driver Assignment"), "#db2777"],
		["📦", __("Load"), __("Scan serials, hand goods to the driver"), "stock-keeper", __("Stock Keeper"), "#ea580c"],
		["🚚", __("Deliver"), __("Signature, collect money, Delivered"), "delivery-schedule", __("Delivery Schedule"), "#16a34a"],
		["💵", __("Hand back"), __("Cash to the accountant, returned goods to the store"), "goods-in-transit", __("Goods in Transit"), "#0891b2"],
		["🏆", __("Pay"), __("Commission and AC Tech payments"), "sales-statistics", __("Sales Statistics"), "#ca8a04"],
	];

	// role: [icon, name, color, [[route, label], ...]]  (the pages in the order they are used)
	const roles = [
		["🧑‍💼", __("Salesman"), "#2563eb", [["posapp", __("POS")], ["branch-send-out", __("Branch Send Out")], ["sales-statistics", __("Sales Statistics")]]],
		["🚚", __("Driver"), "#16a34a", [["delivery-schedule", __("Delivery Schedule")], [null, __("Give the cash to the accountant")], ["installation-statistics", __("My statistics")]]],
		["❄️", __("AC Tech"), "#0891b2", [["delivery-schedule", __("Delivery Schedule")], [null, __("Give the cash to the accountant")], ["installation-statistics", __("My unpaid units")]]],
		["📦", __("Stock Keeper"), "#ea580c", [["stock-keeper", __("Send out")], ["stock-keeper", __("Receive back")], ["goods-in-transit", __("Goods in Transit")]]],
		["🎧", __("Customer Service"), "#7c3aed", [["support-tickets", __("Support Tickets")], ["return-request", __("Return Request")], ["order-control", __("Order Control")]]],
		["🔧", __("Maintenance Tech"), "#64748b", [["maintenance-issues", __("Maintenance Issues")], ["spare-parts", __("Spare Parts")]]],
		["🗺️", __("Delivery Manager"), "#db2777", [["car-routes", __("Car Routes")], ["ac-days", __("AC Days")], ["driver-assignment", __("Driver Assignment")], ["order-control", __("Order Control")]]],
		["📈", __("Sales Manager"), "#ca8a04", [["sales-dashboard", __("Sales Dashboard")], ["sales-statistics", __("Sales Statistics")], ["sales-evaluation", __("Sales Evaluation")]]],
		["🧾", __("Accountant"), "#0f766e", [["goods-in-transit", __("Receive cash")], ["ac-tech-payment", __("AC Tech Payment")], ["sales-commission-payment", __("Commission Payment")]]],
	];

	// how do I: [question, [[label, route|null], ...]]  a small path of steps
	const howto = [
		[__("Customer not home"), [[__("Driver: Deliver later"), "delivery-schedule"], [__("Goods come back"), "stock-keeper"], [__("Book again"), "car-routes"]]],
		[__("Return an item (customer at branch)"), [[__("POS Return / Exchange"), "posapp"], [__("Credit note"), null]]],
		[__("Return an item (driver collects)"), [[__("Return Request"), "return-request"], [__("Driver picks up"), "delivery-schedule"], [__("Stock Keeper receives"), "stock-keeper"]]],
		[__("Cancel an order"), [[__("Goods still in store?"), null], [__("Yes: cancel"), null], [__("No: make a return"), "return-request"]]],
		[__("Repair a device"), [[__("Support Ticket"), "support-tickets"], [__("Workshop"), "maintenance-issues"], [__("Spare parts"), "spare-parts"], [__("Back to customer"), "stock-keeper"]]],
		[__("Change a delivery day"), [[__("TV / other: Car Routes"), "car-routes"], [__("AC: AC Days"), "ac-days"]]],
		[__("Pay a salesman"), [[__("Sales Statistics"), "sales-statistics"], [__("Commission Payment"), "sales-commission-payment"]]],
		[__("Pay an AC Tech"), [[__("Installation Statistics"), "installation-statistics"], [__("AC Tech Payment"), "ac-tech-payment"]]],
		[__("Car off or holiday"), [[__("Car: Block a time"), "car-routes"], [__("AC day: Close this day"), "ac-days"]]],
	];

	// order life: what each status means, as a coloured track
	const life = [
		[__("In store"), "#64748b", __("Can still be cancelled")],
		[__("On the way"), "#ea580c", __("With the driver")],
		[__("Delivered"), "#16a34a", __("Only a return now")],
		[__("Coming back"), "#dc2626", __("Customer did not take it")],
	];

	const esc = frappe.utils.escape_html;
	const href = (r) => `/desk/${r}`;
	const arrow = `<div class="sh-arrow">➜</div>`;

	const flow = steps.map(([ic, t, d, r, l, c], i) => `
		<a class="sh-step" href="${href(r)}" style="--c:${c}">
			<div class="sh-num">${i + 1}</div>
			<div class="sh-ic">${ic}</div>
			<div class="sh-t">${esc(t)}</div>
			<div class="sh-d">${esc(d)}</div>
			<div class="sh-l">${esc(l)} →</div>
		</a>`).join(arrow);

	const roleTabs = roles.map(([ic, n, c], i) =>
		`<button class="sh-role ${i ? "" : "on"}" data-i="${i}" style="--c:${c}">${ic} ${esc(n)}</button>`).join("");
	const rolePath = (i) => {
		const [, , c, pages] = roles[i];
		return `<div class="sh-path" style="--c:${c}">` + pages.map(([r, l], k) =>
			r ? `<a class="sh-chip" href="${href(r)}"><span class="sh-k">${k + 1}</span>${esc(l)}</a>`
				: `<span class="sh-chip"><span class="sh-k">${k + 1}</span>${esc(l)}</span>`).join(`<span class="sh-pa">➜</span>`) + `</div>`;
	};

	const how = howto.map(([q, path]) => `
		<div class="sh-how">
			<div class="sh-q">${esc(q)}</div>
			<div class="sh-mini">${path.map(([l, r]) => r
				? `<a class="sh-m" href="${href(r)}">${esc(l)}</a>`
				: `<span class="sh-m sh-plain">${esc(l)}</span>`).join(`<span class="sh-pa">›</span>`)}</div>
		</div>`).join("");

	const track = life.map(([s, c, d]) => `
		<div class="sh-st" style="--c:${c}"><div class="sh-dot"></div><div class="sh-sn">${esc(s)}</div><div class="sh-sd">${esc(d)}</div></div>`).join("");

	$(page.body).html(`
	<style>
	.sh{padding:8px 0 40px}
	.sh h3{margin:28px 0 12px;font-weight:700}
	.sh-flow{display:flex;align-items:stretch;gap:6px;overflow-x:auto;padding:16px 2px 10px}
	.sh-step{flex:1 0 130px;position:relative;background:var(--card-bg);border:1px solid var(--border-color);border-top:5px solid var(--c);
		border-radius:12px;padding:14px 10px 10px;text-align:center;color:var(--text-color);text-decoration:none!important;transition:.15s}
	.sh-step:hover{transform:translateY(-3px);box-shadow:0 6px 16px rgba(0,0,0,.1)}
	.sh-num{position:absolute;top:-14px;left:50%;transform:translateX(-50%);background:var(--c);color:#fff;border-radius:50%;width:24px;height:24px;line-height:24px;font-size:12px;font-weight:700}
	.sh-ic{font-size:30px;margin:6px 0}
	.sh-t{font-weight:700}
	.sh-d{font-size:12px;color:var(--text-muted);min-height:34px;margin:4px 0}
	.sh-l{font-size:12px;font-weight:600;color:var(--c)}
	.sh-arrow{align-self:center;color:var(--text-muted);font-size:18px}
	.sh-roles{display:flex;flex-wrap:wrap;gap:8px}
	.sh-role{border:1px solid var(--border-color);background:var(--card-bg);border-radius:20px;padding:6px 14px;cursor:pointer;color:var(--text-color)}
	.sh-role.on{background:var(--c);border-color:var(--c);color:#fff}
	.sh-path{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:14px;padding:16px;border-radius:12px;background:var(--card-bg);border-left:5px solid var(--c)}
	.sh-chip{display:inline-flex;align-items:center;gap:8px;padding:8px 14px;border-radius:10px;border:1px solid var(--c);color:var(--text-color);text-decoration:none!important;font-weight:600}
	.sh-chip:hover{background:var(--c);color:#fff}
	.sh-k{background:var(--c);color:#fff;border-radius:50%;width:22px;height:22px;line-height:22px;text-align:center;font-size:12px}
	.sh-pa{color:var(--text-muted)}
	.sh-track{display:flex;margin:10px 0}
	.sh-st{flex:1;text-align:center;position:relative}
	.sh-st:before{content:"";position:absolute;top:11px;left:0;right:0;height:4px;background:var(--c);opacity:.35}
	.sh-dot{position:relative;width:26px;height:26px;border-radius:50%;background:var(--c);margin:0 auto 6px;border:4px solid var(--card-bg)}
	.sh-sn{font-weight:700;color:var(--c)}
	.sh-sd{font-size:12px;color:var(--text-muted)}
	.sh-hows{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
	.sh-how{background:var(--card-bg);border:1px solid var(--border-color);border-radius:12px;padding:12px 14px}
	.sh-q{font-weight:700;margin-bottom:8px}
	.sh-mini{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
	.sh-m{font-size:12px;padding:4px 10px;border-radius:14px;background:var(--control-bg);color:var(--text-color);text-decoration:none!important}
	a.sh-m:hover{background:var(--primary);color:#fff}
	.sh-plain{font-style:italic}
	</style>
	<div class="sh">
		<h3>${__("How the work flows")}</h3>
		<div class="sh-flow">${flow}</div>
		<h3>${__("My day: pick your job")}</h3>
		<div class="sh-roles">${roleTabs}</div>
		<div class="sh-rp">${rolePath(0)}</div>
		<h3>${__("Where is the order?")}</h3>
		<div class="sh-track">${track}</div>
		<h3>${__("How do I…?")}</h3>
		<div class="sh-hows">${how}</div>
	</div>`);

	$(page.body).on("click", ".sh-role", function () {
		$(page.body).find(".sh-role").removeClass("on");
		$(this).addClass("on");
		$(page.body).find(".sh-rp").html(rolePath(+this.dataset.i));
	});
};
