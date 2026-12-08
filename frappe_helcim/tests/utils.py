import hashlib
import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from frappe_helcim import checkout, utils
from frappe_helcim.tests.fakes import FakeHelcim

PAYER_EMAIL = "helcim-payer@example.com"
SERVER_IP = "203.0.113.10"


class HelcimTestCase(IntegrationTestCase):
	"""Runs against a `FakeHelcim` in place of the API client.

	The payment code commits on purpose, so fixtures are committed in `setUp` and deleted in `tearDown`
	instead of relying on the test transaction being rolled back.
	"""

	def setUp(self):
		super().setUp()
		configure_settings()

		self.helcim = FakeHelcim()
		self.start_patch("frappe_helcim.utils.get_client", return_value=self.helcim)

		# Stands in for the reference document's `on_payment_authorized`.
		self.notified = []
		self.notify = self.start_patch(
			"frappe_helcim.checkout.notify_reference",
			side_effect=lambda data: self.notified.append(data.get("reference_docname")),
		)

		self.reference = frappe.get_doc({"doctype": "ToDo", "description": "Helcim test payment"}).insert()
		self.references = [self.reference.name]
		frappe.db.commit()

	def tearDown(self):
		frappe.db.rollback()
		for name in frappe.get_all(
			"Integration Request", {"integration_request_service": utils.SERVICE}, pluck="name"
		):
			frappe.delete_doc("Integration Request", name, force=True)
		for name in frappe.get_all("Helcim Customer", pluck="name"):
			frappe.delete_doc("Helcim Customer", name, force=True)
		for name in self.references:
			frappe.delete_doc("ToDo", name, force=True)
		frappe.db.commit()
		super().tearDown()

	def start_patch(self, target, **kwargs):
		patcher = patch(target, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def details(self, **overrides) -> dict:
		"""Arguments as ERPNext's Payment Request passes them to `get_payment_url`."""
		details = {
			"amount": 100.0,
			"title": "Test Company",
			"description": "Payment Request for INV-1",
			"reference_doctype": "ToDo",
			"reference_docname": self.reference.name,
			"payer_email": PAYER_EMAIL,
			"payer_name": "Pat Payer",
			"order_id": self.reference.name,
			"currency": "CAD",
			"payment_gateway": "Helcim",
		}
		details.update(overrides)
		return details

	def new_request(self, kind=utils.CHECKOUT, **overrides):
		"""A committed Integration Request. `overrides` change the payment details."""
		request = checkout.create_request(self.details(**overrides), kind)
		frappe.db.commit()
		return request

	def new_reference(self) -> str:
		name = frappe.get_doc({"doctype": "ToDo", "description": "Helcim test payment"}).insert().name
		self.references.append(name)
		frappe.db.commit()
		return name

	def new_customer(self, cards=1, autopay=1, party_type="User", party="Administrator"):
		customer = frappe.get_doc(
			{
				"doctype": "Helcim Customer",
				"customer_code": "CST900",
				"helcim_customer_id": "900",
				"party_type": party_type,
				"party": party,
				"autopay_enabled": autopay,
				"cards": [
					{
						"helcim_card_id": str(10 + index),
						"card_token": f"card-token-{10 + index}",
						"card_f6l4": "4124939990",
						"card_expiry": "0128",
						"is_default": 1 if index == 0 else 0,
					}
					for index in range(cards)
				],
			}
		).insert()
		frappe.db.commit()
		return customer

	def status_of(self, request) -> str:
		return frappe.db.get_value("Integration Request", request.name, "status")


class FakePaymentRequest:
	"""The parts of ERPNext's Payment Request that autopay touches, so these tests run without ERPNext."""

	doctype = "Payment Request"

	def __init__(self, **values):
		self.name = "ACC-PRQ-TEST-00001"
		self.docstatus = 1
		self.payment_request_type = "Inward"
		self.status = "Requested"
		self.payment_gateway = "Helcim"
		self.party_type = "User"
		self.party = "Administrator"
		self.party_name = "Administrator"
		self.grand_total = 100.0
		self.currency = "CAD"
		self.subject = "Payment Request for INV-1"
		self.email_to = "helcim-payer@example.com"
		self.mute_email = 0
		self.flags = frappe._dict()
		self.__dict__.update(values)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def precision(self, fieldname):
		return 2


def configure_settings(**overrides) -> None:
	settings = frappe.get_doc("Helcim Settings")
	settings.update(
		{
			"api_token": "test-token",
			"allow_card_saving": 1,
			"enable_autopay": 1,
			"autopay_invoices": "",
			"server_ip_address": SERVER_IP,
		}
	)
	settings.update(overrides)
	settings.flags.ignore_mandatory = True  # skips the live credential check
	settings.save()


def event_message(transaction: dict, secret: str = "secret-token", nested: bool = False) -> str:
	"""A HelcimPay.js SUCCESS message for a transaction, hashed the way Helcim documents."""
	data = {key: str(value) for key, value in transaction.items()}
	digest = hashlib.sha256((json.dumps(data, separators=(",", ":")) + secret).encode()).hexdigest()
	body = {"data": data, "hash": digest}
	return json.dumps({"status": 200, "data": body} if nested else body)
