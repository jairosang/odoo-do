import re
from time import sleep

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from .ecf_document import CONTINGENCY_PERIOD, ISSUED_STATES, STATES, VALID_STATES
from .res_company import ENVIRONMENTS

# Document types whose XML can be generated. The others are only numbered.
SUPPORTED_TYPES = ('31', '32', '33', '34', '41', '43')
# Written by the buyer instead of the supplier: purchases from unregistered people, and expenses of the staff
SELF_ISSUED_TYPES = ('41', '43')
# Type of the note -> types it can correct
CORRECTED_TYPES = {
    '33': ('31', '32'),
    '34': ('31', '32', '33', '41'),
}


class AccountMove(models.Model):
    _inherit = 'account.move'

    # The index of l10n_latam_invoice_document is per journal, but e-NCFs belong to the company.
    # This also makes concurrent postings in different journals wait for each other.
    _l10n_do_ecf_direct_unique_encf = models.UniqueIndex(
        "(name, company_id)"
        " WHERE (state = 'posted' AND (move_type IN ('out_invoice', 'out_refund') OR l10n_do_ecf_direct_is_self_issued)"
        " AND l10n_latam_document_type_id IS NOT NULL AND name ~ '^E[0-9]{2} [0-9]{10}$')",
        "Another invoice already has this e-NCF.",
    )

    l10n_do_ecf_direct_is_self_issued = fields.Boolean(
        compute='_compute_l10n_do_ecf_direct_is_self_issued', store=True, recursive=True,
        help="Bill, or its credit note, that the company numbers and sends to the DGII instead of the supplier")
    l10n_do_ecf_direct_document_ids = fields.One2many('l10n_do_ecf_direct.document', 'move_id', string="e-CF Documents", copy=False)
    l10n_do_ecf_direct_encf = fields.Char("e-NCF", compute='_compute_l10n_do_ecf_direct_encf')
    l10n_do_ecf_direct_state = fields.Selection(
        string="e-CF Status",
        selection=STATES,
        compute='_compute_l10n_do_ecf_direct_state',
        store=True,
    )
    l10n_do_ecf_direct_error = fields.Text(compute='_compute_l10n_do_ecf_direct_error')
    l10n_do_ecf_direct_deadline = fields.Datetime(
        "Contingency Deadline", compute='_compute_l10n_do_ecf_direct_error',
        help="Last moment for the DGII to receive an e-CF delivered without connection")
    l10n_do_ecf_direct_can_send = fields.Boolean(compute='_compute_l10n_do_ecf_direct_can_send')
    l10n_do_ecf_direct_can_retry = fields.Boolean(compute='_compute_l10n_do_ecf_direct_can_send')
    l10n_do_ecf_direct_environment = fields.Selection(
        string="DGII Environment", selection=ENVIRONMENTS, compute='_compute_l10n_do_ecf_direct_environment',
        help="Where the e-CF is sent: the one of the company until it is signed, which cannot be changed later")
    l10n_do_ecf_direct_can_deliver = fields.Boolean(compute='_compute_l10n_do_ecf_direct_delivery')
    l10n_do_ecf_direct_customer_rejection = fields.Text(compute='_compute_l10n_do_ecf_direct_delivery')
    l10n_do_ecf_direct_received_ids = fields.One2many('l10n_do_ecf_direct.received', 'move_id', string="Received e-CF")
    l10n_do_ecf_direct_bill_warning = fields.Text(compute='_compute_l10n_do_ecf_direct_bill_warning')
    l10n_do_ecf_direct_is_note = fields.Boolean(compute='_compute_l10n_do_ecf_direct_is_note')
    l10n_do_ecf_direct_modification_code = fields.Selection(
        string="Correction Type",
        help="Reason of the credit or debit note, as reported to the DGII",
        selection=[
            ('1', "1 - Cancels the original document"),
            ('2', "2 - Corrects the text"),
            ('3', "3 - Corrects the amounts"),
        ],
        compute='_compute_l10n_do_ecf_direct_modification_code',
        store=True,
        readonly=False,
        copy=False,
    )
    l10n_do_ecf_direct_modification_reason = fields.Char("Correction Reason", size=90, copy=False)

    # -------------------------------------------------------------------------
    # Computes
    # -------------------------------------------------------------------------

    @api.depends('move_type', 'l10n_latam_document_type_id', 'journal_id', 'company_id',
                 'reversed_entry_id.l10n_do_ecf_direct_is_self_issued')
    def _compute_l10n_do_ecf_direct_is_self_issued(self):
        for move in self:
            move.l10n_do_ecf_direct_is_self_issued = bool(
                move.company_id.account_fiscal_country_id.code == 'DO'
                and move.l10n_latam_use_documents
                and (
                    (move.move_type == 'in_invoice' and move.l10n_latam_document_type_id.code in SELF_ISSUED_TYPES)
                    or (move.move_type == 'in_refund' and move.reversed_entry_id.l10n_do_ecf_direct_is_self_issued)
                )
            )

    def _l10n_do_ecf_direct_has_encf(self):
        """Whether this document is numbered with the e-NCFs authorized to the company."""
        self.ensure_one()
        return bool(
            self.company_id.account_fiscal_country_id.code == 'DO'
            and (self.move_type in ('out_invoice', 'out_refund') or self.l10n_do_ecf_direct_is_self_issued)
            and self.l10n_latam_use_documents
            and re.fullmatch(r'E\d{2}', self.l10n_latam_document_type_id.doc_code_prefix or '')
        )

    def _l10n_do_ecf_direct_get_number(self):
        """Number in the e-NCF: 1 for E310000000001."""
        self.ensure_one()
        match = re.fullmatch(r'E\d{2} (\d{10})', self.name or '')
        return int(match[1]) if match else 0

    @api.depends('name', 'l10n_latam_document_type_id', 'journal_id', 'move_type', 'company_id')
    def _compute_l10n_do_ecf_direct_encf(self):
        for move in self:
            has_encf = move._l10n_do_ecf_direct_has_encf() and move._l10n_do_ecf_direct_get_number()
            move.l10n_do_ecf_direct_encf = move.name.replace(' ', '') if has_encf else False

    def _l10n_do_ecf_direct_get_document(self):
        """The last e-CF: there are no more attempts after an issued one."""
        self.ensure_one()
        return self.l10n_do_ecf_direct_document_ids.sorted('id')[-1:]

    @api.depends('l10n_do_ecf_direct_document_ids.state')
    def _compute_l10n_do_ecf_direct_state(self):
        for move in self:
            move.l10n_do_ecf_direct_state = move._l10n_do_ecf_direct_get_document().state

    @api.depends('l10n_do_ecf_direct_document_ids.error', 'l10n_do_ecf_direct_document_ids.messages', 'l10n_do_ecf_direct_document_ids.state',
                 'l10n_do_ecf_direct_document_ids.offline_since')
    def _compute_l10n_do_ecf_direct_error(self):
        for move in self:
            document = move._l10n_do_ecf_direct_get_document()
            move.l10n_do_ecf_direct_error = document.error or document.messages
            is_contingency = document.state == 'signed' and document.offline_since
            move.l10n_do_ecf_direct_deadline = is_contingency and document.signed_on + CONTINGENCY_PERIOD

    @api.depends('l10n_do_ecf_direct_state', 'l10n_do_ecf_direct_document_ids.environment', 'company_id.l10n_do_ecf_direct_environment',
                 'l10n_latam_document_type_id', 'journal_id', 'move_type')
    def _compute_l10n_do_ecf_direct_environment(self):
        for move in self:
            document = move.sudo()._l10n_do_ecf_direct_get_document()
            if move.l10n_do_ecf_direct_state in ISSUED_STATES:
                move.l10n_do_ecf_direct_environment = document._get_environment()
            else:
                move.l10n_do_ecf_direct_environment = (
                    move._l10n_do_ecf_direct_has_encf() and move.company_id.sudo().l10n_do_ecf_direct_environment)

    @api.depends('state', 'l10n_do_ecf_direct_state', 'l10n_do_ecf_direct_encf', 'l10n_do_ecf_direct_document_ids.next_try',
                 'l10n_do_ecf_direct_document_ids.attempts', 'l10n_do_ecf_direct_document_ids.maybe_sent')
    def _compute_l10n_do_ecf_direct_can_send(self):
        for move in self:
            document = move._l10n_do_ecf_direct_get_document()
            is_unattempted = bool(document) and document._is_unattempted()
            move.l10n_do_ecf_direct_can_retry = document.state in ('signed', 'in_process') and not is_unattempted
            move.l10n_do_ecf_direct_can_send = is_unattempted or (
                move.state == 'posted'
                and move.l10n_do_ecf_direct_state not in ISSUED_STATES
                and bool(move.l10n_do_ecf_direct_encf)
                and not move._l10n_do_ecf_direct_is_burned()
                and move.l10n_latam_document_type_id.code in SUPPORTED_TYPES
            )

    @api.depends('l10n_do_ecf_direct_state', 'l10n_do_ecf_direct_document_ids.delivery_state', 'l10n_do_ecf_direct_document_ids.customer_answer',
                 'l10n_do_ecf_direct_document_ids.customer_answer_reason')
    def _compute_l10n_do_ecf_direct_delivery(self):
        for move in self:
            document = move.sudo()._l10n_do_ecf_direct_get_document()
            move.l10n_do_ecf_direct_can_deliver = bool(document) and document._can_deliver()
            move.l10n_do_ecf_direct_customer_rejection = (
                document.customer_answer == 'rejected' and (document.customer_answer_reason or '-'))

    @api.depends('l10n_do_ecf_direct_received_ids.state', 'amount_untaxed', 'line_ids.balance', 'state', 'l10n_do_ecf_direct_state',
                 'l10n_do_ecf_direct_is_self_issued', 'invoice_line_ids.tax_ids', 'invoice_line_ids.product_id')
    def _compute_l10n_do_ecf_direct_bill_warning(self):
        for move in self:
            received = move.sudo().l10n_do_ecf_direct_received_ids[:1]
            warnings = []
            if received and received.state not in VALID_STATES:
                warnings.append(self.env._(
                    "The DGII has not confirmed the e-CF of this bill, so it may be false. Check with the supplier before paying."))
            if received:
                # The e-CF does not subtract the withholdings, which are negative taxes
                sign = -1 if move.move_type == 'in_refund' else 1
                total = move.amount_untaxed + sign * sum(
                    line.balance for line in move.line_ids if line.tax_line_id.amount > 0)
                if abs(total - received.amount_total) > 1:  # each line may be rounded in another way
                    warnings.append(self.env._(
                        "The e-CF totals %(ecf)s and this bill %(bill)s before withholdings. Review its lines and taxes.",
                        ecf=move.currency_id.format(received.amount_total), bill=move.currency_id.format(total)))
            if (
                move.l10n_do_ecf_direct_is_self_issued and move.state != 'cancel' and move.l10n_do_ecf_direct_state not in ISSUED_STATES
                and move._l10n_do_ecf_direct_get_lines_without_isr()
            ):
                warnings.append(self.env._(
                    "Some services do not withhold income tax (ISR). Ask your accountant whether they should. "
                    "Lines without a product count as services."))
            move.l10n_do_ecf_direct_bill_warning = '\n'.join(warnings)

    @api.depends('l10n_latam_document_type_id', 'journal_id', 'move_type', 'company_id')
    def _compute_l10n_do_ecf_direct_is_note(self):
        for move in self:
            move.l10n_do_ecf_direct_is_note = (
                move._l10n_do_ecf_direct_has_encf() and move.l10n_latam_document_type_id.code in CORRECTED_TYPES)

    @api.depends('l10n_do_ecf_direct_is_note', 'amount_total', 'reversed_entry_id', 'debit_origin_id')
    def _compute_l10n_do_ecf_direct_modification_code(self):
        # Kept in line with the total, until the signed file reports it
        for move in self.filtered(lambda m: m.l10n_do_ecf_direct_state not in ISSUED_STATES):
            if not move.l10n_do_ecf_direct_is_note:
                move.l10n_do_ecf_direct_modification_code = False
            elif move.l10n_latam_document_type_id.code == '33':
                move.l10n_do_ecf_direct_modification_code = '3'
            elif move.l10n_do_ecf_direct_modification_code != '2':  # chosen by the user, never deduced
                origin = move._l10n_do_ecf_direct_get_origin()
                is_full = origin and move.currency_id.compare_amounts(move.amount_total, origin.amount_total) == 0
                move.l10n_do_ecf_direct_modification_code = '1' if is_full else '3'

    @api.depends('l10n_do_ecf_direct_state')
    def _compute_show_reset_to_draft_button(self):
        super()._compute_show_reset_to_draft_button()
        self.filtered(lambda move: move.l10n_do_ecf_direct_state in ISSUED_STATES).show_reset_to_draft_button = False

    # -------------------------------------------------------------------------
    # Numbering
    # -------------------------------------------------------------------------

    @api.depends('l10n_do_ecf_direct_is_self_issued')
    def _compute_l10n_latam_manual_document_number(self):
        super()._compute_l10n_latam_manual_document_number()

    def _is_manual_document_number(self):
        return super()._is_manual_document_number() and not self.l10n_do_ecf_direct_is_self_issued

    def _get_last_sequence_domain(self, relaxed=False):
        # One sequence per company and document type, whatever the journal
        if not self._l10n_do_ecf_direct_has_encf():
            return super()._get_last_sequence_domain(relaxed)
        self.env['account.move'].flush_model(
            ['name', 'company_id', 'move_type', 'l10n_latam_document_type_id', 'sequence_prefix', 'sequence_number',
             'l10n_do_ecf_direct_is_self_issued'])
        return SQL(
            "company_id = %s AND l10n_latam_document_type_id = %s"
            " AND (move_type IN ('out_invoice', 'out_refund') OR l10n_do_ecf_direct_is_self_issued) AND name ~ '^E[0-9]{2} [0-9]{10}$'",
            self.company_id.id, self.l10n_latam_document_type_id.id,
        )

    def _get_next_sequence_format(self):
        if not self._l10n_do_ecf_direct_has_encf():
            return super()._get_next_sequence_format()
        number = int((self._get_last_sequence() or '0').split(' ')[-1])
        prefix = self.l10n_latam_document_type_id.doc_code_prefix
        burned = self.env['l10n_do_ecf_direct.document']._get_burned_documents(self.company_id, prefix)[:1]
        # The invoices that had the burned numbers may have got others
        number = max(number, int(burned.encf[len(prefix):]) if burned else 0) + 1
        ranges = self.env['l10n_do_ecf_direct.ncf.range']._get_usable_ranges(
            self.company_id, self.l10n_latam_document_type_id, self.invoice_date or fields.Date.context_today(self))
        current_or_next = ranges.filtered(lambda r: r.last_number >= number)[:1]
        format_string = prefix + ' {seq:010d}'
        if current_or_next.first_number > number:
            number = current_or_next.first_number
        # Odoo caches the last number per journal, which would ignore the change to another range
        # and the numbers taken by other journals. Rely on the database instead.
        self._get_sequence_cache().pop(
            (format_string.format(seq=0), self._sequence_index and self[self._sequence_index]), None)
        # The caller increments the number
        return format_string, {'seq': number - 1}

    def _post(self, soft=True):
        if any(move.debit_origin_id.l10n_do_ecf_direct_is_self_issued for move in self):
            raise UserError(self.env._(
                "Debit notes of the purchases that you document yourself are not supported. Create another bill."))
        posted = super()._post(soft)
        for move in posted.filtered(lambda m: m._l10n_do_ecf_direct_has_encf()):
            number = move._l10n_do_ecf_direct_get_number()
            ranges = self.env['l10n_do_ecf_direct.ncf.range']._get_usable_ranges(
                move.company_id, move.l10n_latam_document_type_id, move.invoice_date)
            if not ranges.filtered(lambda r: r.first_number <= number <= r.last_number):
                raise UserError(self.env._(
                    "%(number)s is not in a range authorized by the DGII and valid on %(date)s. "
                    "Request more e-NCFs if needed, and add the range in Invoicing > Configuration > e-NCF Ranges.",
                    number=(move.name or '').replace(' ', ''), date=move.invoice_date,
                ))
            burned = self.env['l10n_do_ecf_direct.document']._get_burned_documents(
                move.company_id, move.l10n_latam_document_type_id.doc_code_prefix)
            if move.l10n_do_ecf_direct_encf in burned.mapped('encf'):
                raise UserError(self.env._(
                    "%s was rejected by the DGII and cannot be used again.", move.l10n_do_ecf_direct_encf))
            if move.l10n_do_ecf_direct_is_note:
                move._l10n_do_ecf_direct_check_note()
        return posted

    def _l10n_do_ecf_direct_is_burned(self):
        """Whether the DGII rejected this invoice and does not allow using its number again."""
        self.ensure_one()
        return any(
            document.number_burned and document.encf == self.l10n_do_ecf_direct_encf
            for document in self.l10n_do_ecf_direct_document_ids)

    def button_draft(self):
        burned = self.filtered(lambda move: move._l10n_do_ecf_direct_is_burned())
        result = super().button_draft()
        burned.name = False  # to get another number when posting again
        return result

    @api.ondelete(at_uninstall=False)
    def _unlink_except_l10n_do_ecf_direct_sent(self):
        if any(document.state != 'error' for document in self.sudo().l10n_do_ecf_direct_document_ids):
            raise UserError(self.env._(
                "You cannot delete an invoice whose e-CF was signed. Cancel it instead, to keep the files."))

    # -------------------------------------------------------------------------
    # Credit and debit notes
    # -------------------------------------------------------------------------

    def _l10n_do_ecf_direct_get_origin(self):
        """Document corrected by this note, empty for invoices."""
        self.ensure_one()
        if not self.l10n_do_ecf_direct_is_note:
            return self.browse()
        return self.reversed_entry_id if self.is_refund() else self.debit_origin_id

    def _l10n_do_ecf_direct_is_late_credit_note(self):
        self.ensure_one()
        origin = self._l10n_do_ecf_direct_get_origin()
        return self.is_refund() and (self.invoice_date - origin.invoice_date).days > 30

    def _l10n_do_ecf_direct_check_note(self):
        """Refuse, before its e-NCF is used, a note that the DGII would reject."""
        self.ensure_one()
        origin = self._l10n_do_ecf_direct_get_origin()
        if not origin:
            raise UserError(self.env._(
                "A credit or debit note must correct an original invoice. Create it from that invoice."))
        if origin.l10n_latam_document_type_id.code == '43':
            raise UserError(self.env._("Credit notes of petty cash expenses (type 43) are not supported."))
        if origin.l10n_latam_document_type_id.code not in CORRECTED_TYPES[self.l10n_latam_document_type_id.code]:
            raise UserError(self.env._(
                "A debit note can only correct an invoice, and a credit note an invoice or a debit note."))
        if origin.l10n_do_ecf_direct_state not in VALID_STATES:
            raise UserError(self.env._("The e-CF of %s must be accepted by the DGII before correcting it.", origin.name))
        if origin.sudo()._l10n_do_ecf_direct_get_document()._get_environment() != self.company_id.l10n_do_ecf_direct_environment:
            raise UserError(self.env._(
                "The e-CF of %s was accepted in another environment of the DGII, so it cannot be corrected in this one.",
                origin.name))
        if self.invoice_date < origin.invoice_date:
            raise UserError(self.env._("The note cannot be dated before the document it corrects."))

        code = self.l10n_do_ecf_direct_modification_code
        compare = self.currency_id.compare_amounts
        if not code:
            raise UserError(self.env._("Set the correction type in the e-CF tab."))
        if code == '1' and compare(self.amount_total, origin.amount_total) != 0:
            raise UserError(self.env._("To cancel %s, the credit note must have the same total.", origin.name))
        if code == '2' and not self.currency_id.is_zero(self.amount_total):
            raise UserError(self.env._("To correct only the text, the amounts of the note must be zero."))
        if code == '3' and self.currency_id.is_zero(self.amount_total):
            raise UserError(self.env._("To correct the amounts, the total of the note cannot be zero."))

        if not self.is_refund():
            return
        origin.lock_for_update()  # two notes posted at once must see each other
        credited = sum(self.search([
            ('reversed_entry_id', '=', origin.id),
            ('move_type', '=', self.move_type),
            ('state', '=', 'posted'),
        ]).mapped('amount_total'))
        if compare(credited, origin.amount_total) > 0:
            raise UserError(self.env._(
                "The credit notes of %(name)s add up to %(credited)s and cannot exceed its total of %(total)s.",
                name=origin.name, credited=credited, total=origin.amount_total))
        has_itbis = any(line.balance for line in self.line_ids if line.tax_line_id.amount > 0)  # even if withheld
        if self._l10n_do_ecf_direct_is_late_credit_note() and has_itbis:
            raise UserError(self.env._(
                "%s was issued more than 30 days before this credit note, so the DGII does not allow refunding its "
                "ITBIS. Ask your accountant how to correct it.", origin.name))

    # -------------------------------------------------------------------------
    # e-CF
    # -------------------------------------------------------------------------

    def action_l10n_do_ecf_direct_send(self):
        """Generate the e-CF and send it to the DGII."""
        self.check_access('write')
        for move in self:
            move.lock_for_update()
            document = move.sudo()._l10n_do_ecf_direct_get_document()
            # Odoo repeats the request after a conflict with another transaction, maybe with the e-CF already saved
            if document.state not in ('signed', 'in_process'):
                if not move.l10n_do_ecf_direct_can_send:
                    raise UserError(self.env._(
                        "An e-CF can only be sent once, for a posted invoice of type %s. If the DGII rejected it, reset "
                        "the invoice to draft and correct it first.", ', '.join(SUPPORTED_TYPES)))
                document = document._generate(move)
                if document.state == 'error':
                    continue
                # Taken over by the background job if this process stops. Later than the request can last.
                document._schedule(5)
                document._commit()
            move._l10n_do_ecf_direct_process(document)

    def action_l10n_do_ecf_direct_retry(self):
        """Contact the DGII now about an e-CF without a final result."""
        self.check_access('write')
        for move in self:
            document = move.sudo()._l10n_do_ecf_direct_get_document()
            document._lock()
            if document.state in ('signed', 'in_process'):
                move._l10n_do_ecf_direct_process(document, resend=True)

    def _l10n_do_ecf_direct_process(self, document, resend=False):
        document._process(resend=resend)
        # Usually validated in less than a second
        for delay in (0.3, 0.7, 2):
            if document.state != 'in_process' or document.error:
                break
            sleep(delay)
            document._process()

    def action_l10n_do_ecf_direct_deliver(self):
        """Send the e-CF now to the system of the customer."""
        self.check_access('write')
        for move in self:
            document = move.sudo()._l10n_do_ecf_direct_get_document()
            document._lock()
            if document._can_deliver():
                document._deliver()

    def action_l10n_do_ecf_direct_download_simulation(self):
        """Files that the portal of the DGII asks for in the simulation tests: the printed invoices, and the whole
        file of the consumer invoices of which it only received the summary."""
        self.check_access('read')
        documents = [
            (move, move.sudo()._l10n_do_ecf_direct_get_document())
            for move in self if move.l10n_do_ecf_direct_state in VALID_STATES]
        documents = [(move, document) for move, document in documents if document.environment == 'certecf']
        if not documents:
            raise UserError(self.env._("Select invoices accepted by the DGII in its certification environment."))
        files = []
        for move, document in documents:
            pdf, _type = self.env['ir.actions.report']._render_qweb_pdf('account.account_invoices', move.ids)
            files.append((f"pdf/{document.filename.removesuffix('.xml')}.pdf", pdf))
            if document.summary_xml:
                files.append((f'xml/{document.filename}', document.signed_xml.content))
        return self.env['l10n_do_ecf_direct.files']._create_zip(self.env._("simulation.zip"), files)

    def _l10n_do_ecf_direct_get_lines_without_isr(self):
        """Services of an unregistered supplier without income tax withheld."""
        self.ensure_one()
        isr_group = self.env['account.chart.template'].with_company(self.company_id).ref(
            'tax_group_isr', raise_if_not_found=False)
        if self.l10n_latam_document_type_id.code != '41':
            return self.env['account.move.line']
        return self.invoice_line_ids.filtered(lambda line: (
            line.display_type == 'product'
            and (not line.product_id or line.product_id.type == 'service')
            and isr_group not in line.tax_ids.flatten_taxes_hierarchy().tax_group_id))

    def _is_draft_disabled(self):
        return super()._is_draft_disabled() or self.l10n_do_ecf_direct_state in ISSUED_STATES

    # -------------------------------------------------------------------------
    # Printed invoice
    # -------------------------------------------------------------------------

    def _get_name_invoice_report(self):
        self.ensure_one()
        if self.state == 'posted' and self.l10n_do_ecf_direct_state in ISSUED_STATES:
            return 'l10n_do_ecf_direct.report_ecf_document'
        return super()._get_name_invoice_report()

    def _l10n_do_ecf_direct_get_print_values(self):
        self.ensure_one()
        # Customers print their invoices from the portal, without access to the e-CF documents
        return self.sudo()._l10n_do_ecf_direct_get_document()._get_print_values()

    def _l10n_do_ecf_direct_is_deliverable(self):
        """Whether the DGII allows giving the invoice to the customer: valid, or issued without connection."""
        self.ensure_one()
        return bool(
            self.state != 'posted'
            or not self.l10n_do_ecf_direct_encf
            or self.l10n_latam_document_type_id.code not in SUPPORTED_TYPES
            or self.l10n_do_ecf_direct_state in VALID_STATES
            or (self.l10n_do_ecf_direct_state in ISSUED_STATES and self.sudo()._l10n_do_ecf_direct_get_document().offline_since)
        )
