from odoo import models


class BaseDocumentLayout(models.TransientModel):
    _inherit = 'base.document.layout'

    def _l10n_do_ecf_direct_is_ecf_preview(self):
        """Whether the customer would receive the layout of the DGII instead of the one chosen here."""
        self.ensure_one()
        if self.env.context.get('active_model') == 'account.move' and self.env.context.get('active_id'):
            return self._get_accessible_preview_move()._l10n_do_ecf_direct_has_encf()
        return (
            # Other applications have their own preview, such as the one of the quotations
            super()._get_preview_template() == 'web.report_invoice_wizard_preview'
            and self.company_id.account_fiscal_country_id.code == 'DO'
            and bool(self.env['account.journal'].sudo().search_count([
                ('company_id', '=', self.company_id.id),
                ('type', '=', 'sale'),
                ('l10n_latam_use_documents', '=', True),
            ], limit=1))
        )

    def _get_preview_template(self):
        if self._l10n_do_ecf_direct_is_ecf_preview():
            return 'l10n_do_ecf_direct.report_ecf_preview'
        return super()._get_preview_template()

    def _get_render_information(self, styles):
        res = super()._get_render_information(styles)
        if self._l10n_do_ecf_direct_is_ecf_preview():
            move = self._get_accessible_preview_move()
            res['ecf'] = (
                move._l10n_do_ecf_direct_get_print_values()
                if move and move._get_name_invoice_report() == 'l10n_do_ecf_direct.report_ecf_document'
                else self.env['l10n_do_ecf_direct.document']._get_sample_print_values(self.company_id)
            )
        return res
