import hashlib
import logging
import re
from datetime import datetime
from decimal import Decimal

from psycopg2.errors import UniqueViolation

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import BinaryBytes, float_round, mute_logger

from odoo.addons.l10n_do_ecf_direct.tools.dgii_client import LOOKUP_ENVIRONMENTS, DgiiError, DgiiRefused, DgiiUnavailable
from odoo.addons.l10n_do_ecf_direct.tools.exchange import (
    BAD_SIGNATURE,
    BAD_SPECIFICATION,
    DUPLICATED,
    WRONG_BUYER,
    build_approval,
    build_receipt,
)
from odoo.addons.l10n_do_ecf_direct.tools.taxpayer_client import TaxpayerClient, TaxpayerError, TaxpayerRefused
from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import NS, get_signer, parse_untrusted, verify_xml

from .ecf_document import DGII_TIMEZONE, VALID_STATES
from .queue import MAX_WAIT, get_delay, get_next_try, process_queue
from .res_company import ENVIRONMENTS

_logger = logging.getLogger(__name__)

# Types that a supplier issues. The buyer issues the others, but the DGII sends all of them in its tests.
RECEIVED_TYPES = ('31', '32', '33', '34', '44', '45')
ONLY_TEST_TYPES = ('41', '43', '46', '47')
UNCONFIRMED_STATES = ('to_check', 'in_process', 'not_found')
# (IndicadorFacturacion, IndicadorBienoServicio) -> purchase tax in l10n_do. Others have no tax.
PURCHASE_TAXES = {
    ('1', '1'): 'tax_18_purch',
    ('1', '2'): 'tax_18_purch_serv',
    ('2', '1'): 'tax_16_purch',
    ('2', '2'): 'tax_16_purch',
    ('3', '1'): 'tax_0_purch',
    ('3', '2'): 'tax_0_purch',
    ('4', '1'): 'tax_0_purch',
    ('4', '2'): 'tax_0_purch',
}
RATES = {'1': 18, '2': 16}


def _parse_date(value):
    return datetime.strptime(value, '%d-%m-%Y').date()


def _read(content):
    """Contents of an e-CF, without the whitespace that its format tolerates around the values."""
    root = parse_untrusted(content)
    for node in root.iter():
        node.text = node.text and node.text.strip()
    return root


