"""What the old site did since for people already imported: the two rules that
decide what may change here. Writing is rehearsed on a clone, rolled back."""

import datetime
from unittest import TestCase

from onerc_vmms_migrate.people_catch_up import application_change, membership_change

DAY = datetime.date


class TestApplicationRule(TestCase):
	def test_an_old_decision_settles_what_was_waiting(self):
		for now in ("Draft", "Submitted", "In Review"):
			for old in ("Approved", "Rejected", "Withdrawn"):
				self.assertEqual(application_change(now, old, {"Draft"}, False), "change")

	def test_a_decision_made_here_is_never_replaced(self):
		self.assertEqual(application_change("Rejected", "Approved", {"Draft"}, True), "conflict")
		self.assertEqual(application_change("In Review", "Approved", {"In Review"}, True), "conflict")

	def test_an_imported_decision_the_old_site_reversed_follows_it(self):
		self.assertEqual(application_change("Rejected", "Approved", {"Rejected"}, False), "change")
		self.assertEqual(application_change("Rejected", "Approved", {"Draft"}, False), "conflict")

	def test_waiting_only_moves_forward(self):
		self.assertEqual(application_change("Draft", "In Review", {"Draft"}, False), "change")
		self.assertIsNone(application_change("In Review", "Draft", {"Draft"}, False))
		self.assertIsNone(application_change("Approved", "Draft", {"Draft"}, False))
		self.assertIsNone(application_change("Approved", "Approved", {"Draft"}, False))


class TestMembershipRule(TestCase):
	def rule(self, now, old, before=(), here=False, now_to=None, old_to=None):
		return membership_change({"status": now, "valid_to": now_to}, {"status": old, "valid_to": old_to}, set(before), here)

	def test_a_membership_approved_there_since(self):
		self.assertEqual(self.rule("Awaiting Payment", "Active", old_to=DAY(2027, 12, 1)), "change")
		self.assertEqual(self.rule("Awaiting Approval", "Active", here=True, old_to=DAY(2027, 12, 1)), "conflict")

	def test_paid_there_while_waiting(self):
		self.assertEqual(self.rule("Awaiting Payment", "Awaiting Approval"), "change")
		self.assertIsNone(self.rule("Awaiting Approval", "Awaiting Payment"))

	def test_only_a_later_end_date_is_a_renewal(self):
		early, late = DAY(2026, 12, 1), DAY(2027, 12, 1)
		self.assertEqual(self.rule("Expired", "Active", ["Active", "Expired"], now_to=early, old_to=late), "change")
		self.assertIsNone(self.rule("Active", "Expired", ["Active"], now_to=early, old_to=early))
		self.assertIsNone(self.rule("Active", "Active", ["Active"], now_to=late, old_to=early))

	def test_a_life_membership_keeps_no_end_date(self):
		self.assertIsNone(self.rule("Active", "Active", ["Active"], now_to=None, old_to=DAY(2125, 1, 1)))

	def test_cancelled_there(self):
		self.assertEqual(self.rule("Active", "Cancelled", ["Active"], now_to=DAY(2027, 1, 1)), "change")
		self.assertEqual(self.rule("Active", "Cancelled", ["Draft"], now_to=DAY(2027, 1, 1)), "conflict")
