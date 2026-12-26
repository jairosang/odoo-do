from odoo import models


class AccountDebitNote(models.TransientModel):
    _inherit = 'account.debit.note'

    def _prepare_default_values(self, move):
        values = super()._prepare_default_values(move)
        if move._l10n_do_edi_has_encf():
            values['l10n_do_edi_modification_reason'] = self.reason
        return values
