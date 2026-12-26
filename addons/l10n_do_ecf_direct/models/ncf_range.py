from odoo import api, fields, models
from odoo.exceptions import ValidationError

# The DGII schemas of these types have no expiry date
TYPES_WITHOUT_EXPIRY = ('32', '34')


class L10nDoEcfDirectNcfRange(models.Model):
    _name = 'l10n_do_ecf_direct.ncf.range'
    _description = "Authorized e-NCF Range"
    _order = 'document_type_id, first_number'

    company_id = fields.Many2one('res.company', required=True, index=True, default=lambda self: self.env.company)
    document_type_id = fields.Many2one(
        'l10n_latam.document.type',
        required=True,
        domain=[('country_id.code', '=', 'DO')],
    )
    first_number = fields.Integer(required=True, help="First authorized number, without the type: 1 for E310000000001")
    last_number = fields.Integer(required=True)
    expiry_date = fields.Date(help="Last day these numbers can be used, as authorized by the DGII")

    @api.depends('document_type_id', 'first_number', 'last_number')
    def _compute_display_name(self):
        for ncf_range in self:
            prefix = ncf_range.document_type_id.doc_code_prefix or ''
            ncf_range.display_name = f'{prefix}{ncf_range.first_number:010d} - {prefix}{ncf_range.last_number:010d}'

    @api.constrains('company_id', 'document_type_id', 'first_number', 'last_number', 'expiry_date')
    def _check_range(self):
        for ncf_range in self:
            if not 0 < ncf_range.first_number <= ncf_range.last_number:
                raise ValidationError(self.env._("The first number must be positive and not greater than the last one."))
            if not ncf_range.expiry_date and ncf_range.document_type_id.code not in TYPES_WITHOUT_EXPIRY:
                raise ValidationError(self.env._("The expiry date is required for this document type."))
            if self.search_count([
                ('id', '!=', ncf_range.id),
                ('company_id', '=', ncf_range.company_id.id),
                ('document_type_id', '=', ncf_range.document_type_id.id),
                ('first_number', '<=', ncf_range.last_number),
                ('last_number', '>=', ncf_range.first_number),
            ], limit=1):
                raise ValidationError(self.env._("The range %s overlaps with another one.", ncf_range.display_name))

    @api.model
    def _get_usable_ranges(self, company, document_type, date):
        """Ranges that can number a document issued on `date`, in the order they are consumed."""
        return self.sudo().search([
            ('company_id', '=', company.id),
            ('document_type_id', '=', document_type.id),
            '|', ('expiry_date', '=', False), ('expiry_date', '>=', date),
        ], order='first_number')
