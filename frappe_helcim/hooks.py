app_name = "frappe_helcim"
app_title = "Helcim"
app_publisher = "Brian Kenkel"
app_description = "Helcim payment gateway for Frappe"
app_email = "briankenkel.t@gmail.com"
app_license = "mit"

# Helcim registers itself as a Payment Gateway, a doctype owned by the payments app.
required_apps = ["frappe/payments"]

export_python_type_annotations = True

# Adds the "Charge Saved Card" button. Payment Request belongs to ERPNext, so this is inert without it.
doctype_js = {"Payment Request": "public/js/payment_request.js"}

# Sales Invoice belongs to ERPNext, so this never fires without it.
doc_events = {
	"Sales Invoice": {
		"on_submit": "frappe_helcim.autopay.on_sales_invoice_submit",
	},
}

scheduler_events = {
	"hourly": [
		"frappe_helcim.reconcile.run",
	],
}
