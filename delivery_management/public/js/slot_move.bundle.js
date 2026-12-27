// delivery_management: the "Move installation day" dialog of an AC booking, shared by the AC Days
// page and the Delivery Note form (TV orders and tickets move on the map: car_routes.bundle.js).

(function () {
	const API = "delivery_management.api.admin.";
	const REASON_LABELS = {
		past_date: __("Past date"),
		manually_disabled: __("Closed by admin"),
		full: __("Full"),
		not_enough_capacity: __("Not enough capacity"),
	};

	const call = (method, args) => frappe.call({ method: API + method, args, freeze: true }).then((r) => r.message);

	/** booking: {reservation, date}; onMoved runs after the move. */
	function moveBooking(booking, onMoved) {
		frappe.prompt(
			[
				{ fieldname: "ac_date", fieldtype: "Date", label: __("New installation date"), reqd: 1, default: booking.date },
				{ fieldname: "force", fieldtype: "Check", label: __("Allow over capacity / closed day") },
			],
			async (args) => {
				await call("move_reservation", { reservation: booking.reservation, ...args });
				frappe.show_alert({ message: __("Booking moved"), indicator: "green" });
				onMoved && onMoved();
			},
			__("Move AC booking"),
			__("Move")
		);
	}

	window.dm_slots = { moveBooking, REASON_LABELS };
})();
