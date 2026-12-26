from unittest.mock import patch

from psycopg2.errors import UniqueViolation

from odoo.exceptions import UserError
from odoo.tests import Form, tagged
from odoo.tools import mute_logger

from odoo.addons.l10n_do_ecf_direct.tools.printed_invoice import get_print_values

from . import fake_dgii
from .common import EcfCase


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestSelfIssued(EcfCase):
    """Documents that the company issues for its own purchases: types 41 and 43."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.purchase_journal = cls.company_data['default_journal_purchase']
        cls.purchase_journal.l10n_latam_use_documents = True
        cls.doc_41 = cls.env.ref('l10n_do_ecf_direct.ecf_41')
        cls.doc_43 = cls.env.ref('l10n_do_ecf_direct.ecf_43')
        cls._create_range(1, 50, document_type=cls.doc_41)
        cls._create_range(1, 50, document_type=cls.doc_43)
        cls._create_range(1, 50, expiry=False, document_type=cls.doc_34)
        chart = cls.env['account.chart.template'].with_company(cls.company)
        cls.tax_goods = chart.ref('tax_group_nonformal_100')
        cls.tax_services = chart.ref('tax_group_person_services_15')
        cls.tax_technical = chart.ref('tax_group_person_construction_3')
        cls.tax_18_purchase = chart.ref('tax_18_purch')
        cls.tax_exempt_purchase = chart.ref('tax_0_purch')
        cls.goods = cls.product_a
        cls.goods.type = 'consu'
        cls.supplier = cls.env['res.partner'].create({
            'name': 'Juan Pérez', 'country_id': cls.env.ref('base.do').id, 'street': 'Calle 2',
            'additional_identifiers': {'DO_CEDULA': '00113918205'},
        })

    @classmethod
    def _bill(cls, document_type, lines, post=True, **kwargs):
        return cls._invoice(
            lines, post=post, move_type='in_invoice', partner_id=kwargs.pop('partner_id', cls.supplier.id),
            journal_id=cls.purchase_journal.id, l10n_latam_document_type_id=document_type.id, **kwargs)

    def _bill_41(self, **kwargs):
        return self._bill(self.doc_41, [
            {'name': 'Tomates', 'product_id': self.goods.id, 'tax': self.tax_goods, 'price_unit': 1000.0},
            {'name': 'Asesoría', 'tax': self.tax_services, 'price_unit': 500.0},
        ], **kwargs)

    def _bill_43(self, **kwargs):
        return self._bill(self.doc_43, [
            {'name': 'Peaje', 'tax': self.env['account.tax'], 'price_unit': 100.0, 'quantity': 3},
            {'name': 'Parqueo', 'tax': self.tax_exempt_purchase, 'price_unit': 200.0, 'discount': 10},
        ], **kwargs)

    # ---- Type 41 ----

    def test_41(self):
        bill = self._bill_41()
        self.assertEqual(bill.l10n_do_ecf_direct_encf, 'E410000000001')
        self.assertAlmostEqual(bill.amount_total, 1425.0)
        root = self._generate(bill)
        self._assert_values(root, {
            'TipoeCF': '41', 'RNCEmisor': '131880738', 'RNCComprador': '00113918205', 'RazonSocialComprador': 'Juan Pérez',
            'TipoIngresos': None, 'TipoPago': '1', 'MontoGravadoTotal': '1500.00', 'TotalITBIS': '270.00',
            'MontoTotal': '1770.00', 'TotalITBISRetenido': '270.00', 'TotalISRRetencion': '75.00',
        })
        goods, service = root.iterfind('.//Item')
        self._assert_values(goods, {
            'IndicadorAgenteRetencionoPercepcion': '1', 'MontoITBISRetenido': '180.00', 'MontoISRRetenido': None,
            'IndicadorBienoServicio': '1'})
        self._assert_values(service, {
            'MontoITBISRetenido': '90.00', 'MontoISRRetenido': '75.00', 'IndicadorBienoServicio': '2'})
        self.assertIn('/testecf/recepcion/', self.dgii.received[0]['path'])
        self.assertFalse(bill.l10n_do_ecf_direct_can_deliver)

    def test_41_technical_and_exempt(self):
        root = self._generate(self._bill(self.doc_41, [
            {'name': 'Plomería', 'tax': self.tax_technical, 'price_unit': 333.33},
            {'name': 'Víveres', 'product_id': self.goods.id, 'tax': self.tax_exempt_purchase, 'price_unit': 50.0},
        ]))
        self._assert_values(root, {
            'MontoGravadoTotal': '333.33', 'MontoExento': '50.00', 'TotalITBIS': '60.00', 'TotalITBISRetenido': '60.00',
            'TotalISRRetencion': '10.00', 'MontoTotal': '443.33'})
        self.assertEqual([node.text for node in root.iter('MontoITBISRetenido')], ['60.00', '0.00'])

    def test_41_rounding(self):
        """The ITBIS withheld is the same as the one of the line, with amounts that must be rounded."""
        self._generate(self._bill(self.doc_41, [
            {'name': f'Artículo {i}', 'product_id': self.goods.id, 'tax': self.tax_goods, 'price_unit': price, 'quantity': 3}
            for i, price in enumerate((0.07, 33.335, 19.99, 1.11, 7.77))]))

    def test_41_errors(self):
        def check(message, partner=self.supplier, **line):
            self._assert_error(self._bill(
                self.doc_41, [{'name': 'X', 'tax': self.tax_goods, **line}], partner_id=partner.id), message)
        check("withholds 0.00", tax=self.tax_18_purchase)
        check("exactly one tax", tax=self.env['account.tax'])
        check("only accepts for services", product_id=self.goods.id, tax=self.tax_services)
        check("Set the Cédula or RNC", partner=self.env['res.partner'].create({'name': 'Sin cédula'}))
        self.assertFalse(self.dgii.received)

    def test_isr_warning(self):
        bill = self._bill(self.doc_41, [{'tax': self.tax_goods}], post=False)
        self.assertIn("income tax", bill.l10n_do_ecf_direct_bill_warning)
        bill.invoice_line_ids.product_id = self.goods
        self.assertFalse(bill.l10n_do_ecf_direct_bill_warning)
        self.assertFalse(self._bill_41().l10n_do_ecf_direct_bill_warning)
        self.assertFalse(self._bill_43().l10n_do_ecf_direct_bill_warning)

    # ---- Type 43 ----

    def test_43(self):
        bill = self._bill_43(partner_id=self.env['res.partner'].create({'name': 'Empleado'}).id)
        self.assertEqual(bill.l10n_do_ecf_direct_encf, 'E430000000001')
        root = self._generate(bill)
        self.assertIsNone(root.find('.//Comprador'))
        self._assert_values(root, {
            'TipoPago': None, 'TotalITBIS': None, 'MontoExento': '480.00', 'MontoTotal': '480.00', 'Retencion': None,
            'DescuentoMonto': None})
        self.assertEqual([node.text for node in root.iter('PrecioUnitarioItem')], ['100.0000', '180.0000'])

    def test_43_taxes(self):
        for tax in (self.tax_18_purchase, self.tax_goods):
            self._assert_error(self._bill(self.doc_43, [{'tax': tax}]), "cannot have taxes")

    # ---- Numbering ----

    def test_numbering(self):
        """Only these types take our numbers in the purchase journal."""
        other_journal = self.purchase_journal.copy({'l10n_latam_use_documents': True})
        bills = self._bill_41() + self._bill_43() + self._bill_41()
        self.assertEqual(bills.mapped('l10n_do_ecf_direct_encf'), ['E410000000001', 'E430000000001', 'E410000000002'])
        bill = self._bill_41(post=False)
        bill.journal_id = other_journal
        bill.action_post()
        self.assertEqual(bill.l10n_do_ecf_direct_encf, 'E410000000003')

        supplier_bill = self._bill(
            self.doc_31, [{'tax': self.tax_18_purchase}], partner_id=self.partner_a.id, post=False)
        self.assertTrue(supplier_bill.l10n_latam_manual_document_number)
        supplier_bill.l10n_latam_document_number = '0000000777'
        supplier_bill.action_post()
        self.assertFalse(supplier_bill.l10n_do_ecf_direct_encf)
        self.assertFalse(supplier_bill.l10n_do_ecf_direct_can_send)
        self.assertEqual(self._invoice().l10n_do_ecf_direct_encf, 'E310000000001')

    @mute_logger('odoo.sql_db')
    def test_unique_number(self):
        first, second = self._bill_41(), self._bill_41(partner_id=self.supplier.copy().id)
        with self.assertRaises(UniqueViolation), self.env.cr.savepoint():
            second.name = first.name
            second.flush_recordset()

    def test_no_range(self):
        self.env['l10n_do_ecf_direct.ncf.range'].search([('document_type_id', '=', self.doc_43.id)]).unlink()
        with self.assertRaisesRegex(UserError, "not in a range"):
            self._bill_43()

    def test_form(self):
        with Form(self.env['account.move'].with_context(default_move_type='in_invoice')) as form:
            form.partner_id = self.supplier
            form.invoice_date = '2026-12-01'
            form.l10n_latam_document_type_id = self.doc_41
            self.assertFalse(form.l10n_latam_manual_document_number)
            with form.invoice_line_ids.new() as line:
                line.product_id = self.goods
                line.price_unit = 10
                line.tax_ids.clear()
                line.tax_ids.add(self.tax_goods)
        bill = form.save()
        bill.action_post()
        self.assertEqual(bill.l10n_do_ecf_direct_encf, 'E410000000001')

    # ---- Corrections ----

    def test_rejected(self):
        bill = self._bill_41()
        self.dgii.result = fake_dgii.REJECTED
        bill.action_l10n_do_ecf_direct_send()
        self.assertEqual(bill.l10n_do_ecf_direct_state, 'rejected')
        self.dgii.result = fake_dgii.ACCEPTED
        bill.button_draft()
        bill.action_post()
        self.assertEqual(bill.l10n_do_ecf_direct_encf, 'E410000000002')
        self._generate(bill)

    def test_credit_note(self):
        bill = self._bill_41()
        with self.assertRaisesRegex(UserError, "must be accepted"):
            self._credit_note(bill)
        self._generate(bill)
        bill.reversal_move_ids.unlink()
        note = self._credit_note(bill)
        self.assertEqual((note.move_type, note.l10n_do_ecf_direct_encf), ('in_refund', 'E340000000001'))
        root = self._generate(note)
        self._assert_values(root, {
            'TipoeCF': '34', 'TipoIngresos': '01', 'NCFModificado': 'E410000000001', 'CodigoModificacion': '1',
            'RNCComprador': '00113918205', 'MontoTotal': '1770.00', 'TotalITBISRetenido': '270.00',
            'TotalISRRetencion': '75.00'})
        with self.assertRaisesRegex(UserError, "cannot exceed"):
            self._credit_note(bill)
        # The credit notes of customers share the numbers
        invoice = self._invoice()
        self._generate(invoice)
        self.assertEqual(self._credit_note(invoice).l10n_do_ecf_direct_encf, 'E340000000002')

    def test_late_credit_note(self):
        """The ITBIS counts even if it was withheld, when the taxes add up to zero."""
        bill = self._bill(self.doc_41, [{'product_id': self.goods.id, 'tax': self.tax_goods}], invoice_date='2026-10-01')
        self._generate(bill)
        with self.assertRaisesRegex(UserError, "30 days"):
            self._credit_note(bill)

    def test_unsupported_notes(self):
        expense = self._bill_43()
        self._generate(expense)
        with self.assertRaisesRegex(UserError, "type 43"):
            self._credit_note(expense)
        purchase = self._bill_41()
        self._generate(purchase)
        with self.assertRaisesRegex(UserError, "Debit notes of the purchases"):
            self._debit_note(purchase)

    def test_supplier_credit_note(self):
        """The credit note of a normal supplier keeps their number."""
        bill = self._bill(self.doc_31, [{'tax': self.tax_18_purchase}], partner_id=self.partner_a.id, post=False)
        bill.l10n_latam_document_number = '0000000777'
        bill.action_post()
        note = self._credit_note(bill, post=False)
        self.assertTrue(note.l10n_latam_manual_document_number)
        note.l10n_latam_document_number = '0000000005'
        note.action_post()
        self.assertFalse(note.l10n_do_ecf_direct_encf)

    # ---- Printing ----

    def test_print(self):
        for bill, title in ((self._bill_41(), 'Compras Electrónico'), (self._bill_43(), 'Gastos Menores Electrónico')):
            with self.assertRaisesRegex(UserError, "accepted the e-CF"):
                self.env['ir.actions.report']._pre_render_qweb_pdf('account.account_invoices', bill.ids)
            self._generate(bill)
            html = self.env['ir.actions.report']._render_qweb_html('account.account_invoices', bill.ids)[0].decode()
            self.assertIn(title, html)
            self.assertEqual('RNC Cliente' in html, bill.l10n_latam_document_type_id == self.doc_41)
            self.assertEqual('ITBIS Retenido' in html, bill.l10n_latam_document_type_id == self.doc_41)
        content = self._last_document(self.env['account.move'].search([('l10n_do_ecf_direct_state', '=', 'accepted')], limit=1))
        self.assertTrue(get_print_values(content.signed_xml.content)['pages'])

    def test_simulation(self):
        self.company.l10n_do_ecf_direct_environment = 'certecf'
        bill = self._bill_43()
        self._generate(bill)
        with patch.object(
            self.env.registry['ir.actions.report'], '_render_qweb_pdf', lambda *args, **kwargs: (b'%PDF', 'pdf')):
            self.assertTrue(bill.action_l10n_do_ecf_direct_download_simulation()['res_id'])
