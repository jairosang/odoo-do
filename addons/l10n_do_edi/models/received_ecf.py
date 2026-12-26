import hashlib
import logging
import re
from datetime import datetime

from psycopg2.errors import UniqueViolation

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import BinaryBytes, mute_logger

from odoo.addons.l10n_do_edi.tools.dgii_client import LOOKUP_ENVIRONMENTS, DgiiError, DgiiUnavailable
from odoo.addons.l10n_do_edi.tools.exchange import (
    BAD_SIGNATURE,
    BAD_SPECIFICATION,
    DUPLICATED,
    WRONG_BUYER,
    build_receipt,
)
from odoo.addons.l10n_do_edi.tools.xml_signer import NS, get_signer, parse_untrusted, verify_xml

from .ecf_document import DGII_TIMEZONE, VALID_STATES
from .queue import MAX_WAIT, get_delay, get_next_try, process_queue
from .res_company import ENVIRONMENTS

_logger = logging.getLogger(__name__)

# Types that can be checked, with an official schema in data/xsd and a document type in l10n_do
RECEIVED_TYPES = ('31', '32', '33', '34')
UNCONFIRMED_STATES = ('to_check', 'in_process', 'not_found')


def _parse_date(value):
    return datetime.strptime(value, '%d-%m-%Y').date()


def _read(content):
    """Contents of an e-CF, without the whitespace that its format tolerates around the values."""
    root = parse_untrusted(content)
    for node in root.iter():
        node.text = node.text and node.text.strip()
    return root


