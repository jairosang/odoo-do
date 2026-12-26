from odoo.tests import tagged

from .common import EcfCase


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestLayoutPreview(EcfCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.report_layout = cls.env['report.layout'].search([], limit=1)

    def _preview(self, move=None, **values):
        context = {'active_model': 'account.move', 'active_id': move.id} if move else {}
        for extra in ({}, {'account_document_layout_configurator': True}):  # Settings and first print
            wizard = self.env['base.document.layout'].with_context(**context, **extra).create({
                'company_id': self.company.id, 'report_layout_id': self.report_layout.id, **values})
            preview = str(wizard.preview)
        return preview

    def test_settings(self):
        preview = self._preview(primary_color='#123456')
        for expected in ('Factura de Crédito Fiscal Electrónica', 'Mi Compañía &amp; Asociados SRL', '131880738',
                         'Código de Seguridad', 'data:image/png;base64,', '#123456'):
            self.assertIn(expected, preview)

    def test_signed_invoice(self):
        move = self._invoice([{'name': 'Consultoría especial'}])
        self._generate(move)
        preview = self._preview(move)
        self.assertIn('Consultoría especial', preview)
        self.assertIn(self._last_document(move).security_code, preview)

    def test_unsigned_invoice_shows_a_sample(self):
        for move in (self._invoice(post=False), self._invoice()):
            preview = self._preview(move)
            self.assertIn('Factura de Crédito Fiscal Electrónica', preview)
            self.assertIn('E310000000000', preview)

    def test_other_documents_keep_the_preview_of_odoo(self):
        self.journal.l10n_latam_use_documents = False
        self.assertNotIn('Código de Seguridad', self._preview())
        self.assertNotIn('Código de Seguridad', self._preview(self._invoice()))
