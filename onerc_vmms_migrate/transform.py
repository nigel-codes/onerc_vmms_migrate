"""Snapshot + crosswalks -> one bundle per person. Pure: no database, no Frappe.

A **bundle** is everything one human being becomes on the new site: an optional
login, a Red Profile, and optionally a volunteer (with the one application that
makes it Active), a member and their memberships, and the files attached to
them. The loader writes a bundle in one transaction or not at all.

**Who is a person.** The old app spreads one human over User, Job Applicant,
Employee and VM Member. They are joined here on a lowercased email, which is
also core's key (`Red Profile.email` is unique). The login's own email is
preferred over the addresses typed into HR fields, because that is the one
the person signs in with.

**What stops a person from loading** is an entry in `bundle["errors"]`: no
email, no surname or an unreviewed crosswalk value. Conflicting ID claims
remain in a labelled review field without merging accounts. None of these is fixed by guessing. They go to rejects.csv, and a human
resolves them in the source data or in a crosswalk before the next run.

**Precedence for a fact held in several places:** User (the portal edits it,
so it is the latest) -> Employee -> the most recent Job Applicant. For a table
(education, references, ...) the first source that has any rows supplies all of
them. Tables are never merged across sources, because the old app copied them
applicant -> user and a merge would double every row.
"""

import datetime
import hashlib
import json
from collections import defaultdict

from onerc_vmms_migrate import normalise, profile_mapping, child_mapping
from onerc_vmms_migrate.history_model import membership_state
from onerc_vmms_migrate.crosswalk import DROP, UNMAPPED, Crosswalks
from onerc_vmms_migrate.emergency_contacts import UNKNOWN_RELATIONSHIP

# Deepest first. The first one the crosswalk maps is where the person lives.
RESIDENCE_FIELDS = ("sub_county", "county")

MARITAL = {"Single", "Married", "Divorced", "Widowed", "Other"}
CITIZENSHIP = {"Citizen", "Non-citizen", "Refugee", "Migrant", "Other"}

# Old roles that mean nothing more than "a volunteer or member with a login".
# Any other role on a migrated account is listed, so staff are re-provisioned
# deliberately on the new site instead of inheriting old grants.
PLAIN_ROLES = {
	"Volunteer",
	"Vmms Guest",
	"Employee",
	"Employee Self Service",
	"LMS Student",
	"Guest",
	"All",
	"Desk User",
	"Website User",
}

MIGRATED_MEMBERSHIP_STATUSES = {"Draft", "Pending", "Rejected", "Active", "Expired"}


def build(snapshot: dict, crosswalks: Crosswalks, conf: dict, today: datetime.date) -> dict:
	crosswalks.placeholders = {normalise.key(v) for v in conf.get("placeholder_values") or []}
	people, unplaced = _group(snapshot)
	bundles = [
		_bundle(key, person, snapshot, crosswalks, conf, today) for key, person in sorted(people.items())
	]
	_flag_shared_identifiers(bundles)

	return {
		"bundles": bundles,
		"not_migrated": unplaced + _not_migrated(snapshot, people) + deferred_values(snapshot),
	}


# --- who is a person ----------------------------------------------------------


def _user_email(snapshot: dict, user_name: str | None) -> str | None:
	user = snapshot["users"].get(user_name or "")
	if user:
		return normalise.email(user.get("email")) or normalise.email(user.get("name"))
	return normalise.email(user_name)


def employee_email(snapshot: dict, employee: dict) -> str | None:
	return (
		_user_email(snapshot, employee.get("user_id"))
		if employee.get("user_id") and snapshot["users"].get(employee["user_id"])
		else None
	) or next(
		filter(
			None,
			(
				normalise.email(employee.get(f))
				for f in ("personal_email", "prefered_email", "user_id", "company_email")
			),
		),
		None,
	)


def member_email(snapshot: dict, member: dict) -> str | None:
	if member.get("email_id"):
		found = _user_email(snapshot, member["email_id"])
		if found:
			return found
	employee = snapshot["employees"].get(member.get("volunteer") or "")
	return employee_email(snapshot, employee) if employee else None


