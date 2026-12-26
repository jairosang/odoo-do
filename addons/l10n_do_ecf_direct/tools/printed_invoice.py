"""Printed representation of an e-CF ("Representación Impresa"), read from its signed XML."""
import base64
from decimal import ROUND_HALF_UP, Decimal
from math import ceil
from urllib.parse import quote

from lxml import etree
from reportlab.graphics.barcode import createBarcodeDrawing

TITLES = {
    '31': 'Factura de Crédito Fiscal Electrónica',
    '32': 'Factura de Consumo Electrónica',
    '33': 'Nota de Débito Electrónica',
    '34': 'Nota de Crédito Electrónica',
    '41': 'Compras Electrónico',
    '43': 'Gastos Menores Electrónico',
}
MODIFICATIONS = {
    '1': 'Anula el NCF modificado',
    '2': 'Corrige texto del Comprobante Fiscal modificado',
    '3': 'Corrige montos del NCF modificado',
}
ITBIS_RATES = {'1': Decimal('0.18'), '2': Decimal('0.16')}
EXEMPT = '4'
QR_8_CAPACITY = 192  # bytes, with the lowest error correction

# Space for the lines on a Letter page and what they use, in millimeters, measured on real PDFs and
# rounded up: a page that overflows would not match the pages reported in the XML.
PAGE_HEIGHT = 115
ROW_PADDING = 2.5
# Capacity of a row, in lowercase letters, and its height
NAME_ROW = (42, 4.0)
DETAIL_ROW = (46, 3.1)


def _get_text_height(text, row):
    width = sum(2.1 if char in 'MW@%' else 1.4 if char.isupper() else 1 for char in text)
    capacity, height = row
    return ceil(width / capacity) * height


def get_detail(name, description):
    """Part of the description that the name does not already say."""
    description = description or ''
    return (description[len(name):] if description.startswith(name) else description).strip()


def split_pages(lines):
    """Group (name, description) pairs in pages: [(first number, last number)], from 1."""
    pages, first, used = [], 1, 0
    for number, (name, description) in enumerate(lines, start=1):
        height = (
            ROW_PADDING
            + _get_text_height(name, NAME_ROW)
            + _get_text_height(get_detail(name, description), DETAIL_ROW)
        )
        if used and used + height > PAGE_HEIGHT:
            pages.append((first, number - 1))
            first, used = number, 0
        used += height
    pages.append((first, len(lines)))
    return pages


def get_qr_url(content, environment, security_code, is_summary):
    root = etree.fromstring(content)
    parameters = [
        ('rncemisor', root.findtext('.//RNCEmisor')),
        ('rnccomprador', root.findtext('.//RNCComprador')),
        ('encf', root.findtext('.//eNCF')),
        ('fechaemision', root.findtext('.//FechaEmision')),
        ('montototal', root.findtext('.//Totales/MontoTotal')),
        ('fechafirma', root.findtext('FechaHoraFirma')),
        ('codigoseguridad', security_code),
    ]
    address = f'https://ecf.dgii.gov.do/{environment}/consultatimbre'
    if is_summary:
        address = f'https://fc.dgii.gov.do/{environment}/consultatimbrefc'
        parameters = [p for p in parameters if p[0] in ('rncemisor', 'encf', 'montototal', 'codigoseguridad')]
    # As in the examples of the DGII, the colons of the time are not escaped
    return address + '?' + '&'.join(f"{key}={quote(value, safe=':')}" for key, value in parameters if value)


def get_qr_image(url):
    """PNG as a data URI, without margin. Version 8 as the DGII asks, or the next one that holds the address."""
    options = {'qrVersion': 8} if len(url.encode()) <= QR_8_CAPACITY else {}
    drawing = createBarcodeDrawing(
        'QR', value=url, width=600, height=600, barBorder=0, barLevel='L', format='png', **options)
    return 'data:image/png;base64,' + base64.b64encode(drawing.asString('png')).decode()


def _money(text):
    """Thousands separators, and only the decimals beyond two that are needed: 1,500.00 or 0.3333"""
    if text is None:
        return None
    value = Decimal(text)
    decimals = max(2, -value.normalize().as_tuple().exponent)
    return f'{value:,.{decimals}f}'


