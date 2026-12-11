from __future__ import annotations
import os
import uuid
import logging
from typing import List, Dict, Any, Optional

logger = logging.getLogger(__name__)


class RulesExtractionError(RuntimeError):
    """Rule extraction could not determine a valid result."""


def _provider_http_kwargs(url: str) -> dict:
    """Give local OpenAI-compatible providers a proxy-free client only."""
    from http_local import is_local
    if not is_local(url):
        return {}
    import httpx
    return {"http_client": httpx.Client(trust_env=False)}

class StructuredRulesExtractor:
    """Extracts compliance rules from normative text with an LLM.

    Off unless config says otherwise. The indexer calls this for every
    normative file, so an extractor that is on by default sends pieces of the
    corpus to whatever endpoint it points at. A missing or empty
    `rules_extraction` section, or a config.yaml that does not parse, now
    means "off". An endpoint that is not on this machine (OpenRouter, Gemini)
    also needs `allow_external: true`:

        rules_extraction:
          enabled: true
          model_url: http://localhost:13305/api/v1   # local: no consent needed
          allow_external: false                      # true for a remote endpoint
    """

    def __init__(self):
        import os
        from pathlib import Path

        from config_loader import home, load_config
        from http_local import is_local

        self.enabled = False
        self.allow_external = False
        self.blocked_reason = "disabled"
        # Fallback models for an OpenRouter endpoint. They are only reached
        # when rules_extraction is enabled and allow_external is true.
        self.model_url = "https://openrouter.ai/api/v1"
        self.models = [
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "nvidia/nemotron-3-super-120b-a12b:free",
            "openai/gpt-oss-120b:free",
            "qwen/qwen3-next-80b-a3b-instruct:free",
            "qwen/qwen3-coder:free",
            "meta-llama/llama-3.3-70b-instruct:free",
            "nousresearch/hermes-3-405b:free",
            "qwen/qwen-2.5-coder-32b-instruct:free",
            "google/gemma-2-9b-it:free",
            "meta-llama/llama-3.2-3b-instruct:free"
        ]
        self.api_key = os.getenv("OPENROUTER_API_KEY")
        self.max_workers = 1

        # config_loader finds the config the runtime uses (FLYING_RAG_CONFIG,
        # FLYING_RAG_HOME), not a config.yaml that happens to sit beside the code.
        try:
            re_cfg = load_config().get("rules_extraction") or {}
        except Exception as e:
            logger.error(f"[EXTRACTOR] Config unreadable, rules extraction stays off: {e}")
            re_cfg = {}
        if not isinstance(re_cfg, dict):
            re_cfg = {}

        self.enabled = re_cfg.get("enabled") is True
        self.allow_external = re_cfg.get("allow_external") is True
        self.model_url = re_cfg.get("model_url", self.model_url)
        self.api_key = re_cfg.get("api_key", self.api_key)
        try:
            self.max_workers = int(re_cfg.get("max_workers", 1))
        except (TypeError, ValueError):
            self.max_workers = 1
        cfg_models = re_cfg.get("models")
        if cfg_models:
            if isinstance(cfg_models, list):
                self.models = cfg_models
            elif isinstance(cfg_models, str):
                self.models = [cfg_models]
        elif re_cfg.get("model_id"):
            self.models = [re_cfg.get("model_id")]

        self.external = not is_local(str(self.model_url or ""))
        if not self.enabled:
            self.blocked_reason = "disabled"
        elif self.external and not self.allow_external:
            logger.warning(
                "[EXTRACTOR] rules_extraction points at %s, which is not on this "
                "machine; set rules_extraction.allow_external: true to send "
                "documents there. Rules extraction stays off.", self.model_url)
            self.enabled = False
            self.blocked_reason = "external_not_allowed"
        else:
            self.blocked_reason = ""

        self.model_id = self.models[0] if self.models else None
                
        # Load from project-local .env if API key still missing
        if not self.api_key:
            env_path = home() / ".env"
            if not env_path.exists():
                env_path = Path(__file__).parent.parent / ".env"
            if env_path.exists():
                try:
                    with open(env_path, "r", encoding="utf-8") as f:
                        for line in f:
                            if line.strip().startswith("OPENROUTER_API_KEY="):
                                self.api_key = line.strip().split("=", 1)[1].strip()
                                break
                except Exception as e:
                    logger.error(f"[EXTRACTOR] Error reading env file: {e}")

    def extract_rules(self, text: str, document_id: str, file_key: str, chunk_id: str, *, raise_on_failure: bool = False) -> List[Dict[str, Any]]:
        if not text or not text.strip():
            return []
        if not any(c.isdigit() for c in text):
            return []

        import re
        import sys
        # Pre-process text to replace Russian decimal commas with dots (e.g. '0,4' -> '0.4')
        text = re.sub(r'(\d),(\d)', r'\1.\2', text)

        try:
            import langextract as lx
        except ImportError as exc:
            logger.warning("[EXTRACTOR] langextract not installed. Skipping rule extraction.")
            if raise_on_failure:
                raise RulesExtractionError("langextract is not installed") from exc
            return []

        prompt = (
            "Extract structured engineering compliance rules from the provided text. "
            "For each rule, locate the exact text matches in the source text. "
            "Verify that the extracted values are mathematically correct and correspond directly to the source text."
        )

        from langextract.data import ExampleData, Extraction
        example_extraction_1 = Extraction(
            extraction_class="EngineeringRule",
            extraction_text="1.2 м",
            attributes={
                "subject": "ширина путей эвакуации",
                "parameter": "ширина",
                "operator": ">=",
                "value": "1.2",
                "unit": "м",
                "condition": "при числе людей более 15"
            }
        )
        example_extraction_2 = Extraction(
            extraction_class="EngineeringRule",
            extraction_text="менее 0.4 сносящих скоростей",
            attributes={
                "subject": "скорость потока",
                "parameter": "скорость",
                "operator": "<",
                "value": "0.4",
                "unit": "м/с",
                "condition": "для рыб наименьшего защищаемого размера"
            }
        )
        examples = [
            ExampleData(
                text="Ширина путей эвакуации из помещений должна быть не менее 1.2 м при числе людей более 15.",
                extractions=[example_extraction_1]
            ),
            ExampleData(
                text="Зона водного объекта, где скорости потока, направленного в гидротехническое сооружение, менее 0.4 сносящих скоростей для рыб наименьшего защищаемого размера.",
                extractions=[example_extraction_2]
            )
        ]

        if not self.enabled:
            logger.info("[EXTRACTOR] Rules extraction is disabled in configuration.")
            return []

        if not self.api_key:
            self.api_key = os.getenv("OPENROUTER_API_KEY")

        if not self.api_key:
            print("[EXTRACTOR] WARNING: API key not found. Rule extraction skipped.", file=sys.stderr)
            if raise_on_failure:
                raise RulesExtractionError("rules extraction API key is missing")
            return []

        from langextract import factory
        result = None
        last_error = None

        for model in self.models:
            print(f"[EXTRACTOR] Trying rules extraction with model: {model}", file=sys.stderr)
            try:
                is_google_model = model.startswith("gemini-") or model.startswith("gemma-")
                is_google_key = self.api_key and (self.api_key.startswith("AIzaSy") or self.api_key.startswith("AQ."))
                use_native_gemini = is_google_model and is_google_key
                if use_native_gemini and not self.allow_external:
                    # The native Gemini client calls Google, whatever model_url says.
                    last_error = RulesExtractionError(
                        f"{model} would be sent to Google; allow_external is not set")
                    print(f"[EXTRACTOR] Skipping {model}: external call not allowed", file=sys.stderr)
                    continue

                p_kwargs = {
                    "api_key": self.api_key,
                    "temperature": 0.0,
                    "timeout": 120.0
                }
                if use_native_gemini:
                    from google.genai.types import HttpOptions
                    p_kwargs["http_options"] = HttpOptions(timeout=120000.0)
                else:
                    p_kwargs["base_url"] = self.model_url
                    p_kwargs["max_retries"] = 0
                    p_kwargs.update(_provider_http_kwargs(self.model_url))

                config_obj = factory.ModelConfig(
                    model_id=model,
                    provider="gemini" if use_native_gemini else "openai",
                    provider_kwargs=p_kwargs
                )
                try:
                    result = lx.extract(
                        text,
                        prompt_description=prompt,
                        examples=examples,
                        config=config_obj
                    )
                finally:
                    if p_kwargs.get("http_client"):
                        p_kwargs["http_client"].close()
                # Success
                break
            except Exception as e:
                last_error = e
                print(f"[EXTRACTOR] Error with model {model}: {e}. Trying fallback...", file=sys.stderr)
                continue

        if result is None:
            print(f"[EXTRACTOR] All models failed. Last error: {last_error}", file=sys.stderr)
            if raise_on_failure:
                raise RulesExtractionError(
                    f"All rules extraction models failed: {last_error}"
                ) from last_error
            return []

        try:
            rules = []
            extractions = []
            if hasattr(result, "extractions") and result.extractions:
                extractions = result.extractions
            elif isinstance(result, list) and len(result) > 0 and hasattr(result[0], "extractions"):
                extractions = result[0].extractions

            for ext in extractions:
                attrs = ext.attributes or {}
                try:
                    val = float(attrs.get("value", 0.0))
                except (ValueError, TypeError) as exc:
                    if raise_on_failure:
                        raise RulesExtractionError("Extracted rule value is not numeric") from exc
                    val = 0.0

                rules.append({
                    "id": str(uuid.uuid4()),
                    "document_id": document_id,
                    "file_key": file_key,
                    "chunk_id": chunk_id,
                    "subject": attrs.get("subject", "N/A"),
                    "parameter": attrs.get("parameter", "N/A"),
                    "operator": attrs.get("operator", "N/A"),
                    "value": val,
                    "unit": attrs.get("unit", "N/A"),
                    "condition": attrs.get("condition", None)
                })
            return rules

        except Exception as e:
            logger.error(f"[EXTRACTOR] Error processing rules extraction result: {e}", exc_info=True)
            if raise_on_failure:
                raise RulesExtractionError(
                    f"Failed to process rules extraction result: {e}"
                ) from e
            return []