def _group(snapshot: dict) -> tuple[dict, list]:
	people: dict[str, dict] = defaultdict(
		lambda: {"employees": [], "members": [], "applicants": [], "user": None}
	)
	unplaced = []
	assigned = {(r["source_doctype"], r["source_name"]): r["email"]
		for r in snapshot.get("_migration_identity_emails", [])}

	for employee in snapshot["employees"].values():
		if not employee.get("is_volunteer"):
			continue
		email = employee_email(snapshot, employee) or assigned.get(("Employee", employee["name"]))
		if not email:
			unplaced.append(_skip("Employee", employee["name"], "volunteer has no usable email"))
			continue
		people[email]["employees"].append(employee)

	for member in snapshot["members"].values():
		email = member_email(snapshot, member) or assigned.get(("VM Member", member["name"]))
		if not email:
			unplaced.append(_skip("VM Member", member["name"], "member has no usable email"))
			continue
		people[email]["members"].append(member)

	# Preserve independent applications as people too. An application never
	# becomes an active volunteer merely because it was captured.
	for applicant in snapshot["applicants"].values():
		if applicant.get("is_volunteer"):
			email = normalise.email(applicant.get("email_id")) or assigned.get(("Job Applicant", applicant["name"]))
			if email:
				people[email]  # Seed the identity; applications are attached below.
			else:
				unplaced.append(_skip("Job Applicant",applicant["name"],"application has no usable email"))

	users_by_email = {}
	for user in snapshot["users"].values():
		email = normalise.email(user.get("email")) or normalise.email(user.get("name")) or assigned.get(("User", user["name"]))
		if email:
			users_by_email[email] = user

	applicants_by_email = defaultdict(list)
	for applicant in snapshot["applicants"].values():
		email = normalise.email(applicant.get("email_id")) or assigned.get(("Job Applicant", applicant["name"]))
		if email:
			applicants_by_email[email].append(applicant)

	for email, person in people.items():
		person["user"] = users_by_email.get(email)
		linked = {e.get("job_applicant") for e in person["employees"] if e.get("job_applicant")}
		chosen = {a["name"]: a for a in applicants_by_email.get(email, [])}
		for name in linked:
			if name in snapshot["applicants"]:
				chosen[name] = snapshot["applicants"][name]
		person["applicants"] = sorted(
			chosen.values(), key=lambda a: str(a.get("creation") or ""), reverse=True
		)

	return dict(people), unplaced


def _not_migrated(snapshot: dict, people: dict) -> list:
	"""Old records that are deliberately not loaded, so the counts add up."""
	skipped = []
	in_scope = {a["name"] for p in people.values() for a in p["applicants"]}

	for applicant in snapshot["applicants"].values():
		if applicant["name"] not in in_scope and applicant.get("is_volunteer"):
			skipped.append(
				_skip(
					"Job Applicant",
					applicant["name"],
					f"open application, never became a volunteer (status {applicant.get('status')}); decide it"
					" before the freeze",
				)
			)
	for membership in snapshot["memberships"].values():
		if membership.get("member") not in snapshot["members"]:
			skipped.append(_skip("VM Membership",membership["name"],
				"Source member record is absent; membership retained as unassigned history"))
	return skipped


def deferred_values(snapshot):
	from onerc_vmms_migrate.history_model import canonical
	out=[]
	for group,dt in (("users","User"),("employees","Employee"),("applicants","Job Applicant")):
		for row in snapshot[group].values():
			for field in ("ward","administrative_location","sub_location","skill","additional_skills",
				"bank_name","cover_image","screening_responses","eligibility","score",
				"twitter","headline","location","open_to","preferred_name","current_address","designation","salutation"):
				if row.get(field) not in (None,"",[]):
					out.append({"source_doctype":dt,"source_name":row["name"],"field":field,
						"original_value":canonical(row[field]),"reason":"Retained in source archive; excluded from this people release"})
	for dt in ("Volunteer Awards Nominations", "Volunteer Award Nomination"):
		count=snapshot.get("schemas",{}).get(dt,{}).get("count",0)
		if count:out.append({"source_doctype":dt,"source_name":"*","field":"*","count":count,"reason":"Awards deferred; retained in source capture"})
	return out


def _skip(doctype: str, name: str, reason: str) -> dict:
	return {"source_doctype": doctype, "source_name": name, "reason": reason}


# --- one person -----------------------------------------------------------------


def raw_text(value):
	return "" if value is None else str(value)


def _first(*values):
	for value in values:
		if value not in (None, "", [], 0):
			return value
	return None


def _first_table(field: str, *records) -> tuple[list, None]:
	"""All rows of `field` from the first record that has any. Never merged."""
	for record in records:
		if record and record.get(field):
			return record[field], None
	return [], None


