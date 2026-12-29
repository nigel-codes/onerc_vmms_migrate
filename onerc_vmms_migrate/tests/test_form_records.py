"""Copying the data capture forms' records: the rules that need no database."""

from collections import Counter
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from onerc_vmms_migrate import form_records as forms


def meta(autoname="", users=(), numbers=()):
	fields = [SimpleNamespace(fieldname=name, fieldtype="Link") for name in users]
	fields += [SimpleNamespace(fieldname=name, fieldtype="Int") for name in numbers]
	return SimpleNamespace(autoname=autoname, fields=fields, get=lambda *_: fields[: len(users)])


def account(**known):
	return SimpleNamespace(find=lambda old: known.get(old) or ("Guest" if old == "Guest" else None))


class TestFormRecords(TestCase):
	def values(self, record, columns, **kwargs):
		lost, absent = Counter(), Counter()
		db = MagicMock()
		db.get_table_columns.return_value = columns
		with patch.object(frappe, "db", db, create=True), patch.object(frappe, "get_meta", return_value=meta(**kwargs)):
			row = forms._values("Form", record, account(old="new@x.org"), lost, absent)
		return row, dict(lost), dict(absent)

	def test_creators_are_shown_under_their_name_here(self):
		row, _, absent = self.values(
			{"name": "1", "owner": "old", "modified_by": "gone", "judge": "gone", "creation": "2026-01-01"},
			["name", "owner", "modified_by", "judge", "creation"], users=("judge",))
		self.assertEqual((row["owner"], row["modified_by"]), ("new@x.org", "Administrator"))
		# The person a record is about is never swapped for Administrator.
		self.assertEqual(row["judge"], "gone")
		self.assertEqual(row["creation"], "2026-01-01")
		self.assertEqual(absent, {"Form.modified_by": 1, "Form.judge": 1})

	def test_a_form_a_visitor_sent_stays_theirs(self):
		self.assertEqual(self.values({"owner": "Guest"}, ["owner"])[0]["owner"], "Guest")

	def test_values_with_no_place_here_are_reported(self):
		row, lost, _ = self.values({"name": "1", "gone": "x", "empty": "", "_assign": "[]", "score": None}, ["name", "score", "_assign"], numbers=("score",))
		self.assertEqual(row, {"name": "1", "score": 0})
		self.assertEqual(lost, {"Form.gone": 1})

	def numbering(self, autoname, names):
		db = MagicMock()
		with patch.object(frappe, "db", db, create=True), patch.object(frappe, "get_meta", return_value=meta(autoname)):
			forms._keep_numbering("Form", names)
		return [call.args[1] for call in db.sql.call_args_list]

	def test_numbering_continues_after_the_highest_old_number(self):
		self.assertEqual(self.numbering("BMA-.#####", ["BMA-00007", "BMA-00023"]), [("BMA-", 23)])

	def test_format_names_share_one_unnamed_counter(self):
		names = ["RRA-2026-00007", "RRA-2026-08860", "RRA-2025-00003"]
		self.assertEqual(self.numbering("format:RRA-{YYYY}-{#####}", names), [("", 8860)])

	def test_awards_wait_for_their_own_move(self):
		self.assertTrue(forms.DEFERRED.match("Volunteer Awards Nomination"))
		self.assertTrue(forms.DEFERRED.match("Volunteer Award Category"))
		self.assertFalse(forms.DEFERRED.match("RPL Nomination"))

	def test_certificate_requests_left_behind_are_counted(self):
		db = MagicMock()
		db.sql.return_value = ()
		captured = {"Service Certificate Request": [{"name": "CSR-1"}, {"name": "CSR-2"}]}
		with (
			patch.object(frappe, "db", db, create=True),
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(forms, "types_here", return_value=[]),
		):
			plan = forms._plan(lambda doctype: iter(captured.get(doctype, ())))
		self.assertEqual(plan["summary"], {"Service Certificate Request: no longer in the forms app, not copied": 2})
		self.assertEqual(plan["todo"], [])

	def test_rows_follow_their_record_in_order(self):
		found = forms._by_parent([
			{"parenttype": "A", "parent": "1", "parentfield": "rows", "idx": 2, "name": "b"},
			{"parenttype": "A", "parent": "1", "parentfield": "rows", "idx": 1, "name": "a"},
		])
		self.assertEqual([row["name"] for row in found[("A", "1", "rows")]], ["a", "b"])
