from odoo import fields, models
from odoo.exceptions import UserError

from odoo.addons.l10n_do_edi.tools.dgii_client import DgiiClient

ENVIRONMENTS = [
    ('testecf', "Pre-certification (TesteCF)"),
    ('certecf', "Certification (CerteCF)"),
    ('ecf', "Production (eCF)"),
]


class ResCompany(models.Model):
    _inherit = 'res.company'

    l10n_do_edi_environment = fields.Selection(
        string="DGII Environment",
        selection=ENVIRONMENTS,
        default='testecf',
        required=True,
        copy=False,
    )

    def _l10n_do_edi_get_certificate(self, required=False):
        """The valid DGII certificate expiring last, or an empty recordset."""
        self.ensure_one()
        certificate = self.env['certificate.certificate'].search([
            ('company_id', '=', self.id),
            ('scope', '=', 'dgii'),
        ], order='date_end desc').filtered('is_valid')[:1]
        if required and not certificate:
            raise UserError(self.env._(
                "There is no valid certificate for the DGII. Add one, or check the validity dates of the current one."))
        return certificate

    def _l10n_do_edi_get_client(self, environment):
        certificate = self.sudo()._l10n_do_edi_get_certificate(required=True)
        return DgiiClient(environment, lambda root: self.env['l10n_do_edi.document']._sign(root, certificate))
