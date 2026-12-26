import functools
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from lxml import etree

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import BinaryBytes, cleanup_xml_node, file_open

from odoo.addons.l10n_do_edi.tools.printed_invoice import (
    SAMPLE_VALUES,
    get_print_values,
    get_qr_image,
    get_qr_url,
    split_pages,
)
from odoo.addons.l10n_do_edi.tools.xml_signer import NS, sign_xml

from .ncf_range import TYPES_WITHOUT_EXPIRY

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


@functools.lru_cache(maxsize=None)
def _get_schema(name):
    with file_open(f'l10n_do_edi/data/xsd/{name}.xsd', 'rb') as schema_file:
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


class L10nDoEdiDocument(models.Model):
    _name = 'l10n_do_edi.document'
    _description = "Electronic Fiscal Document (e-CF)"
    _order = 'id desc'
    _rec_name = 'encf'

    move_id = fields.Many2one('account.move', required=True, readonly=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='move_id.company_id', store=True)
    encf = fields.Char("e-NCF", required=True, readonly=True)
    state = fields.Selection(
        selection=[('error', "Error"), ('signed', "Signed")],
        required=True,
        readonly=True,
    )
    error = fields.Text(readonly=True)
    signed_xml = fields.Binary("Signed XML", attachment=True, readonly=True)
    filename = fields.Char(readonly=True)
    summary_xml = fields.Binary(
        "Signed Summary", attachment=True, readonly=True,
        help="Sent to the DGII instead of the e-CF, for consumer invoices under RD$250,000")
    summary_filename = fields.Char(readonly=True)
    signed_on = fields.Datetime(readonly=True)
    environment = fields.Char(readonly=True, help="Environment of the DGII when signing, part of the QR code")
    line_itbis = fields.Json(readonly=True, help="ITBIS of each line, printed on the invoice but not part of the XML")
    security_code = fields.Char(readonly=True, help="First 6 characters of the signature, shown on the printed invoice")

    _unique_signed = models.UniqueIndex(
        "(move_id) WHERE state = 'signed'",
        "This invoice already has a signed e-CF.",
    )

    @api.model
    def _generate(self, move):
        """Create the signed e-CF of `move`, or a document in error explaining what to correct."""
        values = {'move_id': move.id, 'encf': move.l10n_do_edi_encf}
        try:
            values.update(self._get_signed_values(move), state='signed')
        except UserError as error:
            values.update(state='error', error=str(error))
        return self.sudo().create(values)

    @api.model
    def _get_signed_values(self, move):
        certificate = move.company_id.sudo()._l10n_do_edi_get_certificate()
        if not certificate:
            raise UserError(self.env._(
                "There is no valid certificate for the DGII. Add one, or check the validity dates of the current one."))

        signed_on = datetime.now(DGII_TIMEZONE)
        values = self._get_xml_values(move)
        values['FechaHoraFirma'] = signed_on.strftime('%d-%m-%Y %H:%M:%S')
        code = move.l10n_latam_document_type_id.code
        content, security_code = self._render_signed('l10n_do_edi.ecf', f'ecf_{code}', values, certificate)
        filename = f"{values['issuer']['rnc']}{move.l10n_do_edi_encf}.xml"
        result = {
            'signed_xml': BinaryBytes(content, filename=filename),
            'filename': filename,
            'signed_on': signed_on.astimezone(ZoneInfo('UTC')).replace(tzinfo=None),
            'security_code': security_code,
            'environment': move.company_id.l10n_do_edi_environment,
            'line_itbis': [line['itbis'] for line in values['lines']],
        }
        if code == '32' and move.amount_total < CONSUMER_THRESHOLD:
            values['security_code'] = security_code
            summary, _summary_code = self._render_signed('l10n_do_edi.rfce', 'rfce_32', values, certificate)
            # The DGII expects the same name as the e-CF when sending it. This one tells them apart.
            summary_filename = filename.replace('.xml', '_resumen.xml')
            result.update({
                'summary_xml': BinaryBytes(summary, filename=summary_filename),
                'summary_filename': summary_filename,
            })
        return result

    @api.model
    def _render_signed(self, template, schema_name, values, certificate):
        """Return the signed and validated file, and its security code."""
        rendered = self.env['ir.qweb']._render(template, values)
        root = cleanup_xml_node(rendered)
        for node in root.iter():  # the DGII signs and checks without whitespace between tags
            node.tail = None
            if len(node):
                node.text = None

        content = sign_xml(
            root,
            certificate._get_der_certificate_bytes(formatting='base64').decode(),
            lambda data: certificate._sign(data, formatting='base64').decode(),
        )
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
    # Printed invoice
    # -------------------------------------------------------------------------

    def _get_environment(self):
        # Documents signed by the first versions of this module did not store it
        return self.environment or self.company_id.l10n_do_edi_environment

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
        }

    @api.model
    def _get_sample_print_values(self, company):
        """Values for the preview of the document layout, when there is no signed invoice to show."""
        environment = company.l10n_do_edi_environment
        return {
            **SAMPLE_VALUES,
            'issuer_name': company.name,
            'issuer_rnc': company.vat or '000000000',
            'issuer_address': self._get_address(company.partner_id) or '',
            'qr_image': get_qr_image(f'https://ecf.dgii.gov.do/{environment}/consultatimbre'),
            'is_test': environment == 'testecf',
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

        ncf_range = self.env['l10n_do_edi.ncf.range']._get_usable_ranges(
            company, move.l10n_latam_document_type_id, move.invoice_date,
        ).filtered(lambda r: r.first_number <= move._l10n_do_edi_get_number() <= r.last_number)
        if not ncf_range:
            raise UserError(self.env._("%s is not in an authorized and current range.", move.l10n_do_edi_encf))

        code = move.l10n_latam_document_type_id.code
        origin = move._l10n_do_edi_get_origin()
        due_date = move.invoice_date_due
        on_credit = bool(due_date and due_date > move.invoice_date)
        lines, totals = self._get_lines_and_totals(move)
        return _stringify({
            'document_code': code,
            'encf': move.l10n_do_edi_encf,
            'range_expiry_date': _date(ncf_range.expiry_date) if code not in TYPES_WITHOUT_EXPIRY else None,
            'late_credit_note': int(move._l10n_do_edi_is_late_credit_note()) if code == '34' else None,
            'payment_type': 2 if on_credit else 1,
            'payment_due_date': _date(due_date) if on_credit else None,
            'issue_date': _date(move.invoice_date),
            'issuer': issuer,
            'buyer': self._get_buyer(move),
            'lines': lines,
            'totals': totals,
            'pages': self._get_pages(lines),
            'reference': {
                'encf': origin.l10n_do_edi_encf,
                'date': _date(origin.invoice_date),
                'code': move.l10n_do_edi_modification_code,
                'reason': _text(move.l10n_do_edi_modification_reason, 90),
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
        while origin := invoice._l10n_do_edi_get_origin():
            invoice = origin
        if invoice.l10n_latam_document_type_id.code != '32':
            buyer['rnc'] = self._get_rnc(partner)
            return buyer

        identifiers = partner._get_all_identifiers()
        for key in ('DO_RNC', 'DO_CEDULA'):
            number = re.sub(r'\D', '', identifiers.get(key) or '')
            if len(number) in (9, 11):
                buyer['rnc'] = number
                return buyer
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
    def _get_itbis_type(self, base_line, itbis_types):
        """Value of IndicadorFacturacion for a line, which must have exactly one ITBIS tax."""
        taxes = [data['tax'] for data in base_line['tax_details']['taxes_data']]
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

        lines = []
        for number, base_line in enumerate(base_lines, start=1):
            record = base_line['record']
            tax_details = base_line['tax_details']
            if base_line['special_type'] not in (False, None, 'down_payment'):
                raise UserError(self.env._("Global discounts, early payment discounts and cash rounding are not supported for now."))

            itbis_type = self._get_itbis_type(base_line, itbis_types)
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
            lines.append({
                'number': number,
                'itbis_type': itbis_type,
                'name': name,
                'description': full_name if full_name != name else None,
                'kind': 1 if record.product_id and record.product_id.type != 'service' else 2,
                'quantity': quantity,
                'price_unit': _amount(gross / float(quantity), 4),
                'discount': discount or None,
                'itbis': sum((_amount(data['tax_amount']) for data in tax_details['taxes_data']), Decimal(0)),
                'amount': net,
            })

        totals = self._get_totals(lines)
        if totals['total'] != _amount(move.amount_total) or totals['itbis'] != _amount(move.amount_tax):
            raise UserError(self.env._(
                "The total of the e-CF (%(ecf)s) does not match the invoice (%(invoice)s).",
                ecf=totals['total'], invoice=_amount(move.amount_total),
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
        return {
            'has_itbis': bool(base_by_type),
            'base': sum(base_by_type.values()),
            'base_by_type': base_by_type,
            'itbis': sum(itbis_by_type.values()),
            'itbis_by_type': itbis_by_type,
            'exempt': exempt,
            'total': sum(base_by_type.values()) + sum(itbis_by_type.values()) + (exempt or 0),
        }
