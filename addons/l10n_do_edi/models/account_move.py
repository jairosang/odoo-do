import re

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

# Document types whose XML can be generated. The others are only numbered.
SUPPORTED_TYPES = ('31', '32', '33', '34')
# Type of the note -> types it can correct
CORRECTED_TYPES = {
    '33': ('31', '32'),
    '34': ('31', '32', '33'),
}


class AccountMove(models.Model):
    _inherit = 'account.move'

    # The index of l10n_latam_invoice_document is per journal, but e-NCFs belong to the company.
    # This also makes concurrent postings in different journals wait for each other.
    _l10n_do_edi_unique_encf = models.UniqueIndex(
        "(name, company_id)"
        " WHERE (state = 'posted' AND move_type IN ('out_invoice', 'out_refund')"
        " AND l10n_latam_document_type_id IS NOT NULL AND name ~ '^E[0-9]{2} [0-9]{10}$')",
        "Another invoice already has this e-NCF.",
    )

    l10n_do_edi_document_ids = fields.One2many('l10n_do_edi.document', 'move_id', string="e-CF Documents", copy=False)
    l10n_do_edi_encf = fields.Char("e-NCF", compute='_compute_l10n_do_edi_encf')
    l10n_do_edi_state = fields.Selection(
        string="e-CF Status",
        selection=[('error', "Error"), ('signed', "Signed")],
        compute='_compute_l10n_do_edi_state',
        store=True,
    )
    l10n_do_edi_error = fields.Text(compute='_compute_l10n_do_edi_error')
    l10n_do_edi_can_generate = fields.Boolean(compute='_compute_l10n_do_edi_can_generate')
    l10n_do_edi_is_note = fields.Boolean(compute='_compute_l10n_do_edi_is_note')
    l10n_do_edi_modification_code = fields.Selection(
        string="Correction Type",
        help="Reason of the credit or debit note, as reported to the DGII",
        selection=[
            ('1', "1 - Cancels the original document"),
            ('2', "2 - Corrects the text"),
            ('3', "3 - Corrects the amounts"),
        ],
        compute='_compute_l10n_do_edi_modification_code',
        store=True,
        readonly=False,
        copy=False,
    )
    l10n_do_edi_modification_reason = fields.Char("Correction Reason", size=90, copy=False)

    # -------------------------------------------------------------------------
    # Computes
    # -------------------------------------------------------------------------

    def _l10n_do_edi_has_encf(self):
        """Whether this is a sales document numbered with the e-NCFs authorized to the company."""
        self.ensure_one()
        return bool(
            self.company_id.account_fiscal_country_id.code == 'DO'
            and self.move_type in ('out_invoice', 'out_refund')
            and self.l10n_latam_use_documents
            and re.fullmatch(r'E\d{2}', self.l10n_latam_document_type_id.doc_code_prefix or '')
        )

    def _l10n_do_edi_get_number(self):
        """Number in the e-NCF: 1 for E310000000001."""
        self.ensure_one()
        match = re.fullmatch(r'E\d{2} (\d{10})', self.name or '')
        return int(match[1]) if match else 0

    @api.depends('name', 'l10n_latam_document_type_id', 'journal_id', 'move_type', 'company_id')
    def _compute_l10n_do_edi_encf(self):
        for move in self:
            has_encf = move._l10n_do_edi_has_encf() and move._l10n_do_edi_get_number()
            move.l10n_do_edi_encf = move.name.replace(' ', '') if has_encf else False

    @api.depends('l10n_do_edi_document_ids.state')
    def _compute_l10n_do_edi_state(self):
        for move in self:
            states = move.l10n_do_edi_document_ids.mapped('state')
            move.l10n_do_edi_state = 'signed' if 'signed' in states else 'error' if states else False

    @api.depends('l10n_do_edi_state', 'l10n_do_edi_document_ids.error')
    def _compute_l10n_do_edi_error(self):
        for move in self:
            last_document = move.l10n_do_edi_document_ids.sorted('id')[-1:]
            move.l10n_do_edi_error = move.l10n_do_edi_state == 'error' and last_document.error

    @api.depends('state', 'l10n_do_edi_state', 'l10n_do_edi_encf')
    def _compute_l10n_do_edi_can_generate(self):
        for move in self:
            move.l10n_do_edi_can_generate = (
                move.state == 'posted'
                and move.l10n_do_edi_state != 'signed'
                and bool(move.l10n_do_edi_encf)
                and move.l10n_latam_document_type_id.code in SUPPORTED_TYPES
            )

    @api.depends('l10n_latam_document_type_id', 'journal_id', 'move_type', 'company_id')
    def _compute_l10n_do_edi_is_note(self):
        for move in self:
            move.l10n_do_edi_is_note = (
                move._l10n_do_edi_has_encf() and move.l10n_latam_document_type_id.code in CORRECTED_TYPES)

    @api.depends('l10n_do_edi_is_note', 'amount_total', 'reversed_entry_id', 'debit_origin_id')
    def _compute_l10n_do_edi_modification_code(self):
        # Kept in line with the total, until the signed file reports it
        for move in self.filtered(lambda m: m.l10n_do_edi_state != 'signed'):
            if not move.l10n_do_edi_is_note:
                move.l10n_do_edi_modification_code = False
            elif move.l10n_latam_document_type_id.code == '33':
                move.l10n_do_edi_modification_code = '3'
            elif move.l10n_do_edi_modification_code != '2':  # chosen by the user, never deduced
                origin = move._l10n_do_edi_get_origin()
                is_full = origin and move.currency_id.compare_amounts(move.amount_total, origin.amount_total) == 0
                move.l10n_do_edi_modification_code = '1' if is_full else '3'

    @api.depends('l10n_do_edi_state')
    def _compute_show_reset_to_draft_button(self):
        super()._compute_show_reset_to_draft_button()
        self.filtered(lambda move: move.l10n_do_edi_state == 'signed').show_reset_to_draft_button = False

    # -------------------------------------------------------------------------
    # Numbering
    # -------------------------------------------------------------------------

    def _get_last_sequence_domain(self, relaxed=False):
        # One sequence per company and document type, whatever the journal
        if not self._l10n_do_edi_has_encf():
            return super()._get_last_sequence_domain(relaxed)
        self.env['account.move'].flush_model(
            ['name', 'company_id', 'move_type', 'l10n_latam_document_type_id', 'sequence_prefix', 'sequence_number'])
        return SQL(
            "company_id = %s AND l10n_latam_document_type_id = %s"
            " AND move_type IN ('out_invoice', 'out_refund') AND name ~ '^E[0-9]{2} [0-9]{10}$'",
            self.company_id.id, self.l10n_latam_document_type_id.id,
        )

    def _get_next_sequence_format(self):
        if not self._l10n_do_edi_has_encf():
            return super()._get_next_sequence_format()
        number = int((self._get_last_sequence() or '0').split(' ')[-1]) + 1
        ranges = self.env['l10n_do_edi.ncf.range']._get_usable_ranges(
            self.company_id, self.l10n_latam_document_type_id, self.invoice_date or fields.Date.context_today(self))
        current_or_next = ranges.filtered(lambda r: r.last_number >= number)[:1]
        format_string = self.l10n_latam_document_type_id.doc_code_prefix + ' {seq:010d}'
        if current_or_next.first_number > number:
            number = current_or_next.first_number
        # Odoo caches the last number per journal, which would ignore the change to another range
        # and the numbers taken by other journals. Rely on the database instead.
        self._get_sequence_cache().pop(
            (format_string.format(seq=0), self._sequence_index and self[self._sequence_index]), None)
        # The caller increments the number
        return format_string, {'seq': number - 1}

    def _post(self, soft=True):
        posted = super()._post(soft)
        for move in posted.filtered(lambda m: m._l10n_do_edi_has_encf()):
            number = move._l10n_do_edi_get_number()
            ranges = self.env['l10n_do_edi.ncf.range']._get_usable_ranges(
                move.company_id, move.l10n_latam_document_type_id, move.invoice_date)
            if not ranges.filtered(lambda r: r.first_number <= number <= r.last_number):
                raise UserError(self.env._(
                    "%(number)s is not in a range authorized by the DGII and valid on %(date)s. "
                    "Request more e-NCFs if needed, and add the range in Invoicing > Configuration > e-NCF Ranges.",
                    number=(move.name or '').replace(' ', ''), date=move.invoice_date,
                ))
            if move.l10n_do_edi_is_note:
                move._l10n_do_edi_check_note()
        return posted

    # -------------------------------------------------------------------------
    # Credit and debit notes
    # -------------------------------------------------------------------------

    def _l10n_do_edi_get_origin(self):
        """Document corrected by this note, empty for invoices."""
        self.ensure_one()
        if not self.l10n_do_edi_is_note:
            return self.browse()
        return self.reversed_entry_id if self.move_type == 'out_refund' else self.debit_origin_id

    def _l10n_do_edi_is_late_credit_note(self):
        self.ensure_one()
        origin = self._l10n_do_edi_get_origin()
        return self.move_type == 'out_refund' and (self.invoice_date - origin.invoice_date).days > 30

    def _l10n_do_edi_check_note(self):
        """Refuse, before its e-NCF is used, a note that the DGII would reject."""
        self.ensure_one()
        origin = self._l10n_do_edi_get_origin()
        if not origin:
            raise UserError(self.env._(
                "A credit or debit note must correct an original invoice. Create it from that invoice."))
        if origin.l10n_latam_document_type_id.code not in CORRECTED_TYPES[self.l10n_latam_document_type_id.code]:
            raise UserError(self.env._(
                "A debit note can only correct an invoice, and a credit note an invoice or a debit note."))
        if origin.l10n_do_edi_state != 'signed':
            raise UserError(self.env._("The e-CF of %s must be signed before correcting it.", origin.name))
        if self.invoice_date < origin.invoice_date:
            raise UserError(self.env._("The note cannot be dated before the document it corrects."))

        code = self.l10n_do_edi_modification_code
        compare = self.currency_id.compare_amounts
        if not code:
            raise UserError(self.env._("Set the correction type in the e-CF tab."))
        if code == '1' and compare(self.amount_total, origin.amount_total) != 0:
            raise UserError(self.env._("To cancel %s, the credit note must have the same total.", origin.name))
        if code == '2' and not self.currency_id.is_zero(self.amount_total):
            raise UserError(self.env._("To correct only the text, the amounts of the note must be zero."))
        if code == '3' and self.currency_id.is_zero(self.amount_total):
            raise UserError(self.env._("To correct the amounts, the total of the note cannot be zero."))

        if self.move_type != 'out_refund':
            return
        origin.lock_for_update()  # two notes posted at once must see each other
        credited = sum(self.search([
            ('reversed_entry_id', '=', origin.id),
            ('move_type', '=', 'out_refund'),
            ('state', '=', 'posted'),
        ]).mapped('amount_total'))
        if compare(credited, origin.amount_total) > 0:
            raise UserError(self.env._(
                "The credit notes of %(name)s add up to %(credited)s and cannot exceed its total of %(total)s.",
                name=origin.name, credited=credited, total=origin.amount_total))
        if self._l10n_do_edi_is_late_credit_note() and not self.currency_id.is_zero(self.amount_tax):
            raise UserError(self.env._(
                "%s was issued more than 30 days before this credit note, so the DGII does not allow refunding its "
                "ITBIS. Ask your accountant how to correct it.", origin.name))

    # -------------------------------------------------------------------------
    # e-CF
    # -------------------------------------------------------------------------

    def action_l10n_do_edi_generate(self):
        self.check_access('write')
        for move in self:
            move.lock_for_update()
            if not move.l10n_do_edi_can_generate:
                raise UserError(self.env._(
                    "An e-CF can only be generated once, for a posted invoice of type %s.", ', '.join(SUPPORTED_TYPES)))
            self.env['l10n_do_edi.document']._generate(move)

    def _is_draft_disabled(self):
        return super()._is_draft_disabled() or self.l10n_do_edi_state == 'signed'

    # -------------------------------------------------------------------------
    # Printed invoice
    # -------------------------------------------------------------------------

    def _get_name_invoice_report(self):
        self.ensure_one()
        if self.l10n_do_edi_state == 'signed':
            return 'l10n_do_edi.report_ecf_document'
        return super()._get_name_invoice_report()

    def _l10n_do_edi_get_print_values(self):
        self.ensure_one()
        # Customers print their invoices from the portal, without access to the e-CF documents
        return self.sudo().l10n_do_edi_document_ids.filtered(lambda d: d.state == 'signed')._get_print_values()
