from odoo import api, models


class AccountMoveSend(models.AbstractModel):
    _inherit = 'account.move.send'

    @api.model
    def _get_move_constraints(self, move):
        constraints = super()._get_move_constraints(move)
        if move.l10n_do_edi_can_generate:
            constraints['l10n_do_edi_unsigned'] = self.env._(
                "The e-CF must be signed before sending the invoice. Press \"Generate e-CF\" first.")
        return constraints
