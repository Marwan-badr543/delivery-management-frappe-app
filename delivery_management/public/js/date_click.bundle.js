// delivery_management: a date (or time / month) box opens its calendar wherever it is
// clicked or tapped, not only on the small icon. Works for every native date input in the
// app (our pages, dialogs, slot move, returns...). Frappe's own Date fields already open
// their calendar on focus.
(function () {
	const SELECTOR = 'input[type="date"], input[type="datetime-local"], input[type="month"], input[type="week"], input[type="time"]';
	document.addEventListener("click", (e) => {
		const el = e.target && e.target.closest && e.target.closest(SELECTOR);
		if (!el || el.disabled || el.readOnly || typeof el.showPicker !== "function") return;
		try {
			el.showPicker();
		} catch (err) {
			// The browser refused (e.g. already open): keep its normal behaviour.
		}
	});
	const style = document.createElement("style");
	style.textContent = `${SELECTOR.split(", ").map((s) => s + ":not([disabled])").join(", ")} { cursor: pointer; }`;
	document.head.appendChild(style);
})();

// ‹ › buttons beside every date box: previous / next day.
// * Our native date boxes (pages, dialogs): added when they appear. A MutationObserver looks
//   only at the nodes just added (no scan of the page), and a box is done once (data flag).
// * Frappe Date fields (forms, dialogs): added when the field builds its input.
// One delegated click handler for all of them.
(function () {
	const shift = (value, n) => frappe.datetime.add_days(value || frappe.datetime.get_today(), n);
	// ‹ goes before the date box, › after it.
	const arrow = (n) => `<span class="dm-day-arrows"><button type="button" class="btn btn-default btn-xs" data-day-step="${n}"
		title="${n < 0 ? __("Previous day") : __("Next day")}" tabindex="-1">${n < 0 ? "‹" : "›"}</button></span>`;

	function addArrows(input) {
		if (input.dataset.dmArrows || input.closest(".dm-day-wrap, .frappe-control")) return;
		input.dataset.dmArrows = "1";
		const wrap = document.createElement("span");
		wrap.className = "dm-day-wrap";
		input.parentNode.insertBefore(wrap, input);
		wrap.insertAdjacentHTML("beforeend", arrow(-1));
		wrap.appendChild(input);
		wrap.insertAdjacentHTML("beforeend", arrow(1));
	}

	function scan(node) {
		if (node.nodeType !== 1) return;
		if (node.matches('input[type="date"]')) addArrows(node);
		else if (node.querySelector) node.querySelectorAll('input[type="date"]').forEach(addArrows);
	}

	new MutationObserver((list) => {
		for (const m of list) for (const n of m.addedNodes) scan(n);
	}).observe(document.body, { childList: true, subtree: true });
	scan(document.body);

	$(document).on("click", ".dm-day-wrap [data-day-step]", (e) => {
		const input = e.currentTarget.closest(".dm-day-wrap").querySelector('input[type="date"]');
		if (!input || input.disabled || input.readOnly) return;
		input.value = shift(input.value, +e.currentTarget.dataset.dayStep);
		$(input).trigger("input").trigger("change");
	});

	// Frappe Date fields (not Datetime, which builds on Date).
	const Base = frappe.ui.form.ControlDate;
	if (Base && !Base.prototype.__dm_arrows) {
		const make = Base.prototype.make_input;
		Base.prototype.make_input = function () {
			make.apply(this, arguments);
			// Not in table cells (grid rows): too narrow there.
			if (this.df.fieldtype !== "Date" || !this.$input || this.only_input || this.grid || (this.doc && this.doc.parentfield)) return;
			const $a = $(arrow(-1)).insertBefore(this.$input).add($(arrow(1)).insertAfter(this.$input));
			this.$input.parent().addClass("dm-day-control");
			$a.on("click", "[data-day-step]", (e) => {
				e.preventDefault();
				if (this.df.read_only || this.$input.prop("disabled")) return;
				const cur = this.get_value();
				this.set_value(shift(cur, +e.currentTarget.dataset.dayStep));
			});
		};
		Base.prototype.__dm_arrows = true;
	}

	const style = document.createElement("style");
	style.textContent = `
		.dm-day-wrap { display: flex; align-items: center; gap: 4px; width: 100%; }
		.dm-day-wrap > input { flex: 1 1 auto; min-width: 0; }
		.dm-day-control { display: flex; align-items: center; gap: 4px; }
		.dm-day-control > input { flex: 1 1 auto; min-width: 0; }
		.dm-day-arrows { display: inline-flex; gap: 2px; flex: 0 0 auto; }
		.dm-day-arrows .btn { min-width: 28px; height: 28px; padding: 0 6px; font-size: 16px; line-height: 1; }
		@media (max-width: 767px) { .dm-day-arrows .btn { min-width: 36px; height: 36px; } }`;
	document.head.appendChild(style);
})();
