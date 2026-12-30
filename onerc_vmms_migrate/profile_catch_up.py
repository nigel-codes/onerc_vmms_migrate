"""What people changed on their old account after we imported them.

The people import never touches a person twice, so an address, a phone number or
a diploma somebody added on the old site later is missing here (user decision,
30 December 2026). Each field is compared three ways: the old record as it was
when it was imported, the old record now, and this site now. Both old versions
go through the import's own rules, so only what the person changed counts.

A value is replaced only while this site still holds what was imported. What
was changed here since is kept and listed. A value the old site has now blank
is kept too. Rows of a list are compared one by one: a changed row is edited in
place, so its attachment stays, and a row added here is never removed.
"""

import json
import re
from collections import Counter, defaultdict

import frappe

LEDGER = "Legacy Migration Record"
ARCHIVE = "Legacy VMMS Document"
GROUPS = {"User": "users", "Employee": "employees", "Job Applicant": "applicants", "VM Member": "members"}
NOISE = {"modified", "modified_by", "last_login", "last_active", "last_ip", "idx", "_user_tags", "_comments", "_assign",
	"_liked_by", "status", "docstatus", "roles", "role_profile_name", "user_type", "creation", "owner"}
ROW_NOISE = {"name", "creation", "modified", "modified_by", "owner", "parent", "idx", "docstatus", "parenttype",
	"parentfield", "doctype"}
# One place, written together: half an old address and half a new one is neither.
RESIDENCE = ("vmms_residence_county", "vmms_residence_sub_county")
RESIDENCE_SET = (*RESIDENCE, "home_geo_node", "residency_type")
REVIEW = "data_review_values"
IGNORED = {"legacy_email_placeholder", "email", REVIEW}
LISTED = 500


# --- the rules ------------------------------------------------------------


def norm(value) -> str:
	return "" if value in (None, "", 0, 0.0, "0") else re.sub(r"\s+", " ", str(value)).strip()


def scalar_change(before, now, here) -> str | None:
	"""("change" | "conflict" | "blank" | None) for one value."""
	if norm(before) == norm(now) or norm(here) == norm(now):
		return None
	if not norm(now):
		return "blank"
	return "change" if norm(here) in ("", norm(before)) else "conflict"


def merge_notes(before, now, here) -> str | None:
	"""The import's own notes on values it could not carry as they are. The new
	ones join those already here: saving a date the old site had the wrong way
	round is allowed only where its note is."""
	old, new, mine = (json.loads(v) if v else [] for v in (before, now, here))
	added = [row for row in new if row not in old and row not in mine]
	return json.dumps(mine + added, ensure_ascii=False, sort_keys=True, default=str) if added else None


def _columns(*lists) -> list[str]:
	return sorted({c for rows in lists for row in rows for c in row if not c.startswith("_")})


def _signature(row, columns) -> tuple:
	return tuple(norm(row.get(c)) for c in columns)


def merge_rows(before, now, here) -> dict:
	"""What to do with one list: {"edit": [(index here, row)], "add": [rows],
	"remove": [indexes here], "conflicts": n}. Rows are dicts."""
	columns = _columns(before, now)
	old, new, mine = ([_signature(r, columns) for r in rows] for rows in (before, now, here))
	result = {"edit": [], "add": [], "remove": [], "conflicts": 0}
	if not now or Counter(old) == Counter(new):
		return result
	left, gone = Counter(old), []
	added = []
	for position, signature in enumerate(new):
		if left[signature]:
			left[signature] -= 1
		else:
			added.append(position)
	for position, signature in enumerate(old):
		if left[signature]:
			left[signature] -= 1
			gone.append(position)
	taken = set()

	def find(signature):
		for index, candidate in enumerate(mine):
			if candidate == signature and index not in taken:
				return index

	added = [p for p in added if (index := find(new[p])) is None or taken.add(index)]
	for position in gone:
		index = find(old[position])
		# The added row sharing the most values with this one is its new text.
		def shared(p, position=position):
			return sum(bool(a) and a == b for a, b in zip(old[position], new[p], strict=True))
		successor = max(added, key=shared, default=None)
		if successor is not None and not shared(successor):
			successor = None
		if index is None:
			# Edited or removed here: leave this site's row, and do not add the
			# old site's text of the same row beside it.
			result["conflicts"] += 1
			if successor is not None:
				added.remove(successor)
			continue
		taken.add(index)
		if successor is None:
			result["remove"].append(index)
		else:
			added.remove(successor)
			result["edit"].append((index, now[successor]))
	result["add"] = [now[p] for p in added]
	if not Counter(new) - Counter(mine) and not Counter(mine) - Counter(new) - Counter(old):
		# The list here is the old site's, brought over before.
		result["conflicts"] = 0
	return result


