"""What the old site changed for people who were already imported.

The people import never touches a person twice, so a capture taken later leaves
three things behind for somebody who is already here: a volunteer record the old
site made when it accepted them, memberships they took since, and decisions the
old site made on an application or membership that came across still waiting.
This brings those in from the selected capture, with the import's own rules for
a person, a volunteer and a membership (user decision, 27 December 2026).

What somebody decided or paid for on this site is never replaced: it is listed
instead. Neither is a profile, a branch or a volunteer's own details. Branch and
status differences are listed so they can be made by hand.
"""

import json
from collections import Counter, defaultdict
from types import SimpleNamespace

import frappe
from frappe.utils import getdate, now_datetime

LEDGER = "Legacy Migration Record"
ARCHIVE = "Legacy VMMS Document"
APPLICATION = "VMMS Volunteer Application"
MEMBERSHIP = "VMMS Membership"
WAITING = ("Draft", "Submitted", "In Review")
WAITING_MEMBERSHIP = ("Draft", "Awaiting Payment", "Awaiting Approval")
LISTED = 500


# --- the two rules --------------------------------------------------------


def application_change(now, old, before, decided_here):
	"""("change" | "conflict" | None) for one imported application.

	now: the state here. old: the old site's state today. before: the states
	the old site had when it was imported."""
	if old == now:
		return None
	if old in WAITING:
		# Only forward: Draft here, sent in or on hold there. An application
		# already in this site's review is further along than either.
		return "change" if now == "Draft" and not decided_here else None
	if decided_here:
		return "conflict"
	return "change" if now in WAITING or now in before else "conflict"


def membership_change(now, old, before, decided_here):
	"""The same for a membership. now and old are {status, valid_to}."""
	if old["status"] in WAITING_MEMBERSHIP:
		if now["status"] not in WAITING_MEMBERSHIP or decided_here:
			return None
		forward = WAITING_MEMBERSHIP.index(old["status"]) > WAITING_MEMBERSHIP.index(now["status"])
		return "change" if forward else None
	if now["status"] in ("Active", "Expired") and old["status"] in ("Active", "Expired"):
		# Time passing is not a change: this site expires memberships itself.
		# A renewal that moved the end date is. A life membership has no end.
		if not now["valid_to"] or not old["valid_to"] or getdate(old["valid_to"]) <= getdate(now["valid_to"]):
			return None
	elif now["status"] == old["status"]:
		return None
	if decided_here:
		return "conflict"
	return "change" if now["status"] in WAITING_MEMBERSHIP or now["status"] in before else "conflict"


# --- plan -----------------------------------------------------------------


def plan() -> dict:
	from onerc_vmms_migrate import batches, workspace
	from onerc_vmms_migrate.extract import enrich
	from onerc_vmms_migrate.people_run import core_records
	from onerc_vmms_migrate.source import Source

	conf = workspace.config()
	if not conf.get("browser_capture"):
		return {"summary": {"error": "No capture is selected."}, "details": {}, "todo": []}
	with Source(conf) as source:
		snapshot = source.data
		enrich(snapshot)
		bundles = batches.build(snapshot, conf)["bundles"]
		known = _known()
		unrecorded = _unrecorded_applications(known)
		todo, counts, listed = [], Counter(), defaultdict(list)
		for bundle in bundles:
			person = _person(bundle, known)
			if not person:
				counts["people not imported yet (the people import brings them)"] += 1
				continue
			item = _changes(bundle, person, known, snapshot, counts, listed)
			if not item:
				continue
			if bundle["errors"]:
				counts["held: needs identity or mapping review"] += 1
				listed["held"].append({"person": person["profile"], "why": "; ".join(map(str, bundle["errors"]))[:300]})
				continue
			for kind, number in item.pop("counts").items():
				counts[kind] += number
			item["records"] = core_records(snapshot, bundle)
			todo.append(item)
		origin = dict(snapshot["source"])
	return {
		"summary": {"people_with_changes": len(todo),
			"applications the history import made, to record as theirs": len(unrecorded), **dict(sorted(counts.items()))},
		"details": {
			"examples": [{"person": i["person"]["profile"], "volunteer": i["volunteer"],
				"new_memberships": i["memberships"], "applications": [a["name"] for a in i["applications"]],
				"changed_memberships": [m["name"] for m in i["membership_changes"]]} for i in todo[:LISTED]],
			**{kind: rows[:LISTED] for kind, rows in listed.items()},
		},
		"todo": todo,
		"unrecorded": unrecorded,
		"source": origin,
	}


