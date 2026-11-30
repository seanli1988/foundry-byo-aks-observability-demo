import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

from telemetry import CollectorClientIdentity, CollectorOtlpSession, collector_base_url


class CollectorExportTests(unittest.TestCase):
    def test_collector_endpoint_requires_internal_https_service(self):
        endpoint = "https://otel-collector.otel-collector.svc.cluster.local"
        self.assertEqual(collector_base_url(endpoint + "/"), endpoint)
        for invalid in (
            "http://otel-collector.otel-collector.svc.cluster.local",
            "https://example.com",
            "https://user@otel-collector.otel-collector.svc.cluster.local",
            "https://otel-collector.otel-collector.svc.cluster.local:4318",
            endpoint + "/v1/logs",
            endpoint + "?redirect=1",
        ):
            with self.subTest(endpoint=invalid), self.assertRaises(ValueError):
                collector_base_url(invalid)

    @patch("telemetry.SecretClient")
    def test_identity_loads_only_the_designated_secret_and_cleans_up(self, client_type):
        client = client_type.return_value
        client.get_secret.return_value.value = json.dumps({
            "ca_certificate": "ca",
            "client_certificate": "certificate",
            "client_private_key": "private key",
        })
        identity = CollectorClientIdentity(Mock(), "https://demo.vault.azure.net")
        directory = Path(identity.directory.name)
        self.assertEqual(Path(identity.ca_file).read_text(), "ca")
        self.assertEqual(Path(identity.key_file).read_text(), "private key")
        client.get_secret.assert_called_once_with("collector-client-certificate")
        client.close.assert_called_once()
        identity.close()
        self.assertFalse(directory.exists())

    @patch("telemetry.SecretClient")
    def test_invalid_identity_is_rejected_without_exposing_secret(self, client_type):
        client_type.return_value.get_secret.return_value.value = '{"client_private_key":"sensitive"}'
        with self.assertRaisesRegex(ValueError, "bundle is invalid") as error:
            CollectorClientIdentity(Mock(), "https://demo.vault.azure.net")
        self.assertNotIn("sensitive", str(error.exception))
        with self.assertRaises(ValueError):
            CollectorClientIdentity(Mock(), "https://example.com")

    def test_session_pins_tls_and_does_not_follow_redirects(self):
        identity = Mock(ca_file="ca.pem", cert_file="client.pem", key_file="client.key")
        session = CollectorOtlpSession(
            "https://otel-collector.otel-collector.svc.cluster.local", identity
        )
        request = requests.Request(
            "POST", "https://otel-collector.otel-collector.svc.cluster.local/v1/logs"
        ).prepare()
        with patch.object(requests.Session, "send", return_value=Mock()) as send:
            session.send(request, verify=False, allow_redirects=True)
        self.assertEqual(send.call_args.kwargs["verify"], "ca.pem")
        self.assertEqual(send.call_args.kwargs["cert"], ("client.pem", "client.key"))
        self.assertFalse(send.call_args.kwargs["allow_redirects"])
        self.assertFalse(session.trust_env)
        request.url = "https://example.com/v1/logs"
        with self.assertRaises(ValueError):
            session.send(request)

    def test_exporter_initialization_preserves_collector_tls_pinning(self):
        endpoint = "https://otel-collector.otel-collector.svc.cluster.local"
        identity = Mock(ca_file="ca.pem", cert_file="client.pem", key_file="client.key")
        for exporter_type, signal in (
            (OTLPMetricExporter, "metrics"),
            (OTLPLogExporter, "logs"),
            (OTLPSpanExporter, "traces"),
        ):
            with self.subTest(signal=signal):
                session = CollectorOtlpSession(endpoint, identity)
                exporter = exporter_type(endpoint=f"{endpoint}/v1/{signal}", session=session)
                request = requests.Request("POST", f"{endpoint}/v1/{signal}").prepare()
                with patch.object(requests.Session, "send", return_value=Mock()) as send:
                    session.send(request)
                self.assertEqual(send.call_args.kwargs["verify"], "ca.pem")
                self.assertEqual(send.call_args.kwargs["cert"], ("client.pem", "client.key"))
                exporter.shutdown()


if __name__ == "__main__":
    unittest.main()
