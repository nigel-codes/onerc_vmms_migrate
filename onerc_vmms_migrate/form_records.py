"""The data capture forms' records: RRA, Hackathon, ICHA, RISE, RPL and the rest.

Their record types now ship with `data_capture_forms`, so a record is copied as it
is: same name, values, rows, creator and dates. Which types is decided here on the
new site (every ordinary type that app ships and the capture has), never by a list
that could miss one.

Written straight to the tables. Saving would email learners again, give them a new
facilitator, or push a health screening to the ministry; none of that must happen
for a record that is years or minutes old elsewhere.

Left alone, and counted in the preview: a name already used here, settings (single)
records, Volunteer Awards (this site creates its own categories and rubrics, so a
plain copy would double them), certificate requests and recommendation letters (vmmsx
has its own certificates), and emails and assignments about these records.
"""

import json
import os
import re
from collections import Counter, defaultdict

import frappe
from frappe.utils import get_datetime, now_datetime

APP = "data_capture_forms"
DEFERRED = re.compile(r"^Volunteer Award")
NUMBERS = ("Check", "Int", "Float", "Currency", "Percent")
NOT_CARRIED = {"_assign", "_seen", "_liked_by"}
# This site's own service certificates replace these, so the forms app here does not have them.
REPLACED = ("Service Certificate Request", "Recommendation Letter", "Certificate of service request")
CAMPAIGN = "RRA Email Campaign"
ACTIVE_CAMPAIGN = ("Scheduled", "Sending")
PAUSED_NOTE = "Paused when it was brought over from the old site. Check who has already received it, then resume."
PAGE = 500


def plan() -> dict:
	from onerc_vmms_migrate.post_import_repairs import _capture

	if APP not in frappe.get_installed_apps() or not frappe.db.exists("DocType", "RRA Training Registration"):
		return _nothing("The data capture forms are not on this site yet: install the app and migrate first.")
	with _capture() as rows:
		if rows is None:
			return _nothing("No capture with history is selected.")
		return _plan(rows)


def _nothing(reason) -> dict:
	return {"summary": {reason: 1}, "details": {}, "todo": []}


def types_here() -> list[str]:
	return frappe.get_all(
		"DocType",
		filters={
			"module": ["in", frappe.get_all("Module Def", filters={"app_name": APP}, pluck="name")],
			"istable": 0,
			"issingle": 0,
		},
		pluck="name",
		order_by="name asc",
	)


def _plan(rows) -> dict:
	outcomes, todo, clashes = Counter(), [], []
	fields_lost, accounts_absent = Counter(), Counter()
	account, children, old_names = Accounts(), {}, {}

	for doctype in types_here():
		old = list(rows(doctype))
		if not old:
			outcomes[f"{doctype}: none in this capture"] += 1
			continue
		if DEFERRED.match(doctype):
			outcomes[f"{doctype}: left for the awards move"] += len(old)
			continue
		meta = frappe.get_meta(doctype)
		if meta.autoname == "autoincrement":
			outcomes[f"{doctype}: numbered by the database, cannot be copied"] += len(old)
			continue
		old_names[doctype] = [record["name"] for record in old]
		here = {row.name: row.creation for row in frappe.get_all(doctype, fields=["name", "creation"], limit_page_length=0)}
		here_lower = {str(name).lower(): name for name in here}
		new = []
		for record in old:
			used = here_lower.get(str(record["name"]).lower())
			if used is None:
				new.append(record)
			elif not record.get("creation") or get_datetime(here[used]) == get_datetime(record["creation"]):
				outcomes[f"{doctype}: already here"] += 1
			elif not any(record.get(field) for field in _own_values(meta)):
				outcomes[f"{doctype}: this site has the same one"] += 1
			else:
				outcomes[f"{doctype}: name already used here, not copied"] += 1
				clashes.append({"doctype": doctype, "name": record["name"], "old_creation": str(record["creation"]), "creation_here": str(here[used])})
		if not new:
			continue
		names = {record["name"] for record in new}
		tables = []
		for table in meta.get_table_fields():
			if table.options not in children:
				children[table.options] = _by_parent(rows(table.options))
			tables.append((table, children[table.options]))
		for record in new:
			item = {"doctype": doctype, "row": _values(doctype, record, account, fields_lost, accounts_absent), "children": []}
			for table, found in tables:
				for child in found.get((doctype, record["name"], table.fieldname), ()):
					item["children"].append((table.options, _values(table.options, child, account, fields_lost, accounts_absent)))
			todo.append(item)
		outcomes[f"{doctype}: to copy"] += len(names)
		child_rows = Counter(kind for item in todo if item["doctype"] == doctype for kind, _ in item["children"])
		for kind, count in child_rows.items():
			outcomes[f"{doctype}: rows of {kind} to copy"] += count

	present = set(types_here())
	for doctype in REPLACED:
		count = 0 if doctype in present else len(list(rows(doctype)))
		if count:
			outcomes[f"{doctype}: no longer in the forms app, not copied"] += count

	links = _missing_links(todo)
	activity, files = _activity(rows, todo, account)
	for table, found in activity.items():
		if found:
			outcomes[f"{table}: to copy"] += len(found)
	if files:
		outcomes["File: to copy"] += len(files)
	return {
		"summary": dict(sorted(outcomes.items())),
		"details": {
			"names_already_used_here": clashes,
			"old_fields_with_values_but_no_place_here": dict(fields_lost),
			"accounts_not_on_this_site": dict(accounts_absent),
			"links_to_records_not_on_this_site": links,
		},
		"todo": todo,
		"activity": activity,
		"files": files,
		"old_names": old_names,
	}


