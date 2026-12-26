from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12

from odoo.tools import BinaryBytes

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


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


class L10nDoEdiCommon(AccountTestInvoicingCommon):

    _test_user_groups = None

    @classmethod
    @AccountTestInvoicingCommon.setup_country('do')
    def setUpClass(cls):
        super().setUpClass()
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
        cls.ncf_range = cls._create_range(1, 1000)

        chart = cls.env['account.chart.template'].with_company(cls.company)
        cls.tax_18 = chart.ref('tax_18_sale')
        cls.tax_16 = chart.ref('tax_16_sale')
        cls.tax_0 = chart.ref('tax_0_sale_itbis')
        cls.tax_exempt = chart.ref('tax_0_sale')
        cls.tax_tip = chart.ref('tax_tip_sale')
        cls.tax_18_of_10 = chart.ref('tax_18_of_10')

    @classmethod
    def _create_range(cls, first, last, expiry='2030-12-31', document_type=None):
        return cls.env['l10n_do_edi.ncf.range'].create({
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
