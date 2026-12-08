// Copyright (c) 2026, Brian Kenkel and contributors
// For license information, please see license.txt

frappe.ui.form.on("Helcim Customer", {
	refresh(frm) {
		if (frm.is_new() || !frappe.model.can_write(frm.doctype)) {
			return;
		}

		const group = __("Helcim");
		frm.add_custom_button(__("Sync Cards"), () => call_and_reload(frm, "sync_cards"), group);

		if ((frm.doc.cards || []).length) {
			frm.add_custom_button(
				__("Set Default Card"),
				() => pick_card(frm, __("Set Default Card"), (card) => call_and_reload(frm, "set_default_card", { card })),
				group
			);
			frm.add_custom_button(
				__("Remove Card"),
				() =>
					pick_card(frm, __("Remove Card"), (card) =>
						frappe.confirm(__("Remove this card from Helcim? This cannot be undone."), () =>
							call_and_reload(frm, "remove_card", { card })
						)
					),
				group
			);
		}
	},
});

function call_and_reload(frm, method, args) {
	return frm.call({ doc: frm.doc, method, args, freeze: true }).then(() => frm.reload_doc());
}

function pick_card(frm, title, on_pick) {
	const options = frm.doc.cards.map((row) => ({
		value: row.helcim_card_id,
		label: `${row.card_f6l4 || row.helcim_card_id}${row.is_default ? ` (${__("default")})` : ""}`,
	}));

	frappe.prompt(
		[{ fieldname: "card", fieldtype: "Select", label: __("Card"), options, reqd: 1 }],
		(values) => on_pick(values.card),
		title
	);
}
