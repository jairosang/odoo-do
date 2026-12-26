"""Files exchanged between taxpayers: receipts (ARECF)."""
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
