# Copyright (c) 2026, Brian Kenkel and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import call_hook_method, get_url
from payments.utils import create_payment_gateway

from frappe_helcim import autopay, checkout, utils
from frappe_helcim.core.client import HelcimClient, HelcimError, HelcimUnknownOutcome


class HelcimSettings(Document):
	"""Helcim's credentials and options, and the controller the payments app calls for the Helcim gateway."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_card_saving: DF.Check
		api_token: DF.Password
		autopay_invoices: DF.Literal["", "Subscription Invoices", "All Sales Invoices"]
		enable_autopay: DF.Check
		server_ip_address: DF.Data | None
	# end: auto-generated types

	supported_currencies = ("CAD", "USD")

	def validate(self):
		if not self.enable_autopay:
			self.autopay_invoices = ""
		elif not self.server_ip_address:
			frappe.throw(_("Server IP Address is required to charge saved cards automatically."))

		if not self.flags.ignore_mandatory:
			self.validate_credentials()

	def on_update(self):
		create_payment_gateway(utils.GATEWAY)
		# ERPNext listens for this and creates the Payment Gateway Account.
		call_hook_method("payment_gateway_enabled", gateway=utils.GATEWAY)

	def validate_credentials(self):
		api_token = self.get_password("api_token", raise_exception=False)
		if not api_token:
			return
		try:
			HelcimClient(api_token).connection_test()
		except HelcimUnknownOutcome:
			frappe.throw(_("Helcim could not be reached to check the API token. Please try again."))
		except HelcimError as exc:
			frappe.throw(_("Helcim rejected the API token: {0}").format(exc))

	# Payment gateway contract, called by the payments app and ERPNext

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. Helcim does not support transactions in currency '{0}'"
				).format(currency)
			)

	def get_payment_url(self, **kwargs):
		"""Return the checkout link for a payment. The amount stays server-side, on the Integration Request."""
		request = checkout.create_request(kwargs)
		return get_url(f"/helcim_checkout?token={request.name}")

	def on_payment_request_submission(self, payment_request):
		"""Return False to stop ERPNext creating a payment link, because a saved card will be charged."""
		return autopay.on_payment_request_submission(payment_request)
