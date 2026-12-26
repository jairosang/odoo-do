from urllib.parse import parse_qsl, urlsplit

from lxml import etree, html

from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.l10n_do_ecf_direct.tools.printed_invoice import get_qr_image

from .common import EcfCase


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestPrintedInvoice(EcfCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_note_ranges()
        cls.report = cls.env.ref('account.account_invoices')

    def _html(self, move):
        content = self.env['ir.actions.report']._render_qweb_html(self.report, move.ids)[0]
        return html.fromstring(content)

    def _text(self, node):
        return ' '.join(node.text_content().split())

    # ---- QR ----

    def _qr(self, move):
        url = urlsplit(self._last_document(move)._get_qr_url())
        return f'{url.scheme}://{url.netloc}{url.path}', dict(parse_qsl(url.query))

    def test_qr_of_a_tax_invoice(self):
        move = self._invoice()
        root = self._generate(move)
        document = self._last_document(move)
        address, parameters = self._qr(move)
        self.assertEqual(address, 'https://ecf.dgii.gov.do/testecf/consultatimbre')
        self.assertEqual(parameters, {
            'rncemisor': '131880738',
            'rnccomprador': '101850043',
            'encf': 'E310000000001',
            'fechaemision': '01-12-2026',
            'montototal': '118.00',
            'fechafirma': root.findtext('FechaHoraFirma'),
            'codigoseguridad': document.security_code,
        })
        self.assertIn('%20', document._get_qr_url())
        document.sudo().security_code = 'a+/=&#'
        self.assertTrue(document._get_qr_url().endswith('codigoseguridad=a%2B%2F%3D%26%23'))
        self.assertEqual(self._qr(move)[1]['codigoseguridad'], 'a+/=&#')

    def test_qr_of_consumer_invoices(self):
        small = self._invoice(l10n_latam_document_type_id=self.doc_32.id)
        self._generate(small)
        address, parameters = self._qr(small)
        self.assertEqual(address, 'https://fc.dgii.gov.do/testecf/consultatimbrefc')
        self.assertEqual(list(parameters), ['rncemisor', 'encf', 'montototal', 'codigoseguridad'])
        large = self._invoice([{'price_unit': 300000.0}], l10n_latam_document_type_id=self.doc_32.id)
        self._generate(large)
        self.assertEqual(self._qr(large)[0], 'https://ecf.dgii.gov.do/testecf/consultatimbre')

    def test_qr_version(self):
        for length in (100, 192, 193, 260):
            self.assertTrue(get_qr_image('a' * length).startswith('data:image/png;base64,'))

    def test_qr_keeps_the_environment_of_the_signature(self):
        move = self._invoice()
        self._generate(move)
        self.company.l10n_do_ecf_direct_environment = 'ecf'
        self.assertIn('/testecf/', self._last_document(move)._get_qr_url())
        self.assertIn('sin validez fiscal', self._text(self._html(move)))
        other = self._invoice()
        self._generate(other)
        self.assertIn('/ecf/', self._last_document(other)._get_qr_url())
        self.assertNotIn('sin validez fiscal', self._text(self._html(other)))

    # ---- Content ----

    def test_tax_invoice(self):
        move = self._invoice([
            {'name': 'Consultoría', 'price_unit': 1500.0, 'quantity': 2, 'discount': 10},
            {'name': 'Libro', 'price_unit': 350.0, 'tax': self.tax_exempt},
        ])
        root = self._generate(move)
        text = self._text(self._html(move))
        for expected in (
            'Factura de Crédito Fiscal Electrónica', 'e-NCF: E310000000001', 'Fecha Vencimiento: 31-12-2030',
            'Mi Compañía & Asociados SRL', 'RNC 131880738', 'Fecha Emisión: 01-12-2026',
            'Razón Social Cliente: Peña & Hijos <Ñ> SRL', 'RNC Cliente: 101850043',
            '2.00 Consultoría 1,500.00 300.00 486.00 2,700.00', '1.00 E Libro 350.00',
            'Subtotal Gravado: 2,700.00', 'Subtotal Exento: 350.00', 'Total ITBIS: 486.00', 'Total: 3,536.00',
            'Código de Seguridad: ' + self._last_document(move).security_code,
            'Fecha Firma: ' + root.findtext('FechaHoraFirma'),
        ):
            self.assertIn(expected, text)
        self.assertNotIn('Página No.', text)
        self.assertNotIn('Subtotal Gravado Página', text)

    def test_printed_data_is_the_signed_one(self):
        move = self._invoice()
        self._generate(move)
        self.company.name = 'Otro nombre'
        self.partner_a.name = 'Otro cliente'
        text = self._text(self._html(move))
        self.assertIn('Mi Compañía & Asociados SRL', text)
        self.assertIn('Peña & Hijos <Ñ> SRL', text)
        self.assertNotIn('Otro', text)

    def test_consumer_invoice(self):
        move = self._invoice(l10n_latam_document_type_id=self.doc_32.id)
        self._generate(move)
        text = self._text(self._html(move))
        self.assertIn('Factura de Consumo Electrónica', text)
        self.assertNotIn('Fecha Vencimiento', text)

    def test_notes(self):
        origin = self._invoice()
        self._generate(origin)
        credit = self._credit_note(origin)
        debit = self._debit_note(origin)
        for note, title, reason in (
            (credit, 'Nota de Crédito Electrónica', 'Anula el NCF modificado'),
            (debit, 'Nota de Débito Electrónica', 'Corrige montos del NCF modificado'),
        ):
            self._generate(note)
            text = self._text(self._html(note))
            for expected in (title, 'NCF Modificado: E310000000001', reason):
                self.assertIn(expected, text)

    def test_long_description(self):
        move = self._invoice([{'name': 'Consultoría\nInforme de diciembre'}])
        self._generate(move)
        self.assertIn('Consultoría Informe de diciembre', self._text(self._html(move)))

    # ---- Pages ----

    def test_pages(self):
        move = self._invoice([{'price_unit': 10.01}] * 30 + [{'price_unit': 5.0, 'tax': self.tax_exempt}] * 10)
        root = self._generate(move)
        pages = root.findall('.//Pagina')
        self.assertGreater(len(pages), 1)
        self._assert_values(root, {'TotalPaginas': str(len(pages))})
        numbers = [(int(p.findtext('NoLineaDesde')), int(p.findtext('NoLineaHasta'))) for p in pages]
        self.assertEqual(numbers[0][0], 1)
        self.assertEqual(numbers[-1][1], 40)
        for previous, following in zip(numbers, numbers[1:]):
            self.assertEqual(previous[1] + 1, following[0])
        for page_tag, total_tag in (
            ('SubtotalMontoGravadoPagina', 'MontoGravadoTotal'), ('SubtotalExentoPagina', 'MontoExento'),
            ('SubtotalItbisPagina', 'TotalITBIS'), ('MontoSubtotalPagina', 'MontoTotal'),
        ):
            self.assertAlmostEqual(
                sum(float(p.findtext(page_tag) or 0) for p in pages), float(root.findtext('.//' + total_tag)), 2)

        printed = self._html(move).xpath("//div[hasclass('o_ecf_page')]")
        self.assertEqual(len(printed), len(pages))
        for number, node in enumerate(printed, start=1):
            text = self._text(node)
            self.assertIn(f'Página No. {number} de {len(pages)}', text)
            self.assertIn('Código de Seguridad', text)
            self.assertEqual('Monto Total Página' in text, number < len(pages))
        self.assertEqual(sum(len(node.xpath(".//tr[hasclass('o_ecf_line')]")) for node in printed), 40)

    def test_one_page_is_not_reported(self):
        self._assert_values(self._generate(self._invoice()), {'TotalPaginas': None, 'Paginacion': None})

    # ---- Printing and sending ----

    def test_invoice_is_not_printed_nor_sent_before_being_accepted(self):
        move = self._invoice()
        reports = self.env['ir.actions.report']
        for report in ('account.account_invoices', 'account.account_invoices_without_payment'):
            with self.assertRaisesRegex(UserError, 'accepted'):
                reports._render_qweb_pdf(report, move.ids)
        with self.assertRaisesRegex(UserError, 'accepted'):
            move.action_send_and_print()
        self._generate(move)
        reports._render_qweb_pdf('account.account_invoices', move.ids)
        move.action_send_and_print()

    def test_other_documents_keep_the_layout_of_odoo(self):
        draft = self._invoice(post=False)
        self.assertEqual(draft._get_name_invoice_report(), 'account.report_invoice_document')
        self.env['ir.actions.report']._render_qweb_pdf('account.account_invoices', draft.ids)

    def test_portal_user_can_see_it(self):
        move = self._invoice()
        self._generate(move)
        portal = self.env['res.users'].create({
            'name': 'Cliente', 'login': 'cliente', 'partner_id': self.partner_a.id,
            'group_ids': [(6, 0, self.env.ref('base.group_portal').ids)],
        })
        content = self.env['ir.actions.report'].with_user(portal).sudo()._render_qweb_html(self.report, move.ids)[0]
        self.assertIn('E310000000001', etree.tostring(html.fromstring(content), encoding='unicode'))
