from odoo import models
from odoo.exceptions import UserError


class IrActionsReport(models.Model):
    _inherit = 'ir.actions.report'

    def _pre_render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        # A proforma does not pretend to be the invoice
        if res_ids and self._is_invoice_report(report_ref) and not (data or {}).get('proforma'):
            blocked = self.env['account.move'].browse(res_ids).filtered(lambda move: not move._l10n_do_ecf_direct_is_deliverable())
            if blocked:
                raise UserError(self.env._(
                    "The DGII must have accepted the e-CF of %s before printing or sending it.",
                    ', '.join(blocked.mapped('name'))))
        return super()._pre_render_qweb_pdf(report_ref, res_ids=res_ids, data=data)
