// delivery_management: pick the AC installation day on a Sales Order.
// The AC day is read-only and set from a picker that lists only days with room, so a full
// day cannot be typed in. The server re-checks on save and books it on submit.
// TV / other goods get their delivery time on the Delivery Note (or on the Car Routes page).

const DM_METHOD = "delivery_management.orders.sales_order.get_schedule_options";

frappe.ui.form.on("Sales Order", {
	setup(frm) {
		frm.set_query("dm_delivery_area", () => ({ filters: { enabled: 1 } }));
	},
	refresh(frm) {
		frm.set_df_property("dm_ac_installation_date", "read_only", 1);
		frm.set_df_property("dm_ac_units", "read_only", 1);
		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Choose AC Day"), () => dm_open_ac_picker(frm));
		}
	},
});

function dm_items(frm) {
	return (frm.doc.items || [])
		.filter((i) => i.item_code)
		.map((i) => ({ item_code: i.item_code, qty: i.qty, conversion_factor: i.conversion_factor || 1 }));
}

function dm_open_ac_picker(frm) {
	frappe.call({ method: DM_METHOD, args: { items: dm_items(frm) } }).then((r) => {
		const data = r.message || { ac_days: [], ac_units: 0 };
		if (!data.ac_units) {
			frappe.msgprint(__("This order has no AC unit, so it needs no AC installation day."));
			return;
		}
		let picked = frm.doc.dm_ac_installation_date || null;
		const d = new frappe.ui.Dialog({
			title: __("Choose AC Installation Day"),
			fields: [{ fieldname: "days", fieldtype: "HTML" }],
			primary_action_label: __("Apply"),
			primary_action() {
				frm.set_value("dm_ac_installation_date", picked);
				d.hide();
			},
			secondary_action_label: __("Clear"),
			secondary_action() {
				frm.set_value("dm_ac_installation_date", null);
				d.hide();
			},
		});
		const render = () => {
			const $w = d.fields_dict.days.$wrapper.empty();
			$w.append(`<p class="text-muted">${__("{0} AC unit(s). Only days with enough installation room are shown.", [data.ac_units])}</p>`);
			if (!data.ac_days.length) {
				$w.append(`<p class="text-danger">${__("No day has enough AC room.")}</p>`);
				return;
			}
			const $days = $(`<div style="display:flex;flex-wrap:wrap;gap:8px"></div>`).appendTo($w);
			data.ac_days.forEach((day) => {
				const on = picked === day.date;
				$(`<button type="button" class="btn ${on ? "btn-primary" : "btn-default"}" style="min-width:88px">
					<div class="small">${moment(day.date).format("ddd")}</div><b>${moment(day.date).format("D MMM")}</b>
					<div class="small">${__("{0} free", [day.remaining])}</div></button>`)
					.appendTo($days)
					.on("click", () => {
						picked = day.date;
						render();
					});
			});
		};
		d.show();
		render();
	});
}