def _known() -> SimpleNamespace:
	ledger, people, by_source = {}, {}, {}
	for row in frappe.db.sql(f"""select person_key, source_doctype, source_name, target_doctype, target_name
		from `tab{LEDGER}`""", as_dict=True):
		key = (row.source_doctype, str(row.source_name))
		ledger[(*key, row.target_doctype)] = row.target_name
		if row.source_doctype == "Person" and row.target_doctype == "Red Profile":
			people[row.source_name] = row.target_name
		elif row.person_key and not row.person_key.startswith("account:"):
			by_source.setdefault(key, row.person_key)

	def table(sql):
		return {row.name: row for row in frappe.db.sql(sql, as_dict=True)}

	legacy = "legacy_source_decision" if frappe.get_meta("VMMS Approval Decision").has_field("legacy_source_decision") else "0"
	decided = {(row[0], row[1]) for row in frappe.db.sql(f"""select distinct parenttype, parent
		from `tabVMMS Approval Decision` where ifnull({legacy}, 0) = 0""")}
	return SimpleNamespace(
		ledger=ledger, people=people, by_source=by_source, decided=decided,
		volunteers={row.red_profile: row for row in table(
			"select name, red_profile, status, home_geo_node from `tabVMMS Volunteer`").values()},
		applications=table(f"select name, approval_state, volunteer from `tab{APPLICATION}`"),
		memberships=table(f"""select name, membership_status, approval_state, valid_to, payment_transaction,
			accounting_status, proof_verified_on from `tab{MEMBERSHIP}`"""),
	)


def _unrecorded_applications(known) -> list[dict]:
	"""Applications people sent after their own import came in with the history,
	which leaves only an archive row. Every repair, and saving an old decision,
	looks for a migration record: give them one, and use them here as theirs."""
	keys = {profile: key for key, profile in known.people.items()}
	recorded = {target for (_dt, _name, target_dt), target in known.ledger.items() if target_dt == APPLICATION}
	found = {}
	for row in frappe.db.sql(f"""select l.source_name, l.source_hash, l.target_name, a.red_profile
		from `tab{ARCHIVE}` l join `tab{APPLICATION}` a on a.name = l.target_name
		where l.source_doctype = 'Job Applicant' and l.conversion_status = 'Converted' and l.target_doctype = %s
		order by l.creation""", (APPLICATION,), as_dict=True):
		key = ("Job Applicant", str(row.source_name), APPLICATION)
		if key in known.ledger or row.target_name in recorded or row.red_profile not in keys:
			continue
		found[key] = {"source_name": row.source_name, "source_hash": row.source_hash,
			"target_name": row.target_name, "person_key": keys[row.red_profile]}
	known.ledger.update({key: row["target_name"] for key, row in found.items()})
	return list(found.values())


def _person(bundle, known):
	key = bundle["key"]
	if key not in known.people:
		# An email is mutable; an old record number is not.
		key = next((known.by_source[(dt, str(name))] for dt, name in bundle["sources"]
			if known.by_source.get((dt, str(name))) in known.people), None)
	return {"key": key, "profile": known.people[key]} if key else None


