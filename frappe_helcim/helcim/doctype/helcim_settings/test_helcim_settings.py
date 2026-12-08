# Copyright (c) 2026, Brian Kenkel and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from payments.utils import get_payment_gateway_controller

from frappe_helcim.core.client import HelcimError, HelcimUnknownOutcome
from frappe_helcim.tests.fakes import FakeHelcim
from frappe_helcim.tests.utils import configure_settings

CLIENT = "frappe_helcim.helcim.doctype.helcim_settings.helcim_settings.HelcimClient"


def raiser(exception):
	def fail(*args, **kwargs):
		raise exception

	return fail


class IntegrationTestHelcimSettings(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		configure_settings()

	def save_with_credential_check(self, **values):
		settings = frappe.get_doc("Helcim Settings")
		settings.update(values)
		settings.save()

	def test_saving_registers_the_payment_gateway(self):
		self.assertTrue(frappe.db.exists("Payment Gateway", "Helcim"))
		# This is how ERPNext finds the controller for a Payment Request.
		self.assertEqual(get_payment_gateway_controller("Helcim").doctype, "Helcim Settings")

	def test_supports_only_helcim_currencies(self):
		settings = frappe.get_doc("Helcim Settings")
		settings.validate_transaction_currency("CAD")
		settings.validate_transaction_currency("USD")
		with self.assertRaises(frappe.ValidationError):
			settings.validate_transaction_currency("EUR")

	def test_saving_checks_the_token_with_helcim(self):
		helcim = FakeHelcim()
		with patch(CLIENT, return_value=helcim) as client:
			self.save_with_credential_check(api_token="new-token")
		client.assert_called_once_with("new-token")
		self.assertEqual(len(helcim.called("connection_test")), 1)

	def test_a_rejected_token_is_not_saved(self):
		for failure in (HelcimError("Unauthorized", status_code=401), HelcimUnknownOutcome("timed out")):
			helcim = FakeHelcim()
			helcim.connection_test = raiser(failure)
			with self.subTest(failure=failure), patch(CLIENT, return_value=helcim):
				with self.assertRaises(frappe.ValidationError):
					self.save_with_credential_check(api_token="bad-token")

	def test_autopay_needs_a_server_ip_address(self):
		with patch(CLIENT, return_value=FakeHelcim()), self.assertRaises(frappe.ValidationError):
			self.save_with_credential_check(enable_autopay=1, server_ip_address="")

	def test_turning_autopay_off_clears_the_invoice_trigger(self):
		with patch(CLIENT, return_value=FakeHelcim()):
			self.save_with_credential_check(enable_autopay=1, autopay_invoices="All Sales Invoices")
			self.save_with_credential_check(enable_autopay=0)
		self.assertFalse(frappe.db.get_single_value("Helcim Settings", "autopay_invoices"))