# --- plan -----------------------------------------------------------------


def plan() -> dict:
	from onerc_vmms_migrate import workspace
	from onerc_vmms_migrate.extract import enrich
	from onerc_vmms_migrate.source import Source

	conf = workspace.config()
	if not conf.get("browser_capture"):
		return {"summary": {"error": "No capture is selected."}, "details": {}, "todo": []}
	with Source(conf) as source:
		snapshot = source.data
		enrich(snapshot)
	changed = _changed(snapshot)
	before = _build(snapshot, changed, "before", conf)
	now = _build(snapshot, changed, "now", conf)
	counts, fields, todo, listed = Counter(), Counter(), [], defaultdict(list)
	for key, person in changed.items():
		if key not in before or key not in now:
			counts["held: the old record can no longer be read as one person"] += 1
			listed["held"].append({"person": person["profile"], "why": "no longer one person on the old site"})
			continue
		item = _person(key, person, before[key], now[key], counts, fields, listed)
		if item:
			todo.append(item)
	return {
		"summary": {"people_with_changes": len(todo), **dict(sorted(counts.items())),
			"fields": dict(fields.most_common())},
		"details": {"examples": [{"person": i["profile"], "fields": sorted([*i["values"], *i["lists"]])}
			for i in todo[:LISTED]], **{kind: rows[:LISTED] for kind, rows in listed.items()}},
		"todo": todo,
		"files": {url: snapshot.get("all_file_manifest", {}).get(url) or {} for i in todo for url in i["urls"]},
		"conf": conf,
	}


def _changed(snapshot) -> dict:
	"""Imported people whose old records differ from the version imported."""
	people, sources = {}, defaultdict(set)
	for row in frappe.db.sql(f"""select person_key, source_doctype, source_name, target_doctype, target_name, run_id
		from `tab{LEDGER}`""", as_dict=True):
		if row.source_doctype == "Person" and row.target_doctype == "Red Profile":
			people[row.person_key] = {"profile": row.target_name, "run_id": row.run_id}
		elif row.source_doctype in GROUPS and row.person_key:
			sources[row.person_key].add((row.source_doctype, str(row.source_name)))
	versions = defaultdict(list)
	for row in frappe.db.sql(f"""select name, source_doctype, source_name, run_id from `tab{ARCHIVE}`
		where source_doctype in %s order by creation, name""", (tuple(GROUPS),), as_dict=True):
		versions[(row.source_doctype, str(row.source_name))].append(row)
	wanted = []
	for key, person in people.items():
		for record in sources[key] | sources["account:" + key]:
			rows = versions.get(record)
			if rows:
				wanted.append((key, record, next((r.name for r in rows if r.run_id == person["run_id"]), rows[0].name)))
	changed = {}
	for start in range(0, len(wanted), 2000):
		page = wanted[start : start + 2000]
		payloads = dict(frappe.db.sql(f"select name, source_payload from `tab{ARCHIVE}` where name in %s",
			(tuple(name for *_rest, name in page),)))
		for key, record, name in page:
			new = snapshot[GROUPS[record[0]]].get(record[1])
			if new is None:
				continue
			old = json.loads(payloads[name])
			old = old.get("record", old)
			person = people[key]
			person.setdefault("before", {})[record] = new
			person.setdefault("now", {})[record] = new
			# Only fields both versions carry: a longer export is not an edit.
			if any(_plain(old[f]) != _plain(new[f]) for f in set(old) & set(new) - NOISE):
				person["before"][record] = {**new, **{f: v for f, v in old.items() if f in new}}
				changed[key] = person
	return changed


def _plain(value) -> str:
	if isinstance(value, list):
		value = [{k: v for k, v in row.items() if k not in ROW_NOISE} for row in value]
	return str(value or "")


def _build(snapshot, people, which, conf) -> dict:
	from onerc_vmms_migrate import batches

	part = {**snapshot, **{group: {} for group in GROUPS.values()}, "memberships": {}, "password_hashes": {}}
	part.pop("_people_original", None)
	for person in people.values():
		for (doctype, name), row in person[which].items():
			part[GROUPS[doctype]][name] = json.loads(json.dumps(row, default=str))
	return {bundle["key"]: bundle for bundle in batches.build(part, conf)["bundles"]}


