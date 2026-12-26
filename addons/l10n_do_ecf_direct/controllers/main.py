from odoo import SUPERUSER_ID, http
from odoo.http import request

# An e-CF of 1,000 lines with long descriptions takes less than 3 MB
MAX_SIZE = 5 * 1024 * 1024
ROUTE = {
    'type': 'http', 'auth': 'public', 'methods': ['POST'], 'csrf': False, 'save_session': False,
    'max_content_length': MAX_SIZE,
}


class EcfController(http.Controller):
    """Services that the DGII requires from every electronic taxpayer. Anyone can call them."""

    @http.route('/fe/recepcion/api/ecf', **ROUTE)
    def receive_ecf(self, **_kwargs):
        content = self._get_file()
        if not content:
            return self._answer(400, "Falta el archivo XML en el campo \"xml\".")
        status, answer = request.env['l10n_do_ecf_direct.received'].with_user(SUPERUSER_ID)._receive(content)
        return self._answer(status, answer)

    @http.route('/fe/aprobacioncomercial/api/ecf', **ROUTE)
    def receive_approval(self, **_kwargs):
        content = self._get_file()
        if not content:
            return self._answer(400, "Falta el archivo XML en el campo \"xml\".")
        error = request.env['l10n_do_ecf_direct.document'].with_user(SUPERUSER_ID)._receive_approval(content)
        return self._answer(400 if error else 200, error or "OK")

    def _get_file(self):
        uploaded = {name.lower(): file for name, file in request.httprequest.files.items()}.get('xml')
        return uploaded and uploaded.read()

    def _answer(self, status, answer):
        mimetype = 'text/xml' if isinstance(answer, bytes) else 'text/plain'
        return request.make_response(answer, headers=[('Content-Type', f'{mimetype}; charset=utf-8')], status=status)