class L10nDoEcfDirectReceived(models.Model):
    _name = 'l10n_do_ecf_direct.received'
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
    error = fields.Text(readonly=True, help="What happened in the last attempt to contact the DGII or the supplier")
    attempts = fields.Integer(readonly=True)
    next_try = fields.Datetime(readonly=True, index='btree_not_null', help="When Odoo will try again")
    waiting_since = fields.Datetime(readonly=True)

    answer = fields.Selection(
        string="Our Answer",
        selection=[('approved', "Approved"), ('rejected', "Rejected")],
        readonly=True,
        help="Commercial approval or rejection. If you send none, reporting the bill in the 606 counts as approval",
    )
    answer_state = fields.Selection(
        selection=[('pending', "Pending"), ('sent', "Sent"), ('refused', "Refused by the DGII")],
        readonly=True,
    )
    answer_reason = fields.Char("Rejection Reason", readonly=True)
    answer_xml = fields.Binary("Signed Answer", attachment=True, readonly=True)
    answer_filename = fields.Char(readonly=True)
    answer_reached_dgii = fields.Boolean(readonly=True)
    can_answer = fields.Boolean(compute='_compute_can_answer')

    move_id = fields.Many2one('account.move', "Bill", readonly=True, index='btree_not_null', ondelete='set null', copy=False)

    # The same number can be received again with other contents: anyone could send a false e-CF before the real one
    _unique_file = models.UniqueIndex(
        "(company_id, environment, issuer_rnc, encf, checksum)", "This e-CF was already received.")

    @api.depends('state', 'answer_state', 'environment')
    def _compute_can_answer(self):
        for received in self:
            # The certification environment does not tell the state of an e-CF
            is_valid = received.state in VALID_STATES or (
                received.environment not in LOOKUP_ENVIRONMENTS and received.state == 'to_check')
            received.can_answer = is_valid and received.answer_state in (False, 'refused')

    @api.ondelete(at_uninstall=False)
    def _unlink_except_valid(self):
        if any(received.state not in ('not_found', 'rejected') or received.move_id for received in self):
            raise UserError(self.env._(
                "Only an e-CF without bill that the DGII rejected or does not know can be deleted. "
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
        company = Company._l10n_do_ecf_direct_find(header['buyer']) if header['buyer'] else Company
        if header['encf'][1:3] in ONLY_TEST_TYPES and not header['buyer']:  # their format may not have it
            main_company = Company._l10n_do_ecf_direct_find()
            company = main_company if main_company.l10n_do_ecf_direct_environment != 'ecf' else company
        reason = None if company else WRONG_BUYER
        company = company or Company._l10n_do_ecf_direct_find()
        certificate = company and company._l10n_do_ecf_direct_get_certificate()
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
            header['issuer'], company._l10n_do_ecf_direct_get_rnc(), header['encf'], datetime.now(DGII_TIMEZONE), reason))
        if not reason:
            filename = f"{company._l10n_do_ecf_direct_get_rnc()}{header['encf']}_acuse.xml"
            values.update(receipt_xml=BinaryBytes(receipt, filename=filename), receipt_filename=filename)
            try:
                with self.env.cr.savepoint(), mute_logger('odoo.sql_db'):
                    received = self.create(values)
                    received.flush_recordset()
            except UniqueViolation:  # sent twice at the same time
                reason = DUPLICATED
                receipt = self._build_signed(certificate, 'arecf', build_receipt(
                    header['issuer'], company._l10n_do_ecf_direct_get_rnc(), header['encf'], datetime.now(DGII_TIMEZONE), reason))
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
        is_production = self.env.company.l10n_do_ecf_direct_environment == 'ecf'
        accepted_types = RECEIVED_TYPES if is_production else RECEIVED_TYPES + ONLY_TEST_TYPES
        if code not in accepted_types or not root.findtext('Encabezado/IdDoc/eNCF').startswith(f'E{code}'):
            return BAD_SPECIFICATION
        try:
            self.env['l10n_do_ecf_direct.document']._check_schema(content, f'ecf_{code}')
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
            'environment': company.l10n_do_ecf_direct_environment,
            'encf': encf,
            'document_type_id': self.env['l10n_latam.document.type'].search([
                ('country_id.code', '=', 'DO'), ('code', '=', encf[1:3]), ('doc_code_prefix', '=', encf[:3])], limit=1).id,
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
        Document = self.env['l10n_do_ecf_direct.document']
        content = Document._sign(root, certificate)
        Document._check_schema(content, schema_name)
        return content

    # -------------------------------------------------------------------------
    # DGII and supplier
    # -------------------------------------------------------------------------

    def _schedule(self, minutes):
        self.waiting_since = self.waiting_since or fields.Datetime.now()
        self.next_try = get_next_try(self, minutes, 'l10n_do_ecf_direct.cron_received')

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
        """Do what is pending: ask the DGII about the e-CF, or send our answer."""
        self.ensure_one()
        try:
            client = self.company_id._l10n_do_ecf_direct_get_client(self.environment)
            if self.answer_state == 'pending':
                self._send_answer(client)
            elif self.state in UNCONFIRMED_STATES:
                self._check(client)
        except DgiiUnavailable as error:
            self._postpone(self.env._("The DGII could not be reached (%s).", error))
        except DgiiError as error:
            self._postpone(self.env._("The DGII gave an unexpected answer: %s", error))
        except TaxpayerError as error:
            self._postpone(self.env._("The system of the supplier could not be used (%s).", error))
        except UserError as error:
            self._postpone(str(error))

    def _check(self, client):
        if self.environment not in LOOKUP_ENVIRONMENTS:
            return self._finish(error=self.env._("This environment of the DGII does not tell the state of an e-CF."))
        result = client.find_ecf(self.issuer_rnc, self.encf, self.company_id._l10n_do_ecf_direct_get_rnc(), self.security_code)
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

    def _send_answer(self, client):
        filename = f'{self.company_id._l10n_do_ecf_direct_get_rnc()}{self.encf}.xml'
        content = self.answer_xml.content
        if not self.answer_reached_dgii:
            try:
                client.send_approval(filename, content)
            except DgiiRefused as error:
                return self._finish(
                    answer_state='refused', error=self.env._("The DGII refused the answer: %s", error))
            self.answer_reached_dgii = True
        if self.environment not in LOOKUP_ENVIRONMENTS:
            return self._finish(answer_state='sent')
        addresses = client.find_taxpayer(self.issuer_rnc)
        if not addresses:
            return self._finish(answer_state='sent', error=self.env._(
                "The DGII received the answer, but the supplier is not in its directory. Tell them yourself."))
        try:
            TaxpayerClient(addresses, client.sign).send_approval(filename, content)
        except TaxpayerRefused as error:
            return self._finish(answer_state='sent', error=self.env._(
                "The DGII received the answer, but the system of the supplier refused it: %s", error))
        return self._finish(answer_state='sent')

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

    def action_approve(self):
        self._check_user()
        self._answer()

    def action_reject(self):
        self.ensure_one()
        self._check_user()
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Reject e-CF"),
            'res_model': 'l10n_do_ecf_direct.reject',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_received_id': self.id},
        }

    def _answer(self, reason=None):
        """Sign our approval, or our rejection if there is a `reason`, and send it."""
        self.ensure_one()
        received = self.sudo()
        received.lock_for_update()
        received.invalidate_recordset()
        if not received.can_answer:
            raise UserError(self.env._(
                "Only an e-CF confirmed by the DGII can be answered, and the answer cannot be changed."))
        company = received.company_id
        rnc = company._l10n_do_ecf_direct_get_rnc()
        content = self._build_signed(company._l10n_do_ecf_direct_get_certificate(required=True), 'acecf', build_approval(
            received.issuer_rnc, rnc, received.encf, received.issue_date, received.amount_total,
            datetime.now(DGII_TIMEZONE), reason))
        filename = f'{rnc}{received.encf}_respuesta.xml'
        received.write({
            'answer': 'rejected' if reason else 'approved',
            'answer_state': 'pending',
            'answer_reason': reason,
            'answer_xml': BinaryBytes(content, filename=filename),
            'answer_filename': filename,
            'attempts': 0,
            'waiting_since': False,
            'error': False,
        })
        # The background job takes it over if this process stops
        received._schedule(5)
        if self.env['account.move']._can_commit():
            self.env.cr.commit()
            received.lock_for_update()
            received.invalidate_recordset()
        if received.answer_state == 'pending':
            received._process()

    # -------------------------------------------------------------------------
    # Vendor bill
    # -------------------------------------------------------------------------

    def action_open_bill(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'res_id': self.move_id.id,
            'view_mode': 'form',
        }

    def action_create_bill(self):
        """Create a draft bill, or link the one that was already entered by hand."""
        self.ensure_one()
        self._check_user()
        self.sudo().lock_for_update()
        self.invalidate_recordset(['move_id'])
        if self.move_id:
            return self.action_open_bill()
        if self.state == 'rejected':
            raise UserError(self.env._("The DGII rejected this e-CF, so it is not valid. Ask the supplier for another one."))
        if self.encf[1:3] not in RECEIVED_TYPES:
            raise UserError(self.env._("This type of e-CF is issued by the buyer, so it cannot be a bill of a supplier."))
        if self.answer == 'rejected':
            raise UserError(self.env._("You rejected this e-CF."))
        content = self.sudo().signed_xml.content
        root = _read(content)
        partner = self._get_partner(root)
        move = self._find_bill(partner, self.encf)
        if not move:
            move = self.env['account.move'].with_company(self.company_id).create(self._get_bill_values(root, partner))
            move.message_post(
                body=self.env._("Created from the e-CF %s.", self.encf), attachments=[(self.filename, content)])
        self.sudo().move_id = move
        return self.action_open_bill()

    def _get_partner(self, root):
        rnc = self.issuer_rnc
        numbers = [rnc, f'{rnc[0]}-{rnc[1:3]}-{rnc[3:8]}-{rnc[8:]}' if len(rnc) == 9 else f'{rnc[:3]}-{rnc[3:10]}-{rnc[10:]}']
        Partner = self.env['res.partner']
        partner = Partner.search([
            ('vat', 'in', numbers), ('company_id', 'in', (False, self.company_id.id)), ('parent_id', '=', False)], limit=1)
        return partner or Partner.create({
            'name': self.issuer_name,
            'is_company': True,
            'country_id': self.env.ref('base.do').id,
            'vat': rnc,
            'street': root.findtext('Encabezado/Emisor/DireccionEmisor'),
        })

    def _find_bill(self, partner, encf):
        return self.env['account.move'].search([
            ('company_id', '=', self.company_id.id),
            ('commercial_partner_id', '=', partner.commercial_partner_id.id),
            ('move_type', 'in', ('in_invoice', 'in_refund')),
            ('state', '!=', 'cancel'),
            '|', ('name', '=', f'{encf[:3]} {encf[3:]}'), ('ref', '=', encf),
        ], limit=1)

    def _get_bill_values(self, root, partner):
        journals = self.env['account.journal'].search([
            *self.env['account.journal']._check_company_domain(self.company_id), ('type', '=', 'purchase')])
        journal = journals.filtered('l10n_latam_use_documents')[:1] or journals[:1]
        if not journal:
            raise UserError(self.env._("Create a purchase journal first."))
        code = self.encf[1:3]
        due_date = root.findtext('Encabezado/IdDoc/FechaLimitePago')
        values = {
            'move_type': 'in_refund' if code == '34' else 'in_invoice',
            'partner_id': partner.id,
            'journal_id': journal.id,
            'currency_id': self.env.ref('base.DOP').id,
            'invoice_date': self.issue_date,
            'date': self.issue_date,
            'invoice_payment_term_id': False,
            'invoice_date_due': _parse_date(due_date) if due_date else self.issue_date,
            'invoice_line_ids': [(0, 0, line) for line in self._get_bill_lines(root)],
        }
        if journal.l10n_latam_use_documents:
            values.update(l10n_latam_document_type_id=self.document_type_id.id, l10n_latam_document_number=self.encf[3:])
        else:
            values['ref'] = self.encf
        corrected = root.findtext('InformacionReferencia/NCFModificado')
        origin = corrected and self._find_bill(partner, corrected)
        if origin:
            values['reversed_entry_id' if code == '34' else 'debit_origin_id'] = origin.id
        return values

    def _get_bill_lines(self, root):
        chart = self.env['account.chart.template'].with_company(self.company_id)
        with_itbis = root.findtext('Encabezado/IdDoc/IndicadorMontoGravado') == '1'
        price_digits = self.env['decimal.precision'].precision_get('Product Price')

        def get_line(name, kind, tax_type, quantity, amount):
            if with_itbis and tax_type in RATES:
                amount = float(Decimal(str(amount)) / (1 + Decimal(RATES[tax_type]) / 100))
            amount = float_round(amount, 2)
            price = float_round(amount / quantity, price_digits)
            if float_round(price * quantity, 2) != amount:  # the discount or the decimals do not allow the same total
                name, quantity, price = f'{name} (x {quantity:g})', 1, amount
            xmlid = PURCHASE_TAXES.get((tax_type, kind))
            tax = xmlid and chart.ref(xmlid, raise_if_not_found=False)
            return {'name': name, 'quantity': quantity, 'price_unit': price, 'tax_ids': [(6, 0, tax.ids if tax else [])]}

        lines = []
        for item in root.iterfind('DetallesItems/Item'):
            name, description = item.findtext('NombreItem'), item.findtext('DescripcionItem')
            lines.append(get_line(
                '\n'.join(filter(None, [name, description])),
                item.findtext('IndicadorBienoServicio'),
                item.findtext('IndicadorFacturacion'),
                float(item.findtext('CantidadItem')),
                float(item.findtext('MontoItem')),
            ))
        for adjustment in root.iterfind('DescuentosORecargos/DescuentoORecargo'):
            is_discount = adjustment.findtext('TipoAjuste') == 'D'
            amount = float(adjustment.findtext('MontoDescuentooRecargo') or 0)
            lines.append(get_line(
                adjustment.findtext('DescripcionDescuentooRecargo')
                or (self.env._("Discount") if is_discount else self.env._("Surcharge")),
                '1', adjustment.findtext('IndicadorFacturacionDescuentooRecargo'), 1, -amount if is_discount else amount))
        return lines
