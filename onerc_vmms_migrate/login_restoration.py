"""The old site's current password, on a login that already exists here.

People keep changing their passwords on the old site until the switch, so a
later capture is right and the copy taken earlier is stale (user decision, 27
December 2026). It applies to the live people import only, from the capture and
session in progress. System Managers of this site keep the password they have.
Reports and audit rows contain no password material.
"""

import hmac
from functools import partial

import frappe

from onerc_vmms_migrate import batches

SAME, UPDATED, KEPT, DIFFERENT = "same", "updated", "kept", "different"


def follow_source(ctx, login):
	"""What happened to the password: SAME, UPDATED, KEPT (a System Manager's
	own) or DIFFERENT, when this run may not change it."""
	if not ctx["conf"].get("preserve_passwords") or not login.get("password_hash"):
		return SAME
	rows = frappe.db.sql(
		"SELECT password FROM __Auth WHERE doctype='User' AND name=%s AND fieldname='password' AND encrypted=0",
		(login["email"],),
	)
	if rows and hmac.compare_digest(str(rows[0][0]), login["password_hash"]):
		return SAME
	if not _live_people_import(ctx) or not _captured(ctx, login):
		return DIFFERENT
	if login["email"] in ("Administrator", "Guest") or frappe.db.exists(
		"Has Role", {"parenttype": "User", "parent": login["email"], "role": "System Manager"}
	):
		ctx["warnings"].append(f"login {login['email']} is a System Manager here; its password was kept")
		ctx.setdefault("passwords_kept", []).append(login["email"])
		return KEPT
	_update(ctx, login)
	return UPDATED


def _live_people_import(ctx):
	if not frappe.flags.vmms_migration_import:
		return False
	source = getattr(ctx.get("source"), "data", {}).get("source", {})
	value = batches.checkpoint() or {}
	return not any(
		(
			value.get("scope") != "people",
			value.get("mode") != "import",
			value.get("status") != "ready",
			value.get("phase") not in ("people", "accounts"),
			value.get("run_id") != ctx["run_id"],
			not source.get("source_id"),
			value.get("source_id") != source.get("source_id"),
			value.get("capture_id") != source.get("snapshot_id"),
			ctx["conf"].get("browser_capture") != source.get("snapshot_id"),
			not source.get("logins", {}).get("included"),
		)
	)


def _captured(ctx, login):
	captured = ctx["source"].data.get("password_hashes", {}).get(login.get("source_name"))
	return bool(captured) and hmac.compare_digest(captured, login["password_hash"])


def _update(ctx, login):
	value = batches.checkpoint()
	frappe.db.sql(
		"INSERT INTO __Auth (doctype, name, fieldname, `password`, encrypted) "
		"VALUES ('User', %s, 'password', %s, 0) "
		"ON DUPLICATE KEY UPDATE `password`=VALUES(`password`), encrypted=0",
		(login["email"], login["password_hash"]),
	)
	event = {
		"user": login["email"],
		"source_user": login["source_name"],
		"capture_id": value["capture_id"],
		"run_id": value["run_id"],
		"action": "updated to the old site's current password",
		"actor": frappe.session.user,
	}
	audit = frappe.get_doc(
		{
			"doctype": "Activity Log",
			"user": frappe.session.user,
			"subject": "Migration password update from capture " + value["capture_id"],
			"reference_doctype": "User",
			"reference_name": login["email"],
			"operation": "",
			"status": "Success",
		}
	).insert(ignore_permissions=True)
	ctx.setdefault("password_restorations", []).append(event)
	# No commit: the credential, native audit and person ledger roll back
	# together if any later field on this person fails validation.
	frappe.db.after_commit.add(partial(_expire_sessions, login["email"], audit.name))


def _expire_sessions(user, audit_name):
	# Savepoint rollback can retain a batch after-commit callback. Only the
	# committed audit row authorises cleanup for that person's restored login.
	try:
		if not frappe.db.exists("Activity Log", audit_name):
			return
		from frappe.sessions import clear_sessions

		clear_sessions(user=user, keep_current=True, force=True)
	except Exception:
		# Cleanup outages cannot turn a committed page into a false import failure.
		try:
			frappe.log_error(
				title="Migration login session cleanup needs review",
				message="Password update committed; review session cleanup for Activity Log "
				+ audit_name,
			)
		except Exception:
			# The committed Activity Log remains the audit if logging is unavailable.
			pass
