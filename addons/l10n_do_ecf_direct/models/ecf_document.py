import functools
import logging
import re
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from lxml import etree

from odoo import api, fields, models
from odoo.exceptions import LockError, UserError
from odoo.tools import BinaryBytes, cleanup_xml_node, file_open

from odoo.addons.l10n_do_ecf_direct.tools.dgii_client import (
    LOOKUP_ENVIRONMENTS,
    DgiiAccessDenied,
    DgiiError,
    DgiiNotSent,
    DgiiRefused,
    DgiiUnavailable,
)
from odoo.addons.l10n_do_ecf_direct.tools.exchange import DUPLICATED
from odoo.addons.l10n_do_ecf_direct.tools.printed_invoice import (
    SAMPLE_VALUES,
    get_print_values,
    get_qr_image,
    get_qr_url,
    split_pages,
)
from odoo.addons.l10n_do_ecf_direct.tools.taxpayer_client import TaxpayerClient, TaxpayerError, TaxpayerRefused
from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import NS, get_signer, parse_untrusted, sign_xml, verify_xml

from .ncf_range import TYPES_WITHOUT_EXPIRY
from .queue import MAX_WAIT, RETRY_DELAYS, get_delay, get_next_try, process_queue
from .res_company import ENVIRONMENTS

_logger = logging.getLogger(__name__)

DGII_TIMEZONE = ZoneInfo('America/Santo_Domingo')
MAX_LINES = 1000
# From this total, consumer invoices identify the buyer. Below it, the DGII receives a summary.
CONSUMER_THRESHOLD = 250000
# Tax group in l10n_do -> (rate, value of IndicadorFacturacion). The group alone is not enough:
# "18% of 10%" is in the 18% group. The rate alone is not either: 0% and exempt are different.
ITBIS_TYPES = {
    'tax_group_itbis_18': (18.0, 1),
    'tax_group_itbis_16': (16.0, 2),
    'tax_group_itbis_tax_0': (0.0, 3),
    'tax_group_itbis_0': (0.0, 4),
}
EXEMPT = 4
ITBIS_WITHHOLDING, ISR_WITHHOLDING = 'tax_group_ret', 'tax_group_isr'  # tax groups in l10n_do

STATES = [
    ('error', "Error"),
    ('signed', "Pending"),
    ('in_process', "In Process"),
    ('accepted', "Accepted"),
    ('conditional', "Accepted with Remarks"),
    ('rejected', "Rejected"),
]
VALID_STATES = ('accepted', 'conditional')
# Of the documents that count as issued. An invoice has at most one, and cannot be changed.
ISSUED_STATES = ('signed', 'in_process', *VALID_STATES)
# Without connection, e-CFs can be delivered if the DGII receives them within this time
CONTINGENCY_PERIOD = timedelta(hours=72)
CONTINGENCY_WARNING = timedelta(hours=48)
# Why the system of a customer did not receive an e-CF, according to its receipt
REFUSAL_REASONS = {
    '1': "Error de especificación",
    '2': "Error de firma digital",
    '3': "Envío duplicado",
    '4': "RNC comprador no corresponde",
}


@functools.lru_cache(maxsize=None)
def _get_schema(name):
    with file_open(f'l10n_do_ecf_direct/data/xsd/{name}.xsd', 'rb') as schema_file:
        return etree.XMLSchema(etree.parse(schema_file))


def _amount(value, digits=2):
    """The DGII rounds half up, on the decimal value the user sees rather than on the binary one."""
    return Decimal(str(round(value, 8))).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def _text(value, max_length):
    """One line without characters that are illegal in XML, or None when nothing is left."""
    value = re.sub(r'[\s\x00-\x1f\x7f\ufffe\uffff]+', ' ', value or '')
    return value.strip()[:max_length].strip() or None


def _get_item_name(description):
    """First line of the description, cut between words at the 80 characters that the DGII allows."""
    name = _text((description or '').split('\n')[0], 1000) or _text(description, 1000)
    if not name or len(name) <= 80:
        return name
    return name[:81].rsplit(' ', 1)[0][:80].strip()


def _date(value):
    return value.strftime('%d-%m-%Y')


def _stringify(values):
    """Format the amounts, as QWeb does not accept Decimal instances."""
    if isinstance(values, dict):
        return {key: _stringify(value) for key, value in values.items()}
    if isinstance(values, list):
        return [_stringify(value) for value in values]
    return str(values) if isinstance(values, Decimal) else values