def _bundle(email, person, snapshot, cw: Crosswalks, conf, today) -> dict:
	user = person["user"]
	employees = person["employees"]
	employee = employees[0] if employees else None
	applicant = person["applicants"][0] if person["applicants"] else None

	b = {
		"key": email,
		"errors": [],
		"warnings": [],
		"sources": [],
		"user": None,
		"profile": None,
		"volunteer": None,
		"application": None,
		"member": None,
		"memberships": [],
		"files": [],
		"_import_with_review": conf.get("import_with_review"),
	}

	if len(employees) > 1:
		b["volunteer_excluded"] = True
		b["warnings"].append("Multiple volunteer records share this account; volunteer identity requires review. Profile and member history remain eligible.")

	if user:
		b["sources"].append(("User", user["name"]))
	for record in employees:
		b["sources"].append(("Employee", record["name"]))
	for record in person["applicants"]:
		b["sources"].append(("Job Applicant", record["name"]))
	for record in person["members"]:
		b["sources"].append(("VM Member", record["name"]))

	b["profile"] = _profile(b, email, user, employee, applicant, person, snapshot, cw, conf, today)
	from onerc_vmms_migrate.import_review import finalise
	finalise(b)
	if any(r["email"] == email and r.get("is_placeholder") for r in snapshot.get("_migration_identity_emails", [])):
		b["profile"]["legacy_email_placeholder"] = 1
		b["warnings"].append("Placeholder email assigned; outbound email is blocked until a real address is verified. Only an existing source login can transfer.")
	b["user"] = _login(b, email, user, snapshot)
	if b["user"] and b["profile"].get("legacy_email_placeholder"):
		b["user"]["legacy_email_placeholder"] = 1

	if employee and not b.get("volunteer_excluded"):
		_volunteer(b, employee, applicant, user, cw, conf, today)

	if person["members"]:
		_member(b, person["members"], snapshot, cw, conf, today)

	if not b["volunteer"] and not b["member"] and not person["applicants"] and not employees:
		b["errors"].append("nothing to migrate: no volunteer or member record")

	finalise(b)
	b["source_hash"] = _hash(user, employees, person["applicants"], person["members"], snapshot)
	b["source_evidence_hash"] = _hash(user, employees, person["applicants"], person["members"], snapshot, extended=True)
	return b


def _mapped(b, cw: Crosswalks, kind: str, value, required: bool = False):
	"""Look up one value; an unreviewed one is an error, a dropped one is None."""
	target = cw.lookup(kind, value)
	if required and target is None:
		b["errors"].append(f"missing required {kind} value")
		return None
	if target is UNMAPPED:
		if b.get("_import_with_review") and not required:
			from onerc_vmms_migrate.import_review import record
			record(b, kind, value, "Unmapped vocabulary; review crosswalks/"+kind+".csv")
		else:
			b["errors"].append(f"unmapped {kind}: {raw_text(value)!r} (fill in crosswalks/{kind}.csv)")
		return None
	if target == DROP:
		if required:
			b["errors"].append(f"{kind} {raw_text(value)!r} is marked '-' (not migrated)")
		return None
	return target


