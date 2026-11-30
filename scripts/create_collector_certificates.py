import argparse
import base64
import json
import subprocess
from datetime import datetime, timedelta, timezone

import requests
from azure.identity import AzureCliCredential
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


NAMESPACE = "otel-collector"
SERVICE_DNS = "otel-collector.otel-collector.svc.cluster.local"
CLIENT_SECRET = "collector-client-certificate"
SERVER_SECRET = "collector-server-certificate"


def pem_certificate(certificate):
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


def pem_key(key):
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")


def certificate_material():
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(days=90)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Vacation demo collector CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    def leaf(common_name, purpose, dns_name=None):
        key = ec.generate_private_key(ec.SECP256R1())
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
            .issuer_name(ca.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(expiry)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([purpose]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
        )
        if dns_name:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(dns_name)]), critical=False
            )
        return pem_certificate(builder.sign(ca_key, hashes.SHA256())), pem_key(key)

    server_cert, server_key = leaf(SERVICE_DNS, ExtendedKeyUsageOID.SERVER_AUTH, SERVICE_DNS)
    client_cert, client_key = leaf("vacation-planner", ExtendedKeyUsageOID.CLIENT_AUTH)
    return {
        "ca_certificate": pem_certificate(ca),
        "server_certificate": server_cert,
        "server_private_key": server_key,
        "client_certificate": client_cert,
        "client_private_key": client_key,
    }, expiry


def management_request(method, url, token, body=None):
    response = requests.request(
        method, url, headers={"Authorization": f"Bearer {token}"},
        json=body, timeout=30, allow_redirects=False,
    )
    if response.status_code not in (200, 201, 404):
        raise RuntimeError(f"Key Vault management request failed: HTTP {response.status_code}.")
    return response


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault-resource-id", required=True)
    args = parser.parse_args()
    vault_id = args.vault_resource_id.rstrip("/")
    if not vault_id.lower().startswith("/subscriptions/") or "/providers/Microsoft.KeyVault/vaults/" not in vault_id:
        raise ValueError("An Azure Key Vault resource ID is required.")

    existing = subprocess.run(
        ["kubectl", "get", "secret", "otel-collector-tls", "-n", NAMESPACE,
         "--ignore-not-found", "-o", "name"],
        check=True, capture_output=True, text=True,
    )
    if existing.stdout.strip():
        raise RuntimeError("The collector TLS secret already exists; refusing to replace it.")

    credential = AzureCliCredential()
    try:
        token = credential.get_token("https://management.azure.com/.default").token
        urls = {
            name: f"https://management.azure.com{vault_id}/secrets/{name}?api-version=2023-07-01"
            for name in (CLIENT_SECRET, SERVER_SECRET)
        }
        for name, url in urls.items():
            if management_request("GET", url, token).status_code != 404:
                raise RuntimeError(f"Key Vault secret {name} already exists; refusing to replace it.")

        material, expiry = certificate_material()
        bundles = {
            CLIENT_SECRET: {
                key: material[key]
                for key in ("ca_certificate", "client_certificate", "client_private_key")
            },
            SERVER_SECRET: {
                key: material[key]
                for key in ("ca_certificate", "server_certificate", "server_private_key")
            },
        }
        for name, bundle in bundles.items():
            response = management_request("PUT", urls[name], token, {
                "properties": {
                    "value": json.dumps(bundle),
                    "contentType": "application/json",
                    "attributes": {"enabled": True, "exp": int(expiry.timestamp())},
                }
            })
            if response.status_code == 404:
                raise RuntimeError(f"Could not create Key Vault secret {name}.")

        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "otel-collector-tls", "namespace": NAMESPACE},
            "type": "Opaque",
            "data": {
                name: base64.b64encode(material[key].encode("ascii")).decode("ascii")
                for name, key in (
                    ("ca.crt", "ca_certificate"),
                    ("tls.crt", "server_certificate"),
                    ("tls.key", "server_private_key"),
                )
            },
        }
        subprocess.run(
            ["kubectl", "create", "-f", "-"], input=json.dumps(secret),
            check=True, capture_output=True, text=True,
        )
    finally:
        credential.close()

    print(f"Collector certificates created; client and server expire {expiry.date().isoformat()}.")


if __name__ == "__main__":
    main()
