import re

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL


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

    l10n_do_edi_encf = fields.Char("e-NCF", compute='_compute_l10n_do_edi_encf')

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
        return posted