def _person(key, person, before, now, counts, fields, listed) -> dict | None:
	from onerc_vmms_migrate.load import PROFILE_SCALARS, PROFILE_TABLES

	doc = frappe.get_doc("Red Profile", person["profile"])
	item = {"key": key, "profile": doc.name, "values": {}, "lists": {}, "volunteer": None, "files": [], "urls": []}
	kept = []

	old, new = before["profile"], now["profile"]
	moved = {f: scalar_change(old.get(f), new.get(f), doc.get(f)) for f in RESIDENCE}
	if "conflict" in moved.values():
		kept.append("home address")
	elif "change" in moved.values():
		# The place was worked out from these two; it follows them.
		for field in RESIDENCE_SET:
			if norm(doc.get(field)) != norm(new.get(field)) and (norm(new.get(field)) or field == RESIDENCE[1]):
				item["values"][field] = new.get(field)
	for field in PROFILE_SCALARS:
		if field in RESIDENCE_SET or field in IGNORED or not doc.meta.has_field(field):
			continue
		verdict = scalar_change(old.get(field), new.get(field), doc.get(field))
		if verdict == "change":
			item["values"][field] = new[field]
		elif verdict == "conflict":
			kept.append(field)
		elif verdict == "blank":
			counts["values the old site now has blank (kept)"] += 1
	notes = merge_notes(old.get(REVIEW), new.get(REVIEW), doc.get(REVIEW))
	if notes and doc.meta.has_field(REVIEW):
		item["values"][REVIEW] = notes
	for field in PROFILE_TABLES:
		if doc.meta.has_field(field):
			_list(item["lists"], field, old.get(field), new.get(field), doc.get(field), kept)

	volunteer = frappe.db.get_value("VMMS Volunteer", {"red_profile": doc.name})
	if volunteer and before["volunteer"] and now["volunteer"]:
		vol, lists = frappe.get_doc("VMMS Volunteer", volunteer), {}
		_list(lists, "languages", *([{"language": v} for v in b["volunteer"]["languages"]] for b in (before, now)),
			vol.languages, kept)
		_list(lists, "emergency_contacts", *(b["application"]["emergency_contacts"] for b in (before, now)),
			vol.emergency_contacts, kept)
		if lists:
			item["volunteer"] = {"name": volunteer, "lists": lists}

	known = {(f["url"], f.get("table"), f.get("purpose")) for f in before["files"]}
	photo = next((f["url"] for f in before["files"] if f["purpose"] == "photo"), None)
	for file in now["files"]:
		if (file["url"], file.get("table"), file.get("purpose")) in known:
			continue
		table = "identifications" if file["purpose"] == "identification" else file.get("table")
		rows = new.get(table) or []
		item["files"].append({"url": file["url"], "table": table, "replaces": photo if file["purpose"] == "photo" else None,
			"row": {k: v for k, v in rows[file["index"]].items() if not k.startswith("_") and k != "attachment"} if table else None})
		item["urls"].append(file["url"])
	if kept:
		counts["changed here since (kept)"] += 1
		listed["kept"].append({"person": doc.name, "fields": sorted(set(kept)), "last_edited_here": str(doc.modified)[:16]})
	if not (item["values"] or item["lists"] or item["volunteer"] or item["files"]):
		return None
	fields.update([*item["values"], *item["lists"], *((item["volunteer"] or {}).get("lists") or {})])
	fields.update({"attachments and photographs": len(item["files"])} if item["files"] else {})
	last = max((r for r in person["now"].values()), key=lambda r: str(r.get("modified") or ""))
	item["edited"] = str(last.get("modified") or "")
	return item


def _list(lists, field, before, now, here, kept):
	here = [row.as_dict() for row in here or []]
	merged = merge_rows(before or [], now or [], here)
	if merged.pop("conflicts"):
		kept.append(field)
	if merged["edit"] or merged["add"] or merged["remove"]:
		lists[field] = merged


# --- apply ----------------------------------------------------------------


def apply(plan, progress, quiet) -> dict:
	from onerc_vmms_migrate.post_import_repairs import PAGE, _commit_page
	from onerc_vmms_migrate.source import Source

	done, failed, files = Counter(), [], []
	if not plan["todo"]:
		return {}
	with Source(plan["conf"]) as source:
		for position, item in enumerate(plan["todo"], start=1):
			frappe.db.savepoint("profile_update")
			trusted = frappe.flags.vmms_migration_import
			try:
				frappe.flags.vmms_migration_import = True
				_write(item, plan["conf"])
				result, missing = _files(item, source, plan["files"])
			except Exception as error:
				frappe.db.rollback(save_point="profile_update")
				frappe.clear_messages()
				failed.append({"person": item["profile"], "why": frappe.utils.strip_html(str(error))[:300]})
			else:
				done.update(result, people_updated=1)
				files += missing
			finally:
				frappe.flags.vmms_migration_import = trusted
			if position % PAGE == 0:
				_commit_page(quiet)
				progress(position, len(plan["todo"]))
	return {**dict(done), "files_not_placed": files, "failed": failed}