def _own_values(meta):
	"""Fields that say something beyond the name, e.g. nothing for a County."""
	return [
		field.fieldname
		for field in meta.fields
		if field.fieldtype not in frappe.model.no_value_fields and meta.autoname != f"field:{field.fieldname}"
	]


def _by_parent(rows) -> dict:
	found = defaultdict(list)
	for row in rows:
		found[(row.get("parenttype"), row.get("parent"), row.get("parentfield"))].append(row)
	for part in found.values():
		part.sort(key=lambda row: row.get("idx") or 0)
	return found


class Accounts:
	"""An old account under its name here. Unknown ones are said to be so."""

	def __init__(self):
		self.moved = dict(frappe.db.sql("""select source_name, target_name from `tabLegacy Migration Record`
			where source_doctype = 'User' and target_doctype = 'User'"""))
		self.present = {name.lower(): name for name in frappe.get_all("User", pluck="name", limit_page_length=0)}

	def find(self, old):
		return self.present.get(str(self.moved.get(old) or old or "").lower())


def _values(doctype, record, account, lost, absent) -> dict:
	"""One old row as columns of the same table here."""
	columns = set(frappe.db.get_table_columns(doctype))
	meta = frappe.get_meta(doctype)
	links = {field.fieldname for field in meta.get("fields", {"fieldtype": "Link", "options": "User"})}
	numbers = {field.fieldname for field in meta.fields if field.fieldtype in NUMBERS}
	row = {}
	for field, value in record.items():
		if field in NOT_CARRIED:
			continue
		if field not in columns:
			if value not in (None, "", 0):
				lost[f"{doctype}.{field}"] += 1
			continue
		if field in ("owner", "modified_by") or (field in links and value):
			known = account.find(value)
			if not known:
				absent[f"{doctype}.{field}"] += 1
			# A creator who is not here cannot be shown; a named person in a field still can.
			value = known or (value if field in links else "Administrator")
		if value is None and field in numbers:
			value = 0  # number columns take no blanks here
		row[field] = json.dumps(value) if isinstance(value, dict | list) else value
	return row


def _missing_links(todo) -> dict:
	"""{doctype.field -> linked type: how many different values have no record here}"""
	wanted, coming = defaultdict(set), defaultdict(set)
	for item in todo:
		coming[item["doctype"]].add(item["row"]["name"])
		for doctype, row in ((item["doctype"], item["row"]), *item["children"]):
			for field in frappe.get_meta(doctype).get_link_fields():
				if row.get(field.fieldname) and field.options != "[Select]":
					wanted[(doctype, field.fieldname, field.options)].add(row[field.fieldname])
	missing = {}
	for (doctype, field, target), values in sorted(wanted.items()):
		values -= coming[target]
		if frappe.db.exists("DocType", target):
			for part in _parts(values):
				values = values - set(frappe.get_all(target, filters={"name": ["in", part]}, pluck="name", limit_page_length=0))
		if values:
			missing[f"{doctype}.{field} -> {target}"] = len(values)
	return missing


def _activity(rows, todo, account):
	"""Comments, change history and files of the records being copied."""
	copied = defaultdict(set)
	for item in todo:
		copied[item["doctype"]].add(item["row"]["name"])
	activity = {}
	for table, kind, name in (("Comment", "reference_doctype", "reference_name"), ("Version", "ref_doctype", "docname")):
		found = [row for row in rows(table) if row.get(name) in copied.get(row.get(kind), ())]
		present = set()
		for part in _parts([row["name"] for row in found]):
			present |= set(frappe.get_all(table, filters={"name": ["in", part]}, pluck="name", limit_page_length=0))
		activity[table] = [
			_values(table, row, account, Counter(), Counter()) for row in found if row["name"] not in present
		]
	files = [
		row
		for row in rows("File")
		if row.get("file_url") and row.get("attached_to_name") in copied.get(row.get("attached_to_doctype"), ())
	]
	return activity, files