def _profile(b, email, user, employee, applicant, person, snapshot, cw, conf, today) -> dict:
	u, e, a = user or {}, employee or {}, applicant or {}

	from onerc_vmms_migrate.import_review import record
	records=((u,("first_name","middle_name","last_name")),(e,("first_name","middle_name","last_name")),(a,("first_name","other_names","surname")))
	names=next((tuple(r.get(f) or "" for f in fields) for r,fields in records if r.get(fields[0]) and r.get(fields[2])),None)
	if names is None:
		names=next((tuple(r.get(f) or "" for f in fields) for r,fields in records if any(r.get(f) for f in fields)),("","",""))
	for field,value in zip(("first_name","middle_name","last_name"),names):
		if field != "middle_name" and not value:
			if conf.get("import_with_review"):record(b,field,value,"name was not recorded","kept blank")
			else:b["errors"].append("no first and last name anywhere (core requires both)")
	if not any(names):
		full=_first(a.get("applicant_name"),e.get("employee_name"),*(m.get("member_name") for m in person["members"]))
		if full:record(b,"full_name",full,"Only a combined name was recorded; no structured names invented","retained for review")

	profile = {
		"email": email,
		"first_name": names[0],
		"middle_name": names[1],
		"last_name": names[2],
	}

	raw_phone = _first(u.get("mobile_no"), e.get("cell_number"), a.get("phone_number"), u.get("phone"))
	profile["phone"] = normalise.phone(raw_phone, conf.get("default_country_code"))
	profile["legacy_phone"] = str(raw_phone) if raw_phone else None

	gender = _first(u.get("gender"), e.get("gender"), a.get("gender"))
	if gender:
		profile["gender"] = _mapped(b, cw, "gender", gender)

	for raw in (u.get("mobile_no"),e.get("cell_number"),a.get("phone_number"),u.get("phone")):
		if raw and (raw != profile["phone"] or raw != raw_phone):
			record(b,"phone",raw,"Original contact form or additional source phone","original retained alongside selected phone")
	profile["date_of_birth"]=None
	for origin,raw in (("Employee",e.get("date_of_birth")),("User",u.get("birth_date") or u.get("date_of_birth")),("Job Applicant",a.get("date_of_birth"))):
		if not raw:continue
		dob=normalise.plausible_birth_date(raw,today)
		if not dob:record(b,origin+".date_of_birth",raw,"implausible date of birth")
		elif not profile["date_of_birth"]:profile["date_of_birth"]=dob
	for origin,raw in (("Employee",e.get("marital_status")),("User",u.get("marital_status")),("Job Applicant",a.get("marital_status"))):
		if not raw:continue
		if raw in MARITAL:
			profile.setdefault("marital_status",raw)
		else:
			target=cw.lookup("marital_status",raw)
			if target and target not in (UNMAPPED,DROP):profile.setdefault("marital_status",target)
			else:record(b,origin+".marital_status",raw,"Unsupported marital status; review marital_status crosswalk")

	citizenship=_first(u.get("citizenship"),a.get("citizenship"))
	if citizenship:
		if citizenship in CITIZENSHIP:profile["citizenship_status"]=citizenship
		else:
			target=_mapped(b,cw,"citizenship",citizenship)
			if target:profile["citizenship_status"]=target

	profile["country_of_citizenship"] = _first(
		u.get("country_of_citizenship"), a.get("country_of_citizenship")
	)

	# Residence: deepest mapped node, from the portal's copy first.
	for field in RESIDENCE_FIELDS:
		if field not in conf.get("residence_levels", RESIDENCE_FIELDS):
			continue
		value = _first(u.get(field), a.get(field))
		if not value:
			continue
		node = cw.lookup("residence", f"{field}:{raw_text(value)}")
		if node is UNMAPPED:
			b["warnings"].append(f"Unmapped {field} retained in source archive; using a recorded parent where available")
			continue
		if node == DROP:
			continue
		if node:
			profile["residency_type"] = "Local"
			profile["home_geo_node"] = node
			break

	profile_mapping.personal_details(b, profile, u, e, a, conf, cw=cw)
	profile["identifications"] = _identifications(b, u, a, cw)
	if b.get("untyped_id_number"):
		profile["legacy_untyped_id_number"] = b["untyped_id_number"]
	child_mapping.details(b, profile, u, a)

	rows,_=_first_table("disabilities",u,a)
	chosen=[]
	for row in rows:
		raw=row.get("disability") or row.get("disability_name")
		if not raw:continue
		status=_mapped(b,cw,"disability_status",raw)
		if status and (status=="Yes" or not profile.get("vmms_disability_status")):
			profile["vmms_disability_status"]=status
		if status=="No":continue
		target=_mapped(b,cw,"disability",raw)
		if target:
			item={"disability":target}
			description=row.get("other_disability") or row.get("description") or row.get("disability_name")
			if description:item["disability_name"]=description
			if item not in chosen:chosen.append(item)
	if chosen:profile["vmms_disabilities"]=chosen

	profession = _first(a.get("profession"), u.get("profession"), e.get("custom_profession"))
	if profession:
		target = _mapped(b, cw, "profession", profession)
		if target:
			# A list on the destination since vmmsx's `install_profession_list`;
			# the old system held one, so it becomes the only row.
			profile["vmms_professions"] = [{"profession": target}]
			if target.casefold() == "other":
				profile["vmms_other_profession"] = raw_text(profession)

	profile["vmms_education"] = _education(b, u, e, a, cw)
	profile["vmms_work_experience"] = _work_experience(u, e, a)
	profile["vmms_references"] = [
		{
			"reference_name": raw_text(r.get("reference_name")),
			"position": raw_text(r.get("position")),
			"organization": raw_text(r.get("organization")),
			"email": normalise.email(r.get("email")),
			"legacy_email": str(r.get("email")) if r.get("email") and not normalise.email(r.get("email")) else None,
			"phone": normalise.phone(r.get("phone_number"), conf.get("default_country_code")),
			"notes": r.get("notes"),
		}
		for r in _first_table("work_references", u, a)[0]
		if raw_text(r.get("reference_name"))
	]
	for index,raw in enumerate(_first_table("work_references",u,a)[0],1):
		phone=raw.get("phone_number")
		if phone and phone != normalise.phone(phone,conf.get("default_country_code")):
			record(b,f"vmms_references[{index}].phone",phone,"Original phone form retained","original retained alongside reference")
	profile["vmms_training"] = _training(b, u, a)
	profile["vmms_licences"] = _licences(b, u, a, cw)
	profile["vmms_driving_licences"] = _driving(b, u, a, cw)

	photo = _first(a.get("profile_photo"), u.get("user_image"), e.get("image"))
	if photo:
		b["files"].append({"url": photo, "purpose": "photo"})

	return profile


