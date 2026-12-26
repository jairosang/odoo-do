from lxml import etree

from odoo.tests import Form, HttpCase, tagged

from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import verify_xml

from .common import L10nDoEcfDirectCommon


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestViews(L10nDoEcfDirectCommon, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = cls._create_user('facturador', 'account.group_account_invoice')
        cls.manager = cls._create_user('contable', 'account.group_account_manager')

    @classmethod
    def _create_user(cls, login, group):
        return cls.env['res.users'].create({
            'name': login, 'login': login, 'password': login,
            'company_id': cls.company.id, 'company_ids': [(6, 0, cls.company.ids)],
            'group_ids': [(6, 0, cls.env.ref(group).ids)],
        })

    def _button_is_visible(self, move):
        with Form(move, view='account.view_move_form') as form:
            return form.l10n_do_ecf_direct_can_send

    def test_invoice_form(self):
        move = self._invoice(post=False).with_user(self.user)
        arch = etree.fromstring(move.get_view(self.env.ref('account.view_move_form').id, 'form')['arch'])
        for name in ('action_l10n_do_ecf_direct_send', 'action_l10n_do_ecf_direct_retry'):
            production, test = arch.xpath(f"//button[@name='{name}']")
            self.assertIn('PRODUCTION', production.get('confirm'))
            self.assertIn("l10n_do_ecf_direct_environment != 'ecf'", production.get('invisible'))
            self.assertFalse(test.get('confirm'))
            self.assertIn("l10n_do_ecf_direct_environment == 'ecf'", test.get('invisible'))
            self.assertIn('(Test)', test.get('string'))
        self.assertTrue(arch.xpath("//page[@id='l10n_do_ecf_direct_tab']"))

        self.assertFalse(self._button_is_visible(move))
        move.action_post()
        self.assertTrue(self._button_is_visible(move))
        move.action_l10n_do_ecf_direct_send()
        with Form(move, view='account.view_move_form') as form:
            self.assertIn('certificate', form.l10n_do_ecf_direct_error)
        self._create_certificate()
        move.action_l10n_do_ecf_direct_send()
        with Form(move, view='account.view_move_form') as form:
            self.assertFalse(form.l10n_do_ecf_direct_error)
            self.assertFalse(form.l10n_do_ecf_direct_can_send)

    def test_download(self):
        self._create_certificate()
        move = self._invoice()
        move.action_l10n_do_ecf_direct_send()
        document = move.l10n_do_ecf_direct_document_ids
        self.authenticate('facturador', 'facturador')
        response = self.url_open(
            f'/web/content/l10n_do_ecf_direct.document/{document.id}/signed_xml?download=true&filename_field=filename')
        self.assertEqual(response.status_code, 200)
        self.assertIn('131880738E310000000001.xml', response.headers['Content-Disposition'])
        self.assertEqual(response.content, document.signed_xml.content)
        self.assertTrue(verify_xml(response.content))

    def test_range_list_and_settings(self):
        ranges = self.env['l10n_do_ecf_direct.ncf.range'].with_user(self.manager)
        with Form(ranges, view='l10n_do_ecf_direct.ncf_range_view_list') as form:
            form.document_type_id = self.doc_31
            form.first_number = 5001
            form.last_number = 6000
            form.expiry_date = '2027-12-31'
        self.assertEqual(ranges.search_count([]), 2)

        settings = self.env['res.config.settings']
        arch = etree.fromstring(settings.get_view(self.env.ref('account.res_config_settings_view_form').id, 'form')['arch'])
        self.assertTrue(arch.xpath("//field[@name='l10n_do_ecf_direct_environment']"))
