import requests

from odoo.exceptions import UserError
from odoo.tests import tagged

from . import fake_dgii
from .common import EcfCase

RECEPTION = '/recepcion/'
SEED = '/semilla'


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestSending(EcfCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_note_ranges()

    def _send(self, move=None, **kwargs):
        move = move or self._invoice(**kwargs)
        move.action_l10n_do_edi_send()
        return move, self._last_document(move).sudo()

    def _consumer(self, price=100.0):
        return self._invoice([{'price_unit': price}], l10n_latam_document_type_id=self.doc_32.id)

    def _is_printable(self, move):
        try:
            self.env['ir.actions.report']._render_qweb_pdf('account.account_invoices', move.ids)
        except UserError:
            return False
        return True

    # ---- Results ----

    def test_accepted(self):
        move, document = self._send()
        self.assertEqual(move.l10n_do_edi_state, 'accepted')
        [received] = self.dgii.received
        self.assertEqual(received['path'], '/testecf/recepcion/api/facturaselectronicas')
        self.assertEqual(received['filename'], '131880738E310000000001.xml')
        self.assertEqual(received['content'], document.signed_xml.content)
        self.assertEqual(document.track_id, 'track-1')
        self.assertFalse(document.next_try)
        self.assertFalse(move.l10n_do_edi_error)
        self.assertTrue(self._is_printable(move))

    def test_consumer_invoices(self):
        move, document = self._send(self._consumer())
        self.assertEqual(move.l10n_do_edi_state, 'accepted')
        self.assertEqual(self.dgii.received[0]['path'], '/testecf/recepcionfc/api/recepcion/ecf')
        self.assertEqual(self.dgii.received[0]['filename'], '131880738E320000000001.xml')
        self.assertEqual(self.dgii.received[0]['content'], document.summary_xml.content)
        large, _document = self._send(self._consumer(300000.0))
        self.assertEqual(large.l10n_do_edi_state, 'accepted')
        self.assertEqual(self.dgii.received[1]['path'], '/testecf/recepcion/api/facturaselectronicas')

    def test_accepted_with_remarks(self):
        self.dgii.result = fake_dgii.CONDITIONAL
        for move in (self._invoice(), self._consumer()):
            self._send(move)
            self.assertEqual(move.l10n_do_edi_state, 'conditional')
            self.assertIn('El municipio del emisor no es válido', move.l10n_do_edi_error)
            self.assertTrue(self._is_printable(move))
            with self.assertRaises(UserError):
                move.button_draft()

    def test_rejected_with_a_reusable_number(self):
        self.dgii.result = fake_dgii.REJECTED_REUSABLE
        move, _document = self._send()
        self.assertEqual(move.l10n_do_edi_state, 'rejected')
        self.assertIn('La firma no es válida', move.l10n_do_edi_error)
        self.assertFalse(self._is_printable(move))
        with self.assertRaisesRegex(UserError, 'accepted'), self.cr.savepoint():
            move.action_send_and_print()
        self.dgii.result = fake_dgii.ACCEPTED
        self.assertTrue(move.show_reset_to_draft_button)
        move.button_draft()
        self.assertEqual(move.name, 'E31 0000000001')
        move.action_post()
        self._send(move)
        self.assertEqual(move.l10n_do_edi_state, 'accepted')
        self.assertEqual([d['encf'] for d in self.dgii.received], ['E310000000001'] * 2)
        self.assertEqual(move.l10n_do_edi_document_ids.sorted('id').mapped('state'), ['rejected', 'accepted'])

    # ---- Failures ----

    def test_refused_file(self):
        """The DGII answers without a tracking number: the number was not used."""
        for failure in (
            (400, {'mensaje': 'Archivo no válido'}),
            (200, {'trackId': None, 'error': 'E1', 'mensaje': 'Archivo no válido'}),
        ):
            with self.subTest(failure=failure):
                self.dgii.reset()
                self.dgii.fail(RECEPTION, failure)
                move, _document = self._send()
                self.assertEqual(move.l10n_do_edi_state, 'error')
                self.assertIn('Archivo no válido', move.l10n_do_edi_error)
                self.assertFalse(self._is_printable(move))
                self.assertTrue(move.l10n_do_edi_can_send)
                self._send(move)
                self.assertEqual(move.l10n_do_edi_state, 'accepted')

    def test_expired_token(self):
        self.dgii.fail(RECEPTION, (401, b''))
        move, _document = self._send()
        self.assertEqual(move.l10n_do_edi_state, 'accepted')
        self.assertEqual(self.dgii.logins, 2)

    def test_unknown_result(self):
        self.dgii.result = {**fake_dgii.ACCEPTED, 'codigo': 9, 'estado': 'Otro'}
        move, _document = self._send()
        self.assertEqual(move.l10n_do_edi_state, 'in_process')
        self.assertIn('Otro', move.l10n_do_edi_error)

    # ---- Safety ----

    def test_only_the_seed_is_signed(self):
        for seed in (
            b'<ECF><eNCF>E310000000001</eNCF></ECF>',
            b'<SemillaModel><valor>1</valor><fecha>2</fecha><ECF/></SemillaModel>',
            b'not xml',
        ):
            self.dgii.reset()
            self.dgii.seed = seed
            move, _document = self._send()
            self.assertEqual(move.l10n_do_edi_state, 'signed')
            self.assertFalse([path for path in self.dgii.requests if 'validarsemilla' in path])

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
