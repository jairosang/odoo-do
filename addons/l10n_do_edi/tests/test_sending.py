import requests

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import EcfCase

RECEPTION = '/recepcion/'
SEED = '/semilla'


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestSending(EcfCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_note_ranges()

    # ---- Connection test ----

    def test_connection(self):
        settings = self.env['res.config.settings'].with_company(self.company).create({})
        action = settings.action_l10n_do_edi_test_connection()
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('TesteCF', action['params']['message'])
        self.assertEqual(self.dgii.logins, 1)
        self.assertFalse(self.dgii.received)
        self.dgii.fail(SEED, requests.ConnectTimeout())
        with self.assertRaisesRegex(UserError, 'reached'):
            settings.action_l10n_do_edi_test_connection()
        self.certificate.scope = 'general'
        with self.assertRaisesRegex(UserError, 'certificate'):
            settings.action_l10n_do_edi_test_connection()