def _identifications(b, u, a, cw) -> list[dict]:
	rows = []
	id_type = _first(u.get("identification_type"), a.get("identification_type"))
	id_number = raw_text(_first(u.get("id_number"), a.get("id_number")))
	if cw.is_placeholder("id_number", id_number):
		id_number = ""

	if id_number:
		if not id_type:
			b["untyped_id_number"] = id_number
			b["warnings"].append("Identification number has no recorded type; retained as an untyped legacy identifier")
		else:
			target = _mapped(b, cw, "identification_type", id_type)
			if target:
				rows.append({"id_type": target, "id_number": id_number, "is_primary": 1})

	passport = raw_text(_first(u.get("passport_number"), a.get("passport_number")))
	if cw.is_placeholder("passport_number", passport):
		passport = ""
	if passport:
		target = _mapped(b, cw, "identification_type", "__passport_number__")
		if target:
			rows.append({"id_type": target, "id_number": passport, "is_primary": 0 if rows else 1})

	return rows


def _education(b, u, e, a, cw) -> list[dict]:
	# The effective User table can be HRMS Employee Education or LMS
	# Education Detail. Decode each row by its actual fields, not its parent.
	out = []
	for r in child_mapping.selected_rows(b, "education", u, e, a):
		institution = raw_text(_first(r.get("school_univ"), r.get("institution_name")))
		if not institution:
			if b.get("_import_with_review"):
				from onerc_vmms_migrate.import_review import record
				record(b,"vmms_education.institution",r,"Institution was not recorded; qualification row retained")
			else:
				b["errors"].append("education row has no institution; original retained")
				continue
		hrms = "school_univ" in r or "year_of_passing" in r
		raw_level = r.get("level") if hrms else r.get("degree_type")
		row = {
			"institution": institution,
			"level": _mapped(b, cw, "education_level", raw_level) if raw_level else None,
			"qualification": raw_text(_first(r.get("qualification"),r.get("degree_type"))),
			"finished_in": normalise.year(r.get("year_of_passing") if hrms else r.get("end_date")),
		}
		if not hrms:
			row["started_in"] = normalise.year(r.get("start_date"))
			if r.get("major"):row["maj_opt_subj"]=r["major"]
		for field in ("class_per", "maj_opt_subj"):
			if r.get(field) not in (None, ""):
				row[field] = raw_text(r[field])
		if r.get("attachment"):
			b["files"].append({"url": r["attachment"], "purpose": "table", "table": "vmms_education", "index": len(out)})
		out.append(_education_limits(b, row))
	return out


def _education_limits(bundle,row):
	for field in ("institution","qualification"):
		value=row.get(field)
		if isinstance(value,str) and len(value)>140:
			row["legacy_"+field]=value
			row[field]=None
			from onerc_vmms_migrate.import_review import record
			record(bundle,"education."+field,value,"Text exceeds native length; complete original retained in legacy_"+field)
	return row


