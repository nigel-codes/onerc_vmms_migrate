from unittest import TestCase

from onerc_vmms_migrate.profile_catch_up import merge_notes, merge_rows, scalar_change


class TestScalar(TestCase):
	def test_only_what_the_person_changed_and_nobody_changed_here(self):
		for before, now, here, expected in (
			("A", "A", "B", None),  # never changed there
			("A", "B", "B", None),  # already the same
			("A", "B", "A", "change"),
			("A", "B", None, "change"),  # empty here
			("A", "B", "C", "conflict"),
			("A", None, "A", "blank"),
			("A ", "A", "A", None),  # spacing is not a change
			(0, None, 0, None),
		):
			with self.subTest(before=before, now=now, here=here):
				self.assertEqual(scalar_change(before, now, here), expected)


class TestNotes(TestCase):
	def test_new_notes_join_the_ones_here_once(self):
		self.assertEqual(merge_notes('[{"field": "a"}]', '[{"field": "a"}, {"field": "b"}]', '[{"field": "c"}]'),
			'[{"field": "c"}, {"field": "b"}]')
		self.assertIsNone(merge_notes(None, '[{"field": "b"}]', '[{"field": "b"}]'))
		self.assertIsNone(merge_notes('[{"field": "a"}]', None, None))


class TestRows(TestCase):
	def school(self, name, level="degree", **more):
		return {"institution": name, "level": level, **more}

	def test_a_new_row_is_added_and_a_row_made_here_stays(self):
		a, b, mine = self.school("A"), self.school("B"), self.school("Mine")
		result = merge_rows([a], [a, b], [a, mine])
		self.assertEqual(result, {"edit": [], "add": [b], "remove": [], "conflicts": 0})

	def test_a_changed_row_is_edited_in_place_so_its_file_stays(self):
		old, new = self.school("A"), self.school("A", "diploma")
		result = merge_rows([old], [new], [{**old, "attachment": "/private/files/x.pdf"}])
		self.assertEqual(result["edit"], [(0, new)])
		self.assertEqual((result["add"], result["remove"]), ([], []))

	def test_a_row_removed_there_goes_only_while_it_is_as_imported(self):
		a, b = self.school("A"), self.school("B", "diploma")
		self.assertEqual(merge_rows([a, b], [a], [a, b])["remove"], [1])
		edited = merge_rows([a, b], [a], [a, self.school("B edited here", "phd")])
		self.assertEqual((edited["remove"], edited["conflicts"]), ([], 1))

	def test_both_sites_changed_the_same_row(self):
		result = merge_rows([self.school("A")], [self.school("A", "diploma")], [self.school("A", "phd")])
		self.assertEqual(result, {"edit": [], "add": [], "remove": [], "conflicts": 1})

	def test_a_row_already_brought_over_is_not_added_again(self):
		a, b = self.school("A"), self.school("B")
		self.assertEqual(merge_rows([a], [a, b], [a, b]), {"edit": [], "add": [], "remove": [], "conflicts": 0})

	def test_an_edit_already_brought_over_is_not_called_a_conflict(self):
		old, new = self.school("A"), self.school("A", "diploma")
		self.assertEqual(merge_rows([old], [new], [new]), {"edit": [], "add": [], "remove": [], "conflicts": 0})

	def test_an_emptied_or_unchanged_list_does_nothing(self):
		a, b = self.school("A"), self.school("B")
		for now in ([], [a, b], [b, a]):
			self.assertEqual(merge_rows([a, b], now, [a, b]), {"edit": [], "add": [], "remove": [], "conflicts": 0})
