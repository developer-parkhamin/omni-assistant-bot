from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, TypeVar

from google import genai
from pydantic import BaseModel
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.config import get_settings
from app.database.models import GeminiApiUsage
from app.database.session import AsyncSessionLocal

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

# Rough USD cost per 1M tokens for daily cost estimation (Feature #36)
MODEL_COST_PER_1M = {
    "gemini-4-hydrogen": (0.15, 0.60),
    "gemini-4-neon": (0.50, 2.00),
    "gemini-3.5-transcribe": (0.10, 0.30),
}


class GeminiService:
    """Async-safe wrapper around google-genai Interactions API with retry & usage tracking."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._client: genai.Client | None = None

    @property
    def client(self) -> genai.Client:
        if self._client is None:
            if not self.settings.gemini_api_key:
                raise RuntimeError("GEMINI_API_KEY is not configured in .env")
            self._client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options={"timeout": 15_000},
            )
        return self._client

    def _create_interaction_sync(self, **kwargs: Any) -> Any:
        primary_model = kwargs.get("model") or self.settings.gemini_model_fast
        fallback_models = [
            primary_model,
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-4-hydrogen",
        ]
        # Deduplicate while preserving order
        candidates = list(dict.fromkeys(fallback_models))
        last_exc: Exception | None = None
        for idx, model_name in enumerate(candidates):
            try:
                call_kwargs = {**kwargs, "model": model_name}
                return self.client.interactions.create(**call_kwargs)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.warning(
                    "Gemini call failed on model=%s (attempt %d/%d): %s",
                    model_name,
                    idx + 1,
                    len(candidates),
                    exc,
                )
        assert last_exc is not None
        raise last_exc

    async def generate_with_search(self, prompt: str, *, system_instruction: str | None = None) -> str:
        """Use Gemini Google Search grounding, gracefully falling back to standard generation on 429/503."""
        target_model = self.settings.gemini_model_fast
        kwargs: dict[str, Any] = {
            "model": target_model,
            "input": prompt,
            "tools": [{"type": "google_search"}],
            "store": False,
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction
        try:
            interaction = await asyncio.to_thread(self._create_interaction_sync, **kwargs)
            await self._log_usage(target_model, interaction)
            return (interaction.output_text or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Google Search grounding unavailable (%s); falling back to standard text.", exc)
            return await self.generate_text(prompt, system_instruction=system_instruction)

    async def _log_usage(self, model: str, interaction: Any) -> None:
        try:
            usage = getattr(interaction, "usage", None)
            in_tok = int(getattr(usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(usage, "output_tokens", 0) or 0)
            in_rate, out_rate = MODEL_COST_PER_1M.get(model, (0.20, 0.80))
            cost = (in_tok / 1_000_000) * in_rate + (out_tok / 1_000_000) * out_rate
            async with AsyncSessionLocal() as session:
                session.add(
                    GeminiApiUsage(
                        model=model,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        estimated_cost_usd=cost,
                    )
                )
                await session.commit()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Usage log skipped: %s", exc)

    async def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        model: str | None = None,
        store: bool = False,
    ) -> str:
        target_model = model or self.settings.gemini_model_fast
        kwargs: dict[str, Any] = {
            "model": target_model,
            "input": prompt,
            "store": store,
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction

        interaction = await asyncio.to_thread(self._create_interaction_sync, **kwargs)
        await self._log_usage(target_model, interaction)
        return (interaction.output_text or "").strip()

    async def generate_structured(
        self,
        prompt: str | list[dict[str, Any]],
        schema_cls: type[T],
        *,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> T:
        target_model = model or self.settings.gemini_model_fast
        kwargs: dict[str, Any] = {
            "model": target_model,
            "input": prompt,
            "store": False,
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": schema_cls.model_json_schema(),
            },
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction

        interaction = await asyncio.to_thread(self._create_interaction_sync, **kwargs)
        await self._log_usage(target_model, interaction)
        return schema_cls.model_validate_json(interaction.output_text)

    async def analyze_image_structured(
        self,
        image_bytes: bytes,
        mime_type: str,
        prompt: str,
        schema_cls: type[T],
    ) -> T:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        multimodal_input = [
            {"type": "image", "mime_type": mime_type, "data": b64},
            {"type": "text", "text": prompt},
        ]
        return await self.generate_structured(
            multimodal_input,
            schema_cls,
            model=self.settings.gemini_model_vision,
        )

    async def analyze_image_text(
        self,
        image_bytes: bytes,
        mime_type: str,
        prompt: str,
    ) -> str:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        target_model = self.settings.gemini_model_vision
        interaction = await asyncio.to_thread(
            self._create_interaction_sync,
            model=target_model,
            input=[
                {"type": "image", "mime_type": mime_type, "data": b64},
                {"type": "text", "text": prompt},
            ],
            store=False,
        )
        await self._log_usage(target_model, interaction)
        return (interaction.output_text or "").strip()

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        """Feature #18: Transcribe voice note using gemini-3.5-transcribe."""
        b64 = base64.b64encode(audio_bytes).decode("utf-8")
        target_model = self.settings.gemini_model_stt
        interaction = await asyncio.to_thread(
            self._create_interaction_sync,
            model=target_model,
            input=[
                {"type": "audio", "mime_type": mime_type, "data": b64},
                {"type": "text", "text": "음성을 정확하게 받아쓰고 핵심 내용을 3줄로 요약하세요."},
            ],
            store=False,
        )
        await self._log_usage(target_model, interaction)
        return (interaction.output_text or "").strip()

    async def analyze_document_bytes(
        self,
        doc_bytes: bytes,
        mime_type: str,
        question: str,
    ) -> str:
        """Feature #45: PDF/Document Q&A and summary."""
        b64 = base64.b64encode(doc_bytes).decode("utf-8")
        target_model = self.settings.gemini_model_fast
        interaction = await asyncio.to_thread(
            self._create_interaction_sync,
            model=target_model,
            input=[
                {"type": "document", "mime_type": mime_type, "data": b64},
                {"type": "text", "text": question},
            ],
            store=False,
        )
        await self._log_usage(target_model, interaction)
        return (interaction.output_text or "").strip()


gemini_service = GeminiService()