def apply(plan, progress, quiet) -> dict:
	from onerc_vmms_migrate.post_import_repairs import _commit_page

	done = Counter()
	files = defaultdict(list)
	for row in plan.get("files", ()):
		files[(row["attached_to_doctype"], row["attached_to_name"])].append(row)
	source = _source() if files else None
	missing_files, total = [], len(plan["todo"])

	# Each page is whole when it commits: a record, its rows and its files together.
	for start in range(0, total, PAGE):
		page = plan["todo"][start : start + PAGE]
		grouped = defaultdict(list)
		for item in page:
			name = (item["doctype"], item["row"]["name"])
			urls = _copy_files(source, files.get(name, ()), *name, missing_files) if name in files else {}
			for doctype, row in ((item["doctype"], item["row"]), *item["children"]):
				if doctype == CAMPAIGN and row.get("status") in ACTIVE_CAMPAIGN:
					row.update(status="Paused", last_error=PAUSED_NOTE)
				grouped[doctype].append({key: urls.get(value, value) if isinstance(value, str) else value for key, value in row.items()})
			done["File"] += len(urls)
		for doctype, rows in grouped.items():
			_insert(doctype, rows)
			done[doctype] += len(rows)
		_commit_page(quiet)
		progress(min(start + PAGE, total), total)

	for table, rows in (plan.get("activity") or {}).items():
		for part in _parts(rows):
			_insert(table, part)
			done[table] += len(part)
			_commit_page(quiet)
	# From every old name, not only this run's: a run that was stopped never got this far.
	for doctype, names in (plan.get("old_names") or {}).items():
		_keep_numbering(doctype, names)
		frappe.clear_document_cache(doctype)
	result = {"copied": dict(done), "files_not_in_the_capture": missing_files}
	if (plan.get("old_names") or {}).get("RRA Training Registration"):
		from data_capture_forms.rra.facilitators import build_from_registrations

		result["facilitators_added"] = len(build_from_registrations())
	_commit_page(quiet)
	return result


def _insert(doctype, rows) -> None:
	"""Rows may differ in which columns they carry, so each set of columns goes together."""
	shapes = defaultdict(list)
	for row in rows:
		shapes[tuple(row)].append(tuple(row.values()))
	for fields, values in shapes.items():
		columns = ", ".join(f"`{field}`" for field in fields)
		one = "(" + ", ".join(["%s"] * len(fields)) + ")"
		for part in _parts(values, 200):
			frappe.db.sql(
				f"insert into `tab{doctype}` ({columns}) values " + ", ".join([one] * len(part)),
				[value for row in part for value in row],
			)


def _keep_numbering(doctype, names) -> None:
	"""The next record made here continues after the highest old number."""
	autoname = frappe.get_meta(doctype).autoname or ""
	if "#" not in autoname:
		return
	highest = {}
	for name in names:
		found = re.fullmatch(r"(.*?)(\d+)", str(name))
		if found:
			# Frappe numbers every "format:" type from one shared counter, kept under a blank name.
			prefix = "" if autoname.startswith("format:") else found[1]
			highest[prefix] = max(highest.get(prefix, 0), int(found[2]))
	for prefix, number in highest.items():
		frappe.db.sql(
			"""insert into `tabSeries` (name, current) values (%s, %s)
			on duplicate key update current = greatest(current, values(current))""",
			(prefix, number),
		)


def _source():
	from onerc_vmms_migrate.browser_source import SnapshotSource

	return SnapshotSource({"browser_capture": frappe.db.get_single_value("VMMS Migration Settings", "browser_capture")})


def _copy_files(source, rows, doctype, name, missing) -> dict:
	"""{old address: new address}. Always private: these are people's own papers."""
	from onerc_vmms_migrate.file_transfer import copy_verified

	urls = {}
	for row in rows:
		url = row["file_url"]
		if url in urls:
			continue
		path = source.file_path(url)
		if not path:
			missing.append({"doctype": doctype, "name": name, "file_url": url})
			continue
		source.verify_file(url, path)
		manifest = source.data.get("captured_file_manifest", {}).get(url, {})
		since = now_datetime()
		urls[url] = copy_verified(path, row.get("file_name") or os.path.basename(path), doctype, name, True, manifest.get("sha256"))
		# Attaching writes "X attached a file" to the timeline; the old one is copied instead.
		frappe.db.delete(
			"Comment",
			{"reference_doctype": doctype, "reference_name": name, "comment_type": "Attachment", "creation": [">=", since]},
		)
	return urls


def _parts(values, size=PAGE):
	values = list(values)
	for start in range(0, len(values), size):
		yield values[start : start + size]
