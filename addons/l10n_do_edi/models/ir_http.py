from odoo import models
from odoo.tools import remove_accents


class IrHttp(models.AbstractModel):
    _inherit = 'ir.http'

    @classmethod
    def _match(cls, path_info):
        # The DGII requires services that ignore the case, and writes "recepción" both with and without accent
        if path_info[:4].lower() == '/fe/':
            path_info = remove_accents(path_info).lower()
        return super()._match(path_info)
