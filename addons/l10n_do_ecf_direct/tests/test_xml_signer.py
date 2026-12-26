import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import pkcs12
from lxml import etree

from odoo.tests import BaseCase, tagged

from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import NS, sign_xml, verify_xml

from .common import make_pkcs12


@tagged('post_install', '-at_install')
class TestXmlSigner(BaseCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.key, certificate, _others = pkcs12.load_key_and_certificates(make_pkcs12(), b'test')
        cls.certificate_b64 = base64.b64encode(certificate.public_bytes(serialization.Encoding.DER)).decode()

    def _sign(self, xml):
        return sign_xml(
            etree.fromstring(xml),
            self.certificate_b64,
            lambda data: base64.b64encode(self.key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode(),
        )

    def test_structure(self):
        root = etree.fromstring(self._sign('<ECF><A>1</A></ECF>'))
        signature = root[-1]
        self.assertEqual(signature.tag, '{%s}Signature' % NS)
        self.assertEqual(signature.find('.//{%s}Reference' % NS).get('URI'), '')
        self.assertEqual(signature.findtext('.//{%s}X509Certificate' % NS), self.certificate_b64)

    def test_verifies(self):
        self.assertTrue(verify_xml(self._sign('<ECF><A>Ñandú &amp; Co</A></ECF>')))

    def test_verifies_with_inherited_namespaces(self):
        # Same shape as the DGII seed file, signed in the next phase
        self.assertTrue(verify_xml(self._sign(
            '<SemillaModel xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><valor>x</valor></SemillaModel>')))

    def test_canonical_signed_info(self):
        # verify_xml shares its canonicalization with sign_xml, so check the exact bytes as well.
        # They were confirmed with xmlsec1. lxml alone adds wrong xmlns="" attributes here.
        for namespaces in ('', ' xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'):
            with self.subTest(namespaces=namespaces):
                signed_bytes = []
                root = etree.fromstring(f'<A{namespaces}><b>1</b></A>')
                sign_xml(root, self.certificate_b64, lambda data: signed_bytes.append(data) or 'x')
                digest = root.findtext('.//{%s}DigestValue' % NS)
                self.assertEqual(signed_bytes[0].decode(), (
                    f'<SignedInfo xmlns="{NS}"{namespaces}>'
                    '<CanonicalizationMethod Algorithm="http://www.w3.org/TR/2001/REC-xml-c14n-20010315"></CanonicalizationMethod>'
                    '<SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"></SignatureMethod>'
                    '<Reference URI=""><Transforms>'
                    '<Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"></Transform>'
                    '</Transforms><DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"></DigestMethod>'
                    f'<DigestValue>{digest}</DigestValue></Reference></SignedInfo>'
                ))

    def test_tampering_is_detected(self):
        signed = self._sign('<ECF><Total>100.00</Total></ECF>')
        self.assertFalse(verify_xml(signed.replace(b'100.00', b'900.00')))

    def test_tampered_signature_is_detected(self):
        root = etree.fromstring(self._sign('<ECF><A>1</A></ECF>'))
        value = root.find('.//{%s}SignatureValue' % NS)
        value.text = ('A' if value.text[0] != 'A' else 'B') + value.text[1:]
        self.assertFalse(verify_xml(etree.tostring(root)))
