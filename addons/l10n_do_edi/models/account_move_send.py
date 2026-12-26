from odoo import api, models


class AccountMoveSend(models.AbstractModel):
    _inherit = 'account.move.send'

    @api.model
    def _get_move_constraints(self, move):
        constraints = super()._get_move_constraints(move)
        if not move._l10n_do_edi_is_deliverable():
            constraints['l10n_do_edi_unsigned'] = self.env._(
                "The DGII must have accepted the e-CF before sending the invoice. See the e-CF tab.")
        return constraints