def _changes(bundle, person, known, snapshot, counts, listed):
	item = {"bundle": bundle, "person": person, "volunteer": None, "application": None, "member": False,
		"memberships": [], "applications": [], "membership_changes": [], "counts": Counter()}
	found = item["counts"]
	here = known.volunteers.get(person["profile"])
	data = bundle["volunteer"]
	taken = None

	if data and ("Employee", str(data["source_name"]), "VMMS Volunteer") not in known.ledger:
		origin = bundle["application"]
		if origin["source_doctype"] == "Job Applicant":
			taken = known.ledger.get(("Job Applicant", str(origin["source_name"]), APPLICATION))
		state = known.applications.get(taken) if taken else None
		if here:
			item["volunteer"] = "link"
			found["volunteers already made here: old number linked"] += 1
			if here.name != data["source_name"]:
				listed["volunteer_number_differs"].append({"volunteer": here.name, "old_number": data["source_name"]})
		elif state and state.approval_state not in (*WAITING, "Approved") and (APPLICATION, taken) in known.decided:
			counts["decided differently here (listed, not changed)"] += 1
			listed["conflicts"].append({"record": f"{APPLICATION} {taken}", "here": state.approval_state,
				"old_site": f"accepted, volunteer {data['source_name']}"})
			return None
		else:
			item["volunteer"] = "make"
			item["application"] = taken
			found["volunteers to add under their old number"] += 1
	elif data and here:
		if data["status"] in ("Suspended", "Exited") and data["status"] != here.status or (
			data["home_geo_node"] != here.home_geo_node):
			counts["volunteer branch or status differs (listed, not changed)"] += 1
			listed["volunteer_details_differ"].append({"volunteer": here.name,
				"here": f"{here.status}, {here.home_geo_node}", "old_site": f"{data['status']}, {data['home_geo_node']}"})

	for dt, name in bundle["sources"]:
		target = known.ledger.get((dt, str(name), APPLICATION)) if dt == "Job Applicant" else None
		current = known.applications.get(target)
		if not current or (target == taken and item["volunteer"] == "make"):
			continue
		from onerc_vmms_migrate.history_model import application_state

		row = snapshot["applicants"].get(name)
		if not row:
			continue
		state = application_state(row)
		if state == current.approval_state:
			continue
		if current.approval_state == "Approved" and current.volunteer:
			verdict = "conflict" if state not in WAITING else None
		else:
			verdict = application_change(current.approval_state, state,
				_before(snapshot, dt, name, application_state), (APPLICATION, target) in known.decided)
		if verdict == "change":
			found[f"applications: {current.approval_state} to {state}"] += 1
			item["applications"].append({"name": target, "state": state, "row": row})
		elif verdict == "conflict":
			counts["decided differently here (listed, not changed)"] += 1
			listed["conflicts"].append({"record": f"{APPLICATION} {target}", "here": current.approval_state, "old_site": state})

	if bundle.get("member"):
		item["member"] = any(("VM Member", str(n), "VMMS Member") not in known.ledger for n in bundle["member"]["source_names"])
	for row in bundle["memberships"]:
		target = known.ledger.get(("VM Membership", str(row["source_name"]), MEMBERSHIP))
		if not target:
			item["memberships"].append(row["source_name"])
			found[f"memberships to add: {row['membership_status']}"] += 1
			continue
		current = known.memberships.get(target)
		if not current:
			continue
		decided = bool((MEMBERSHIP, target) in known.decided or current.payment_transaction
			or current.proof_verified_on or current.accounting_status == "Posted")
		now = {"status": current.membership_status, "valid_to": current.valid_to}
		old = {"status": row["membership_status"], "valid_to": row["valid_to"]}
		if now == old:
			continue
		verdict = membership_change(now, old, _before(snapshot, "VM Membership", row["source_name"], _membership_status), decided)
		if verdict == "change":
			found[f"memberships: {now['status']} to {old['status']}" + (" (renewed)" if now["status"] == old["status"] else "")] += 1
			item["membership_changes"].append({"name": target, "row": row})
		elif verdict == "conflict":
			counts["decided differently here (listed, not changed)"] += 1
			listed["conflicts"].append({"record": f"{MEMBERSHIP} {target}", "here": now["status"], "old_site": old["status"]})
	changed = item["volunteer"] or item["applications"] or item["member"] or item["memberships"] or item["membership_changes"]
	return item if changed else None


