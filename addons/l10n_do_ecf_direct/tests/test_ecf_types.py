from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import Form, tagged

from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import verify_xml

from .common import EcfCase


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestConsumerInvoice(EcfCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_note_ranges()
        cls.consumer = cls.env['res.partner'].create({
            'name': 'Ana Pérez', 'country_id': cls.env.ref('base.do').id})

    def _consumer_invoice(self, price=100.0, partner=None, **kwargs):
        return self._invoice(
            [{'price_unit': price, 'tax': self.tax_exempt}], partner_id=(partner or self.consumer).id,
            l10n_latam_document_type_id=self.doc_32.id, **kwargs)

    def _summary(self, move):
        content = self._last_document(move).summary_xml.content
        self.assertTrue(verify_xml(content))
        return etree.fromstring(content)

    def test_small_invoice(self):
        move = self._consumer_invoice()
        root = self._generate(move)
        self._assert_values(root, {
            'TipoeCF': '32',
            'eNCF': 'E320000000001',
            'FechaVencimientoSecuencia': None,
            'RNCComprador': None,
            'IdentificadorExtranjero': None,
            'RazonSocialComprador': 'Ana Pérez',
            'InformacionReferencia': None,
            'MontoTotal': '100.00',
        })

    def test_expiry_of_the_range_is_never_sent(self):
        self.env['l10n_do_ecf_direct.ncf.range'].search([
            ('document_type_id', '=', self.doc_32.id)]).expiry_date = '2030-12-31'
        self._assert_values(self._generate(self._consumer_invoice()), {'FechaVencimientoSecuencia': None})

    def test_summary(self):
        move = self._invoice([
            {'price_unit': 100.0, 'tax': self.tax_18},
            {'price_unit': 200.0, 'tax': self.tax_16},
            {'price_unit': 300.0, 'tax': self.tax_0},
            {'price_unit': 400.0, 'tax': self.tax_exempt},
        ], l10n_latam_document_type_id=self.doc_32.id)
        self._generate(move)
        document = self._last_document(move)
        root = self._summary(move)
        self.assertEqual(root.tag, 'RFCE')
        self._assert_values(root, {
            'TipoeCF': '32',
            'eNCF': 'E320000000001',
            'TipoIngresos': '01',
            'TipoPago': '1',
            'RNCEmisor': '131880738',
            'RazonSocialEmisor': 'Mi Compañía & Asociados SRL',
            'FechaEmision': '01-12-2026',
            'RNCComprador': '101850043',
            'MontoGravadoTotal': '600.00',
            'MontoGravadoI1': '100.00',
            'MontoGravadoI2': '200.00',
            'MontoGravadoI3': '300.00',
            'MontoExento': '400.00',
            'TotalITBIS': '50.00',
            'TotalITBIS1': '18.00',
            'TotalITBIS2': '32.00',
            'TotalITBIS3': '0.00',
            'MontoTotal': '1050.00',
            'CodigoSeguridadeCF': document.security_code,
        })
        self.assertNotEqual(document.summary_filename, document.filename)

    def test_cedula(self):
        self.consumer.additional_identifiers = {'DO_CEDULA': '00113918205'}
        self._assert_values(self._generate(self._consumer_invoice()), {'RNCComprador': '00113918205'})

    def test_threshold(self):
        small = self._consumer_invoice(249999.99)
        self._generate(small)
        self.assertTrue(self._last_document(small).summary_xml)
        for price in (250000.0, 250000.01):
            large = self._consumer_invoice(price)
            self._assert_error(large, '250,000')
            self.assertFalse(self._last_document(large).summary_xml)
        self.consumer.additional_identifiers = {'DO_CEDULA': '00113918205'}
        root = self._generate(large)
        self._assert_values(root, {'RNCComprador': '00113918205', 'RazonSocialComprador': 'Ana Pérez'})
        self.assertFalse(self._last_document(large).summary_xml)

    def test_foreign_buyer(self):
        tourist = self.env['res.partner'].create({
            'name': 'John Smith', 'country_id': self.env.ref('base.us').id,
            'additional_identifiers': {'PASSPORT': 'X1234567'},
        })
        self._assert_values(self._generate(self._consumer_invoice(300000.0, tourist)), {
            'RNCComprador': None, 'IdentificadorExtranjero': 'X1234567', 'RazonSocialComprador': 'John Smith'})
        # Only asked for from RD$250,000
        self._assert_values(self._generate(self._consumer_invoice(100.0, tourist)), {'IdentificadorExtranjero': None})

    def test_note_on_a_large_consumer_invoice_identifies_the_buyer(self):
        self.consumer.additional_identifiers = {'DO_CEDULA': '00113918205'}
        origin = self._consumer_invoice(300000.0)
        self._generate(origin)
        note = self._credit_note(origin, post=False)
        note.invoice_line_ids.price_unit = 10.0
        note.action_post()
        self.consumer.additional_identifiers = False
        self._assert_error(note, '250,000')
        self.consumer.additional_identifiers = {'DO_CEDULA': '00113918205'}
        self._assert_values(self._generate(note), {'RNCComprador': '00113918205'})

    def test_note_on_a_small_consumer_invoice(self):
        origin = self._consumer_invoice()
        self._generate(origin)
        note = self._credit_note(origin)
        self._assert_values(self._generate(note), {'NCFModificado': 'E320000000001', 'RNCComprador': None})
        self.assertFalse(self._last_document(note).summary_xml)


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestNotes(EcfCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_note_ranges()
        cls.origin = cls._invoice()
        cls.origin.action_l10n_do_ecf_direct_send()

    # ---- Credit notes ----

    def test_full_credit_note(self):
        note = self._credit_note(self.origin, reason='Devolución')
        self.assertEqual(note.l10n_latam_document_type_id, self.doc_34)
        self._assert_values(self._generate(note), {
            'TipoeCF': '34',
            'eNCF': 'E340000000001',
            'IndicadorNotaCredito': '0',
            'FechaVencimientoSecuencia': None,
            'NCFModificado': 'E310000000001',
            'FechaNCFModificado': '01-12-2026',
            'CodigoModificacion': '1',
            'RazonModificacion': 'Devolución',
            'MontoItem': '100.00',
            'TotalITBIS': '18.00',
            'MontoTotal': '118.00',
        })

    def test_partial_credit_note(self):
        note = self._credit_note(self.origin, post=False)
        self.assertEqual(note.l10n_do_ecf_direct_modification_code, '1')
        note.invoice_line_ids.price_unit = 40.0
        self.assertEqual(note.l10n_do_ecf_direct_modification_code, '3')
        note.action_post()
        self._assert_values(self._generate(note), {'CodigoModificacion': '3', 'MontoTotal': '47.20'})

    def test_text_correction(self):
        note = self._credit_note(self.origin, l10n_do_ecf_direct_modification_code='2', reason='Dirección errónea')
        self.assertEqual(note.amount_total, 0)
        self._assert_values(self._generate(note), {
            'CodigoModificacion': '2', 'PrecioUnitarioItem': '0.0000', 'MontoItem': '0.00', 'MontoTotal': '0.00'})
        self.assertEqual(self.origin.amount_residual, 118.0)

    def test_reverse_and_create_invoice(self):
        note = self._credit_note(self.origin, modify=True)
        self.assertEqual(note.state, 'posted')
        self._assert_values(self._generate(note), {'CodigoModificacion': '1'})
        with self.assertRaisesRegex(UserError, 'cancel'):
            self._credit_note(self.origin, modify=True, l10n_do_ecf_direct_modification_code='2')

    def test_code_must_match_the_amount(self):
        note = self._credit_note(self.origin, post=False)
        for code, price in (('2', 40.0), ('3', 0.0)):
            note.invoice_line_ids.price_unit = price
            self.env.flush_all()  # a change of the total updates the code
            note.l10n_do_ecf_direct_modification_code = code
            with self.subTest(code=code), self.assertRaises(UserError), self.cr.savepoint():
                note.action_post()

    def test_cancelling_a_part_is_an_amount_correction(self):
        note = self._credit_note(self.origin, post=False)
        note.invoice_line_ids.price_unit = 40.0
        note.l10n_do_ecf_direct_modification_code = '1'
        note.action_post()
        self.assertEqual(note.l10n_do_ecf_direct_modification_code, '3')

    def test_thirty_days(self):
        origin = self._invoice(invoice_date='2026-01-01')
        self._generate(origin)
        note = self._credit_note(origin, date='2026-01-31')
        self._assert_values(self._generate(note), {'IndicadorNotaCredito': '0'})

    def test_more_than_thirty_days(self):
        origin = self._invoice(invoice_date='2026-01-01')
        self._generate(origin)
        with self.assertRaisesRegex(UserError, 'ITBIS'), self.cr.savepoint():
            self._credit_note(origin, date='2026-02-01')
        exempt = self._invoice([{'tax': self.tax_exempt}], invoice_date='2026-01-01')
        self._generate(exempt)
        note = self._credit_note(exempt, date='2026-02-01')
        self._assert_values(self._generate(note), {'IndicadorNotaCredito': '1'})

    def test_note_dated_before_the_original(self):
        with self.assertRaisesRegex(UserError, 'before'), self.cr.savepoint():
            self._credit_note(self.origin, date='2026-11-30')

    def test_credit_notes_cannot_exceed_the_original(self):
        first = self._credit_note(self.origin, post=False)
        first.invoice_line_ids.price_unit = 60.0
        first.action_post()
        second = self._credit_note(self.origin, post=False)
        second.invoice_line_ids.price_unit = 40.01
        with self.assertRaisesRegex(UserError, 'exceed'), self.cr.savepoint():
            second.action_post()
        second.invoice_line_ids.price_unit = 40.0
        second.action_post()

    def test_original_is_required_and_accepted(self):
        with self.assertRaisesRegex(UserError, 'original'), self.cr.savepoint():
            self._invoice(move_type='out_refund')
        unsigned = self._invoice()
        with self.assertRaisesRegex(UserError, 'accepted'), self.cr.savepoint():
            self._credit_note(unsigned)
        with self.assertRaisesRegex(UserError, 'original'), self.cr.savepoint():
            self._invoice(l10n_latam_document_type_id=self.doc_33.id)

    # ---- Debit notes ----

    def test_debit_note(self):
        note = self._debit_note(self.origin, reason='Mora')
        self.assertEqual(note.l10n_latam_document_type_id, self.doc_33)
        self._assert_values(self._generate(note), {
            'TipoeCF': '33',
            'eNCF': 'E330000000001',
            'IndicadorNotaCredito': None,
            'FechaVencimientoSecuencia': '31-12-2030',
            'NCFModificado': 'E310000000001',
            'FechaNCFModificado': '01-12-2026',
            'CodigoModificacion': '3',
            'RazonModificacion': 'Mora',
            'MontoTotal': '59.00',
        })

    def test_credit_note_on_a_debit_note(self):
        debit = self._debit_note(self.origin)
        self._generate(debit)
        self._assert_values(self._generate(self._credit_note(debit)), {
            'NCFModificado': 'E330000000001', 'CodigoModificacion': '1', 'RNCComprador': '101850043'})

    def test_debit_note_on_a_credit_note(self):
        credit = self._credit_note(self.origin)
        self._generate(credit)
        with self.assertRaisesRegex(UserError, 'debit note'), self.cr.savepoint():
            self._debit_note(credit)

    # ---- Screens ----

    def test_wizard_and_form(self):
        wizard = Form(self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=self.origin.ids))
        self.assertEqual(wizard.l10n_do_ecf_direct_modification_code, '1')
        wizard.date = '2026-12-10'
        wizard.l10n_do_ecf_direct_modification_code = '2'
        wizard.save().refund_moves()
        with Form(self.origin.reversal_move_ids, view='account.view_move_form') as form:
            self.assertTrue(form.l10n_do_ecf_direct_is_note)
            self.assertEqual(form.l10n_do_ecf_direct_modification_code, '2')
            form.l10n_do_ecf_direct_modification_reason = 'Corrige nombre'
        self.assertEqual(self.origin.reversal_move_ids.l10n_do_ecf_direct_modification_reason, 'Corrige nombre')
