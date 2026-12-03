// delivery_management: a search field in the desk header, like v14/v15.
// v16 moved the search to a sidebar button that opens a modal; this field just
// opens that same modal, so Frappe's own search is reused. Desk only (POS Awesome
// does not load desk assets).
(function () {
	const BTN = "#navbar-modal-search, [id='navbar-modal-search']";

	function open_search() {
		const $btn = $(BTN).first();
		if ($btn.length) return $btn.trigger("click");
		// fallback: Ctrl+K handler
		document.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true }));
	}

	function mount() {
		// every page (list, form, report...) has its own .page-head, so add one field to each.
		const hint = /Mac/i.test(navigator.platform) ? "⌘K" : "Ctrl+K";
		$(".page-head-content").each(function () {
			const $host = $(this);
			if ($host.find(".dm-header-search").length) return;
			const $el = $(`<div class="dm-header-search" role="search">
				<span class="dm-hs-icon">${frappe.utils.icon("search", "sm")}</span>
				<input type="text" readonly class="form-control" placeholder="${__("Search or type a command")}" aria-label="${__("Search")}">
				<kbd>${hint}</kbd></div>`);
			$el.on("click focusin", "input", (e) => { e.preventDefault(); $(e.target).blur(); open_search(); });
			$host.find(".standard-items-section").first().before($el);
		});
	}

	// Each page draws its own .page-head when it opens, so mount after every page change (a few
	// tries, as a page may take a moment to draw). No timer runs between page changes.
	const after_change = () => [50, 300, 1000, 2500].forEach((ms) => setTimeout(mount, ms));
	$(document).on("page-change", after_change);
	$(document).on("toolbar_setup", () => setTimeout(mount, 300));
	after_change();
})();