def _work_experience(u, e, a) -> list[dict]:
	rows, _ = _first_table("work_experience", u, a)
	out = [
		{
			"organization": raw_text(r.get("company")),
			"role": raw_text(r.get("title")),
			"started_on": normalise.date(r.get("from_date")),
			"ended_on": normalise.date(r.get("to_date")),
			"is_current": 1 if r.get("current") else 0,
			"summary": r.get("description"),
			"location": raw_text(r.get("location")),
		}
		for r in rows
		if raw_text(r.get("company"))
	]
	for r in u.get("internship") or []:
		if raw_text(r.get("company")):
			out.append(
				{
					"organization": raw_text(r.get("company")),
					"role": raw_text(r.get("title")),
					"started_on": normalise.date(r.get("from_date")),
					"ended_on": normalise.date(r.get("to_date")),
					"is_current": 1 if r.get("current") else 0,
					"summary": r.get("description"),
					"location": raw_text(r.get("location")),
				}
			)
	if not out:
		out = [
			{
				"organization": raw_text(r.get("company_name")),
				"role": raw_text(r.get("designation")),
			}
			for r in e.get("external_work_history") or []
			if raw_text(r.get("company_name"))
		]
	return out


def _training(b, u, a) -> list[dict]:
	out = []
	courses, _ = _first_table("courses", u, a)
	for r in courses:
		if not raw_text(r.get("course_name")):
			continue
		if r.get("attachment"):
			b["files"].append(
				{"url": r["attachment"], "purpose": "table", "table": "vmms_training", "index": len(out)}
			)
		out.append(
			{
				"course_name": raw_text(r.get("course_name")),
				"institution": raw_text(r.get("institution")),
				"started_on": normalise.date(r.get("start_date")),
				"completed_on": normalise.date(r.get("date_completed")),
				"remarks": r.get("remarks"),
			}
		)

	return out


def _licences(b, u, a, cw) -> list[dict]:
	out = []
	rows, _ = _first_table("licences", u, a)
	for r in rows:
		licence_type = _mapped(b, cw, "licence_type", r.get("license_type"))
		if not licence_type:
			continue
		if not (
			raw_text(r.get("institution"))
			and raw_text(r.get("qualification"))
			and r.get("valid_from")
		):
			b["warnings"].append(f"licence {r.get('license_type')!r} is missing a required part; not carried")
			continue
		if r.get("attachment"):
			b["files"].append(
				{"url": r["attachment"], "purpose": "table", "table": "vmms_licences", "index": len(out)}
			)
		out.append(
			{
				"license_type": licence_type,
				"institution": raw_text(r.get("institution")),
				"qualification": raw_text(r.get("qualification")),
				"registration_no": raw_text(r.get("registration_no")),
				"license_name": raw_text(r.get("license_name")),
				"description": r.get("description"),
				"valid_from": normalise.date(r.get("valid_from")),
				"valid_to": normalise.date(r.get("valid_to")),
				"does_not_expire": 1 if r.get("does_not_expire") else 0,
			}
		)
	return out


def _driving(b, u, a, cw) -> list[dict]:
	out = []
	rows, _ = _first_table("driving_licence", u, a)
	for r in rows:
		licence_class = _mapped(b, cw, "driving_licence_class", r.get("class"))
		if not licence_class:
			continue
		if r.get("attachment"):
			b["files"].append(
				{
					"url": r["attachment"],
					"purpose": "table",
					"table": "vmms_driving_licences",
					"index": len(out),
				}
			)
		out.append({"licence_class": licence_class})
	return out


def _login(b, email, user, snapshot) -> dict | None:
	if not user:
		return None
	roles = sorted({r.get("role") for r in user.get("roles") or [] if r.get("role")})
	unusual = [r for r in roles if r not in PLAIN_ROLES]
	if unusual:
		b["warnings"].append(
			"old login held roles beyond a volunteer's: " + ", ".join(unusual) + ". Retained under the approved role policy"
		)
	return {
		"email": email,
		"source_name": user["name"],
		"enabled": 1 if user.get("enabled") else 0,
		"password_hash": snapshot["password_hashes"].get(user["name"]),
		"username": user.get("username"),
		"bio": user.get("bio"),
		"mobile_no": user.get("mobile_no"),
		"login_after": user.get("login_after"),
		"login_before": user.get("login_before"),
		"restrict_ip": user.get("restrict_ip"),
		"social_logins": [
			{"provider": r.get("provider"), "userid": r.get("userid"), "username": r.get("username")}
			for r in user.get("social_logins") or []
			if r.get("provider") and r.get("userid")
		],
		"old_roles": roles,
		"user_type": user.get("user_type"),
		"role_profile_name": user.get("role_profile_name"),
		"last_login": user.get("last_login"),
	}