def get_print_values(content, line_itbis=None):
    """Values for the template.

    :param line_itbis: ITBIS of each line, which the XML does not report. Deduced when missing.
    """
    root = etree.fromstring(content)

    def text(path):
        return root.findtext('.//' + path)

    lines = []
    for index, item in enumerate(root.iterfind('.//Item')):
        kind = item.findtext('IndicadorFacturacion')
        amount = item.findtext('MontoItem')
        if line_itbis:
            itbis = line_itbis[index]
        else:
            itbis = str((Decimal(amount) * ITBIS_RATES.get(kind, 0)).quantize(Decimal('0.01'), ROUND_HALF_UP))
        name = item.findtext('NombreItem')
        lines.append({
            'quantity': _money(item.findtext('CantidadItem')),
            'is_exempt': kind == EXEMPT,
            'name': name,
            'detail': get_detail(name, item.findtext('DescripcionItem')),
            'price': _money(item.findtext('PrecioUnitarioItem')),
            'discount': _money(item.findtext('DescuentoMonto')),
            'itbis': _money(itbis) if kind != EXEMPT else None,
            'amount': _money(amount),
        })

    pages = [{
        'lines': lines[int(page.findtext('NoLineaDesde')) - 1:int(page.findtext('NoLineaHasta'))],
        'totals': [
            ('Subtotal Gravado Página', _money(page.findtext('SubtotalMontoGravadoPagina'))),
            ('Subtotal Exento Página', _money(page.findtext('SubtotalExentoPagina'))),
            ('Subtotal ITBIS Página', _money(page.findtext('SubtotalItbisPagina'))),
            ('Monto Total Página', _money(page.findtext('MontoSubtotalPagina'))),
        ],
    } for page in root.iterfind('.//Pagina')] or [{'lines': lines}]
    pages[-1]['totals'] = [
        ('Subtotal Gravado', _money(text('MontoGravadoTotal'))),
        ('Subtotal Exento', _money(text('MontoExento'))),
        ('Total ITBIS', _money(text('TotalITBIS'))),
        ('Total', _money(text('Totales/MontoTotal'))),
        ('ITBIS Retenido', _money(text('TotalITBISRetenido'))),
        ('ISR Retenido', _money(text('TotalISRRetencion'))),
    ]

    return {
        'title': TITLES[text('TipoeCF')],
        'encf': text('eNCF'),
        'expiry_date': text('FechaVencimientoSecuencia'),
        'modified_ncf': text('NCFModificado'),
        'modification': MODIFICATIONS.get(text('CodigoModificacion')),
        'issuer_name': text('RazonSocialEmisor'),
        'issuer_rnc': text('RNCEmisor'),
        'issuer_address': text('DireccionEmisor'),
        'issue_date': text('FechaEmision'),
        'due_date': text('FechaLimitePago'),
        'buyer_name': text('RazonSocialComprador'),
        'buyer_rnc': text('RNCComprador'),
        'buyer_foreign_id': text('IdentificadorExtranjero'),
        'has_discount': any(line['discount'] for line in lines),
        'pages': pages,
        'signed_on': root.findtext('FechaHoraFirma'),
    }


# As returned by get_print_values. The number 0 is never authorized, so it cannot pass for a real one.
SAMPLE_VALUES = {
    'title': TITLES['31'],
    'encf': 'E310000000000',
    'expiry_date': '31-12-2030',
    'modified_ncf': None,
    'modification': None,
    'issue_date': '01-01-2030',
    'due_date': None,
    'buyer_name': 'Cliente de Ejemplo SRL',
    'buyer_rnc': '000000000',
    'buyer_foreign_id': None,
    'has_discount': False,
    'pages': [{
        'lines': [
            {'quantity': '2.00', 'is_exempt': False, 'name': 'Servicio de ejemplo', 'detail': 'Descripción del servicio',
             'price': '1,500.00', 'discount': None, 'itbis': '540.00', 'amount': '3,000.00'},
            {'quantity': '1.00', 'is_exempt': True, 'name': 'Producto exento', 'detail': '',
             'price': '350.00', 'discount': None, 'itbis': None, 'amount': '350.00'},
        ],
        'totals': [
            ('Subtotal Gravado', '3,000.00'),
            ('Subtotal Exento', '350.00'),
            ('Total ITBIS', '540.00'),
            ('Total', '3,890.00'),
        ],
    }],
    'signed_on': '01-01-2030 09:00:00',
    'security_code': 'AbC123',
}
