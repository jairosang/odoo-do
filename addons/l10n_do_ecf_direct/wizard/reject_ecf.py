from odoo import fields, models
from odoo.exceptions import UserError

from odoo.addons.l10n_do_ecf_direct.models.ecf_document import _text


class L10nDoEcfDirectReject(models.TransientModel):
    _name = 'l10n_do_ecf_direct.reject'
    _description = "Reject a Received e-CF"

    received_id = fields.Many2one('l10n_do_ecf_direct.received', required=True, readonly=True)
    environment = fields.Selection(related='received_id.environment')
    reason = fields.Char(required=True, size=250)

    def action_reject(self):
        self.ensure_one()
        self.received_id._check_user()
        reason = _text(self.reason, 250)
        if not reason:  # without a reason, it would be an approval
            raise UserError(self.env._("Write the reason of the rejection."))
        self.received_id._answer(reason)
        return {'type': 'ir.actions.act_window_close'}
