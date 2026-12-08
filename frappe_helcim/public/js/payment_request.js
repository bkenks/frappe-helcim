// Adds "Charge Saved Card" to submitted, unpaid Payment Requests that use the Helcim gateway.

frappe.ui.form.on("Payment Request", {
	refresh(frm) {
		const doc = frm.doc;
		if (
			doc.docstatus !== 1 ||
			doc.payment_request_type !== "Inward" ||
			doc.status !== "Requested" ||
			doc.payment_gateway !== "Helcim"
		) {
			return;
		}

		frappe.call({
			method: "frappe_helcim.autopay.get_saved_cards",
			args: { payment_request: doc.name },
			callback: (r) => {
				const cards = r.message || [];
				if (cards.length) {
					frm.add_custom_button(__("Charge Saved Card"), () => charge_saved_card(frm, cards), __("Helcim"));
				}
			},
		});
	},
});

function charge_saved_card(frm, cards) {
	const default_card = cards.find((card) => card.is_default) || cards[0];
	const amount = format_currency(frm.doc.grand_total, frm.doc.currency);

	frappe.prompt(
		[
			{
				fieldname: "card",
				fieldtype: "Select",
				label: __("Card"),
				options: cards.map((card) => ({ value: card.card, label: card.label })),
				default: default_card.card,
				reqd: 1,
			},
		],
		(values) => {
			frappe.call({
				method: "frappe_helcim.autopay.charge_saved_card",
				type: "POST",
				args: { payment_request: frm.doc.name, card: values.card },
				freeze: true,
				freeze_message: __("Charging card..."),
				callback: (r) => {
					const result = r.message || {};
					if (result.status === "Completed") {
						frappe.show_alert({ message: __("Card charged."), indicator: "green" });
					} else if (result.status === "Authorized") {
						frappe.msgprint(__("The card was charged, but the payment could not be recorded yet. It will be retried automatically."));
					} else if (result.status === "Queued") {
						frappe.msgprint(__("Helcim did not confirm the charge. It will be checked automatically within the hour; do not charge again until then."));
					} else {
						frappe.msgprint({
							title: __("Card Not Charged"),
							indicator: "red",
							message: result.error || __("The charge was not completed."),
						});
					}
					frm.reload_doc();
				},
			});
		},
		__("Charge {0} to a Saved Card", [amount]),
		__("Charge")
	);
}
