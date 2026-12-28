// Help for new users: a "How this page works" box on top of every app page, and a
// one-line intro on top of the app forms. Text only; nothing here changes any data.
(() => {
	const H = (icon, color, what, who, steps, next) => ({ icon, color, what, who, steps, next });

	// page name -> help. next = [route, label] of the page that usually comes after.
	const PAGES = {
		"delivery-schedule": H("🚚", "#16a34a",
			__("Your delivery and installation jobs, day by day, on a list and a map."),
			__("Driver, AC Tech, Delivery Manager"),
			[__("Pick the day (and the car or AC Tech) at the top."),
			 __("Open a job: customer, address, items and the amount to collect."),
			 __("At the door: customer signature, collect the money, press Delivered."),
			 __("Customer not home? Press 'Customer not available: deliver later'. The goods go back to the store."),
			 __("Customer refuses some items? Press 'Items not delivered': they come back to the store and a credit note is made."),
			 __("End of the day: give the cash you collected to the accountant.")],
			null),
		"car-routes": H("🗺️", "#7c3aed",
			__("The day plan of every car: stops in time order, driving time between them, and free time."),
			__("Delivery Manager"),
			[__("Choose a date. Each car is a column of stops."),
			 __("Add a stop: for a Delivery Note, or a manual task (bank, pickup)."),
			 __("Block a time: break, day off or repair. Nothing is booked there."),
			 __("'Needs a time' stops were booked without an hour: press 'Give a time' and put the map pin."),
			 __("Orders booked in POS appear here by themselves.")],
			["driver-assignment", __("Driver Assignment")]),
		"ac-days": H("❄️", "#0891b2",
			__("How many AC units can be installed each day, and how many are already booked."),
			__("Delivery Manager"),
			[__("Green = free, orange = partly booked, red = full or closed."),
			 __("Change the capacity of one date, or close the day (holiday)."),
			 __("Open a day to see its bookings; move or release one."),
			 __("Orders with AC items book a day here automatically.")],
			["driver-assignment", __("Assign an AC Tech: Driver Assignment")]),
		"driver-assignment": H("👷", "#db2777",
			__("Give each order to a driver (TV and other goods) or an AC Tech (AC installations)."),
			__("Delivery Manager"),
			[__("Filter by day and area."),
			 __("Press 'Assign driver' or 'Assign AC Tech'. You see who is free and how much each one has."),
			 __("Click a technician to change his limit for that day, or give him a day off.")],
			["stock-keeper", __("The store prepares the goods: Stock Keeper")]),
		"stock-keeper": H("📦", "#ea580c",
			__("Goods going out of the main store with a driver, and goods coming back."),
			__("Stock Keeper, Delivery Manager"),
			[__("Send out: scan every serial of the order, then 'Hand to driver'."),
			 __("Coming back: scan what the customer did not take and 'Receive' it into the store."),
			 __("Customer devices for repair are received and sent out here too.")],
			["goods-in-transit", __("Goods in Transit")]),
		"branch-send-out": H("🏬", "#ea580c",
			__("When a car loads an order at your branch instead of the main store."),
			__("Branch salesman, Stock Keeper"),
			[__("Pick your branch and the day."),
			 __("Scan every serial of the order."),
			 __("Press 'Send out': the goods leave the branch with the car."),
			 __("Branch missing? Ask the delivery office to add it as a Delivery Store.")],
			null),
		"goods-in-transit": H("💵", "#0891b2",
			__("Everything outside the store right now: goods with drivers, and cash not handed in yet."),
			__("Goods tab: Stock Keeper, Delivery Manager. Cash tab: Accountant, System Manager only"),
			[__("Goods tab: on the way, coming back, customer items. Receive what came back."),
			 __("Cash tab (Accountant, System Manager): what each driver / AC Tech holds and since when."),
			 __("Count the money, then press 'I received'."),
			 __("Old items are shown in red: follow them up the same day.")],
			null),
		"order-control": H("🔎", "#0f766e",
			__("Find any order or ticket and see its full story: every step, who did it and when."),
			__("Delivery Manager, Customer Service"),
			[__("Search by order, invoice, delivery note, customer or phone."),
			 __("See where the item is now, the driver, what is paid and what is still due."),
			 __("Use it to answer the customer's 'where is my order?' call. Nothing is changed here.")],
			null),
		"support-tickets": H("🎧", "#7c3aed",
			__("Customer complaints and repairs, from the first call until the device is back."),
			__("Customer Service"),
			[__("Create a ticket: customer, item / serial, the problem and the address."),
			 __("Book a visit: the technician (driver) goes to the customer."),
			 __("Device must go to the workshop? Book a pickup: a driver brings it to the workshop (Maintenance Issues)."),
			 __("Follow the stage of every ticket and close it when solved.")],
			["maintenance-issues", __("Maintenance Issues")]),
		"maintenance-issues": H("🔧", "#64748b",
			__("Devices in the workshop waiting for repair."),
			__("Maintenance Tech"),
			[__("Open an issue to see the device and the problem."),
			 __("Need parts? Ask for them; they go to Spare Parts for approval."),
			 __("Upload a photo, write what you did and mark it repaired: customer service then books the return.")],
			["spare-parts", __("Spare Parts")]),
		"spare-parts": H("⚙️", "#64748b",
			__("Spare parts in the store and the requests to use them."),
			__("Maintenance Tech, System Manager (approves)"),
			[__("Approvals: approve or reject waiting requests. Rejecting frees the parts."),
			 __("Store: what is in stock; add parts or count the store."),
			 __("History: every request, newest first.")],
			null),
		"sales-dashboard": H("📊", "#ca8a04",
			__("The big picture of sales for a period."),
			__("Sales Manager, Accountant"),
			[__("Choose the period and press Refresh."),
			 __("See orders, customers, pending orders and sales per branch and online."),
			 __("Best-selling items, sales by area and order status.")],
			["sales-statistics", __("Sales Statistics")]),
		"sales-statistics": H("📈", "#ca8a04",
			__("Each salesman's sales, targets and commission."),
			__("Salesman (own), Sales Manager, Accountant"),
			[__("Choose the dates and press Show."),
			 __("Click a commission to see how it was calculated, step by step."),
			 __("Returns reduce the commission; returns of already paid sales come off the next payment.")],
			["sales-commission-payment", __("Pay it: Sales Commission Payment")]),
		"installation-statistics": H("🛠️", "#0891b2",
			__("How many units each technician delivered or installed, and what is not paid yet."),
			__("Driver, AC Tech, System Manager"),
			[__("Choose the period, the technician and the unit type."),
			 __("'Unpaid' = installations not paid to the AC Tech yet.")],
			["ac-tech-payment", __("Pay AC Techs: AC Tech Payment")]),
	};

	// doctype -> one line on top of the form
	const FORMS = {
		"Delivery Settings": __("All rules of the app: stores, AC capacity, item groups and tech limits. Change with care."),
		"Delivery Car": __("A delivery car: its driver, staff, working hours and how many units it carries."),
		"Delivery Store": __("A place where cars load goods: the main store or a branch."),
		"Delivery Area": __("An area customers live in, used to plan routes and filter jobs."),
		"AC Day Capacity": __("A special AC capacity for one date. Other days use Delivery Settings."),
		"Car Blocked Time": __("A time when a car takes no stops: break, day off or repair."),
		"Car Stop": __("Made by the system from bookings. Do not edit here; use the Car Routes page."),
		"Car Route": __("Made by the system from bookings. Do not edit here; use the Car Routes page."),
		"Delivery Slot Reservation": __("A booking of delivery space or AC units for an order. Made by the system."),
		"Driver Schedule": __("Which driver has which delivery note. Kept in sync by Driver Assignment."),
		"Delivery Transit": __("Goods of one delivery note outside the store (on the way or coming back)."),
		"Driver Cash": __("Cash a driver collected and has not handed to the accountant yet. Only the Accountant and System Manager see it."),
		"Order Log": __("Every step of an order, written by the system. Shown on Order Control."),
		"Return Request": __("The customer wants to return goods: Customer Service books a pickup by a driver."),
		"Customer Return": __("A return or exchange done at the branch POS when the customer brings the item."),
		"AC Site Check": __("An AC Tech visits the house to check the rooms and recommend the right AC."),
		"Spare Part Request": __("Parts a technician needs for a repair. Approved on the Spare Parts page."),
		"AC Tech Payment": __("Pays an AC Tech for installed units. Each installation is paid once."),
		"Sales Commission Payment": __("Pays a salesman his commission month by month, less returns."),
		"Sales Evaluation": __("A sales manager's rating of a salesman. It changes 25% of his commission."),
	};

	const CSS = `
	.dm-help{margin:0 0 14px;border:1px solid var(--border-color);border-left:5px solid var(--c);border-radius:12px;background:var(--card-bg)}
	.dm-help-bar{display:flex;align-items:center;gap:10px;padding:10px 14px;cursor:pointer;user-select:none}
	.dm-help-ic{font-size:22px}
	.dm-help-what{flex:1;font-weight:600}
	.dm-help-who{font-size:12px;color:var(--text-muted);font-weight:400}
	.dm-help-tg{color:var(--text-muted);font-size:12px;white-space:nowrap}
	.dm-help-body{display:flex;flex-wrap:wrap;align-items:flex-start;gap:10px;padding:0 14px 14px}
	.dm-help.closed .dm-help-body{display:none}
	.dm-help-st{flex:1 1 180px;display:flex;gap:8px;background:var(--control-bg);border-radius:10px;padding:8px 10px;font-size:13px}
	.dm-help-n{flex:0 0 22px;height:22px;line-height:22px;border-radius:50%;background:var(--c);color:#fff;text-align:center;font-size:12px;font-weight:700}
	.dm-help-next{align-self:center;padding:8px 14px;border-radius:10px;background:var(--c);color:#fff!important;font-weight:600;text-decoration:none!important;white-space:nowrap}
	.dm-help-guide{align-self:center;font-size:12px}`;

	const key = (name) => `dm_help_closed:${name}`;
	const esc = (s) => frappe.utils.escape_html(s);

	function box(name, h) {
		const closed = localStorage.getItem(key(name)) === "1";
		const $b = $(`
			<div class="dm-help ${closed ? "closed" : ""}" style="--c:${h.color}">
				<div class="dm-help-bar">
					<span class="dm-help-ic">${h.icon}</span>
					<div class="dm-help-what">${esc(h.what)}<div class="dm-help-who">${__("Used by")}: ${esc(h.who)}</div></div>
					<span class="dm-help-tg"></span>
				</div>
				<div class="dm-help-body">
					${h.steps.map((s, i) => `<div class="dm-help-st"><span class="dm-help-n">${i + 1}</span><span>${esc(s)}</span></div>`).join("")}
					${h.next ? `<a class="dm-help-next" href="/desk/${h.next[0]}">${__("Next")} ➜ ${esc(h.next[1])}</a>` : ""}
					<a class="dm-help-guide" href="/desk/start-here">📖 ${__("Full guide")}</a>
				</div>
			</div>`);
		const label = () => $b.find(".dm-help-tg").text($b.hasClass("closed") ? __("ℹ️ How this page works ▾") : __("Hide ▴"));
		label();
		$b.find(".dm-help-bar").on("click", () => {
			$b.toggleClass("closed");
			localStorage.setItem(key(name), $b.hasClass("closed") ? "1" : "0");
			label();
		});
		return $b;
	}

	function show_page_help() {
		const route = frappe.get_route() || [];
		const name = route.length === 1 && route[0];
		const h = name && PAGES[name];
		if (!h) return;
		// pages render asynchronously: wait for the page container of this route
		let tries = 0;
		const put = () => {
			const $page = $(`#page-${name}`);
			const $main = $page.find(".layout-main").first();
			if (!$main.length) return ++tries < 40 && setTimeout(put, 100);
			if (!$page.find(".dm-help").length) $main.before(box(name, h).css({ margin: "0 var(--padding-md, 15px) 14px" }));
		};
		put();
	}

	$(() => {
		$("<style>").text(CSS).appendTo("head");
		$(document).on("page-change", show_page_help);
		show_page_help();
		$(document).on("form-refresh", (e, frm) => {
			const text = frm && FORMS[frm.doctype];
			// keep any intro the form itself shows (warnings come first)
			if (!text || (frm.$intro_message && !frm.__dm_intro)) return;
			frm.set_intro(`ℹ️ ${esc(text)}`, "blue");
			frm.__dm_intro = true;
		});
	});
})();
