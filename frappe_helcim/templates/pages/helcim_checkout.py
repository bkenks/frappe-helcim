# Copyright (c) 2026, Brian Kenkel and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import fmt_money

from frappe_helcim import checkout, utils

no_cache = 1


def get_context(context):
	"""Render the payment summary. Helcim is not contacted until the customer presses Pay, so link
	prefetchers and email scanners do not open checkout sessions."""
	context.no_cache = 1

	try:
		request = checkout.get_checkout_request(frappe.form_dict.get("token"))
		data = utils.get_data(request)
		settled = checkout.is_settled(request, data)
	except frappe.ValidationError:
		# Raised for an unknown or expired token and for a cancelled reference document.
		frappe.redirect_to_message(
			_("Payment Link Not Available"),
			_("This payment link is invalid, has expired, or belongs to a cancelled request."),
			http_status_code=400,
			indicator_color="red",
		)
		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect

	if settled:
		frappe.local.flags.redirect_location = checkout.success_url(data)
		raise frappe.Redirect

	context.token = request.name
	context.title = data.get("title") or _("Payment")
	context.description = data.get("description")
	context.payer_name = data.get("payer_name")
	context.amount = fmt_money(data.get("amount"), currency=data.get("currency"))
	context.can_save_card = checkout.can_save_card(data)
