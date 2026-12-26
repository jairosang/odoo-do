from odoo import models
from odoo.exceptions import UserError


class IrActionsReport(models.Model):
    _inherit = 'ir.actions.report'

    def _pre_render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        # A proforma does not pretend to be the invoice
        if res_ids and self._is_invoice_report(report_ref) and not (data or {}).get('proforma'):
            unsigned = self.env['account.move'].browse(res_ids).filtered('l10n_do_edi_can_generate')
            if unsigned:
                raise UserError(self.env._(
                    "The e-CF of %s must be signed before printing or sending it. Press \"Generate e-CF\" first.",
                    ', '.join(unsigned.mapped('name'))))
        return super()._pre_render_qweb_pdf(report_ref, res_ids=res_ids, data=data)
