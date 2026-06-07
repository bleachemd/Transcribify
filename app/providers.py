import abc
import asyncio
import json
import logging

import aiohttp

from app.config import settings

log = logging.getLogger(__name__)


async def _request_with_retry(session, method, url, max_retries=2, **kwargs):
    """makes http request, retrying up to max_retries times on 5xx or timeout"""
    for attempt in range(max_retries + 1):
        is_last = attempt == max_retries
        try:
            async with session.request(method, url, **kwargs) as resp:
                status_code = resp.status
                body = await resp.read()
                if status_code >= 500 and not is_last:
                    log.warning(f"got {status_code} from {url}, retrying (attempt {attempt + 1})...")
                    await asyncio.sleep(1.5**attempt)
                    continue
                return status_code, body
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as exc:
            if not is_last:
                log.warning(f"network error calling {url}: {exc}, retrying (attempt {attempt + 1})...")
                await asyncio.sleep(1.5**attempt)
            else:
                raise
    raise RuntimeError("unreachable")  # safety net — should never be hit


# --- abstract interfaces ---


class transcription_provider(abc.ABC):
    @abc.abstractmethod
    async def transcribe(self, audio_bytes: bytes, filename: str) -> str:
        """returns transcribed text from audio bytes"""
        ...


class llm_provider(abc.ABC):
    @abc.abstractmethod
    async def generate_report(self, transcript: str) -> dict:
        """returns structured json report built from the transcript"""
        ...


# --- groq whisper ---


class groq_whisper_provider(transcription_provider):
    url = "https://api.groq.com/openai/v1/audio/transcriptions"

    async def transcribe(self, audio_bytes: bytes, filename: str) -> str:
        timeout = aiohttp.ClientTimeout(total=120)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            form = aiohttp.FormData()
            form.add_field(
                "file", audio_bytes, filename=filename, content_type="audio/mpeg"
            )
            form.add_field("model", "whisper-large-v3")

            headers = {"Authorization": f"Bearer {settings.groq_api_key}"}
            status_code, body = await _request_with_retry(
                session, "POST", self.url, headers=headers, data=form
            )

        if status_code != 200:
            raise ValueError(f"groq returned {status_code}: {body.decode()[:300]}")

        try:
            result = json.loads(body)
            return result["text"]
        except (json.JSONDecodeError, KeyError) as exc:
            raise ValueError(f"unexpected groq response format: {exc}")


# --- openrouter llm ---


class openrouter_llm_provider(llm_provider):
    url = "https://openrouter.ai/api/v1/chat/completions"
    model = "google/gemma-4-31b-it:free"

    async def generate_report(self, transcript: str) -> dict:
        prompt = (
            "analyze the following transcript and return a json object with these fields:\n"
            "- summary: short summary (2-3 sentences)\n"
            "- key_points: list of the main points (strings)\n"
            "- topics: list of topics discussed\n"
            "- sentiment: overall sentiment — one of: positive, neutral, negative\n\n"
            f"transcript:\n{transcript}\n\n"
            "return only valid json. no markdown, no extra text."
        )

        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {settings.openrouter_api_key}",
            "Content-Type": "application/json",
        }

        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            status_code, body = await _request_with_retry(
                session, "POST", self.url, headers=headers, json=payload
            )

        if status_code != 200:
            raise ValueError(f"openrouter returned {status_code}: {body.decode()[:300]}")

        try:
            result = json.loads(body)
            content = result["choices"][0]["message"]["content"]
            return json.loads(content)
        except (json.JSONDecodeError, KeyError, IndexError) as exc:
            raw = body.decode()[:300]
            raise ValueError(f"invalid json from llm: {exc}. raw response: {raw}")
