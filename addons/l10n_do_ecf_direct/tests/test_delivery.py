from datetime import datetime, timedelta
from unittest.mock import patch

import requests

from odoo import fields
from odoo.tests import tagged

from odoo.addons.l10n_do_ecf_direct.tools.exchange import build_receipt
from odoo.addons.l10n_do_ecf_direct.tools.taxpayer_client import TaxpayerClient, TaxpayerError

from .common import EcfCase


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestDelivery(EcfCase):

    def setUp(self):
        super().setUp()
        self.reason = None
        self.dgii.directory['101850043'] = dict(self.peer.addresses)
        self.peer.make_receipt = lambda root: self.sign_as_other(build_receipt(
            root.findtext('.//RNCEmisor'), root.findtext('.//RNCComprador'), root.findtext('.//eNCF'),
            datetime.now(), self.reason))

    def _accepted(self, **kwargs):
        move = self._invoice(**kwargs)
        self._generate(move)
        return move, self._last_document(move).sudo()

    def _run_job(self, document):
        self.assertTrue(document.delivery_next_try)
        document.delivery_next_try = fields.Datetime.now() - timedelta(minutes=1)
        with patch.object(type(self.env['ir.cron']), '_commit_progress', lambda *args, **kwargs: float('inf')):
            self.env['l10n_do_ecf_direct.document'].sudo().with_context(cron_id=1)._cron_deliver()

    def test_tests_are_delivered_by_hand(self):
        move, document = self._accepted()
        self.assertFalse(document.delivery_state)
        self.assertFalse(document.delivery_next_try)
        self.assertTrue(move.l10n_do_ecf_direct_can_deliver)
        move.action_l10n_do_ecf_direct_deliver()
        self.assertEqual(document.delivery_state, 'delivered')
        self.assertFalse(document.delivery_error)
        self.assertTrue(document.receipt_xml)
        self.assertEqual(self.peer.received, [
            ('/facturas/fe/recepcion/api/ecf', '131880738E310000000001.xml', document.signed_xml.content)])
        self.assertFalse(move.l10n_do_ecf_direct_can_deliver)

    def test_production_is_automatic(self):
        self.company.l10n_do_ecf_direct_environment = 'ecf'
        _move, document = self._accepted()
        self.assertEqual(document.delivery_state, 'pending')
        self.assertFalse(self.peer.received)
        self._run_job(document)
        self.assertEqual(document.delivery_state, 'delivered')

    def test_not_delivered(self):
        self.company.l10n_do_ecf_direct_environment = 'certecf'
        self.assertFalse(self._accepted()[0].l10n_do_ecf_direct_can_deliver)
        self.company.l10n_do_ecf_direct_environment = 'testecf'
        self.dgii.directory.clear()
        move, document = self._accepted()
        move.action_l10n_do_ecf_direct_deliver()
        self.assertEqual(document.delivery_state, 'not_electronic')

    def test_login(self):
        self.dgii.directory['101850043']['urlOpcional'] = 'https://otro.example/facturas'
        self.peer.requires_login = True
        move, document = self._accepted()
        move.action_l10n_do_ecf_direct_deliver()
        self.assertEqual(document.delivery_state, 'delivered', document.delivery_error)

    def test_refused_and_duplicated(self):
        move, document = self._accepted()
        self.reason = '4'
        move.action_l10n_do_ecf_direct_deliver()
        self.assertEqual((document.delivery_state, document.delivery_error), ('refused', "RNC comprador no corresponde"))
        self.reason = '3'  # the earlier receipt was lost
        move.action_l10n_do_ecf_direct_deliver()
        self.assertEqual(document.delivery_state, 'delivered')

    def test_retries(self):
        move, document = self._accepted()
        for failure in (requests.ConnectTimeout(), (500, b''), (302, b''), (200, b'<html/>'), (200, b'no')):
            self.peer.failure = failure
            move.action_l10n_do_ecf_direct_deliver()
            self.assertEqual(document.delivery_state, 'pending', failure)
        self.assertEqual(document.delivery_attempts, 5)
        self.peer.failure = requests.ConnectTimeout()
        document.delivery_since = fields.Datetime.now() - timedelta(days=5)
        self._run_job(document)
        self.assertFalse(document.delivery_next_try)
        self.assertRegex(move.activity_ids.summary, 'not received by the customer')
        self.assertTrue(move.l10n_do_ecf_direct_can_deliver)

    def test_addresses(self):
        def get_url(address):
            return TaxpayerClient({'urlRecepcion': address}, None)._get_url('urlRecepcion', '/fe/recepcion/api/ecf')
        for address in ('https://otro.example', 'https://otro.example/', 'https://otro.example/fe/recepcion/api/ecf',
                        'https://otro.example/FE/Recepcion'):
            self.assertEqual(get_url(address), 'https://otro.example/fe/recepcion/api/ecf')
        self.assertEqual(get_url('https://otro.example/a/b?x=1'), 'https://otro.example/a/b/fe/recepcion/api/ecf')
        for address in (None, '', 'otro.example', 'http://otro.example', 'https://otro.example:8069', 'https://127.0.0.1',
                        'https://10.0.0.1', 'https://[::1]', 'https://169.254.169.254', 'https://a@otro.example'):
            with self.assertRaises(TaxpayerError, msg=address):
                get_url(address)
