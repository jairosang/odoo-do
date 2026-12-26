from lxml import etree
from psycopg2 import IntegrityError

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.l10n_do_edi.tools.xml_signer import NS, verify_xml

from .common import L10nDoEdiCommon


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestEcf(L10nDoEdiCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.certificate = cls._create_certificate()

    def _last_document(self, move):
        return move.l10n_do_edi_document_ids.sorted('id')[-1:]

    def _generate(self, move):
        """Generation validates against the official XSD, so a signed state implies a valid file."""
        move.action_l10n_do_edi_generate()
        document = self._last_document(move)
        self.assertEqual(document.state, 'signed', document.error)
        content = document.signed_xml.content
        self.assertTrue(verify_xml(content))
        return etree.fromstring(content)

    def _assert_error(self, move, message):
        move.action_l10n_do_edi_generate()
        self.assertEqual(move.l10n_do_edi_state, 'error')
        self.assertFalse(self._last_document(move).signed_xml)
        self.assertRegex(self._last_document(move).error, message)

    def _assert_values(self, root, expected):
        self.assertEqual({tag: root.findtext('.//' + tag) for tag in expected}, expected)

    # ---- Content ----

    def test_simple_invoice(self):
        move = self._invoice()
        root = self._generate(move)
        self._assert_values(root, {
            'TipoeCF': '31',
            'eNCF': 'E310000000001',
            'FechaVencimientoSecuencia': '31-12-2030',
            'IndicadorMontoGravado': '0',
            'TipoIngresos': '01',
            'TipoPago': '1',
            'FechaLimitePago': None,
            'RNCEmisor': '131880738',
            'RazonSocialEmisor': 'Mi Compañía & Asociados SRL',
            'DireccionEmisor': 'Calle El Conde 1, Santo Domingo',
            'FechaEmision': '01-12-2026',
            'RNCComprador': '101850043',
            'RazonSocialComprador': 'Peña & Hijos <Ñ> SRL',
            'MontoGravadoTotal': '100.00',
            'MontoGravadoI1': '100.00',
            'MontoGravadoI2': None,
            'MontoExento': None,
            'ITBIS1': '18',
            'TotalITBIS': '18.00',
            'TotalITBIS1': '18.00',
            'MontoTotal': '118.00',
        })
        document = move.l10n_do_edi_document_ids
        self.assertEqual(document.filename, '131880738E310000000001.xml')
        self.assertEqual(document.security_code, root.findtext('.//{%s}SignatureValue' % NS)[:6])

    def test_no_empty_tags_nor_blanks(self):
        root = self._generate(self._invoice())
        for node in root.iter():
            if len(node):
                self.assertFalse(node.text, node.tag)
            elif not node.tag.startswith('{'):
                self.assertTrue(node.text, node.tag)
            self.assertFalse(node.tail, node.tag)

    def test_all_itbis_rates(self):
        move = self._invoice([
            {'price_unit': 100.0, 'tax': self.tax_18},
            {'price_unit': 200.0, 'tax': self.tax_16},
            {'price_unit': 300.0, 'tax': self.tax_0},
            {'price_unit': 400.0, 'tax': self.tax_exempt},
        ])
        root = self._generate(move)
        self.assertEqual([n.text for n in root.iter('IndicadorFacturacion')], ['1', '2', '3', '4'])
        self._assert_values(root, {
            'MontoGravadoTotal': '600.00',
            'MontoGravadoI1': '100.00',
            'MontoGravadoI2': '200.00',
            'MontoGravadoI3': '300.00',
            'MontoExento': '400.00',
            'ITBIS1': '18',
            'ITBIS2': '16',
            'ITBIS3': '0',
            'TotalITBIS': '50.00',
            'TotalITBIS1': '18.00',
            'TotalITBIS2': '32.00',
            'TotalITBIS3': '0.00',
            'MontoTotal': '1050.00',
        })

    def test_exempt_only(self):
        root = self._generate(self._invoice([{'tax': self.tax_exempt}]))
        self._assert_values(root, {
            'IndicadorMontoGravado': None,
            'MontoGravadoTotal': None,
            'TotalITBIS': None,
            'MontoExento': '100.00',
            'MontoTotal': '100.00',
        })

    def test_discount(self):
        root = self._generate(self._invoice([{'price_unit': 50.0, 'quantity': 3, 'discount': 10}]))
        self._assert_values(root, {
            'CantidadItem': '3.00',
            'PrecioUnitarioItem': '50.0000',
            'DescuentoMonto': '15.00',
            'TipoSubDescuento': '$',
            'MontoSubDescuento': '15.00',
            'MontoItem': '135.00',
            'MontoTotal': '159.30',
        })

    def test_price_with_itbis_included(self):
        tax = self.tax_18.copy({'name': '18% incl.', 'price_include_override': 'tax_included'})
        root = self._generate(self._invoice([{'price_unit': 118.0, 'quantity': 2, 'tax': tax}]))
        self._assert_values(root, {
            'PrecioUnitarioItem': '100.0000',
            'MontoItem': '200.00',
            'MontoTotal': '236.00',
        })

    def test_totals_always_match_the_invoice(self):
        for lines in (
            [{'price_unit': 0.333, 'quantity': 7}] * 9,
            [{'price_unit': 33.335, 'discount': 7.5}, {'price_unit': 19.99, 'quantity': 3, 'tax': self.tax_16}] * 4,
            [{'price_unit': 10.005}, {'price_unit': 10.005, 'tax': self.tax_exempt}],
        ):
            move = self._invoice(lines)
            root = self._generate(move)
            total = lambda tag: sum(float(n.text) for n in root.iter(tag))
            self.assertAlmostEqual(total('MontoTotal'), move.amount_total, places=2)
            self.assertAlmostEqual(total('TotalITBIS'), move.amount_tax, places=2)
            self.assertAlmostEqual(total('MontoItem'), move.amount_untaxed, places=2)

    def test_credit_payment(self):
        root = self._generate(self._invoice(invoice_date_due='2026-12-31'))
        self._assert_values(root, {'TipoPago': '2', 'FechaLimitePago': '31-12-2026'})

    def test_goods_services_and_long_names(self):
        self.product_a.type = 'consu'
        name = 'Descripción larga ' * 10
        root = self._generate(self._invoice([
            {'product_id': self.product_a.id, 'name': 'Café'},
            {'name': name + '\nsegunda línea'},
        ]))
        self.assertEqual([n.text for n in root.iter('IndicadorBienoServicio')], ['1', '2'])
        self.assertEqual(len(list(root.iter('NombreItem'))[1].text), 80)
        self.assertEqual(root.findtext('.//DescripcionItem'), name + 'segunda línea')

    # ---- Unsupported or incomplete invoices ----

    def test_foreign_currency(self):
        usd = self.env.ref('base.USD')
        usd.active = True
        self._assert_error(self._invoice(currency_id=usd.id), 'DOP')

    def test_unsupported_taxes(self):
        self._assert_error(self._invoice([{'tax': self.tax_18 + self.tax_tip}]), 'ITBIS')
        self._assert_error(self._invoice([{'tax': self.tax_18_of_10}]), 'ITBIS')
        self._assert_error(self._invoice([{'tax': self.env['account.tax']}]), 'ITBIS')

    def test_negative_line(self):
        self._assert_error(self._invoice([{'price_unit': 500.0}, {'price_unit': -100.0}]), 'negative')

    def test_too_many_lines(self):
        self._assert_error(self._invoice([{'price_unit': 1.0}] * 1001), '1,?000')

    def test_missing_identification(self):
        move = self._invoice()
        self.partner_a.vat = False
        self._assert_error(move, 'RNC')
        self.partner_a.vat = '101850043'
        self.company.vat = False
        self._assert_error(move, 'RNC')

    def test_missing_address(self):
        move = self._invoice()
        self.company.write({'street': False, 'city': False})
        self._assert_error(move, 'address')

    def test_unsupported_document_type(self):
        doc_32 = self.env.ref('l10n_do.ecf_32')
        self._create_range(1, 10, expiry=False, document_type=doc_32)
        move = self._invoice(l10n_latam_document_type_id=doc_32.id)
        self.assertFalse(move.l10n_do_edi_can_generate)
        with self.assertRaises(UserError):
            move.action_l10n_do_edi_generate()

    # ---- Certificate ----

    def test_no_certificate(self):
        self.certificate.unlink()
        self._assert_error(self._invoice(), 'certificate')

    def test_expired_certificate(self):
        self.certificate.unlink()
        self._create_certificate(valid_from_days=-10, valid_to_days=-1)
        self._assert_error(self._invoice(), 'certificate')

    # ---- Lifecycle ----

    def test_retry_after_error(self):
        self.certificate.scope = 'general'
        move = self._invoice()
        self._assert_error(move, 'certificate')
        self.assertTrue(move.l10n_do_edi_can_generate)
        self.certificate.scope = 'dgii'
        self._generate(move)
        self.assertEqual(move.l10n_do_edi_state, 'signed')
        self.assertEqual(move.l10n_do_edi_document_ids.sorted('id').mapped('state'), ['error', 'signed'])

    def test_signed_invoice_is_locked(self):
        move = self._invoice()
        self.assertTrue(move.show_reset_to_draft_button)
        self._generate(move)
        self.assertFalse(move.show_reset_to_draft_button)
        self.assertFalse(move.l10n_do_edi_can_generate)
        with self.assertRaises(UserError):
            move.action_l10n_do_edi_generate()
        with self.assertRaises(UserError):
            move.button_draft()
        with self.assertRaises(UserError):
            move.button_cancel()

    @mute_logger('odoo.sql_db')
    def test_database_refuses_two_signed_documents(self):
        move = self._invoice()
        self._generate(move)
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            move.l10n_do_edi_document_ids.sudo().copy()

    def test_invoicing_user_can_generate(self):
        user = self.env['res.users'].create({
            'name': 'Facturador', 'login': 'facturador',
            'company_id': self.company.id, 'company_ids': [(6, 0, self.company.ids)],
            'group_ids': [(6, 0, self.env.ref('account.group_account_invoice').ids)],
        })
        move = self._invoice()
        move.with_user(user).action_l10n_do_edi_generate()
        self.assertEqual(move.with_user(user).l10n_do_edi_state, 'signed', move.l10n_do_edi_document_ids.error)
