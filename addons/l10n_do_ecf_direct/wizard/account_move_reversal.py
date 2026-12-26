from odoo import api, fields, models
from odoo.exceptions import UserError


class AccountMoveReversal(models.TransientModel):
    _inherit = 'account.move.reversal'

    l10n_do_ecf_direct_is_ecf = fields.Boolean(compute='_compute_l10n_do_ecf_direct_is_ecf')
    l10n_do_ecf_direct_modification_code = fields.Selection(
        selection=lambda self: self.env['account.move']._fields['l10n_do_ecf_direct_modification_code'].selection,
        string="Correction Type",
        default='1',
    )

    @api.depends('move_ids')
    def _compute_l10n_do_ecf_direct_is_ecf(self):
        for wizard in self:
            wizard.l10n_do_ecf_direct_is_ecf = any(move._l10n_do_ecf_direct_has_encf() for move in wizard.move_ids)

    def _prepare_default_reversal(self, move):
        values = super()._prepare_default_reversal(move)
        if move._l10n_do_ecf_direct_has_encf():
            values.update({
                'l10n_do_ecf_direct_modification_code': self.l10n_do_ecf_direct_modification_code,
                'l10n_do_ecf_direct_modification_reason': self.reason,
            })
        return values

    def reverse_moves(self, is_modify=False):
        if is_modify and self.l10n_do_ecf_direct_is_ecf and self.l10n_do_ecf_direct_modification_code != '1':
            raise UserError(self.env._("To create a new invoice, the credit note must cancel the original one."))
        action = super().reverse_moves(is_modify)
        if self.l10n_do_ecf_direct_is_ecf and self.l10n_do_ecf_direct_modification_code == '2':
            # The DGII requires zero amounts when only the text is corrected
            lines = self.new_move_ids.invoice_line_ids.filtered(lambda line: line.display_type == 'product')
            lines.write({'price_unit': 0.0, 'discount': 0.0})
        return action
