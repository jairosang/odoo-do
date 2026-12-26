from odoo import fields, models


class ResCompany(models.Model):
    _inherit = 'res.company'

    l10n_do_edi_environment = fields.Selection(
        string="DGII Environment",
        selection=[
            ('testecf', "Pre-certification (TesteCF)"),
            ('certecf', "Certification (CerteCF)"),
            ('ecf', "Production (eCF)"),
        ],
        default='testecf',
        required=True,
        copy=False,
    )

    def _l10n_do_edi_get_certificate(self):
        """The valid DGII certificate expiring last, or an empty recordset."""
        self.ensure_one()
        return self.env['certificate.certificate'].search([
            ('company_id', '=', self.id),
            ('scope', '=', 'dgii'),
        ], order='date_end desc').filtered('is_valid')[:1]