def _membership_status(row):
	from onerc_vmms_migrate.history_model import membership_state

	return membership_state(row, bool(row.get("paid")))[0]


def _before(snapshot, doctype, name, state) -> set:
	"""The states every archived version of one old record had."""
	from onerc_vmms_migrate.historical import archive_id

	origin = snapshot["source"]
	record = archive_id(str(origin.get("source_id") or origin["db_name"]), doctype, str(name))
	states = set()
	for (payload,) in frappe.db.sql(f"select source_payload from `tab{ARCHIVE}` where record_id = %s", (record,)):
		data = json.loads(payload)
		try:
			states.add(state(data.get("record", data)))
		except ValueError:
			continue
	return states | ({"Expired"} if "Active" in states else set())


# --- apply ----------------------------------------------------------------


def apply(plan, progress, quiet) -> dict:
	from onerc_vmms_migrate.post_import_repairs import PAGE, _account_here, _commit_page, _run_id

	account, run_id = _account_here(), _run_id("people-updates")
	done, failed, renumbered = Counter(), [], []
	for row in plan.get("unrecorded", ()):
		frappe.get_doc({"doctype": LEDGER, "source_doctype": "Job Applicant", "target_doctype": APPLICATION,
			"outcome": "created", "run_id": run_id, "migrated_on": now_datetime(), **row}).insert(ignore_permissions=True)
		done["applications_recorded"] += 1
	if plan.get("unrecorded"):
		_commit_page(quiet)
	for position, item in enumerate(plan["todo"], start=1):
		frappe.db.savepoint("people_update")
		trusted = frappe.flags.vmms_migration_import
		try:
			# Old records written with the import's rules, as the import writes them.
			frappe.flags.vmms_migration_import = True
			result = _one(item, {"source": plan["source"]}, account, run_id)
		except Exception as error:
			frappe.db.rollback(save_point="people_update")
			failed.append({"person": item["person"]["profile"], "why": frappe.utils.strip_html(str(error))[:300]})
		else:
			done.update(result["done"])
			renumbered += result["renumbered"]
		finally:
			frappe.flags.vmms_migration_import = trusted
		if position % PAGE == 0:
			_commit_page(quiet)
			progress(position, len(plan["todo"]))
	return {**dict(done), "renumbered": renumbered, "failed": failed}


