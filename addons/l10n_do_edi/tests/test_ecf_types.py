from lxml import etree

from odoo.tests import tagged

from odoo.addons.l10n_do_edi.tools.xml_signer import verify_xml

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
        self.env['l10n_do_edi.ncf.range'].search([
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
