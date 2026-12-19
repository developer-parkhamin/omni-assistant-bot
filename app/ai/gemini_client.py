from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, TypeVar
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup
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

    async def _fetch_free_web_snippets(self, query: str, max_items: int = 6) -> str:
        """Fast, free live web search via DuckDuckGo Lite (0.5s, zero Gemini grounding quota)."""
        url = f"https://lite.duckduckgo.com/lite/?q={quote_plus(query)}"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            snippets = [td.get_text(" ", strip=True) for td in soup.select("td.result-snippet")][:max_items]
            titles = [a.get_text(" ", strip=True) for a in soup.select("a.result-link")][:max_items]
            lines = []
            for i in range(max(len(titles), len(snippets))):
                t = titles[i] if i < len(titles) else ""
                s = snippets[i] if i < len(snippets) else ""
                if t or s:
                    lines.append(f"- {t}: {s}")
            return "\n".join(lines)[:3000]
        except Exception as exc:  # noqa: BLE001
            logger.debug("Free web snippet fetch skipped: %s", exc)
            return ""

    async def generate_with_search(self, prompt: str, *, system_instruction: str | None = None) -> str:
        """Fetch live web snippets for free (~0.5s, no 429 grounding limit) and synthesize with Gemini."""
        # Extract concise search query from first line of prompt
        first_line = prompt.strip().splitlines()[0][:120]
        snippets = await self._fetch_free_web_snippets(first_line)
        enriched_prompt = (
            f"{prompt}\n\n"
            + (f"[실시간 웹 검색 결과 참고]\n{snippets}\n\n" if snippets else "")
            + "위 정보를 바탕으로 구체적인 수치와 핵심 내용을 한국어로 간결하게 정리하세요 (마크다운 ** 금지)."
        )
        return await self.generate_text(enriched_prompt, system_instruction=system_instruction)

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

    async def generate_image_bytes(self, prompt: str, aspect_ratio: str = "1:1") -> bytes:
        """Generate an image via Gemini Nano Banana image models."""
        for img_model in ("gemini-3.1-flash-lite-image", "gemini-nano-banana-2.1"):
            try:
                interaction = await asyncio.to_thread(
                    self.client.interactions.create,
                    model=img_model,
                    input=prompt,
                    response_modalities=["image"],
                    response_format={"type": "image", "aspect_ratio": aspect_ratio},
                    store=False,
                )
                if getattr(interaction, "output_image", None) and interaction.output_image.data:
                    return base64.b64decode(interaction.output_image.data)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Image gen failed on %s: %s", img_model, exc)
        raise RuntimeError("이미지 생성 모델 호출에 실패했습니다.")

    async def generate_tts_bytes(self, text: str) -> bytes:
        """Generate speech audio (WAV) via Gemini 3.8 Flash Lite TTS."""
        interaction = await asyncio.to_thread(
            self.client.interactions.create,
            model="gemini-3.8-flash-lite-tts",
            input=text,
            response_modalities=["audio"],
            store=False,
        )
        if getattr(interaction, "output_audio", None) and interaction.output_audio.data:
            return base64.b64decode(interaction.output_audio.data)
        raise RuntimeError("음성 생성(TTS) 모델 호출에 실패했습니다.")


gemini_service = GeminiService()


def format_gemini_error_ko(exc: Exception) -> str:
    """Translate Gemini API errors into clear, human-friendly Korean explanations."""
    raw = str(exc).lower()
    if "429" in raw or "resource_exhausted" in raw or "rate" in raw or "quota" in raw:
        if any(k in raw for k in ("per day", "daily", "rpd", "day", "billing", "exceeded your current quota")):
            return (
                "🚫 [Gemini 일일/전체 한도 초과]\n"
                "무료 API 일일 사용량(RPD) 또는 할당량을 모두 사용했습니다.\n"
                "내일 자동 초기화되거나, Google AI Studio에서 새 API 키/결제를 연결하시면 바로 다시 됩니다."
            )
        return (
            "⏳ [Gemini 분당 요청 제한(RPM) 초과]\n"
            "짧은 시간에 요청이 몰려 잠깐 제한에 걸렸습니다.\n"
            "30초~1분만 기다렸다가 다시 보내주시면 바로 정상 응답합니다!"
        )
    if "503" in raw or "500" in raw or "unavailable" in raw or "overloaded" in raw:
        return (
            "☁️ [Google Gemini 서버 일시 혼잡(503)]\n"
            "구글 AI 서버가 잠깐 바쁜 상태입니다. 10초 뒤 다시 보내주세요!"
        )
    if "401" in raw or "403" in raw or "api key" in raw or "permission" in raw:
        return (
            "🔑 [Gemini API 키 인증 오류]\n"
            "API 키가 잘못되었거나 권한이 없습니다. Railway의 GEMINI_API_KEY를 확인해 주세요."
        )
    if "timeout" in raw or "timed out" in raw:
        return (
            "⏱️ [AI 응답 시간 초과]\n"
            "네트워크/AI 응답이 지연되었습니다. 한 번 더 보내주시면 바로 처리해 드릴게요!"
        )
    return f"⚠️ [AI 처리 중 일시적 오류]\n잠시 후 다시 시도해 주세요. ({type(exc).__name__})"