def _one(item, snapshot, account, run_id) -> dict:
	from vmmsx.cards.services import token
	from vmmsx.member.services import member as member_service
	from vmmsx.volunteer.services import volunteer as volunteer_service

	from onerc_vmms_migrate import historical, load

	bundle, profile, done = item["bundle"], item["person"]["profile"], Counter()
	applicants = {r["record"]["name"]: r["record"] for r in item["records"] if r["doctype"] == "Job Applicant"}
	ctx = {"bundle": bundle, "source": SimpleNamespace(data={"applicants": applicants}), "ledger": [], "warnings": [],
		"run_id": run_id, "existing_application": item["application"]}
	historical.archive(snapshot, run_id, records=item["records"])

	volunteer = None
	if item["volunteer"] == "make":
		volunteer = load._volunteer(ctx, profile)
		done["volunteers_added"] += 1
		if item["application"]:
			row = applicants.get(bundle["application"]["source_name"]) or {}
			_settle(APPLICATION, item["application"], _edited(row, account))
			_add_decisions(item["application"], row)
	elif item["volunteer"] == "link":
		volunteer = frappe.db.get_value("VMMS Volunteer", {"red_profile": profile})
		load._ledger(ctx, "Employee", bundle["volunteer"]["source_name"], "VMMS Volunteer", volunteer, "adopted")
		done["old_numbers_linked"] += 1

	for change in item["applications"]:
		values = {"approval_state": change["state"], **_edited(change["row"], account)}
		if change["state"] == "Approved":
			# The next repair makes the volunteer, as it does for the others
			# the old site accepted without one.
			values["legacy_orphan_application"] = 1
		_settle(APPLICATION, change["name"], values, clear=change["state"] not in WAITING)
		_add_decisions(change["name"], change["row"])
		done["applications_updated"] += 1

	member = None
	if item["member"] or item["memberships"]:
		wanted = set(item["memberships"])
		ctx["bundle"] = {**bundle, "memberships": [r for r in bundle["memberships"] if r["source_name"] in wanted]}
		member = load._member(ctx, profile)
		done["memberships_added"] += len(wanted)
	for change in item["membership_changes"]:
		row = change["row"]
		values = {field: row[field] for field in ("membership_status", "approval_state", "valid_from", "valid_to",
			"paid_on", "payment_receipt", "legacy_status")}
		values.update(legacy_paid=row.get("paid"), modified=row.get("modified"))
		_settle(MEMBERSHIP, change["name"], {k: v for k, v in values.items() if v is not None},
			clear=row["membership_status"] not in WAITING_MEMBERSHIP)
		member = member or frappe.db.get_value(MEMBERSHIP, change["name"], "member")
		done["memberships_updated"] += 1

	_write_ledger(ctx, item["person"]["key"], run_id)
	for row in ctx["ledger"]:
		historical.mark(snapshot, row["source_doctype"], row["source_name"], row["target_doctype"], row["target_name"], run_id)
	if item["application"]:
		historical.mark(snapshot, "Job Applicant", bundle["application"]["source_name"], APPLICATION, item["application"], run_id)

	if volunteer:
		volunteer_service.refresh(volunteer)
		token.ensure(frappe.get_doc("VMMS Volunteer", volunteer))
	if member:
		member_service.refresh(member)
		for name in frappe.get_all(MEMBERSHIP, {"member": member, "membership_status": "Active"}, pluck="name"):
			token.ensure(frappe.get_doc(MEMBERSHIP, name))
	return {"done": done, "renumbered": ctx.get("renumbered", [])}


def _write_ledger(ctx, person_key, run_id):
	for row in ctx["ledger"]:
		target = frappe.db.get_value(LEDGER, {"source_doctype": row["source_doctype"], "source_name": row["source_name"],
			"target_doctype": row["target_doctype"]}, "target_name")
		if target and target != row["target_name"]:
			raise ValueError("An existing source mapping points to a different destination record; it was not overwritten.")
		if not target:
			frappe.get_doc({"doctype": LEDGER, "person_key": person_key, "source_hash": ctx["bundle"]["source_hash"],
				"source_evidence_hash": ctx["bundle"].get("source_evidence_hash"), "run_id": run_id,
				"migrated_on": now_datetime(), **row}).insert(ignore_permissions=True)


def _edited(row, account) -> dict:
	"""Who made the old site's last change, and when."""
	return {"modified": row["modified"], "modified_by": account(row.get("modified_by"))} if row.get("modified") else {}


def _settle(doctype, name, values, clear=True):
	"""Record what the old site decided, and take it off its reviewers' lists.
	Written directly: closing an assignment through Frappe notifies people."""
	if clear:
		values = {**values, "approval_stage": "", "approval_stage_entered_on": None, "_assign": None}
		frappe.db.sql("""update tabToDo set status = 'Cancelled' where reference_type = %s and reference_name = %s
			and status in ('Open', 'Overdue')""", (doctype, name))
	if values:
		frappe.db.set_value(doctype, name, values, update_modified=False)
	frappe.clear_document_cache(doctype, name)


def _add_decisions(name, row):
	from onerc_vmms_migrate.people_applications import decisions

	present = frappe.get_all("VMMS Approval Decision", {"parent": name, "parenttype": APPLICATION}, pluck="reason")
	for decision in decisions(row):
		if decision["reason"] not in present:
			frappe.get_doc({"doctype": "VMMS Approval Decision", "parent": name, "parenttype": APPLICATION,
				"parentfield": "approval_decisions", "idx": len(present) + 1, **decision}).db_insert()
			present.append(decision["reason"])
