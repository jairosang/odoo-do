from datetime import timedelta
from unittest.mock import patch

import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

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
        move.action_l10n_do_ecf_direct_send()
        return move, self._last_document(move).sudo()

    def _consumer(self, price=100.0):
        return self._invoice([{'price_unit': price}], l10n_latam_document_type_id=self.doc_32.id)

    def _run_job(self, document=None):
        """Run the background job, once the next attempt of `document` is due."""
        if document:
            self.assertTrue(document.next_try)
            document.next_try = fields.Datetime.now() - timedelta(minutes=1)
        with patch.object(type(self.env['ir.cron']), '_commit_progress', lambda *args, **kwargs: float('inf')):
            self.env['l10n_do_ecf_direct.document'].sudo()._cron_process()

    def _is_printable(self, move):
        try:
            self.env['ir.actions.report']._render_qweb_pdf('account.account_invoices', move.ids)
        except UserError:
            return False
        return True

    def _get_text(self, move):
        return self.env['ir.actions.report']._render_qweb_html('account.account_invoices', move.ids)[0].decode()

    # ---- Results ----

    def test_accepted(self):
        move, document = self._send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        [received] = self.dgii.received
        self.assertEqual(received['path'], '/testecf/recepcion/api/facturaselectronicas')
        self.assertEqual(received['filename'], '131880738E310000000001.xml')
        self.assertEqual(received['content'], document.signed_xml.content)
        self.assertEqual(document.track_id, 'track-1')
        self.assertFalse(document.next_try)
        self.assertFalse(move.l10n_do_ecf_direct_error)
        self.assertTrue(self._is_printable(move))

    def test_consumer_invoices(self):
        move, document = self._send(self._consumer())
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual(self.dgii.received[0]['path'], '/testecf/recepcionfc/api/recepcion/ecf')
        self.assertEqual(self.dgii.received[0]['filename'], '131880738E320000000001.xml')
        self.assertEqual(self.dgii.received[0]['content'], document.summary_xml.content)
        large, _document = self._send(self._consumer(300000.0))
        self.assertEqual(large.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual(self.dgii.received[1]['path'], '/testecf/recepcion/api/facturaselectronicas')

    def test_accepted_with_remarks(self):
        self.dgii.result = fake_dgii.CONDITIONAL
        for move in (self._invoice(), self._consumer()):
            self._send(move)
            self.assertEqual(move.l10n_do_ecf_direct_state, 'conditional')
            self.assertIn('El municipio del emisor no es válido', move.l10n_do_ecf_direct_error)
            self.assertTrue(self._is_printable(move))
            with self.assertRaises(UserError):
                move.button_draft()

    def test_in_process(self):
        self.dgii.result = fake_dgii.IN_PROCESS
        move, document = self._send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'in_process')
        self.assertFalse(self._is_printable(move))
        self.dgii.received[0]['result'] = fake_dgii.ACCEPTED
        self._run_job()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'in_process', "Not due yet")
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual(len(self.dgii.received), 1)

    def test_rejected_with_a_reusable_number(self):
        self.dgii.result = fake_dgii.REJECTED_REUSABLE
        move, _document = self._send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'rejected')
        self.assertIn('La firma no es válida', move.l10n_do_ecf_direct_error)
        self.assertFalse(self._is_printable(move))
        with self.assertRaisesRegex(UserError, 'accepted'), self.cr.savepoint():
            move.action_send_and_print()
        self.dgii.result = fake_dgii.ACCEPTED
        self.assertTrue(move.show_reset_to_draft_button)
        move.button_draft()
        self.assertEqual(move.name, 'E31 0000000001')
        move.action_post()
        self._send(move)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual([d['encf'] for d in self.dgii.received], ['E310000000001'] * 2)
        self.assertEqual(move.l10n_do_ecf_direct_document_ids.sorted('id').mapped('state'), ['rejected', 'accepted'])

    def test_rejected_with_a_used_number(self):
        for move in (self._invoice(), self._consumer()):
            with self.subTest(type=move.l10n_latam_document_type_id.code):
                prefix = move.name[:3]
                self.dgii.result = fake_dgii.REJECTED
                self._send(move)
                self.assertEqual(move.l10n_do_ecf_direct_state, 'rejected')
                self.assertFalse(move.l10n_do_ecf_direct_can_send)
                with self.assertRaises(UserError), self.cr.savepoint():
                    move.action_l10n_do_ecf_direct_send()

                move.button_draft()
                self.assertFalse(move.name)
                other = self._invoice(l10n_latam_document_type_id=move.l10n_latam_document_type_id.id)
                self.assertEqual(other.name, f'{prefix} 0000000002')
                move.action_post()
                self.assertEqual(move.name, f'{prefix} 0000000003')
                self.dgii.result = fake_dgii.ACCEPTED
                self.assertTrue(move.l10n_do_ecf_direct_can_send)
                self._send(move)
                self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
                self.assertEqual(
                    move.l10n_do_ecf_direct_document_ids.sorted('id').mapped('encf'),
                    [f'{prefix}0000000001', f'{prefix}0000000003'])

    def test_used_number_is_never_assigned_again(self):
        self.dgii.result = fake_dgii.REJECTED
        move, _document = self._send()
        move.button_draft()
        with self.assertRaisesRegex(UserError, 'rejected'), self.cr.savepoint():
            self._invoice(name='E31 0000000001')
        with self.assertRaisesRegex(UserError, 'delete'), self.cr.savepoint():
            move.unlink()

    # ---- Failures ----

    def test_outage(self):
        for failure in (requests.ConnectTimeout(), requests.ConnectionError(), (503, b'<html/>'), (200, b'<html/>')):
            with self.subTest(failure=failure):
                self.dgii.reset()
                self.dgii.fail(SEED, failure)
                move, document = self._send()
                self.assertEqual(move.l10n_do_ecf_direct_state, 'signed')
                self.assertTrue(move.l10n_do_ecf_direct_error)
                self.assertFalse(self.dgii.received)
                self._run_job(document)
                self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
                self.assertFalse(move.l10n_do_ecf_direct_error)
                self.assertFalse([path for path in self.dgii.requests if 'trackids' in path])

    def test_contingency_notice(self):
        self.dgii.fail(SEED, requests.ConnectTimeout())
        move, document = self._send()
        self.assertTrue(self._is_printable(move))
        move.action_send_and_print()
        self.assertIn('emitido en modalidad de Contingencia', self._get_text(move))
        self.env['account.move.send']._generate_and_send_invoices(move, sending_methods=['manual'])
        self.assertTrue(move.invoice_pdf_report_id)
        self._run_job(document)
        self.assertNotIn('Contingencia', self._get_text(move))
        self.assertFalse(move.invoice_pdf_report_id, "The PDF with the notice is not the official one any more")

    def test_deadline_warning(self):
        self.dgii.fail(SEED, requests.ConnectTimeout(), times=3)
        move, document = self._send()
        self._run_job(document)
        self.assertFalse(move.activity_ids)
        document.signed_on -= timedelta(hours=49)
        self._run_job(document)
        self.assertEqual(len(move.activity_ids), 1)
        self.dgii.fail(SEED, requests.ConnectTimeout())
        self._run_job(document)
        self.assertEqual(len(move.activity_ids), 1)

    def test_lost_reply(self):
        for failure in (requests.ReadTimeout(), requests.ConnectionError(), (502, b'')):
            with self.subTest(failure=failure):
                self.dgii.reset()
                self.dgii.fail(RECEPTION, failure, processed=True)
                move, document = self._send()
                self.assertEqual(move.l10n_do_ecf_direct_state, 'signed')
                self._run_job(document)
                self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
                self.assertEqual(len(self.dgii.received), 1)

    def test_lost_reply_of_a_summary(self):
        self.dgii.fail('/recepcionfc/', requests.ReadTimeout(), processed=True)
        move, document = self._send(self._consumer())
        self.assertEqual(move.l10n_do_ecf_direct_state, 'signed')
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual(len(self.dgii.received), 1)

    def test_lost_request(self):
        for move, path in ((self._invoice(), RECEPTION), (self._consumer(), '/recepcionfc/')):
            self.dgii.fail(path, requests.ConnectionError())
            _move, document = self._send(move)
            self._run_job(document)
            self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')

    def test_lost_reply_when_the_number_was_rejected_before(self):
        self.dgii.result = fake_dgii.REJECTED_REUSABLE
        move, _document = self._send()
        self.dgii.result = fake_dgii.ACCEPTED
        self.dgii.fail(RECEPTION, requests.ReadTimeout(), processed=True)
        _move, document = self._send(move)
        self._run_job(document)
        self.assertEqual(document.track_id, 'track-2')
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')

    def test_lost_reply_in_certification(self):
        """The DGII has no lookup there: the user decides."""
        self.company.l10n_do_ecf_direct_environment = 'certecf'
        self.dgii.fail(RECEPTION, requests.ReadTimeout())
        move, document = self._send()
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'signed')
        self.assertFalse(document.next_try)
        self.assertFalse(self.dgii.received)
        self.assertIn('Retry', move.l10n_do_ecf_direct_error)
        move.action_l10n_do_ecf_direct_retry()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')

    def test_result_not_found(self):
        self.dgii.result = fake_dgii.IN_PROCESS
        move, document = self._send()
        self.dgii.received.clear()
        self.dgii.result = fake_dgii.ACCEPTED
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'in_process', "It may take a while to appear")
        document.received_on -= timedelta(hours=2)
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'signed')
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')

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
                self.assertEqual(move.l10n_do_ecf_direct_state, 'error')
                self.assertIn('Archivo no válido', move.l10n_do_ecf_direct_error)
                self.assertFalse(self._is_printable(move))
                self.assertTrue(move.l10n_do_ecf_direct_can_send)
                self._send(move)
                self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')

    def test_expired_token(self):
        self.dgii.fail(RECEPTION, (401, b''))
        move, _document = self._send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual(self.dgii.logins, 2)

    def test_access_denied(self):
        self.dgii.fail(RECEPTION, (403, {'mensaje': 'No está delegado'}))
        move, document = self._send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'signed')
        self.assertIn('No está delegado', move.l10n_do_ecf_direct_error)
        self.assertFalse(self._is_printable(move), "This is not a contingency")
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')

    def test_unknown_result(self):
        self.dgii.result = {**fake_dgii.ACCEPTED, 'codigo': 9, 'estado': 'Otro'}
        move, _document = self._send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'in_process')
        self.assertIn('Otro', move.l10n_do_ecf_direct_error)

    @mute_logger('odoo.addons.l10n_do_ecf_direct.models.ecf_document')
    def test_job_continues_after_an_unexpected_error(self):
        self.dgii.fail(SEED, requests.ConnectTimeout(), times=2)
        documents = [self._send()[1], self._send()[1]]
        for document in documents:
            document.next_try = fields.Datetime.now() - timedelta(minutes=1)
        original = type(documents[0])._process

        def process(document, *args, **kwargs):
            if document == documents[0]:
                raise ValueError('bug')
            return original(document, *args, **kwargs)

        with patch.object(type(documents[0]), '_process', process), \
                patch.object(type(self.env['ir.cron']), '_rollback_progress', lambda self: None):
            self._run_job()
        self.assertEqual([d.state for d in documents], ['signed', 'accepted'])
        self.assertGreater(documents[0].next_try, fields.Datetime.now())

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
            self.assertEqual(move.l10n_do_ecf_direct_state, 'signed')
            self.assertFalse([path for path in self.dgii.requests if 'validarsemilla' in path])

    def test_environment_of_the_signature(self):
        self.dgii.fail(SEED, requests.ConnectTimeout())
        move, document = self._send()
        self.company.l10n_do_ecf_direct_environment = 'ecf'
        self._run_job(document)
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertTrue(all(path.startswith('/testecf/') for path in self.dgii.requests))
        with self.assertRaisesRegex(UserError, 'environment'), self.cr.savepoint():
            self._credit_note(move)

    def test_invoices_signed_before_are_not_sent_alone(self):
        move = self._invoice()
        document = self.env['l10n_do_ecf_direct.document']._generate(move)
        self.assertEqual(document.state, 'signed')
        self._run_job()
        self.assertFalse(self.dgii.requests)
        self.assertFalse(self._is_printable(move))
        self.assertTrue(move.l10n_do_ecf_direct_can_send)
        self.assertFalse(move.l10n_do_ecf_direct_can_retry)
        move.action_l10n_do_ecf_direct_send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual(len(move.l10n_do_ecf_direct_document_ids), 1)

    def test_unknown_environment_is_never_production(self):
        """The first versions of the module did not store it."""
        move = self._invoice()
        self.env['l10n_do_ecf_direct.document']._generate(move).environment = False
        self.company.l10n_do_ecf_direct_environment = 'ecf'
        self.assertEqual(move.l10n_do_ecf_direct_environment, 'testecf')
        self._send(move)
        self.assertTrue(self.dgii.requests)
        self.assertTrue(all(path.startswith('/testecf/') for path in self.dgii.requests))

    def test_retry_is_only_offered_after_an_attempt(self):
        self.dgii.fail(SEED, requests.ConnectTimeout())
        move = self._invoice()
        self.assertEqual((move.l10n_do_ecf_direct_can_send, move.l10n_do_ecf_direct_can_retry), (True, False))
        self._send(move)
        self.assertEqual((move.l10n_do_ecf_direct_can_send, move.l10n_do_ecf_direct_can_retry), (False, True))
        move.action_l10n_do_ecf_direct_retry()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'accepted')
        self.assertEqual((move.l10n_do_ecf_direct_can_send, move.l10n_do_ecf_direct_can_retry), (False, False))

    def test_environment_shown(self):
        """The one where the button would send: of the signature once signed, of the company before."""
        self.dgii.fail(SEED, requests.ConnectTimeout())
        signed, _document = self._send()
        unsent = self._invoice()
        self.company.l10n_do_ecf_direct_environment = 'ecf'
        self.assertEqual(signed.l10n_do_ecf_direct_environment, 'testecf')
        self.assertEqual(unsent.l10n_do_ecf_direct_environment, 'ecf')
        self.assertFalse(self._invoice(move_type='entry', invoice_line_ids=[], post=False,
                                       journal_id=self.company_data['default_journal_misc'].id).l10n_do_ecf_direct_environment)

    # ---- Connection test ----

    def test_connection(self):
        settings = self.env['res.config.settings'].with_company(self.company).create({})
        action = settings.action_l10n_do_ecf_direct_test_connection()
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('TesteCF', action['params']['message'])
        self.assertEqual(self.dgii.logins, 1)
        self.assertFalse(self.dgii.received)
        self.dgii.fail(SEED, requests.ConnectTimeout())
        with self.assertRaisesRegex(UserError, 'reached'):
            settings.action_l10n_do_ecf_direct_test_connection()
        self.certificate.scope = 'general'
        with self.assertRaisesRegex(UserError, 'certificate'):
            settings.action_l10n_do_ecf_direct_test_connection()
