from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged

from .common import L10nDoEcfDirectCommon


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestNumbering(L10nDoEcfDirectCommon):

    def test_first_and_next_number(self):
        first, second = self._invoice(), self._invoice()
        self.assertEqual(first.l10n_latam_document_type_id, self.doc_31)
        self.assertEqual(first.name, 'E31 0000000001')
        self.assertEqual(second.name, 'E31 0000000002')
        self.assertEqual(first.l10n_do_ecf_direct_encf, 'E310000000001')

    def test_range_not_starting_at_one(self):
        self.ncf_range.write({'first_number': 501, 'last_number': 600})
        self.assertEqual(self._invoice().l10n_do_ecf_direct_encf, 'E310000000501')

    def test_batch_posting_moves_on_to_the_next_range(self):
        self.ncf_range.last_number = 2
        self._create_range(101, 200)
        moves = self._invoice(post=False) + self._invoice(post=False) + self._invoice(post=False) + self._invoice(post=False)
        moves.action_post()
        self.assertEqual(sorted(moves.mapped('l10n_do_ecf_direct_encf')), [
            'E310000000001', 'E310000000002', 'E310000000101', 'E310000000102',
        ])

    def test_exhausted_range(self):
        self.ncf_range.last_number = 1
        self._invoice()
        with self.assertRaisesRegex(UserError, 'E310000000002'):
            self._invoice()

    def test_expired_range(self):
        self.ncf_range.expiry_date = '2026-11-30'
        with self.assertRaises(UserError):
            self._invoice()

    def test_no_range(self):
        self.ncf_range.unlink()
        with self.assertRaises(UserError):
            self._invoice()

    def test_numbers_are_shared_between_journals(self):
        other_journal = self.journal.copy({'code': 'INV2', 'l10n_latam_use_documents': True})
        self._invoice()
        self.assertEqual(self._invoice(journal_id=other_journal.id).name, 'E31 0000000002')
        self.assertEqual(self._invoice().name, 'E31 0000000003')

    def test_document_types_are_numbered_separately(self):
        doc_32 = self.env.ref('l10n_do.ecf_32')
        self._create_range(1, 10, expiry=False, document_type=doc_32)
        self._invoice()
        self.assertEqual(self._invoice(l10n_latam_document_type_id=doc_32.id).name, 'E32 0000000001')
        self.assertEqual(self._invoice().name, 'E31 0000000002')

    def test_other_journals_are_unaffected(self):
        self.ncf_range.unlink()
        self.journal.l10n_latam_use_documents = False
        self.assertNotIn('E31', self._invoice().name)

        self.company_data['default_journal_purchase'].l10n_latam_use_documents = True
        bill = self.init_invoice('in_invoice', partner=self.partner_a, invoice_date='2026-12-01', amounts=[100.0])
        bill.l10n_latam_document_type_id = self.doc_31
        bill.l10n_latam_document_number = '0000000777'
        bill.action_post()
        self.assertEqual(bill.name, 'E31 0000000777')
        self.assertFalse(bill.l10n_do_ecf_direct_encf)

    def test_range_constraints(self):
        with self.assertRaises(ValidationError):
            self._create_range(1000, 1100)  # overlaps
        with self.assertRaises(ValidationError):
            self._create_range(3000, 2000)
        with self.assertRaises(ValidationError):
            self._create_range(0, 0)
        with self.assertRaises(ValidationError):
            self._create_range(2000, 3000, expiry=False)
