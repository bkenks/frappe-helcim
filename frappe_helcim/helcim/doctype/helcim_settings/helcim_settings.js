// Copyright (c) 2026, Brian Kenkel and contributors
// For license information, please see license.txt

frappe.ui.form.on("Helcim Settings", {
	refresh(frm) {
		frm.set_intro(
			__(
				"Saving checks the API token with Helcim and registers Helcim as a Payment Gateway. Your site's domain must also be listed on the API Access Configuration in Helcim for the checkout to open."
			)
		);
	},
});
