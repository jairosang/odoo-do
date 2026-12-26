"""Enveloped XML signatures as the DGII requires them.

C14N 1.0, RSA-SHA256, SHA-256 digest over the whole document (``URI=""``) and the
certificate in ``KeyInfo``. The XML must not contain whitespace between tags.
"""
import base64
import binascii
import hashlib

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from lxml import etree

NS = 'http://www.w3.org/2000/09/xmldsig#'
C14N = 'http://www.w3.org/TR/2001/REC-xml-c14n-20010315'
EXCLUSIVE_C14N = 'http://www.w3.org/2001/10/xml-exc-c14n#'
RSA_SHA256 = 'http://www.w3.org/2001/04/xmldsig-more#rsa-sha256'
SHA256 = 'http://www.w3.org/2001/04/xmlenc#sha256'
ENVELOPED = 'http://www.w3.org/2000/09/xmldsig#enveloped-signature'


def _canonicalize(node, exclusive=False):
    # Canonicalizing an inner node directly makes lxml add wrong xmlns="" attributes. Serializing it
    # first copies the namespaces of its ancestors, which C14N 1.0 requires, and makes it a root.
    root = etree.fromstring(etree.tostring(node, with_tail=False))
    return etree.tostring(root, method='c14n', exclusive=exclusive, with_comments=False)


def _digest(node, exclusive=False):
    return base64.b64encode(hashlib.sha256(_canonicalize(node, exclusive)).digest()).decode()


def _add(parent, tag, text=None, **attributes):
    node = etree.SubElement(parent, f'{{{NS}}}{tag}', attributes)
    node.text = text
    return node


def sign_xml(root, certificate_b64, sign):
    """Sign `root` in place and serialize it. The result must be stored and sent as is.

    :param root: root element of the document, without whitespace between tags
    :param certificate_b64: DER certificate, base64-encoded in one line
    :param sign: function signing bytes with RSA-SHA256 and returning base64 text
    :return: the signed document, as bytes
    """
    digest = _digest(root)

    signature = etree.SubElement(root, f'{{{NS}}}Signature', nsmap={None: NS})
    signed_info = _add(signature, 'SignedInfo')
    _add(signed_info, 'CanonicalizationMethod', Algorithm=C14N)
    _add(signed_info, 'SignatureMethod', Algorithm=RSA_SHA256)
    reference = _add(signed_info, 'Reference', URI='')
    _add(_add(reference, 'Transforms'), 'Transform', Algorithm=ENVELOPED)
    _add(reference, 'DigestMethod', Algorithm=SHA256)
    _add(reference, 'DigestValue', digest)

    # Canonicalized inside the document, as it inherits the namespaces of its ancestors
    _add(signature, 'SignatureValue', sign(_canonicalize(signed_info)))
    _add(_add(_add(signature, 'KeyInfo'), 'X509Data'), 'X509Certificate', certificate_b64)

    return etree.tostring(root, xml_declaration=True, encoding='UTF-8')


def parse_untrusted(content):
    """Parse a file of someone else. Raise ValueError if it is not plain XML.

    Comments are removed, as they are not signed and could split a value in two.
    """
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False, remove_comments=True, remove_pis=True)
    try:
        root = etree.fromstring(content, parser)
    except etree.XMLSyntaxError as error:
        raise ValueError(str(error)) from error
    if root.getroottree().docinfo.doctype:
        raise ValueError('DOCTYPE')
    return root


def _strip(root):
    for node in root.iter():
        if not (node.tail or '').strip():
            node.tail = None
        if len(node) and not (node.text or '').strip():
            node.text = None


def _is_signed(root):
    signature = root.find(f'{{{NS}}}Signature')
    signed_info = signature.find(f'{{{NS}}}SignedInfo') if signature is not None else None
    if signed_info is None:
        return False

    def is_exclusive(path):
        return any(node.get('Algorithm') == EXCLUSIVE_C14N for node in signed_info.iterfind(path))

    try:
        public_key = _load_certificate(signature).public_key()
        if not isinstance(public_key, rsa.RSAPublicKey):
            return False
        public_key.verify(
            base64.b64decode(signature.findtext(f'{{{NS}}}SignatureValue') or ''),
            _canonicalize(signed_info, is_exclusive(f'{{{NS}}}CanonicalizationMethod')),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError, binascii.Error):
        return False
    expected_digest = (signed_info.findtext(f'.//{{{NS}}}DigestValue') or '').strip()
    exclusive = is_exclusive(f'.//{{{NS}}}Transform')
    root.remove(signature)
    return _digest(root, exclusive) == expected_digest


def _load_certificate(signature):
    return x509.load_der_x509_certificate(base64.b64decode(signature.findtext(f'.//{{{NS}}}X509Certificate') or ''))


def verify_xml(content):
    """Whether `content` is intact and signed by the certificate it embeds.

    This does not check who issued the certificate, nor its validity dates.
    """
    if _is_signed(parse_untrusted(content)):
        return True
    # The DGII signs and checks without whitespace between tags, that some programs add when saving the file
    root = parse_untrusted(content)
    _strip(root)
    return _is_signed(root)


def get_signer(content):
    """Name in the certificate of a signed file, as declared by it."""
    certificate = _load_certificate(parse_untrusted(content).find(f'{{{NS}}}Signature'))
    names = certificate.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
    return str(names[0].value) if names else ''
