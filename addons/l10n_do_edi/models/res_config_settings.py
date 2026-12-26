from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    l10n_do_edi_environment = fields.Selection(
        related='company_id.l10n_do_edi_environment',
        readonly=False,
        required=True,
    )
