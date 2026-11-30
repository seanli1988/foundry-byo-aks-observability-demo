import unittest

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

from create_collector_certificates import SERVICE_DNS, certificate_material


class CollectorCertificateTests(unittest.TestCase):
    def test_server_and_client_certificates_are_signed_for_their_purposes(self):
        material, expiry = certificate_material()
        ca = x509.load_pem_x509_certificate(material["ca_certificate"].encode("ascii"))
        server = x509.load_pem_x509_certificate(material["server_certificate"].encode("ascii"))
        client = x509.load_pem_x509_certificate(material["client_certificate"].encode("ascii"))
        ca_key_id = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
        for certificate in (server, client):
            ca.public_key().verify(
                certificate.signature, certificate.tbs_certificate_bytes,
                ec.ECDSA(certificate.signature_hash_algorithm),
            )
            self.assertEqual(certificate.not_valid_after_utc.date(), expiry.date())
            self.assertEqual(
                certificate.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)
                .value.key_identifier,
                ca_key_id,
            )
        self.assertIn(
            SERVICE_DNS,
            server.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            .value.get_values_for_type(x509.DNSName),
        )
        self.assertIn(
            ExtendedKeyUsageOID.SERVER_AUTH,
            server.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value,
        )
        self.assertIn(
            ExtendedKeyUsageOID.CLIENT_AUTH,
            client.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value,
        )


if __name__ == "__main__":
    unittest.main()
