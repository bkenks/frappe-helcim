# Copyright (c) 2026, Brian Kenkel and Contributors
# See license.txt

import frappe

from frappe_helcim import customers
from frappe_helcim.tests.utils import HelcimTestCase


def card(card_id: int) -> dict:
	"""A card as Helcim's API lists it."""
	return {
		"id": card_id,
		"cardToken": f"card-token-{card_id}",
		"cardF6L4": "4124939990",
		"cardExpiry": "0128",
	}


class IntegrationTestHelcimCustomer(HelcimTestCase):
	def default_tokens(self, customer) -> list[str]:
		customer.reload()
		return [row.card_token for row in customer.cards if row.is_default]

	# Linking

	def test_a_party_can_have_only_one_helcim_customer(self):
		self.new_customer()
		duplicate = frappe.get_doc(
			{
				"doctype": "Helcim Customer",
				"customer_code": "CST901",
				"helcim_customer_id": "901",
				"party_type": "User",
				"party": "Administrator",
			}
		)
		with self.assertRaises(frappe.ValidationError):
			duplicate.insert()

	def test_a_customer_added_by_hand_is_looked_up_in_helcim(self):
		self.helcim.get_customer_by_code = lambda code: {
			"id": 4242,
			"customerCode": code,
			"contactName": "Pat Payer",
		}
		customer = frappe.get_doc({"doctype": "Helcim Customer", "customer_code": "CST4242"}).insert()
		self.assertEqual(customer.helcim_customer_id, "4242")
		self.assertEqual(customer.contact_name, "Pat Payer")

	def test_a_code_helcim_does_not_know_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({"doctype": "Helcim Customer", "customer_code": "CST0"}).insert()

	def test_payer_is_found_by_email_when_the_reference_has_no_party(self):
		data = frappe._dict(self.details())
		self.assertIsNone(customers.find_customer_for(data))

		created = customers.get_or_create_customer(data, self.helcim)
		self.assertEqual(created.name, "CST501")
		self.assertEqual(customers.find_customer_for(data).name, "CST501")
		# Found, so Helcim is not asked to create a second customer.
		customers.get_or_create_customer(data, self.helcim)
		self.assertEqual(len(self.helcim.called("create_customer")), 1)

	def test_a_payer_without_a_usable_email_cannot_save_a_card(self):
		self.assertFalse(customers.can_identify(frappe._dict(self.details(payer_email="Administrator"))))
		self.assertTrue(customers.can_identify(frappe._dict(self.details())))

	# Cards

	def test_sync_replaces_cards_and_keeps_the_default(self):
		customer = self.new_customer(cards=2)  # cards 10 (default) and 11
		self.helcim.cards = [card(11), card(10), card(12)]

		customers.sync_cards(customer)
		customer.reload()
		self.assertEqual(sorted(row.helcim_card_id for row in customer.cards), ["10", "11", "12"])
		self.assertEqual(self.default_tokens(customer), ["card-token-10"])

	def test_sync_makes_the_card_just_used_the_default(self):
		customer = self.new_customer(cards=2)
		self.helcim.cards = [card(10), card(11)]

		customers.sync_cards(customer, default_token="card-token-11")
		self.assertEqual(self.default_tokens(customer), ["card-token-11"])

	def test_an_only_card_becomes_the_default(self):
		customer = self.new_customer(cards=0)
		self.helcim.cards = [card(30)]

		customers.sync_cards(customer)
		self.assertEqual(self.default_tokens(customer), ["card-token-30"])

	def test_no_card_is_guessed_as_default_when_the_default_is_gone(self):
		customer = self.new_customer(cards=2)
		self.helcim.cards = [card(11), card(12)]

		customers.sync_cards(customer)
		self.assertEqual(self.default_tokens(customer), [])
		self.assertIsNone(customers.get_default_card(customer))

	def test_set_default_card_tells_helcim(self):
		customer = self.new_customer(cards=2)
		customer.set_default_card("11")
		self.assertEqual(self.helcim.called("set_default_card"), [("set_default_card", "900", "11")])
		self.assertEqual(self.default_tokens(customer), ["card-token-11"])

	def test_remove_card_deletes_it_in_helcim(self):
		customer = self.new_customer(cards=2)
		self.helcim.cards = [card(10), card(11)]

		customer.remove_card("11")
		self.assertEqual(self.helcim.called("delete_card"), [("delete_card", "900", "11")])
		customer.reload()
		self.assertEqual([row.helcim_card_id for row in customer.cards], ["10"])

	def test_unknown_card_is_rejected(self):
		customer = self.new_customer(cards=1)
		with self.assertRaises(frappe.ValidationError):
			customer.set_default_card("999")
		self.assertEqual(self.helcim.called("set_default_card"), [])