def _write(item, conf):
	from onerc_vmms_migrate import load

	ctx = {"conf": conf, "warnings": [], "bundle": {"warnings": [], "profile": {}}}
	if item["values"] or item["lists"]:
		doc = _open("Red Profile", item["profile"], item)
		values = dict(item["values"])
		load._check_links(ctx, values)
		load._review_profile_phones(ctx, values)
		doc.update({field: value for field, value in values.items() if norm(value) or field in RESIDENCE_SET})
		_rows(doc, item["lists"])
		doc.save(ignore_permissions=True)
		_stamp("Red Profile", doc.name, item)
	if item["volunteer"]:
		doc = _open("VMMS Volunteer", item["volunteer"]["name"], item)
		lists = item["volunteer"]["lists"]
		if "emergency_contacts" in lists:
			merged = lists["emergency_contacts"]
			checked = load._review_emergency_contacts(ctx, [r for _i, r in merged["edit"]] + merged["add"])
			edits = len(merged["edit"])
			lists["emergency_contacts"] = {**merged, "add": checked[edits:],
				"edit": [(i, row) for (i, _r), row in zip(merged["edit"], checked[:edits], strict=True)]}
		_rows(doc, lists)
		doc.save(ignore_permissions=True)
		_stamp("VMMS Volunteer", doc.name, item)


def _open(doctype, name, item):
	doc = frappe.get_doc(doctype, name)
	item.setdefault("edited_here", {})[doctype] = (str(doc.modified), doc.modified_by)
	return doc


def _rows(doc, lists):
	from onerc_vmms_migrate.load import _clean_rows

	for field, merged in lists.items():
		rows = list(doc.get(field) or [])
		for index, values in merged["edit"]:
			rows[index].update({k: v for k, v in values.items() if not k.startswith("_") and k != "attachment"})
		for index in sorted(merged["remove"], reverse=True):
			doc.remove(rows[index])
		for values in _clean_rows(merged["add"]):
			doc.append(field, values)


def _stamp(doctype, name, item):
	"""Theirs, at the time they made it: not an edit by whoever runs this. An
	edit made here since stays the last one."""
	before = item.setdefault("edited_here", {}).get(doctype)
	if before and before[0] >= item["edited"]:
		frappe.db.set_value(doctype, name, {"modified": before[0], "modified_by": before[1]}, update_modified=False)
	elif item["edited"] and frappe.db.exists("User", item["key"]):
		frappe.db.set_value(doctype, name, {"modified": item["edited"], "modified_by": item["key"]}, update_modified=False)


def _files(item, source, manifest):
	from onerc_vmms_migrate.file_transfer import copy_verified

	done, missing = Counter(), []
	for file in item["files"]:
		entry = manifest.get(file["url"]) or {}
		path = source.file_path(file["url"]) if entry.get("status") == "ready" else None
		if not path:
			missing.append({"person": item["profile"], "url": file["url"], "why": "not available from the old site"})
			continue
		target, field = _place(item["profile"], file, source, entry)
		if not target:
			missing.append({"person": item["profile"], "url": file["url"], "why": "changed here since; kept"})
			continue
		source.verify_file(file["url"], path)
		url = copy_verified(path, source.file_name(file["url"]), "Red Profile", item["profile"], True, entry["sha256"])
		if frappe.db.exists("User", item["key"]):
			frappe.db.set_value("File", {"file_url": url, "attached_to_name": item["profile"]}, "owner", item["key"],
				update_modified=False)
		frappe.db.set_value(target.doctype, target.name, field, url, update_modified=False)
		done["files_added"] += 1
	frappe.clear_document_cache("Red Profile", item["profile"])
	return done, missing


def _place(profile, file, source, entry):
	doc = frappe.get_doc("Red Profile", profile)
	if not file["table"]:
		held = str(doc.profile_photo or "")
		manifest = source.data.get("all_file_manifest", {})
		imported = (manifest.get(file["replaces"]) or {}).get("sha256") if file["replaces"] else None
		return (doc, "profile_photo") if not held or imported and imported in held else (None, None)
	columns = sorted(file["row"])
	wanted = _signature(file["row"], columns)
	row = next((r for r in doc.get(file["table"]) or [] if _signature(r.as_dict(), columns) == wanted), None)
	# A file somebody attached here is theirs; one the import placed is not.
	imported = not row or not row.get("attachment") or "/private/files/vmms-" in str(row.attachment)
	return (row, "attachment") if row and imported else (None, None)