def _volunteer(b, employee, applicant, user, cw, conf, today) -> None:
	u, a = user or {}, applicant or {}

	# Everything is looked up before anything can stop this volunteer, so a
	# crosswalk generation run sees every value in use, not only the values of
	# people whose branch happens to be mapped already.
	geo = None
	if employee.get("company"):
		geo = _mapped(b, cw, "branch", employee["company"], required=True)
	else:
		b["errors"].append(f"Employee {employee['name']} has no company (branch)")
	status = _mapped(b, cw, "volunteer_status", employee.get("status") or "Active", required=True)

	skills = []

	languages = []
	language_rows, _ = _first_table("languages", u, a)
	for row in language_rows:
		target = _mapped(b, cw, "language", row.get("language"))
		if target and target not in languages:
			languages.append(target)

	joined_on = normalise.date(employee.get("date_of_joining"))
	contacts, answers = _contacts_and_answers(b, employee, u, a, cw, conf)

	if not geo or not status:
		return

	b["volunteer"] = {
		"source_name": employee["name"],
		"home_geo_node": geo,
		"status": status,
		"joined_on": joined_on,
		"exited_on": normalise.date(employee.get("relieving_date")) if status == "Exited" else None,
		"skills": skills,
		"languages": languages,
	}

	b["application"] = {
		"source_name": a["name"] if a.get("name") and a.get("status") == "Accepted" else employee["name"],
		"source_doctype": "Job Applicant" if a.get("name") and a.get("status") == "Accepted" else "Employee",
		"created_by_migration": not (a.get("name") and a.get("status") == "Accepted"),
		"motivation": [{"motivation":target}] if a.get("reason_to_join_krcs") and (target := _mapped(b,cw,"motivation",a["reason_to_join_krcs"])) else [],
		"applied_on": normalise.date(a.get("creation"))
		or joined_on
		or normalise.date(employee.get("creation")),
		"geo_node": geo,
		"skills": skills,
		"languages": languages,
		"emergency_contacts": contacts,
		"custom_answers": answers,
	}


def _contacts_and_answers(b, employee, u, a, cw, conf) -> tuple[list, list]:
	contacts = []
	from onerc_vmms_migrate.import_review import record
	contact_name=employee.get("person_to_be_contacted")
	raw_phone=employee.get("emergency_phone_number")
	contact_phone=normalise.phone(raw_phone,conf.get("default_country_code"))
	if contact_name or raw_phone:
		relationship=employee.get("relation")
		contacts.append({"contact_name":contact_name,"relationship":relationship,
			"primary_phone":contact_phone,"may_contact_in_emergency":int(bool(conf.get("emergency_contact_may_call")))})
		if raw_phone != contact_phone:record(b,"emergency_contacts.primary_phone",raw_phone,"Original phone form retained","original retained alongside contact")
		for field,value in (("contact_name",contact_name),("relationship",relationship),("primary_phone",contact_phone)):
			if not value:record(b,"emergency_contacts."+field,value,"Contact field was not recorded","contact retained with blank field")

	# Person facts use native profile fields. Motivation remains in original
	# application history; insurance and legacy consent are excluded.
	return contacts, []


