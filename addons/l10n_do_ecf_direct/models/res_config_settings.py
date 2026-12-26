from odoo import api, fields, models
from odoo.exceptions import UserError

from odoo.addons.l10n_do_ecf_direct.tools.dgii_client import DgiiError, DgiiUnavailable


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    l10n_do_ecf_direct_environment = fields.Selection(
        related='company_id.l10n_do_ecf_direct_environment',
        readonly=False,
        required=True,
    )

    l10n_do_ecf_direct_public_url = fields.Char("Address of Your Services", compute='_compute_l10n_do_ecf_direct_public_url')
    l10n_do_ecf_direct_is_public = fields.Boolean(compute='_compute_l10n_do_ecf_direct_public_url')

    @api.depends('company_id')
    def _compute_l10n_do_ecf_direct_public_url(self):
        url = self.env['ir.config_parameter'].sudo().get_str('web.base.url')
        self.l10n_do_ecf_direct_public_url = url
        self.l10n_do_ecf_direct_is_public = url.startswith('https://')

    def action_l10n_do_ecf_direct_test_connection(self):
        """Log in to the DGII with the certificate, without sending any document."""
        self.ensure_one()
        self.check_access('write')
        try:
            self.company_id._l10n_do_ecf_direct_get_client(self.l10n_do_ecf_direct_environment).login()
        except DgiiUnavailable as error:
            raise UserError(self.env._("The DGII could not be reached (%s).", error)) from error
        except DgiiError as error:
            raise UserError(self.env._("The DGII did not authorize the certificate (%s).", error)) from error
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success', 'message': self.env._(
                "The DGII accepted the certificate. Environment: %s",
                dict(self._fields['l10n_do_ecf_direct_environment']._description_selection(self.env))[
                    self.l10n_do_ecf_direct_environment])},
        }
