"""Simulated web services of the DGII, following "Descripción Técnica Servicios DGII" (January 2026)."""
from email.parser import BytesParser
from urllib.parse import parse_qs, urlsplit

from lxml import etree

from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import verify_xml

SEED = b"""<?xml version="1.0" encoding="utf-8"?>\r
<SemillaModel xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema">\r
  <valor>GzK4ZC5yI62lTrjOWL1hcxXf3x7NWKwhX0GSGJLKr1k=</valor>\r
  <fecha>2026-12-26T00:58:38.8448046-04:00</fecha>\r
</SemillaModel>"""

ACCEPTED = {'codigo': 1, 'estado': 'Aceptado', 'mensajes': [{'valor': '', 'codigo': 0}], 'secuenciaUtilizada': True}
CONDITIONAL = {
    'codigo': 4, 'estado': 'Aceptado Condicional', 'secuenciaUtilizada': True,
    'mensajes': [{'valor': 'El municipio del emisor no es válido', 'codigo': 1209}],
}
IN_PROCESS = {'codigo': 3, 'estado': 'En Proceso', 'mensajes': [], 'secuenciaUtilizada': False}
REJECTED = {
    'codigo': 2, 'estado': 'Rechazado', 'secuenciaUtilizada': True,
    'mensajes': [{'valor': 'El monto total no cuadra', 'codigo': 1010}],
}
REJECTED_REUSABLE = {
    'codigo': 2, 'estado': 'Rechazado', 'secuenciaUtilizada': False,
    'mensajes': [{'valor': 'La firma no es válida', 'codigo': 1003}],
}
NOT_FOUND = {'codigo': 0, 'estado': 'No encontrado', 'mensajes': None, 'secuenciaUtilizada': False}


