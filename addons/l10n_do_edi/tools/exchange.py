"""Files exchanged between taxpayers: receipts (ARECF) and commercial approvals (ACECF)."""
from lxml import etree

# Reasons for not receiving an e-CF
BAD_SPECIFICATION = '1'
BAD_SIGNATURE = '2'
DUPLICATED = '3'
WRONG_BUYER = '4'


def _build(tag, detail_tag, values):
    root = etree.Element(tag)
    detail = etree.SubElement(root, detail_tag)
    for name, value in values.items():
        if value is not None:
            etree.SubElement(detail, name).text = value
    return root


def build_receipt(issuer_rnc, buyer_rnc, encf, now, reason=None):
    return _build('ARECF', 'DetalleAcusedeRecibo', {
        'Version': '1.0',
        'RNCEmisor': issuer_rnc,
        'RNCComprador': buyer_rnc,
        'eNCF': encf,
        'Estado': '1' if reason else '0',
        'CodigoMotivoNoRecibido': reason,
        'FechaHoraAcuseRecibo': now.strftime('%d-%m-%Y %H:%M:%S'),
    })


def build_approval(issuer_rnc, buyer_rnc, encf, issue_date, total, now, reason=None):
    """Commercial approval, or a rejection if there is a `reason`."""
    return _build('ACECF', 'DetalleAprobacionComercial', {
        'Version': '1.0',
        'RNCEmisor': issuer_rnc,
        'eNCF': encf,
        'FechaEmision': issue_date.strftime('%d-%m-%Y'),
        'MontoTotal': f'{total:.2f}',
        'RNCComprador': buyer_rnc,
        'Estado': '2' if reason else '1',
        'DetalleMotivoRechazo': reason,
        'FechaHoraAprobacionComercial': now.strftime('%d-%m-%Y %H:%M:%S'),
    })
