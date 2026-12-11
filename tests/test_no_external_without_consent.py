"""Nothing leaves the machine unless config says it may.

Two parts of indexing could send documents to outside services on their own:
Gemini Vision for scanned PDF pages, and the rules extractor for normative
files. Each used to switch itself on when a key happened to be in the
environment. These tests set the keys and check that, without an explicit
`enabled` and `allow_external` in config, no request goes out.
"""
from __future__ import annotations

import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class _NoNetwork:
    """Refuse every connection that is not to this machine, and count the tries."""

    LOCAL = {"127.0.0.1", "::1", "localhost"}

    def __init__(self):
        self.attempts: list = []
        self._real_connect = socket.socket.connect

    def __enter__(self):
        guard = self

        def connect(sock, address, *args, **kwargs):
            host = address[0] if isinstance(address, tuple) else address
            if str(host) not in guard.LOCAL:
                guard.attempts.append(address)
                raise ConnectionRefusedError(f"network blocked in test: {address}")
            return guard._real_connect(sock, address, *args, **kwargs)

        self._patch = patch.object(socket.socket, "connect", connect)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        return False


class _Config:
    """Point the runtime at a temporary config.yaml for the length of a test."""

    def __init__(self, text: str | None):
        self.text = text

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "config.yaml"
        if self.text is not None:
            path.write_text(self.text, encoding="utf-8")
        self._env = patch.dict(os.environ, {"FLYING_RAG_CONFIG": str(path)})
        self._env.start()
        return path

    def __exit__(self, *exc):
        self._env.stop()
        self.tmp.cleanup()
        return False


KEYS = {"GEMINI_API_KEY": "test-gemini-key", "OPENROUTER_API_KEY": "test-openrouter-key"}


class VisionOcrConsentTests(unittest.TestCase):
    def _call(self, config_text):
        from parsers import pdf_vision

        post = MagicMock()
        post.return_value.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "распознано"}]}}]
        }
        with _Config(config_text), patch.dict(os.environ, KEYS), \
                patch("requests.post", post), _NoNetwork() as net:
            text = pdf_vision._call_vision_llm("aW1n")
            state = pdf_vision.vision_ocr_state()
        return text, state, post, net

    def test_a_key_alone_sends_nothing(self):
        text, state, post, net = self._call("embedding:\n  model: x\n")
        self.assertEqual(text, "")
        self.assertEqual(state, "off")
        post.assert_not_called()
        self.assertEqual(net.attempts, [])

    def test_enabled_without_consent_sends_nothing(self):
        text, state, post, _ = self._call("vision_ocr:\n  enabled: true\n")
        self.assertEqual(text, "")
        self.assertEqual(state, "no_consent")
        post.assert_not_called()

    def test_no_config_file_sends_nothing(self):
        text, state, post, _ = self._call(None)
        self.assertEqual((text, state), ("", "off"))
        post.assert_not_called()

    def test_a_broken_config_sends_nothing(self):
        text, state, post, _ = self._call("vision_ocr: [enabled: true\n")
        self.assertEqual(text, "")
        self.assertEqual(state, "off")
        post.assert_not_called()

    def test_with_consent_the_key_goes_in_a_header_not_the_url(self):
        text, state, post, _ = self._call(
            "vision_ocr:\n  enabled: true\n  allow_external: true\n")
        self.assertEqual(state, "on")
        self.assertEqual(text, "распознано")
        post.assert_called_once()
        url = post.call_args.args[0]
        self.assertNotIn("key=", url)
        self.assertNotIn(KEYS["GEMINI_API_KEY"], url)
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"],
                         KEYS["GEMINI_API_KEY"])

    def test_consent_without_a_key_is_reported(self):
        from parsers import pdf_vision

        with _Config("vision_ocr:\n  enabled: true\n  allow_external: true\n"), \
                patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            self.assertEqual(pdf_vision.vision_ocr_state(), "no_key")

    def test_a_scanned_pdf_reports_why_gemini_was_not_used(self):
        from parsers import pdf_vision

        class FakePage:
            def get_text(self, *_args):
                return ""

        class FakeDoc(list):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with _Config("embedding:\n  model: x\n"), patch.dict(os.environ, KEYS), \
                patch.object(pdf_vision.fitz, "open", return_value=FakeDoc([FakePage(), FakePage()])), \
                patch.object(pdf_vision, "_render_page_b64", return_value="aW1n"), \
                patch.object(pdf_vision, "_extract_scanned_pages_local", return_value=("локально", "tesseract")), \
                patch("requests.post") as post, \
                tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
            parsed = pdf_vision.parse(Path(tmp.name))
        post.assert_not_called()
        self.assertEqual(parsed.extra["method"], "ocr_tesseract")
        self.assertEqual(parsed.extra["ocr"]["vision_ocr"], "off")


