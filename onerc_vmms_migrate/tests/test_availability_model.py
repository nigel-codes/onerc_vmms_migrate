from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from onerc_vmms_migrate import history_load
from onerc_vmms_migrate.availability_model import slot_for


class TestHistoricalAvailability(TestCase):
	def test_old_shifts_are_matched_by_name(self):
		self.assertEqual([slot_for(n) for n in ("Morning", "Afternoon", "Night")], ["morning", "afternoon", "overnight"])
		self.assertIsNone(slot_for("Split shift"))
		self.assertIsNone(slot_for(None))

	def days(self, *children):
		tables = {
			"Shift Type": [{"name": n} for n in ("Morning", "Afternoon", "Night")],
			"Personnel Availability Schedule": [{"name": "PAS-1", "employee": "VOL-1"}],
		}
		made = []
		loader = SimpleNamespace(
			history=SimpleNamespace(rows=tables.get, children=lambda *a: list(children)),
			target=lambda *a, **k: "VOL-1",
			one=lambda dt, row, target, build, name=None: made.append(build(row)),
		)
		db = MagicMock()
		db.exists.side_effect = lambda doctype, name: name
		with patch.object(history_load.frappe, "db", db), patch.object(history_load.frappe, "get_doc") as created:
			history_load.Loader.availability(loader)
		created.assert_not_called()  # never a slot of its own
		return [(d["day"], d["availability_slot"]) for d in made[0]["available_days"]]

	def test_a_night_is_one_offer_on_its_own_day(self):
		got = self.days({"day": "Sunday", "shift_type": "Night"}, {"day": "Sunday", "shift_type": "Night"},
			{"day": "Monday", "shift_type": "Morning"})
		self.assertEqual(got, [("Sunday", "overnight"), ("Monday", "morning")])

	def test_an_unmatched_shift_is_reported(self):
		with self.assertRaises(ValueError):
			self.days({"day": "Monday", "shift_type": "Split shift"})
