import base64
import json
import socket
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from lxml import etree

from odoo.tools import BinaryBytes

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import NS, sign_xml, verify_xml

from .fake_dgii import FakeDgii, FakeTaxpayer


def make_pkcs12(password='test', valid_from_days=-10, valid_to_days=10):
    """Self-signed certificate, generated on the fly so that no key is stored in git."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([
        x509.NameAttribute(x509.oid.NameOID.COUNTRY_NAME, 'DO'),
        x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, 'e-CF test'),
        x509.NameAttribute(x509.oid.NameOID.SERIAL_NUMBER, '00113918205'),
    ])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + timedelta(days=valid_from_days))
        .not_valid_after(now + timedelta(days=valid_to_days))
        .sign(key, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(
        b'test', key, certificate, None,
        serialization.BestAvailableEncryption(password.encode()),
    )


def make_signer():
    """Function signing an XML element with a certificate that is not in Odoo, as another taxpayer does."""
    key, certificate, _others = pkcs12.load_key_and_certificates(make_pkcs12(), b'test')
    certificate_b64 = base64.b64encode(certificate.public_bytes(serialization.Encoding.DER)).decode()
    return lambda root: sign_xml(root, certificate_b64, lambda data: base64.b64encode(
        key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode())


class L10nDoEcfDirectCommon(AccountTestInvoicingCommon):
    """With a simulated DGII, to never reach the real one."""

    _test_user_groups = None
    dgii = FakeDgii()
    peer = FakeTaxpayer()

    @classmethod
    def _request_handler(cls, s, r, /, **kw):
        if r.url.startswith(('https://ecf.dgii.gov.do/', 'https://fc.dgii.gov.do/')):
            server = cls.dgii
        elif r.url.startswith(f'https://{cls.peer.host}/'):
            server = cls.peer
        else:
            return super()._request_handler(s, r, **kw)
        status, body = server.handle(r.method, r.url, r.headers, r.body)
        response = requests.Response()
        response.status_code = status
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        response._content_consumed = True
        response.request, response.url = r, r.url
        return response

    @classmethod
    @AccountTestInvoicingCommon.setup_country('do')
    def setUpClass(cls):
        super().setUpClass()
        cls.dgii.reset()
        cls.startClassPatcher(patch('odoo.addons.l10n_do_ecf_direct.models.account_move.sleep'))
        cls.startClassPatcher(patch(
            'socket.getaddrinfo', cls._make_getaddrinfo(socket.getaddrinfo)))
        cls.company = cls.company_data['company']
        cls.company.write({
            'name': 'Mi Compañía & Asociados SRL',
            'vat': '131880738',
            'street': 'Calle El Conde 1',
            'city': 'Santo Domingo',
        })
        cls.partner_a.write({
            'name': 'Peña & Hijos <Ñ> SRL',
            'vat': '101850043',
            'country_id': cls.env.ref('base.do').id,
            'property_payment_term_id': False,
            'property_account_position_id': False,
        })
        cls.journal = cls.company_data['default_journal_sale']
        cls.journal.l10n_latam_use_documents = True
        cls.doc_31 = cls.env.ref('l10n_do.ecf_31')
        cls.doc_32 = cls.env.ref('l10n_do.ecf_32')
        cls.doc_33 = cls.env.ref('l10n_do.ecf_33')
        cls.doc_34 = cls.env.ref('l10n_do.ecf_34')
        cls.ncf_range = cls._create_range(1, 1000)

        chart = cls.env['account.chart.template'].with_company(cls.company)
        cls.tax_18 = chart.ref('tax_18_sale')
        cls.tax_16 = chart.ref('tax_16_sale')
        cls.tax_0 = chart.ref('tax_0_sale_itbis')
        cls.tax_exempt = chart.ref('tax_0_sale')
        cls.tax_tip = chart.ref('tax_tip_sale')
        cls.tax_18_of_10 = chart.ref('tax_18_of_10')

    @classmethod
    def _make_getaddrinfo(cls, original):
        def getaddrinfo(host, *args, **kwargs):
            if host == cls.peer.host:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
            return original(host, *args, **kwargs)
        return getaddrinfo

    def setUp(self):
        super().setUp()
        self.peer.reset()
        self.dgii.reset()  # its data must be undone between tests, as the database

    @classmethod
    def _create_range(cls, first, last, expiry='2030-12-31', document_type=None):
        return cls.env['l10n_do_ecf_direct.ncf.range'].create({
            'company_id': cls.company.id,
            'document_type_id': (document_type or cls.doc_31).id,
            'first_number': first,
            'last_number': last,
            'expiry_date': expiry,
        })

    @classmethod
    def _create_certificate(cls, **kwargs):
        return cls.env['certificate.certificate'].create({
            'name': 'DGII test',
            'content': BinaryBytes(make_pkcs12(**kwargs)),
            'pkcs12_password': 'test',
            'scope': 'dgii',
            'company_id': cls.company.id,
        })

    @classmethod
    def _invoice(cls, lines=None, post=True, **kwargs):
        """lines: list of dicts of invoice line values, `tax` being a shortcut for `tax_ids`."""
        commands = []
        for line in lines or [{}]:
            values = {'name': 'Servicio', 'price_unit': 100.0, 'quantity': 1.0, 'tax': cls.tax_18, **line}
            values['tax_ids'] = [(6, 0, values.pop('tax').ids)]
            commands.append((0, 0, values))
        move = cls.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': cls.partner_a.id,
            'journal_id': cls.journal.id,
            'invoice_date': '2026-12-01',
            'invoice_payment_term_id': False,
            'invoice_line_ids': commands,
            **kwargs,
        })
        if post:
            move.action_post()
        return move

    @classmethod
    def _create_note_ranges(cls):
        cls._create_range(1, 100, expiry=False, document_type=cls.doc_32)
        cls._create_range(1, 100, document_type=cls.doc_33)
        cls._create_range(1, 100, expiry=False, document_type=cls.doc_34)

    @classmethod
    def _credit_note(cls, origin, date='2026-12-10', post=True, modify=False, **kwargs):
        """Credit note created with the wizard, as a user does."""
        wizard = cls.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=origin.ids,
        ).create({'journal_id': origin.journal_id.id, 'date': date, **kwargs})
        wizard.modify_moves() if modify else wizard.refund_moves()
        note = origin.reversal_move_ids.sorted('id')[-1:]
        if post and note.state == 'draft':
            note.action_post()
        return note

    @classmethod
    def _debit_note(cls, origin, date='2026-12-10', price=50.0, post=True, reason=False):
        wizard = cls.env['account.debit.note'].with_context(
            active_model='account.move', active_ids=origin.ids,
        ).create({'date': date, 'copy_lines': False, 'reason': reason})
        note = cls.env['account.move'].browse(wizard.create_debit()['res_id'])
        note.invoice_line_ids = [(0, 0, {
            'name': 'Mora', 'price_unit': price, 'quantity': 1, 'tax_ids': [(6, 0, cls.tax_18.ids)]})]
        if post:
            note.action_post()
        return note


class EcfCase(L10nDoEcfDirectCommon):
    """With a certificate, to generate, send and read signed files."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.certificate = cls._create_certificate()
        cls.sign_as_other = staticmethod(make_signer())

    def _last_document(self, move):
        return move.l10n_do_ecf_direct_document_ids.sorted('id')[-1:]

    def _generate(self, move):
        """Generation validates against the official XSD, so an accepted state implies a valid file."""
        move.action_l10n_do_ecf_direct_send()
        document = self._last_document(move)
        self.assertEqual(document.state, 'accepted', document.error)
        content = document.signed_xml.content
        self.assertTrue(verify_xml(content))
        return etree.fromstring(content)

    def _assert_error(self, move, message):
        move.action_l10n_do_ecf_direct_send()
        self.assertEqual(move.l10n_do_ecf_direct_state, 'error')
        self.assertFalse(self._last_document(move).signed_xml)
        self.assertRegex(self._last_document(move).error, message)

    def _assert_values(self, root, expected):
        self.assertEqual({tag: root.findtext('.//' + tag) for tag in expected}, expected)

    def _make_supplier_ecf(self, move=None, encf=None, change=None):
        """An e-CF of partner_a to our company, made by exchanging the parties of one of ours.

        :param change: function modifying the XML before it is signed
        :return: the signed file
        """
        root = self._generate(move or self._invoice())
        root.remove(root.find(f'{{{NS}}}Signature'))
        root.find('.//RNCEmisor').text = '101850043'
        root.find('.//RazonSocialEmisor').text = 'Peña & Hijos SRL'
        root.find('.//RNCComprador').text = '131880738'
        if encf:
            root.find('.//eNCF').text = encf
        if change:
            change(root)
        return self.sign_as_other(root)
