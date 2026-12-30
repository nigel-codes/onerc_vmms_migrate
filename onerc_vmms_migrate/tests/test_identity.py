from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
import frappe


class TestOriginalRecordIdentity(TestCase):
    def test_new_record_uses_the_exact_source_name_without_consuming_a_series(self):
        from onerc_vmms_migrate.identity import create
        doc = MagicMock()
        with patch.object(frappe, 'db', SimpleNamespace(exists=lambda *a: False)), patch.object(frappe, 'get_doc', return_value=doc):
            create('VMMS Volunteer', 'profile', ['VOL-26-031709'], {'home_geo_node': 'county'})
        doc.insert.assert_called_once_with(ignore_permissions=True, set_name='VOL-26-031709')

    def test_multiple_old_member_numbers_are_not_silently_coalesced(self):
        from onerc_vmms_migrate.identity import create
        with self.assertRaisesRegex(ValueError, 'one original'):
            create('VMMS Member', 'profile', ['VM-MEM-1', 'VM-MEM-2'], {})

    def occupied(self, holder='someone else', from_old=False):
        """A site where VOL-26-032399 is taken; the counter would issue 032676 (also taken), then 032677."""
        from onerc_vmms_migrate import identity
        taken = {'VOL-26-032399', 'VOL-26-032676'}
        issued = iter(['VOL-26-032676', 'VOL-26-032677'])
        db = SimpleNamespace(
            exists=lambda dt, name: from_old if dt.startswith('Legacy') else name in taken,
            get_value=lambda *a: holder, table_exists=lambda dt: False)
        doc = MagicMock()
        return (identity, doc, patch.object(frappe, 'db', db), patch.object(frappe, 'get_doc', return_value=doc),
            patch.object(frappe, 'new_doc', side_effect=lambda dt: SimpleNamespace(name=None)),
            patch('frappe.model.naming.set_new_name', side_effect=lambda d: setattr(d, 'name', next(issued))),
            patch('frappe.model.rename_doc.rename_doc'))

    def test_a_record_made_here_gives_its_number_to_the_old_sites_holder(self):
        identity, doc, a, b, c, d, rename = self.occupied()
        moved = []
        with a, b, c, d, rename as renamed:
            identity.create('VMMS Volunteer', 'profile', ['VOL-26-032399'], {}, renumbered=moved)
        self.assertEqual(renamed.call_args.args, ('VMMS Volunteer', 'VOL-26-032399', 'VOL-26-032677'))
        doc.insert.assert_called_once_with(ignore_permissions=True, set_name='VOL-26-032399')
        self.assertEqual(moved, [{'doctype': 'VMMS Volunteer', 'number': 'VOL-26-032399', 'now': 'VOL-26-032677'}])

    def test_a_number_from_the_old_site_or_of_the_same_person_never_moves(self):
        for doctype, options in (('VMMS Volunteer', {'from_old': True}), ('VMMS Volunteer', {'holder': 'profile'}),
                ('VMMS Membership', {'from_old': True}), ('VMMS Card', {})):
            with self.subTest(doctype=doctype, **options):
                identity, doc, a, b, c, d, rename = self.occupied(**options)
                with a, b, c, d, rename as renamed:
                    with self.assertRaisesRegex(ValueError, 'already exists'):
                        identity.create(doctype, 'profile', ['VOL-26-032399'], {})
                renamed.assert_not_called()
                doc.insert.assert_not_called()

    def test_a_membership_made_here_gives_its_number_up_and_a_free_one_is_left_alone(self):
        identity, doc, a, b, c, d, rename = self.occupied()
        moved = []
        with a, b, c, d, rename as renamed:
            identity.free_membership_number('VOL-26-032399', moved)
            identity.free_membership_number('VOL-26-000001', moved)
        renamed.assert_called_once()
        self.assertEqual(moved, [{'doctype': 'VMMS Membership', 'number': 'VOL-26-032399', 'now': 'VOL-26-032677'}])

    def test_payments_follow_the_membership_that_moved(self):
        identity, doc, a, b, c, d, rename = self.occupied()
        with a, b, c, d, rename:
            frappe.db.table_exists, frappe.db.set_value = lambda dt: True, MagicMock()
            with patch.object(frappe, 'get_all', return_value=['PAY-1']) as found:
                identity.free_membership_number('VOL-26-032399', [])
            self.assertEqual(found.call_args.kwargs['filters'],
                {'source_doctype': 'VMMS Membership', 'source_document': 'VOL-26-032399'})
            frappe.db.set_value.assert_called_once_with(
                'OneRC Payment Transaction', 'PAY-1', 'source_document', 'VOL-26-032677', update_modified=False)

    def test_an_adopted_target_cannot_change_the_public_number(self):
        from onerc_vmms_migrate.identity import assert_same_name
        with self.assertRaisesRegex(ValueError, 'original identifier'):
            assert_same_name('VOL-00001', ['VOL-26-031709'])
