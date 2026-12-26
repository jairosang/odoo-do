from datetime import timedelta
from unittest.mock import patch

import requests
from lxml import etree

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger

from odoo.addons.l10n_do_edi.tools.xml_signer import NS, verify_xml

from .common import EcfCase

RECEPTION = '/fe/recepcion/api/ecf'
APPROVAL = '/fe/aprobacioncomercial/api/ecf'


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestReceiving(EcfCase, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.purchase_journal = cls.company_data['default_journal_purchase']
        cls.purchase_journal.l10n_latam_use_documents = True
        cls.Received = cls.env['l10n_do_edi.received']

    def _post(self, content, path=RECEPTION):
        return self.url_open(path, files={'xml': ('x.xml', content, 'text/xml')})

    def _post_ecf(self, content):
        """Return the state and the reason of the receipt, after checking it."""
        response = self._post(content)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(verify_xml(response.content))
        self.env['l10n_do_edi.document']._check_schema(response.content, 'arecf')
        root = etree.fromstring(response.content)
        self._assert_values(root, {'RNCComprador': '131880738'})
        return root.findtext('.//Estado'), root.findtext('.//CodigoMotivoNoRecibido')

    def _receive(self, content=None, state='Aceptado', **kwargs):
        """Receive an e-CF that the DGII knows with `state`."""
        content = content or self._make_supplier_ecf(**kwargs)
        self.assertEqual(self._post_ecf(content), ('0', None))
        received = self.Received.search([], limit=1)
        if state:
            self.dgii.issued[received.issuer_rnc, received.encf, received.security_code] = {
                'codigo': 1, 'estado': state, 'montoTotal': received.amount_total}
            received.action_retry()
        return received

    # ---- Public service ----

    def test_receive(self):
        content = self._make_supplier_ecf()
        self.assertEqual(self._post_ecf(content), ('0', None))
        received = self.Received.search([])
        self.assertRecordValues(received, [{
            'issuer_rnc': '101850043', 'issuer_name': 'Peña & Hijos SRL', 'encf': 'E310000000001', 'amount_total': 118.0,
            'state': 'to_check', 'environment': 'testecf', 'company_id': self.company.id, 'signer': 'e-CF test',
            'document_type_id': self.doc_31.id, 'issue_date': fields.Date.to_date('2026-12-01'),
        }])
        self.assertEqual(received.signed_xml.content, content)
        self.assertTrue(verify_xml(received.receipt_xml.content))
        self.assertTrue(received.next_try)

    def test_path_ignores_case_and_accents(self):
        content = self._make_supplier_ecf()
        for path in ('/FE/Recepcion/API/eCF', '/fe/recepción/api/ecf', '/fe/recepcion/api/ecf/'):
            self.assertEqual(self._post(content, path).status_code, 200, path)
        self.assertEqual(self.url_open(RECEPTION).status_code, 405)

    def test_unusable_files(self):
        bomb = b'<!DOCTYPE a [<!ENTITY b "bbbb">]><ECF>&b;</ECF>'
        for content in (b'', b'hello', b'<a/>', b'<ECF/>', bomb):
            self.assertEqual(self._post(content).status_code, 400, content)
        self.assertEqual(self.url_open(RECEPTION, data={'a': 'b'}).status_code, 400)
        try:
            self.assertEqual(self._post(b'<a>' + b'x' * 6 * 1024 * 1024 + b'</a>').status_code, 413)
        except requests.ConnectionError:
            pass  # the server may close the connection without reading everything
        self.assertFalse(self.Received.search([]))

    def test_refusals(self):
        good = self._make_supplier_ecf()
        root = etree.fromstring(good)

        def set_text(path, text):
            return lambda root: setattr(root.find(path), 'text', text)
        make = lambda *change: self._make_supplier_ecf(self._invoice(), change=set_text(*change))  # noqa: E731
        self.assertEqual(self._post_ecf(good.replace(b'>118.00<', b'>119.00<')), ('1', '2'))
        root.remove(root.find(f'{{{NS}}}Signature'))
        self.assertEqual(self._post_ecf(etree.tostring(root)), ('1', '2'))
        self.assertEqual(self._post_ecf(make('.//RNCComprador', '999999999')), ('1', '4'))
        self.assertEqual(self._post_ecf(make('.//MontoTotal', 'mucho')), ('1', '1'))
        self.assertEqual(self._post_ecf(make('.//FechaEmision', '31-02-2026')), ('1', '1'))
        self.assertEqual(self._post_ecf(make('.//eNCF', 'E410000000001')), ('1', '1'))
        self.assertFalse(self.Received.search([]))

    def test_comment_cannot_hide_a_value(self):
        content = self._make_supplier_ecf().replace(b'<MontoTotal>118.00', b'<MontoTotal>1<!-- -->18.00')
        self.assertEqual(self._post_ecf(content), ('0', None))
        self.assertEqual(self.Received.search([]).amount_total, 118.0)

    def test_file_saved_with_indentation(self):
        root = etree.fromstring(self._make_supplier_ecf())
        etree.indent(root)
        self.assertEqual(self._post_ecf(etree.tostring(root)), ('0', None))

    def test_duplicates(self):
        content = self._make_supplier_ecf()
        self._receive(content, state=None)
        self.assertEqual(self._post_ecf(content), ('1', '3'))
        self.assertEqual(len(self.Received.search([])), 1)

    def test_false_ecf_does_not_block_the_real_one(self):
        false = self._receive(state=None)
        real = self._receive(self._make_supplier_ecf(self._invoice([{'price_unit': 200.0}]), encf=false.encf))
        self.assertNotEqual(false, real)
        self.assertEqual(real.state, 'accepted')
        false.action_retry()
        self.assertEqual(false.state, 'not_found')
        # Once confirmed, no other file can have its number
        other = self._make_supplier_ecf(self._invoice([{'price_unit': 300.0}]), encf=real.encf)
        self.assertEqual(self._post_ecf(other), ('1', '3'))

    @mute_logger('odoo.addons.l10n_do_edi.models.received_ecf')
    def test_without_certificate(self):
        content = self._make_supplier_ecf()
        self.certificate.unlink()
        self.assertEqual(self._post(content).status_code, 503)
        self.assertFalse(self.Received.search([]))

    # ---- Confirmation of the DGII ----

    def test_states(self):
        for state, expected in (
            ('Aceptado', 'accepted'), ('Aceptado Condicional', 'conditional'), ('Rechazado', 'rejected'),
            ('En Proceso', 'in_process'),
        ):
            received = self._receive(state=state, move=self._invoice())
            self.assertEqual(received.state, expected)
            self.assertEqual(bool(received.next_try), expected == 'in_process')

    def test_other_total(self):
        received = self._receive(state=None)
        self.dgii.issued[received.issuer_rnc, received.encf, received.security_code] = {
            'codigo': 1, 'estado': 'Aceptado', 'montoTotal': 5.0}
        received.action_retry()
        self.assertEqual(received.state, 'not_found')
        self.assertRegex(received.error, 'another total')

    def test_job(self):
        received = self._receive(state=None)
        self.dgii.fail('/semilla', requests.ConnectTimeout())
        self._run_job(received)
        self.assertEqual((received.state, received.attempts), ('to_check', 1))
        self.assertRegex(received.error, 'could not be reached')
        self._run_job(received)
        self.assertEqual(received.state, 'not_found')
        self.assertTrue(received.next_try)
        received.sudo().waiting_since = fields.Datetime.now() - timedelta(days=5)
        self._run_job(received)
        self.assertFalse(received.next_try)

    def _run_job(self, received):
        received = received.sudo()
        received.next_try = fields.Datetime.now() - timedelta(minutes=1)
        with patch.object(type(self.env['ir.cron']), '_commit_progress', lambda *args, **kwargs: float('inf')):
            self.Received.sudo()._cron_process()

    def test_delete(self):
        valid = self._receive()
        with self.assertRaises(UserError):
            valid.unlink()
        unknown = self._receive(state=None, move=self._invoice())
        unknown.action_retry()
        unknown.unlink()

    # ---- Bill ----

    # ---- Answers of our customers ----