class RulesExtractionConsentTests(unittest.TestCase):
    def _extractor(self, config_text):
        from storage.rules_extractor import StructuredRulesExtractor

        with _Config(config_text), patch.dict(os.environ, KEYS):
            return StructuredRulesExtractor()

    def test_no_section_means_off_even_with_a_key(self):
        extractor = self._extractor("embedding:\n  model: x\n")
        self.assertFalse(extractor.enabled)
        self.assertEqual(extractor.blocked_reason, "disabled")

    def test_an_empty_section_means_off(self):
        self.assertFalse(self._extractor("rules_extraction: {}\n").enabled)

    def test_no_config_file_means_off(self):
        self.assertFalse(self._extractor(None).enabled)

    def test_a_broken_config_means_off(self):
        self.assertFalse(self._extractor("rules_extraction: [enabled: true\n").enabled)

    def test_a_remote_endpoint_needs_consent(self):
        extractor = self._extractor(
            "rules_extraction:\n  enabled: true\n  model_url: https://openrouter.ai/api/v1\n")
        self.assertFalse(extractor.enabled)
        self.assertEqual(extractor.blocked_reason, "external_not_allowed")

    def test_the_default_endpoint_is_remote_and_needs_consent(self):
        extractor = self._extractor("rules_extraction:\n  enabled: true\n")
        self.assertFalse(extractor.enabled)
        self.assertEqual(extractor.blocked_reason, "external_not_allowed")

    def test_a_remote_endpoint_with_consent_is_on(self):
        extractor = self._extractor(
            "rules_extraction:\n  enabled: true\n  allow_external: true\n"
            "  model_url: https://openrouter.ai/api/v1\n")
        self.assertTrue(extractor.enabled)

    def test_a_local_endpoint_needs_no_consent(self):
        extractor = self._extractor(
            "rules_extraction:\n  enabled: true\n"
            "  model_url: http://localhost:13305/api/v1\n  model_id: local-model\n")
        self.assertTrue(extractor.enabled)
        self.assertEqual(extractor.models, ["local-model"])

    def test_the_config_named_by_the_runtime_is_the_one_read(self):
        # FLYING_RAG_CONFIG / FLYING_RAG_HOME, not a config.yaml beside the code.
        extractor = self._extractor(
            "rules_extraction:\n  enabled: true\n"
            "  model_url: http://127.0.0.1:9/api/v1\n  max_workers: 3\n")
        self.assertEqual(extractor.max_workers, 3)

    def test_a_disabled_extractor_makes_no_request(self):
        extractor = self._extractor("embedding:\n  model: x\n")
        with _NoNetwork() as net, patch.dict(os.environ, KEYS):
            rules = extractor.extract_rules(
                "Ширина путей эвакуации не менее 1.2 м.", "doc", "file", "chunk")
        self.assertEqual(rules, [])
        self.assertEqual(net.attempts, [])

    def test_native_gemini_is_skipped_without_consent(self):
        # A Google key with a gemini-* model goes to Google whatever model_url says.
        extractor = self._extractor(
            "rules_extraction:\n  enabled: true\n"
            "  model_url: http://localhost:13305/api/v1\n  model_id: gemini-2.5-flash\n"
            "  api_key: AIzaSy-test\n")
        self.assertTrue(extractor.enabled)
        fake_lx = MagicMock()
        with patch.dict("sys.modules", {
            "langextract": fake_lx, "langextract.data": MagicMock(),
            "langextract.factory": MagicMock(),
        }), _NoNetwork() as net:
            rules = extractor.extract_rules(
                "Ширина путей эвакуации не менее 1.2 м.", "doc", "file", "chunk")
        self.assertEqual(rules, [])
        fake_lx.extract.assert_not_called()
        self.assertEqual(net.attempts, [])


if __name__ == "__main__":
    unittest.main()
