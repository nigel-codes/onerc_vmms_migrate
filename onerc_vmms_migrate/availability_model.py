"""Which of this site's availability slots an old shift means."""

SLOTS = {"morning": "morning", "afternoon": "afternoon", "evening": "evening", "night": "overnight", "overnight": "overnight"}


def slot_for(shift):
	"""The key of the matching slot, or None when the shift's name matches none.

	The old Night ran to seven the next morning. It is one offer, on the day it
	started, so nothing is recorded for the day after.
	"""
	return SLOTS.get(str(shift or "").strip().lower())