class L10nDoEdiReceived(models.Model):
    _name = 'l10n_do_edi.received'
    _description = "Received Electronic Fiscal Document (e-CF)"
    _order = 'id desc'
    _rec_name = 'encf'

    company_id = fields.Many2one('res.company', required=True, readonly=True, index=True)
    company_currency_id = fields.Many2one(related='company_id.currency_id')
    environment = fields.Selection(selection=ENVIRONMENTS, required=True, readonly=True)
    encf = fields.Char("e-NCF", required=True, readonly=True)
    document_type_id = fields.Many2one('l10n_latam.document.type', "Type", readonly=True)
    issuer_rnc = fields.Char("Supplier RNC", required=True, readonly=True)
    issuer_name = fields.Char("Supplier", readonly=True, help="As written in the e-CF")
    signer = fields.Char(
        "Signed By", readonly=True,
        help="Name in the certificate. Only the confirmation of the DGII proves that the e-CF comes from the supplier")
    issue_date = fields.Date(readonly=True)
    amount_total = fields.Monetary("Total", currency_field='company_currency_id', readonly=True)
    security_code = fields.Char(readonly=True)
    checksum = fields.Char(required=True, readonly=True)
    signed_xml = fields.Binary("e-CF", attachment=True, readonly=True)
    filename = fields.Char(readonly=True)
    receipt_xml = fields.Binary("Receipt", attachment=True, readonly=True)
    receipt_filename = fields.Char(readonly=True)

    state = fields.Selection(
        string="DGII Status",
        selection=[
            ('to_check', "Not Checked"),
            ('not_found', "Not Found"),
            ('in_process', "In Process"),
            ('accepted', "Accepted"),
            ('conditional', "Accepted with Remarks"),
            ('rejected', "Rejected"),
        ],
        default='to_check',
        required=True,
        readonly=True,
        help="What the DGII answers about this e-CF",
    )
    error = fields.Text(readonly=True, help="What happened in the last attempt to contact the DGII")
    attempts = fields.Integer(readonly=True)
    next_try = fields.Datetime(readonly=True, index='btree_not_null', help="When Odoo will try again")
    waiting_since = fields.Datetime(readonly=True)


    # The same number can be received again with other contents: anyone could send a false e-CF before the real one
    _unique_file = models.UniqueIndex(
        "(company_id, environment, issuer_rnc, encf, checksum)", "This e-CF was already received.")

    @api.ondelete(at_uninstall=False)
    def _unlink_except_valid(self):
        if any(received.state not in ('not_found', 'rejected') for received in self):
            raise UserError(self.env._(
                "Only an e-CF that the DGII rejected or does not know can be deleted. "
                "The others must be kept for 10 years."))

    # -------------------------------------------------------------------------
    # Reception
    # -------------------------------------------------------------------------

    @api.model
    def _receive(self, content):
        """Handle a file sent by anyone through the public service.

        :return: status and body of the HTTP answer: a signed receipt, or a text if it cannot be made
        """
        try:
            root = _read(content)
        except ValueError:
            return 400, "El archivo no es un XML válido."
        header = {
            tag: root.findtext(f'Encabezado/{path}') or ''
            for tag, path in (('issuer', 'Emisor/RNCEmisor'), ('buyer', 'Comprador/RNCComprador'), ('encf', 'IdDoc/eNCF'))
        }
        if (
            root.tag != 'ECF'
            or not re.fullmatch(r'[0-9]{9}|[0-9]{11}', header['issuer'])
            or not re.fullmatch(r'E[0-9]{12}', header['encf'])
        ):
            return 400, "El XML no es un e-CF con RNCEmisor y eNCF válidos."

        Company = self.env['res.company']
        company = Company._l10n_do_edi_find(header['buyer']) if header['buyer'] else Company
        reason = None if company else WRONG_BUYER
        company = company or Company._l10n_do_edi_find()
        certificate = company and company._l10n_do_edi_get_certificate()
        if not certificate:
            _logger.error("An e-CF could not be received: there is no valid certificate for the DGII")
            return 503, "Servicio no disponible."

        self = self.with_company(company)  # noqa: PLW0642
        reason = reason or self._get_refusal_reason(root, content)
        values = None
        if not reason:
            try:
                values = self._get_received_values(root, content, company)
            except ValueError:  # such as the 31st of February
                reason = BAD_SPECIFICATION
        if not reason and self._is_duplicated(values):
            reason = DUPLICATED

        receipt = self._build_signed(certificate, 'arecf', build_receipt(
            header['issuer'], company._l10n_do_edi_get_rnc(), header['encf'], datetime.now(DGII_TIMEZONE), reason))
        if not reason:
            filename = f"{company._l10n_do_edi_get_rnc()}{header['encf']}_acuse.xml"
            values.update(receipt_xml=BinaryBytes(receipt, filename=filename), receipt_filename=filename)
            try:
                with self.env.cr.savepoint(), mute_logger('odoo.sql_db'):
                    received = self.create(values)
                    received.flush_recordset()
            except UniqueViolation:  # sent twice at the same time
                reason = DUPLICATED
                receipt = self._build_signed(certificate, 'arecf', build_receipt(
                    header['issuer'], company._l10n_do_edi_get_rnc(), header['encf'], datetime.now(DGII_TIMEZONE), reason))
            else:
                received._schedule(0)
        if reason:
            _logger.info("e-CF %s of %s not received, reason %s", header['encf'], header['issuer'], reason)
        return 200, receipt

    @api.model
    def _get_refusal_reason(self, root, content):
        if not verify_xml(content):
            return BAD_SIGNATURE
        code = root.findtext('Encabezado/IdDoc/TipoeCF')
        if code not in RECEIVED_TYPES or not root.findtext('Encabezado/IdDoc/eNCF').startswith(f'E{code}'):
            return BAD_SPECIFICATION
        try:
            self.env['l10n_do_edi.document']._check_schema(content, f'ecf_{code}')
        except UserError as error:
            _logger.info("Received e-CF with a wrong format: %s", error)
            return BAD_SPECIFICATION
        return None

    @api.model
    def _get_received_values(self, root, content, company):
        encf = root.findtext('Encabezado/IdDoc/eNCF')
        issuer_rnc = root.findtext('Encabezado/Emisor/RNCEmisor')
        filename = f'{issuer_rnc}{encf}.xml'
        return {
            'company_id': company.id,
            'environment': company.l10n_do_edi_environment,
            'encf': encf,
            'document_type_id': self.env.ref(f'l10n_do.ecf_{encf[1:3]}').id,
            'issuer_rnc': issuer_rnc,
            'issuer_name': root.findtext('Encabezado/Emisor/RazonSocialEmisor'),
            'signer': get_signer(content),
            'issue_date': _parse_date(root.findtext('Encabezado/Emisor/FechaEmision')),
            'amount_total': float(root.findtext('Encabezado/Totales/MontoTotal')),
            'security_code': ''.join(root.findtext(f'.//{{{NS}}}SignatureValue').split())[:6],
            'checksum': hashlib.sha256(content).hexdigest(),
            'signed_xml': BinaryBytes(content, filename=filename),
            'filename': filename,
        }

    @api.model
    def _is_duplicated(self, values):
        same_number = self.search([
            (name, '=', values[name]) for name in ('company_id', 'environment', 'issuer_rnc', 'encf')])
        return any(
            received.checksum == values['checksum'] or received.state in VALID_STATES for received in same_number)

    @api.model
    def _build_signed(self, certificate, schema_name, root):
        Document = self.env['l10n_do_edi.document']
        content = Document._sign(root, certificate)
        Document._check_schema(content, schema_name)
        return content

    # -------------------------------------------------------------------------
    # DGII and supplier
    # -------------------------------------------------------------------------

    def _schedule(self, minutes):
        self.waiting_since = self.waiting_since or fields.Datetime.now()
        self.next_try = get_next_try(self, minutes, 'l10n_do_edi.cron_received')

    def _postpone(self, error):
        self.write({'error': error, 'attempts': self.attempts + 1})
        if fields.Datetime.now() - (self.waiting_since or fields.Datetime.now()) > MAX_WAIT:
            self.next_try = False  # the user can still try again
        else:
            self._schedule(get_delay(self.attempts))

    def _finish(self, **values):
        self.write({'error': False, 'next_try': False, 'attempts': 0, 'waiting_since': False, **values})

    @api.model
    def _cron_process(self):
        domain = [('next_try', '<=', fields.Datetime.now())]
        process_queue(
            self.search(domain, order='next_try'), domain,
            lambda received: received._process(), lambda received: received._schedule(60))

    def _process(self):
        """Do what is pending: ask the DGII about the e-CF."""
        self.ensure_one()
        try:
            client = self.company_id._l10n_do_edi_get_client(self.environment)
            if self.state in UNCONFIRMED_STATES:
                self._check(client)
        except DgiiUnavailable as error:
            self._postpone(self.env._("The DGII could not be reached (%s).", error))
        except DgiiError as error:
            self._postpone(self.env._("The DGII gave an unexpected answer: %s", error))
        except UserError as error:
            self._postpone(str(error))

    def _check(self, client):
        if self.environment not in LOOKUP_ENVIRONMENTS:
            return self._finish(error=self.env._("This environment of the DGII does not tell the state of an e-CF."))
        result = client.find_ecf(self.issuer_rnc, self.encf, self.company_id._l10n_do_edi_get_rnc(), self.security_code)
        if (
            result.state in VALID_STATES and result.total is not None
            and self.company_currency_id.compare_amounts(float(result.total), self.amount_total) != 0
        ):
            self.state = 'not_found'
            return self._postpone(self.env._("The DGII has an e-CF with this number, but with another total."))
        self.state = result.state
        if result.state in UNCONFIRMED_STATES:
            return self._postpone(False)
        return self._finish()

    # -------------------------------------------------------------------------
    # Actions
    # -------------------------------------------------------------------------

    def _check_user(self):
        self.check_access('read')
        if not self.env.user.has_group('account.group_account_invoice'):
            raise AccessError(self.env._("Only invoicing users can do this."))

    def action_retry(self):
        """Contact the DGII now."""
        self._check_user()
        for received in self.sudo():
            received.lock_for_update()
            received._process()
