"""Preserve public record numbers without silent adoption.

A number the old site issued belongs to the person who holds it there. When
this site has since given the same number to somebody it created itself (the
post-import repair made volunteers from approved applications and numbered
them here), that record moves to the next free number and every link follows
(user decision, 27 December 2026). A number that came from the old site never
moves: two old records claiming one number still stops for review.
"""

RENUMBERED = ("VMMS Volunteer", "VMMS Member", "VMMS Membership")
PAYMENT = "OneRC Payment Transaction"


def original_name(names):
    names = [str(name) for name in names if name is not None and str(name)]
    if len(names) != 1:
        raise ValueError('A native identity needs exactly one original source identifier; review shared identities first.')
    return names[0]


def assert_same_name(target, source_names):
    if str(target) != original_name(source_names):
        raise ValueError('The existing destination record has a different original identifier; review adoption without renumbering.')


def from_old_site(doctype, name):
    # Every volunteer and member the import writes or adopts has a ledger row.
    import frappe
    return bool(frappe.db.exists('Legacy Migration Record', {'target_doctype': doctype, 'target_name': name}))


def next_number(doctype):
    """The next number this site would issue. The import has already raised the
    counters past the old site's highest (naming_continuity)."""
    import frappe
    from frappe.model.naming import set_new_name
    for _attempt in range(1000):
        doc = frappe.new_doc(doctype)
        set_new_name(doc)
        if not frappe.db.exists(doctype, doc.name):
            return doc.name
    raise ValueError(f'No free number was found for {doctype}; review its numbering.')


def give_up_number(doctype, name, profile):
    """Move a record this site created off a number the old site issued.
    Runs inside the person's savepoint: if they fail, the number moves back."""
    import frappe
    from frappe.model.rename_doc import rename_doc
    # One person has one volunteer and one member record, so a record of theirs
    # already here is a review question. Memberships are many to a person.
    theirs = doctype != 'VMMS Membership' and frappe.db.get_value(doctype, name, 'red_profile') == profile
    if doctype not in RENUMBERED or theirs or from_old_site(doctype, name):
        raise ValueError(f'{doctype} {name} already exists; resolve its identity before import.')
    new = next_number(doctype)
    rename_doc(doctype, name, new, force=True, ignore_permissions=True, show_alert=False, rebuild_search=False)
    # The payments app names what a payment is for in plain text, which a rename
    # does not follow. Left behind, a late confirmation would pay for whoever
    # takes the number.
    if frappe.db.table_exists(PAYMENT):
        for payment in frappe.get_all(PAYMENT, filters={'source_doctype': doctype, 'source_document': name}, pluck='name'):
            frappe.db.set_value(PAYMENT, payment, 'source_document', new, update_modified=False)
    return {'doctype': doctype, 'number': name, 'now': new}


def free_membership_number(name, renumbered):
    """The same rule for a membership, which historical.insert writes."""
    import frappe
    if frappe.db.exists('VMMS Membership', name):
        renumbered.append(give_up_number('VMMS Membership', name, None))


def create(doctype, profile, source_names, values, renumbered=None):
    import frappe
    name = original_name(source_names)
    if frappe.db.exists(doctype, name):
        moved = give_up_number(doctype, name, profile)
        if renumbered is not None:
            renumbered.append(moved)
    doc = frappe.get_doc({'doctype': doctype, 'red_profile': profile, **values})
    doc.insert(ignore_permissions=True, set_name=name)
    return doc