class FakeDgii:

    def __init__(self):
        self.reset()

    def reset(self):
        self.seed = SEED
        self.result = ACCEPTED
        self.tokens = set()
        self.logins = 0
        self.received = []  # files of e-CFs and summaries: dicts with path, filename, content, encf, code, result
        self.requests = []  # paths
        self.directory = {}  # RNC -> addresses
        self.issued = {}  # (RNC, e-NCF, security code) -> answer about e-CFs of other taxpayers
        self.approvals = []  # files
        self.approval_answer = {'mensaje': ['OK'], 'estado': 'Aprobación comercial aprobada', 'codigo': '1'}
        self._failures = []

    def fail(self, path, failure, processed=False, times=1):
        """Make the next requests to `path` fail.

        :param failure: exception raised to the client, or tuple of status and body
        :param processed: whether the DGII handles the request before failing, as when the reply is lost
        """
        self._failures.append({'path': path, 'failure': failure, 'processed': processed, 'times': times})

    def handle(self, method, url, headers, body):
        """Return the status and the body, bytes for XML and anything else for JSON."""
        path = urlsplit(url).path
        self.requests.append(path)
        failure = next((f for f in self._failures if f['times'] and f['path'] in path), None)
        if failure:
            failure['times'] -= 1
            if failure['processed']:
                self._answer(method, url, headers, body)
            if isinstance(failure['failure'], Exception):
                raise failure['failure']
            return failure['failure']
        return self._answer(method, url, headers, body)

    def _answer(self, method, url, headers, body):
        parts = urlsplit(url)
        environment, _separator, path = parts.path.strip('/').partition('/')
        if environment not in ('testecf', 'certecf', 'ecf'):
            return 404, b'<html/>'
        query = {name.lower(): values[0] for name, values in parse_qs(parts.query).items()}
        if path == 'autenticacion/api/autenticacion/semilla':
            return 200, self.seed
        if path == 'autenticacion/api/autenticacion/validarsemilla':
            _filename, content = self._get_file(headers, body)
            if etree.fromstring(content).tag != 'SemillaModel' or not verify_xml(content):
                return 400, {'mensaje': 'La firma no es válida'}
            self.logins += 1
            token = f'token-{self.logins}'
            self.tokens.add(token)
            return 200, {'token': token, 'expira': '2026-12-26T06:00:00Z', 'expedido': '2026-12-26T05:00:00Z'}

        if headers.get('Authorization', '').removeprefix('Bearer ') not in self.tokens:
            return 401, b''
        is_consumer_host = parts.netloc == 'fc.dgii.gov.do'
        if not is_consumer_host and path == 'recepcion/api/facturaselectronicas':
            document = self._receive(parts.path, headers, body, 'ECF')
            return 200, {'trackId': document['track_id'], 'error': None, 'mensaje': None}
        if not is_consumer_host and path == 'consultaresultado/api/consultas/estado':
            document = next((d for d in self.received if d['track_id'] == query['trackid']), None)
            return 200, {'trackId': query['trackid'], **(document['result'] if document else NOT_FOUND)}
        if not is_consumer_host and path == 'consultatrackids/api/trackids/consulta' and environment != 'certecf':
            return 200, [
                {'trackId': d['track_id'], 'estado': d['result']['estado'], 'fechaRecepcion': '26-12-2026'}
                for d in self.received if d['encf'] == query['encf'] and d['rnc'] == query['rncemisor']
            ]
        if not is_consumer_host and path == 'consultaestado/api/consultas/estado' and environment != 'certecf':
            key = query['rncemisor'], query['ncfelectronico'], query['codigoseguridad']
            return 200, self.issued.get(key, {'codigo': 0, 'estado': 'No encontrado', 'montoTotal': 0})
        if not is_consumer_host and path == 'consultadirectorio/api/consultas/obtenerdirectorioporrnc':
            found = self.directory.get(query['rnc'])
            return 200, [{'nombre': 'X', 'rnc': query['rnc'], **found}] if found else []
        if not is_consumer_host and path == 'aprobacioncomercial/api/aprobacioncomercial':
            filename, content = self._get_file(headers, body)
            assert verify_xml(content)
            self.approvals.append((filename, content))
            return 200, self.approval_answer
        if is_consumer_host and path == 'recepcionfc/api/recepcion/ecf':
            document = self._receive(parts.path, headers, body, 'RFCE')
            return 200, {**document['result'], 'encf': document['encf']}
        if is_consumer_host and path == 'consultarfce/api/Consultas/Consulta':
            document = next((
                d for d in self.received
                if (d['encf'], d['code']) == (query['encf'], query['cod_seguridad_ecf'])), None)
            return 200, document['result'] if document else NOT_FOUND
        return 404, b'<html/>'

    def _get_file(self, headers, body):
        message = BytesParser().parsebytes(b'Content-Type: ' + headers['Content-Type'].encode() + b'\r\n\r\n' + body)
        [part] = message.get_payload()
        assert part.get_param('name', header='content-disposition') == 'xml', "The file must be in the `xml` field"
        return part.get_filename(), part.get_payload(decode=True)

    def _receive(self, path, headers, body, tag):
        filename, content = self._get_file(headers, body)
        root = etree.fromstring(content)
        encf, rnc = root.findtext('.//eNCF'), root.findtext('.//RNCEmisor')
        result = self.result
        if root.tag != tag or not verify_xml(content) or filename != f'{rnc}{encf}.xml':
            result = REJECTED_REUSABLE
        elif any(d['encf'] == encf and d['result']['secuenciaUtilizada'] for d in self.received):
            result = {**REJECTED, 'mensajes': [{'valor': 'La secuencia ya fue utilizada', 'codigo': 1}]}
        document = {
            'path': path, 'filename': filename, 'content': content, 'encf': encf, 'rnc': rnc, 'result': result,
            'code': root.findtext('.//CodigoSeguridadeCF'), 'track_id': f'track-{len(self.received) + 1}',
        }
        self.received.append(document)
        return document


class FakeTaxpayer:
    """Services of another electronic taxpayer, at https://otro.example/facturas."""

    host = 'otro.example'
    addresses = {
        'urlRecepcion': 'https://otro.example/facturas/',
        'urlAceptacion': 'https://otro.example/facturas/fe/aprobacioncomercial/api/ecf',
        'urlOpcional': '',
    }

    def __init__(self):
        self.reset()

    def reset(self):
        self.received = []  # path, filename, content
        self.requires_login = False
        self.failure = None  # exception, or tuple of status and body
        self.make_receipt = None  # function of the e-CF

    def handle(self, method, url, headers, body):
        path = urlsplit(url).path
        if self.failure:
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        if path == '/facturas/fe/autenticacion/api/semilla' and method == 'GET':
            return 200, SEED
        if path == '/facturas/fe/autenticacion/api/validacioncertificado':
            assert verify_xml(FakeDgii._get_file(self, headers, body)[1])
            return 200, {'token': 'peer', 'expira': '', 'expedido': ''}
        if self.requires_login and headers.get('Authorization') != 'Bearer peer':
            return 401, b''
        filename, content = FakeDgii._get_file(self, headers, body)
        self.received.append((path, filename, content))
        if path == '/facturas/fe/recepcion/api/ecf':
            return 200, self.make_receipt(etree.fromstring(content))
        if path == '/facturas/fe/aprobacioncomercial/api/ecf':
            return 200, b'OK'
        return 404, b''