class L10nDoEcfDirectDocument(models.Model):
    _name = 'l10n_do_ecf_direct.document'
    _description = "Electronic Fiscal Document (e-CF)"
    _order = 'id desc'
    _rec_name = 'encf'

    move_id = fields.Many2one('account.move', required=True, readonly=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='move_id.company_id', store=True)
    encf = fields.Char("e-NCF", required=True, readonly=True)
    state = fields.Selection(
        selection=STATES,
        required=True,
        readonly=True,
        help="Pending: signed, but the DGII has not confirmed that it received it",
    )
    error = fields.Text(readonly=True, help="Why it could not be generated, sent or checked in the last attempt")
    messages = fields.Text("Remarks of the DGII", readonly=True)
    signed_xml = fields.Binary("Signed XML", attachment=True, readonly=True)
    filename = fields.Char(readonly=True)
    summary_xml = fields.Binary(
        "Signed Summary", attachment=True, readonly=True,
        help="Sent to the DGII instead of the e-CF, for consumer invoices under RD$250,000")
    summary_filename = fields.Char(readonly=True)
    signed_on = fields.Datetime(readonly=True)
    environment = fields.Selection(selection=ENVIRONMENTS, readonly=True, help="Environment of the DGII when signing, part of the QR code")
    line_itbis = fields.Json(readonly=True, help="ITBIS of each line, printed on the invoice but not part of the XML")
    security_code = fields.Char(readonly=True, help="First 6 characters of the signature, shown on the printed invoice")

    track_id = fields.Char("Tracking Number", readonly=True, help="Given by the DGII when it receives an e-CF")
    received_on = fields.Datetime(readonly=True)
    number_burned = fields.Boolean(readonly=True, help="Rejected by the DGII, which does not allow using its number again")
    # A request may be lost, or only its answer. Set before sending, to look for the document before sending it again.
    maybe_sent = fields.Boolean(readonly=True)
    attempts = fields.Integer(readonly=True)
    next_try = fields.Datetime(readonly=True, index='btree_not_null', help="When Odoo will contact the DGII again")
    offline_since = fields.Datetime(readonly=True, help="First failed connection, while there is no answer")
    deadline_warned = fields.Boolean(readonly=True)

    # Electronic customers must get the file in their own system once the DGII accepts it
    delivery_state = fields.Selection(
        string="Customer Delivery",
        selection=[
            ('pending', "Pending"),
            ('delivered', "Delivered"),
            ('refused', "Refused"),
            ('not_electronic', "Customer Not Electronic"),
        ],
        readonly=True,
        help="Whether the system of the customer received the e-CF. Customers who are not electronic need the printed invoice")
    delivery_error = fields.Text(readonly=True)
    delivery_attempts = fields.Integer(readonly=True)
    delivery_since = fields.Datetime(readonly=True)
    delivery_next_try = fields.Datetime(readonly=True, index='btree_not_null')
    receipt_xml = fields.Binary("Customer Receipt", attachment=True, readonly=True)
    receipt_filename = fields.Char(readonly=True)
    customer_answer = fields.Selection(
        selection=[('approved', "Approved"), ('rejected', "Rejected")], readonly=True)
    customer_answer_reason = fields.Text(readonly=True)

    _unique_signed = models.UniqueIndex(
        "(move_id) WHERE state NOT IN ('error', 'rejected')",
        "This invoice already has a signed e-CF.",
    )

    def _is_unattempted(self):
        """Whether it was only signed: Odoo neither tried to send it nor is going to."""
        self.ensure_one()
        return self.state == 'signed' and not (self.maybe_sent or self.attempts or self.next_try)

    @api.model
    def _generate(self, move):
        """Create the signed e-CF of `move`, or a document in error explaining what to correct."""
        values = {'move_id': move.id, 'encf': move.l10n_do_ecf_direct_encf}
        try:
            values.update(self._get_signed_values(move), state='signed')
        except UserError as error:
            values.update(state='error', error=str(error))
        self.flush_model(['state'])  # the index must know that the previous e-CF was rejected
        return self.sudo().create(values)

    @api.model
    def _get_signed_values(self, move):
        certificate = move.company_id.sudo()._l10n_do_ecf_direct_get_certificate(required=True)
        signed_on = datetime.now(DGII_TIMEZONE)
        values = self._get_xml_values(move)
        values['FechaHoraFirma'] = signed_on.strftime('%d-%m-%Y %H:%M:%S')
        code = move.l10n_latam_document_type_id.code
        content, security_code = self._render_signed('l10n_do_ecf_direct.ecf', f'ecf_{code}', values, certificate)
        filename = f"{values['issuer']['rnc']}{move.l10n_do_ecf_direct_encf}.xml"
        result = {
            'signed_xml': BinaryBytes(content, filename=filename),
            'filename': filename,
            'signed_on': signed_on.astimezone(ZoneInfo('UTC')).replace(tzinfo=None),
            'security_code': security_code,
            'environment': move.company_id.l10n_do_ecf_direct_environment,
            'line_itbis': [line['itbis'] for line in values['lines']],
        }
        if code == '32' and move.amount_total < CONSUMER_THRESHOLD:
            values['security_code'] = security_code
            summary, _summary_code = self._render_signed('l10n_do_ecf_direct.rfce', 'rfce_32', values, certificate)
            # The DGII expects the same name as the e-CF when sending it. This one tells them apart.
            summary_filename = filename.replace('.xml', '_resumen.xml')
            result.update({
                'summary_xml': BinaryBytes(summary, filename=summary_filename),
                'summary_filename': summary_filename,
            })
        return result

    @api.model
    def _sign(self, root, certificate):
        return sign_xml(
            root,
            certificate._get_der_certificate_bytes(formatting='base64').decode(),
            lambda data: certificate._sign(data, formatting='base64').decode(),
        )

    @api.model
    def _render_signed(self, template, schema_name, values, certificate):
        """Return the signed and validated file, and its security code."""
        rendered = self.env['ir.qweb']._render(template, values)
        root = cleanup_xml_node(rendered)
        for node in root.iter():  # the DGII signs and checks without whitespace between tags
            node.tail = None
            if len(node):
                node.text = None

        content = self._sign(root, certificate)
        self._check_schema(content, schema_name)
        return content, root.findtext(f'.//{{{NS}}}SignatureValue')[:6]

    @api.model
    def _check_schema(self, content, schema_name):
        schema = _get_schema(schema_name)
        document = etree.fromstring(content)
        if not schema.validate(document):
            raise UserError(self.env._(
                "The e-CF does not follow the DGII format:\n%s",
                '\n'.join(error.message for error in schema.error_log),
            ))

    # -------------------------------------------------------------------------
    # Sending
    # -------------------------------------------------------------------------

    def _process(self, client=None, resend=False):
        """Take the document as far as possible: send it, or ask for its result.

        Its progress is committed, since what the DGII received cannot be rolled back.

        :param client: DgiiClient to share a session between several documents
        :param resend: send it again even if it cannot be known whether the DGII already received it
        :return: whether the DGII could be reached
        """
        self.ensure_one()
        try:
            client = client or self.company_id._l10n_do_ecf_direct_get_client(self._get_environment())
            if self.state == 'signed':
                self._send(client, resend)
            if self.state == 'in_process':
                self._update_result(client)
        except LockError:
            raise
        except DgiiUnavailable as error:
            self.offline_since = self.offline_since or fields.Datetime.now()
            self._postpone(self.env._("The DGII could not be reached (%s).", error))
            return False
        except DgiiAccessDenied as error:
            self._postpone(self.env._(
                "The DGII did not authorize the certificate (%s). It must be a tax-procedure certificate, "
                "and its holder a delegate of the company.",
                error))
        except DgiiError as error:
            self._postpone(self.env._("The DGII gave an unexpected answer: %s", error))
        except UserError as error:
            self._postpone(str(error))
        return True

    def _send(self, client, resend):
        rnc = self.filename.removesuffix(f'{self.encf}.xml')
        client.ensure_login()
        if self.maybe_sent:
            if self.summary_xml:
                result = client.find_summary(rnc, self.encf, self.security_code)
                if result.state != 'not_found':
                    return self._set_result(result)
            elif client.environment in LOOKUP_ENVIRONMENTS:
                # The same number may have been rejected before, with another file
                known = self.search([('company_id', '=', self.company_id.id), ('encf', '=', self.encf)]).mapped('track_id')
                track_ids = [track_id for track_id in client.find_track_ids(rnc, self.encf) if track_id not in known]
                if track_ids:
                    return self._set_received(track_ids[-1])
            elif not resend:
                self.write({'next_try': False, 'error': self.env._(
                    "The connection failed while sending, and this environment of the DGII does not tell whether the "
                    "e-CF arrived. Check it in the website of the DGII, or press \"Retry Now\" to send it again.")})
                return None

        self.maybe_sent = True
        self._commit()
        if self.state != 'signed':  # processed by someone else in between
            return None
        try:
            if self.summary_xml:
                return self._set_result(client.send_summary(self.filename, self.summary_xml.content))
            return self._set_received(client.send(self.filename, self.signed_xml.content))
        except (DgiiNotSent, DgiiAccessDenied):
            self.maybe_sent = False
            raise
        except DgiiRefused as error:
            self._end_contingency()
            self.write({
                'state': 'error', 'maybe_sent': False, 'next_try': False,
                'error': self.env._("The DGII did not receive the e-CF: %s", error),
            })

    def _end_contingency(self):
        if self.offline_since:
            self.offline_since = False
            self.move_id._detach_attachments()  # the PDF with the contingency notice
            self.move_id.invalidate_recordset(['invoice_pdf_report_id', 'invoice_pdf_report_file'])

    def _set_received(self, track_id):
        self._end_contingency()
        self.write({
            'state': 'in_process',
            'track_id': track_id,
            'received_on': fields.Datetime.now(),
            'error': False,
            'attempts': 0,
        })
        self._schedule(RETRY_DELAYS[0])
        self._commit()

    def _update_result(self, client):
        result = client.get_result(self.track_id)
        if result.state == 'not_found' and self.received_on < fields.Datetime.now() - timedelta(hours=1):
            self.state = 'signed'  # it will be looked for by its number before sending it again
            self._postpone(self.env._("The DGII lost track of the e-CF. It will be sent again."))
        elif result.state in ('not_found', 'in_process'):
            self._end_contingency()
            self._postpone(False)
        else:
            self._set_result(result)

    def _set_result(self, result):
        if result.state == 'in_process':  # not expected for summaries
            raise DgiiError(result.state)
        self._end_contingency()
        self.write({
            'state': result.state,
            'messages': '\n'.join(result.messages) or False,
            'number_burned': result.number_burned,
            'received_on': self.received_on or fields.Datetime.now(),
            'error': False,
            'next_try': False,
        })
        if result.state == 'rejected' and self.env.context.get('cron_id'):
            self._notify_user(self.env._("e-CF rejected by the DGII"), self.messages)
        # Tests are only delivered when the user asks for it
        if self._get_environment() == 'ecf' and self._can_deliver():
            self.delivery_state = 'pending'
            self._schedule_delivery(0)

    def _postpone(self, error):
        """Try again later, waiting longer each time."""
        self.write({'error': error, 'attempts': self.attempts + 1})
        self._schedule(get_delay(self.attempts))
        if (
            self.state == 'signed'
            and not self.deadline_warned
            and fields.Datetime.now() > self.signed_on + CONTINGENCY_WARNING
        ):
            self.deadline_warned = True
            self._notify_user(
                self.env._("e-CF not received by the DGII"),
                self.env._("The DGII must receive it within 72 hours of its signature. %s", error))

    def _schedule(self, minutes):
        self.next_try = fields.Datetime.now() + timedelta(minutes=minutes)
        self.env.ref('l10n_do_ecf_direct.cron_process')._trigger(self.next_try)

    def _notify_user(self, summary, note):
        user = self.move_id.invoice_user_id or self.create_uid
        self.move_id.activity_schedule(
            'mail.mail_activity_data_warning', user_id=user.id, summary=summary, note=note or '')

    def _commit(self):
        if self.env['account.move']._can_commit():
            self.env.cr.commit()
            self._lock()

    def _lock(self):
        """Prevent others from processing the document, and read what they did before."""
        self.lock_for_update()
        self.invalidate_recordset()

    @api.model
    def _cron_process(self):
        domain = [('state', 'in', ('signed', 'in_process')), ('next_try', '<=', fields.Datetime.now())]
        documents = self.search(domain, order='next_try')
        cron = self.env['ir.cron']
        cron._commit_progress(remaining=len(documents))
        clients = {}
        for document in documents:
            is_reachable = True
            try:
                document._lock()
                if document.filtered_domain(domain):
                    key = document.company_id, document._get_environment()
                    if key not in clients:
                        clients[key] = document._get_client_or_none()
                    is_reachable = document._process(clients[key])
            except LockError:
                cron._rollback_progress()
            except Exception:
                cron._rollback_progress()
                _logger.exception("Could not process the e-CF %s", document.encf)
                document._schedule(RETRY_DELAYS[-1])
            if not is_reachable:
                cron._commit_progress(1, remaining=0)
                break  # the others would only wait for the same failure
            if not cron._commit_progress(1):
                break

    def _get_client_or_none(self):
        try:
            return self.company_id._l10n_do_ecf_direct_get_client(self._get_environment())
        except UserError:
            return None  # reported when processing the document

    @api.model
    def _get_burned_documents(self, company, prefix):
        """Documents whose number can never be used again, the last number first."""
        return self.sudo().search([
            ('company_id', '=', company.id),
            ('number_burned', '=', True),
            ('encf', '=like', f'{prefix}%'),
            ('environment', '=', company.l10n_do_ecf_direct_environment),
        ], order='encf desc')

    # -------------------------------------------------------------------------
    # Delivery to electronic customers
    # -------------------------------------------------------------------------

    def _can_deliver(self):
        self.ensure_one()
        return bool(
            self.state in VALID_STATES
            and not self.move_id.l10n_do_ecf_direct_is_self_issued  # the supplier is not a taxpayer
            and self.delivery_state != 'delivered'
            and self._get_environment() in LOOKUP_ENVIRONMENTS  # the others have no directory
            and self._get_buyer_rnc()
        )

    def _get_buyer_rnc(self):
        return etree.fromstring(self.signed_xml.content).findtext('Encabezado/Comprador/RNCComprador')

    def _schedule_delivery(self, minutes):
        self.delivery_since = self.delivery_since or fields.Datetime.now()
        self.delivery_next_try = get_next_try(self, minutes, 'l10n_do_ecf_direct.cron_deliver')

    @api.model
    def _cron_deliver(self):
        domain = [('delivery_state', '=', 'pending'), ('delivery_next_try', '<=', fields.Datetime.now())]
        process_queue(
            self.search(domain, order='delivery_next_try'), domain,
            lambda document: document._deliver(), lambda document: document._schedule_delivery(60))

    def _deliver(self):
        """Send the e-CF to the system of the customer, whose address is in the directory of the DGII.

        Sending it twice does no harm: the customer answers that it is duplicated.
        """
        self.ensure_one()
        self.delivery_state = 'pending'
        try:
            client = self.company_id._l10n_do_ecf_direct_get_client(self._get_environment())
            addresses = client.find_taxpayer(self._get_buyer_rnc())
            if not addresses:
                return self._end_delivery('not_electronic')
            receipt = TaxpayerClient(addresses, client.sign).send_ecf(self.filename, self.signed_xml.content)
            return self._read_receipt(receipt)
        except TaxpayerRefused as error:
            self._end_delivery('refused', str(error))
        except TaxpayerError as error:
            self._postpone_delivery(self.env._("The system of the customer could not be used (%s).", error))
        except DgiiError as error:
            self._postpone_delivery(self.env._("The directory of the DGII could not be used (%s).", error))
        except UserError as error:
            self._postpone_delivery(str(error))

    def _read_receipt(self, receipt):
        try:
            root = parse_untrusted(receipt)
            state = (root.findtext('DetalleAcusedeRecibo/Estado') or '').strip()
            if (
                root.tag != 'ARECF' or state not in ('0', '1')
                or (root.findtext('DetalleAcusedeRecibo/eNCF') or '').strip() != self.encf
            ):
                raise ValueError('ARECF')
        except ValueError as error:
            raise TaxpayerError(error) from error
        filename = f'{self._get_buyer_rnc()}{self.encf}_acuse.xml'
        self.write({'receipt_xml': BinaryBytes(receipt, filename=filename), 'receipt_filename': filename})
        reason = (root.findtext('DetalleAcusedeRecibo/CodigoMotivoNoRecibido') or '').strip()
        if state == '1' and reason != DUPLICATED:  # a duplicate means that an earlier receipt was lost
            return self._end_delivery('refused', REFUSAL_REASONS.get(reason, reason))
        return self._end_delivery(
            'delivered', not verify_xml(receipt) and self.env._("The signature of the customer's receipt is not valid."))

    def _end_delivery(self, state, error=False):
        self.write({
            'delivery_state': state, 'delivery_error': error, 'delivery_next_try': False, 'delivery_attempts': 0,
            'delivery_since': False})
        if state == 'refused' and self.env.context.get('cron_id'):
            self._notify_user(self.env._("e-CF not received by the customer"), error)

    def _postpone_delivery(self, error):
        self.write({'delivery_error': error, 'delivery_attempts': self.delivery_attempts + 1})
        if fields.Datetime.now() - (self.delivery_since or fields.Datetime.now()) > MAX_WAIT:
            self.delivery_next_try = False
            self._notify_user(self.env._("e-CF not received by the customer"), error)
        else:
            self._schedule_delivery(get_delay(self.delivery_attempts))

    @api.model
    def _receive_approval(self, content):
        """Handle the commercial approval, or rejection, sent by a customer through the public service.

        Nothing proves who sent it, as the certificate belongs to a person: it is only shown to the user.

        :return: why it is not valid, or None
        """
        try:
            root = parse_untrusted(content)
        except ValueError:
            return "El archivo no es un XML válido."
        if root.tag != 'ACECF':
            return "El XML no es una aprobación comercial."
        if not verify_xml(content):
            return "La firma digital no es válida."
        try:
            self._check_schema(content, 'acecf')
        except UserError:
            return "El XML no cumple con el formato de aprobación comercial."
        values = {node.tag: (node.text or '').strip() for node in root.find('DetalleAprobacionComercial')}
        company = self.env['res.company']._l10n_do_ecf_direct_find(values['RNCEmisor'])
        document = company and self.search([
            ('company_id', '=', company.id),
            ('encf', '=', values['eNCF'].upper()),
            ('state', 'in', VALID_STATES),
            ('environment', '=', company.l10n_do_ecf_direct_environment),
        ], limit=1)
        if not document and company.l10n_do_ecf_direct_environment == 'certecf':
            # In its communication tests, the DGII answers invoices that nobody issued and expects them to be received
            _logger.info("Test approval received for the unknown e-CF %s", values['eNCF'])
            return None
        if not document or not document._matches_approval(values):
            return "No existe un e-CF con estos datos."
        document.lock_for_update()
        document._set_customer_answer(content, values)
        return None

    def _matches_approval(self, values):
        header = etree.fromstring(self.signed_xml.content).find('Encabezado')
        return (
            values['RNCComprador'] == header.findtext('Comprador/RNCComprador')
            and Decimal(values['MontoTotal']) == Decimal(header.findtext('Totales/MontoTotal'))
            and [int(part) for part in values['FechaEmision'].split('-')]
            == [int(part) for part in header.findtext('Emisor/FechaEmision').split('-')]
        )

    def _set_customer_answer(self, content, values):
        answer = 'approved' if values['Estado'] == '1' else 'rejected'
        reason = answer == 'rejected' and values.get('DetalleMotivoRechazo') or False
        if (answer, reason) == (self.customer_answer, self.customer_answer_reason):
            return
        self.write({'customer_answer': answer, 'customer_answer_reason': reason})
        signer = get_signer(content)
        if answer == 'approved':
            message = self.env._("The customer approved the e-CF %(encf)s. Signed by %(signer)s.", encf=self.encf, signer=signer)
        else:
            message = self.env._(
                "The customer rejected the e-CF %(encf)s: %(reason)s. Signed by %(signer)s.",
                encf=self.encf, reason=reason or '-', signer=signer)
        self.move_id.message_post(body=message, attachments=[(f"{values['RNCComprador']}{self.encf}_respuesta.xml", content)])
        if answer == 'rejected':
            self._notify_user(
                self.env._("e-CF rejected by the customer"),
                self.env._("%s If you agree, cancel the invoice with a credit note.", message))

    # -------------------------------------------------------------------------
    # Printed invoice
    # -------------------------------------------------------------------------

    def _get_environment(self):
        # The first versions of this module did not store it. An old test must never reach production.
        return self.environment or 'testecf'

    def _get_qr_url(self):
        self.ensure_one()
        return get_qr_url(
            self.signed_xml.content, self._get_environment(), self.security_code, is_summary=bool(self.summary_xml))

    def _get_print_values(self):
        self.ensure_one()
        return {
            **get_print_values(self.signed_xml.content, self.line_itbis),
            'qr_image': get_qr_image(self._get_qr_url()),
            'security_code': self.security_code,
            'is_test': self._get_environment() == 'testecf',
            'is_contingency': bool(self.offline_since),
        }

    @api.model
    def _get_sample_print_values(self, company):
        """Values for the preview of the document layout, when there is no signed invoice to show."""
        environment = company.l10n_do_ecf_direct_environment
        return {
            **SAMPLE_VALUES,
            'issuer_name': company.name,
            'issuer_rnc': company.vat or '000000000',
            'issuer_address': self._get_address(company.partner_id) or '',
            'qr_image': get_qr_image(f'https://ecf.dgii.gov.do/{environment}/consultatimbre'),
            'is_test': environment == 'testecf',
            'is_contingency': False,
        }

    # -------------------------------------------------------------------------
    # Values of the XML
    # -------------------------------------------------------------------------

    @api.model
    def _get_xml_values(self, move):
        company = move.company_id
        dop = self.env.ref('base.DOP')
        if move.currency_id != dop or company.currency_id != dop:
            raise UserError(self.env._("Only invoices in DOP are supported for now."))

        issuer = {
            'rnc': self._get_rnc(company.partner_id),
            'name': _text(company.name, 150),
            'address': self._get_address(company.partner_id),
        }
        if not issuer['address']:
            raise UserError(self.env._("Set the address of your company."))

        ncf_range = self.env['l10n_do_ecf_direct.ncf.range']._get_usable_ranges(
            company, move.l10n_latam_document_type_id, move.invoice_date,
        ).filtered(lambda r: r.first_number <= move._l10n_do_ecf_direct_get_number() <= r.last_number)
        if not ncf_range:
            raise UserError(self.env._("%s is not in an authorized and current range.", move.l10n_do_ecf_direct_encf))

        code = move.l10n_latam_document_type_id.code
        origin = move._l10n_do_ecf_direct_get_origin()
        due_date = move.invoice_date_due
        on_credit = bool(due_date and due_date > move.invoice_date)
        lines, totals = self._get_lines_and_totals(move)
        return _stringify({
            'document_code': code,
            'encf': move.l10n_do_ecf_direct_encf,
            'range_expiry_date': _date(ncf_range.expiry_date) if code not in TYPES_WITHOUT_EXPIRY else None,
            'late_credit_note': int(move._l10n_do_ecf_direct_is_late_credit_note()) if code == '34' else None,
            'income_type': '01' if code not in ('41', '43') else None,
            'payment_type': (2 if on_credit else 1) if code != '43' else None,
            'payment_due_date': _date(due_date) if on_credit and code != '43' else None,
            'issue_date': _date(move.invoice_date),
            'issuer': issuer,
            'buyer': self._get_buyer(move),
            'lines': lines,
            'totals': totals,
            'pages': self._get_pages(lines),
            'reference': {
                'encf': origin.l10n_do_ecf_direct_encf,
                'date': _date(origin.invoice_date),
                'code': move.l10n_do_ecf_direct_modification_code,
                'reason': _text(move.l10n_do_ecf_direct_modification_reason, 90),
            } if origin else None,
        })

    @api.model
    def _get_pages(self, lines):
        """Pages of the printed invoice, reported only when there are several."""
        ranges = split_pages([(line['name'], line['description']) for line in lines])
        if len(ranges) == 1:
            return []
        return [
            {'number': number, 'first': first, 'last': last, **self._get_totals(lines[first - 1:last])}
            for number, (first, last) in enumerate(ranges, start=1)
        ]

    @api.model
    def _get_buyer(self, move):
        partner = move.commercial_partner_id
        buyer = {
            'rnc': None,
            'foreign_id': None,
            'name': _text(partner.name, 150),
            'address': self._get_address(partner),
        }
        # Notes follow the rules of the invoice they correct, directly or through a debit note
        invoice = move
        while origin := invoice._l10n_do_ecf_direct_get_origin():
            invoice = origin
        code = invoice.l10n_latam_document_type_id.code
        if code == '43':  # its format has no buyer
            return dict.fromkeys(buyer)
        if code not in ('32', '41'):
            buyer['rnc'] = self._get_rnc(partner)
            return buyer

        identifiers = partner._get_all_identifiers()
        for key in ('DO_RNC', 'DO_CEDULA'):
            number = re.sub(r'\D', '', identifiers.get(key) or '')
            if len(number) in (9, 11):
                buyer['rnc'] = number
                return buyer
        if code == '41':
            raise UserError(self.env._("Set the Cédula or RNC of %s, required for this type of e-CF.", partner.display_name))
        if invoice.amount_total >= CONSUMER_THRESHOLD:
            foreign_id = identifiers.get('PASSPORT')
            if not foreign_id and partner.country_id and partner.country_code != 'DO':
                foreign_id = partner.vat
            foreign_id = (foreign_id or '').strip()
            if not 0 < len(foreign_id) <= 20:
                raise UserError(self.env._(
                    "Set the RNC, Cédula or Passport of %s, required for consumer invoices of RD$250,000 or more.",
                    partner.display_name))
            buyer['foreign_id'] = foreign_id
        return buyer

    @api.model
    def _get_rnc(self, partner):
        rnc = re.sub(r'\D', '', partner._get_all_identifiers().get('DO_RNC') or '')
        if len(rnc) not in (9, 11):
            raise UserError(self.env._("Set the RNC of %s.", partner.display_name))
        return rnc

    @api.model
    def _get_address(self, partner):
        return _text(', '.join(filter(None, [partner.street, partner.street2, partner.city, partner.state_id.name])), 100)

    @api.model
    def _get_withholdings(self, base_line, chart):
        """Split the taxes of a line of a purchase from an unregistered supplier.

        :return: the taxes that are not withholdings, and the ITBIS and ISR withheld
        """
        withheld = dict.fromkeys((ITBIS_WITHHOLDING, ISR_WITHHOLDING), Decimal('0.00'))
        groups = {chart.ref(name, raise_if_not_found=False): name for name in withheld}
        taxes = self.env['account.tax']
        for data in base_line['tax_details']['taxes_data']:
            name = groups.get(data['tax'].tax_group_id)
            if name and data['tax'].amount < 0:
                withheld[name] -= _amount(data['tax_amount'])
            else:
                taxes += data['tax']
        return taxes, withheld[ITBIS_WITHHOLDING], withheld[ISR_WITHHOLDING]

    @api.model
    def _get_itbis_type(self, base_line, taxes, itbis_types):
        """Value of IndicadorFacturacion for a line, which must have exactly one ITBIS tax."""
        if len(taxes) == 1:
            tax = taxes[0]
            rate, itbis_type = itbis_types.get(tax.tax_group_id, (None, None))
            if tax.amount_type == 'percent' and tax.amount == rate:
                return itbis_type
        raise UserError(self.env._(
            "The line \"%s\" must have exactly one tax: ITBIS 18%%, 16%%, 0%% or exempt. Other taxes are not supported for now.",
            base_line['record'].name or '',
        ))

    @api.model
    def _get_lines_and_totals(self, move):
        AccountTax = self.env['account.tax']
        company = move.company_id
        base_lines, _tax_lines = move._get_rounded_base_and_tax_lines()
        if not base_lines:
            raise UserError(self.env._("The invoice has no lines."))
        if len(base_lines) > MAX_LINES:
            raise UserError(self.env._("An e-CF cannot have more than %s lines.", MAX_LINES))
        base_lines.sort(key=lambda base_line: (base_line['record'].sequence, base_line['record'].id))

        chart = self.env['account.chart.template'].with_company(company)
        itbis_types = {
            group: values
            for xmlid, values in ITBIS_TYPES.items()
            if (group := chart.ref(xmlid, raise_if_not_found=False))
        }

        invoice = move
        while origin := invoice._l10n_do_ecf_direct_get_origin():
            invoice = origin
        invoice_code = invoice.l10n_latam_document_type_id.code

        lines = []
        for number, base_line in enumerate(base_lines, start=1):
            record = base_line['record']
            tax_details = base_line['tax_details']
            if base_line['special_type'] not in (False, None, 'down_payment'):
                raise UserError(self.env._("Global discounts, early payment discounts and cash rounding are not supported for now."))

            taxes = self.env['account.tax'].union(data['tax'] for data in tax_details['taxes_data'])
            itbis_withheld = isr_withheld = None
            if invoice_code == '41':
                taxes, itbis_withheld, isr_withheld = self._get_withholdings(base_line, chart)
            if invoice_code == '43':
                if any(tax.amount for tax in taxes):
                    raise UserError(self.env._(
                        "Petty cash expenses (type 43) cannot have taxes. Remove those of the line \"%s\" and enter the "
                        "whole amount paid as its price.", record.name or ''))
                itbis_type = EXEMPT
            else:
                itbis_type = self._get_itbis_type(base_line, taxes, itbis_types)
            quantity = _amount(base_line['quantity'])
            net = _amount(tax_details['total_excluded'] + tax_details['delta_total_excluded'])
            gross = AccountTax._get_gross_total_without_tax(base_line, company, in_foreign_currency=False)
            if quantity <= 0 or net < 0 or gross < 0:
                raise UserError(self.env._(
                    "The line \"%s\" has a negative or zero quantity, or a negative amount.", record.name or ''))

            full_name = _text(record.name or record.product_id.display_name, 1000)
            name = _get_item_name(record.name or record.product_id.display_name)
            if not name:
                raise UserError(self.env._("The line %s has no description.", number))
            discount = max(_amount(gross) - net, Decimal(0)) if base_line['discount'] else None
            if invoice_code == '43':  # its format has no discounts
                gross, discount = net, None
            kind = 1 if record.product_id and record.product_id.type != 'service' else 2
            itbis = sum((
                _amount(data['tax_amount']) for data in tax_details['taxes_data'] if data['tax'] in taxes), Decimal(0))
            if itbis_withheld is not None and itbis_withheld != itbis:
                raise UserError(self.env._(
                    "The line \"%(line)s\" has %(itbis)s of ITBIS but withholds %(withheld)s. All of it must be withheld in "
                    "purchases from unregistered suppliers (type 41). For 18%%, use the taxes \"100%%\" for goods, or "
                    "\"15%% Serv.\" or \"3%% Mat.\" for services.",
                    line=record.name or '', itbis=itbis, withheld=itbis_withheld))
            if isr_withheld and kind == 1:
                raise UserError(self.env._(
                    "The line \"%s\" withholds income tax (ISR), which the DGII only accepts for services. Change its "
                    "taxes or its product.", record.name or ''))
            lines.append({
                'number': number,
                'itbis_type': itbis_type,
                'name': name,
                'description': full_name if full_name != name else None,
                'kind': kind,
                'itbis_withheld': itbis_withheld,
                'isr_withheld': isr_withheld if kind == 2 else None,
                'quantity': quantity,
                'price_unit': _amount(float(gross) / float(quantity), 4),
                'discount': discount or None,
                'itbis': itbis,
                'amount': net,
            })

        totals = self._get_totals(lines)
        # The total of the e-CF includes what is withheld, but the one of the bill is what the supplier gets
        withheld = (totals['itbis_withheld'] or 0) + (totals['isr_withheld'] or 0)
        if (
            totals['total'] - withheld != _amount(move.amount_total)
            or totals['itbis'] - withheld != _amount(move.amount_tax)
        ):
            raise UserError(self.env._(
                "The total of the e-CF (%(ecf)s) does not match the invoice (%(invoice)s).",
                ecf=totals['total'] - withheld, invoice=_amount(move.amount_total),
            ))
        return lines, totals

    @api.model
    def _get_totals(self, lines):
        base_by_type, itbis_by_type = {}, {}
        for line in lines:
            itbis_type = line['itbis_type']
            base_by_type[itbis_type] = base_by_type.get(itbis_type, Decimal(0)) + line['amount']
            itbis_by_type[itbis_type] = itbis_by_type.get(itbis_type, Decimal(0)) + line['itbis']
        exempt = base_by_type.pop(EXEMPT, None)
        itbis_by_type.pop(EXEMPT, None)

        def get_withheld(name):
            amounts = [line[name] for line in lines if line[name] is not None]
            return sum(amounts) if amounts else None
        return {
            'itbis_withheld': get_withheld('itbis_withheld'),
            'isr_withheld': get_withheld('isr_withheld'),
            'has_itbis': bool(base_by_type),
            'base': sum(base_by_type.values()),
            'base_by_type': base_by_type,
            'itbis': sum(itbis_by_type.values()),
            'itbis_by_type': itbis_by_type,
            'exempt': exempt,
            'total': sum(base_by_type.values()) + sum(itbis_by_type.values()) + (exempt or 0),
        }
