"""Client of the web services that every electronic taxpayer offers to the others
("Descripción Técnica Emisores Electrónicos"). It knows nothing about Odoo.
"""
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import requests

from .dgii_client import DgiiClient, DgiiUnavailable

TIMEOUT = (10, 30)
MAX_ANSWER_SIZE = 1024 * 1024


class TaxpayerError(Exception):
    """The other system could not be used now."""


class TaxpayerRefused(TaxpayerError):
    """The other system refused the file."""


def _check_public(host):
    """The addresses come from others: do not let them reach our internal network."""
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
    except (OSError, UnicodeError) as error:
        raise TaxpayerError(host) from error
    if not all(ipaddress.ip_address(address).is_global for address in addresses):
        raise TaxpayerError(host)


class TaxpayerClient:

    def __init__(self, addresses, sign):
        """
        :param addresses: item of the directory of the DGII
        :param sign: function signing an XML element into bytes
        """
        self._addresses = addresses
        self._sign = sign
        self._token = None

    def send_ecf(self, filename, content):
        """Deliver an e-CF and return the receipt, signed by the other taxpayer."""
        return self._send('urlRecepcion', '/fe/recepcion/api/ecf', filename, content)

    def send_approval(self, filename, content):
        self._send('urlAceptacion', '/fe/aprobacioncomercial/api/ecf', filename, content)

    def _send(self, key, path, filename, content):
        if self._addresses.get('urlOpcional') and not self._token:
            self._login()
        headers = {'Accept': '*/*'}
        if self._token:
            headers['Authorization'] = f'Bearer {self._token}'
        return self._request('POST', key, path, headers=headers, files={'xml': (filename, content, 'text/xml')}).content

    def _login(self):
        key, path = 'urlOpcional', '/fe/autenticacion/api'
        seed = self._request('GET', key, f'{path}/semilla', headers={'Accept': 'application/xml'})
        try:
            signed = self._sign(DgiiClient.parse_seed(seed.content))
        except DgiiUnavailable as error:
            raise TaxpayerError(str(error)) from error
        response = self._request(
            'POST', key, f'{path}/validacioncertificado', headers={'Accept': 'application/json'},
            files={'xml': ('semilla.xml', signed, 'text/xml')})
        try:
            self._token = response.json()['token']
        except (ValueError, KeyError, TypeError) as error:
            raise TaxpayerError('token') from error

    def _get_url(self, key, path):
        """Taxpayers register their host, but some may include the path that is the same for all."""
        address = str(self._addresses.get(key) or '').strip()
        try:
            parts = urlsplit(address)
            is_valid = parts.scheme == 'https' and parts.hostname and parts.port in (None, 443) and not parts.username
        except ValueError:
            is_valid = False
        if not is_valid:
            raise TaxpayerError(address or key)
        _check_public(parts.hostname)
        prefix = re.split(r'/fe(?:/|$)', parts.path, maxsplit=1, flags=re.IGNORECASE)[0].rstrip('/')
        return f'https://{parts.hostname}{prefix}{path}'

    def _request(self, method, key, path, **kwargs):
        url = self._get_url(key, path)
        try:
            response = requests.request(method, url, timeout=TIMEOUT, allow_redirects=False, stream=True, **kwargs)
            with response:
                content = b''
                for chunk in response.iter_content(65536):
                    content += chunk
                    if len(content) > MAX_ANSWER_SIZE:
                        raise TaxpayerError(f'> {MAX_ANSWER_SIZE} bytes')
        except requests.RequestException as error:
            raise TaxpayerError(type(error).__name__) from error
        response._content = content
        if response.status_code == 200:
            return response
        detail = f'HTTP {response.status_code}: {content[:300].decode(errors="replace")}'.strip(': ')
        if response.status_code in (400, 413, 415, 422):
            raise TaxpayerRefused(detail)
        raise TaxpayerError(detail)