def _member(b, members, snapshot, cw, conf, today) -> None:
	names = {m["name"] for m in members}
	if len(members) > 1:
		b["errors"].append("multiple source member identifiers share one profile; exact-number identity requires review: " + ", ".join(sorted(names)))

	joined = []
	for membership in sorted(snapshot["memberships"].values(), key=lambda m: m["name"]):
		if membership.get("member") not in names:
			continue

		status = membership.get("status")

		if status not in MIGRATED_MEMBERSHIP_STATUSES:
			b["errors"].append(f"unsupported membership status: {status}")
			continue

		if not membership.get("company"):
			b["errors"].append(f"membership {membership['name']} has no company (branch)")
			continue

		geo = _mapped(b, cw, "branch", membership["company"], required=True)
		membership_type = _mapped(b, cw, "membership_type", membership.get("membership_type"), required=True)
		if not geo or not membership_type:
			continue

		valid_from = normalise.date(membership.get("from_date"))
		valid_to = normalise.date(membership.get("to_date"))

		invoice = snapshot["invoices"].get(membership["name"]) or {}
		paid = invoice.get("status") == "Paid" or bool(membership.get("paid"))
		new_status, approval_state = membership_state(membership, paid)
		if new_status == "Active" and valid_to and valid_to < today:
			new_status = "Expired"
			b["warnings"].append(
				f"{membership['name']} was still Active on the old site but ended {valid_to}"
			)

		if not valid_from and status in ("Active", "Expired"):
			b["errors"].append(f"membership {membership['name']} has no start date")
			continue

		invoice = snapshot["invoices"].get(membership["name"]) or {}
		paid = invoice.get("status") == "Paid" or bool(membership.get("paid"))
		if new_status == "Active" and not paid:
			b["warnings"].append(f"{membership['name']} is Active but no payment is recorded")

		if status in ("Active", "Expired"):
			joined.extend(d for d in (normalise.date(membership.get("member_since_date")), valid_from) if d)
		b["memberships"].append(
			{
				"source_name": membership["name"],
				"amount": membership.get("amount"),
				"currency": membership.get("currency"),
				"member_since_date": normalise.date(membership.get("member_since_date")),
				"membership_type": membership_type,
				"geo_node": geo,
				"membership_status": new_status,
				"approval_state": approval_state,
				"legacy_status": status,
				**{f:membership.get(f) for f in ("creation","modified","paid","qr_code","is_existing_member")},
				"valid_from": valid_from,
				"valid_to": valid_to,
				"paid_on": invoice.get("posting_date") if paid else None,
				"payment_receipt": invoice.get("name") if paid else None,
			}
		)

	# A member is a person even when no historical membership is Active/Expired.
	# Preserve their identity without inventing payment, approval or joining dates.
	b["member"] = {"source_names": sorted(names), "joined_on": min(joined) if joined else None,
		**{f:members[0].get(f) for f in ("creation","modified","customer_name") if members[0].get(f) is not None}}
	if len(members) == 1 and members[0].get("customer"):
		b["member"]["customer"] = members[0]["customer"]


def _flag_shared_identifiers(bundles: list[dict]) -> None:
	"""Keep accounts separate and move conflicting claims out of primary IDs."""
	holders = defaultdict(set)
	phones = defaultdict(set)
	for b in bundles:
		for row in (b["profile"] or {}).get("identifications", []):
			if row.get("id_number"):
				holders[(row["id_type"], normalise.key(row["id_number"]))].add(b["key"])
		if (b["profile"] or {}).get("phone"):
			phones[b["profile"]["phone"]].add(b["key"])

	by_key = {b["key"]: b for b in bundles}
	for (id_type, number), keys in holders.items():
		if len(keys) > 1:
			for k in keys:
				bundle=by_key[k]
				bundle.setdefault("conflicting_identifiers",set()).add((id_type,number))
				bundle["warnings"].append("Identification is claimed by multiple source accounts; retained for identity review, with accounts kept separate")
	for bundle in bundles:
		conflicts=bundle.pop("conflicting_identifiers",set())
		if not conflicts:continue
		profile=bundle["profile"]
		original=profile.get("identifications",[])
		retained=[];review=[];indices={}
		for index,row in enumerate(original):
			if (row["id_type"],normalise.key(row["id_number"])) in conflicts:
				review.append(row)
			else:
				indices[index]=len(retained);retained.append(row)
		profile["identifications"]=retained
		profile["legacy_identity_claims"]=json.dumps(review,ensure_ascii=False,sort_keys=True)
		for attachment in bundle["files"]:
			if attachment.get("purpose")=="identification":
				index=attachment["index"]
				if index in indices:attachment["index"]=indices[index]
				else:
					attachment["purpose"]="file"
					attachment.pop("index",None)
	for phone, keys in phones.items():
		if len(keys) > 1:
			for k in keys:
				by_key[k]["warnings"].append(f"phone {phone} is shared with " + ", ".join(sorted(keys - {k})))


def _hash(user, employees, applicants, members, snapshot, extended=False) -> str:
	if not extended and snapshot.get("_people_original"):
		original=snapshot["_people_original"]
		def originals(group,rows):return [original[group].get(row["name"],row) for row in rows]
		user=original["users"].get((user or {}).get("name"),user)
		employees=originals("employees",employees)
		applicants=originals("applicants",applicants)
		members=originals("members",members)
		snapshot={**snapshot,"memberships":original["memberships"]}
	names = {m["name"] for m in members}
	# Signing in is not a change to the person.
	user = {k: v for k, v in (user or {}).items() if k != "last_login"}
	payload = {
		"profile_mapping_version": profile_mapping.VERSION,
		"user": user,
		"employees": employees,
		"applicants": applicants,
		"members": members,
		"memberships": [m for m in snapshot["memberships"].values() if m.get("member") in names],
	}
	blob = json.dumps(payload, sort_keys=True, default=str)
	return hashlib.sha256(blob.encode()).hexdigest()
