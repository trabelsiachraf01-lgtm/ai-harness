import base64

import httpx

from harness.config import LLMConfig
from harness.tools.base import ToolError

PROMPT = ("Transcribe this document verbatim as Markdown. Keep headings, lists and tables. "
          "Output only the transcription, nothing else.")


class MistralOcr:
    """Scanned PDF pages -> Markdown, through OpenRouter's `file-parser` plugin (Mistral OCR) with the
    same API key as the chat. The plugin hands the parsed pages to the model and the response carries
    only the model's reply, so the model is asked to transcribe them."""

    def __init__(self, config: LLMConfig, http: httpx.Client | None = None, max_output_tokens: int = 12_000):
        self.config = config
        self.max_output_tokens = max_output_tokens
        self._http = http or httpx.Client(
            base_url=config.base_url, timeout=config.timeout,
            headers={"Authorization": f"Bearer {config.api_key}", "X-Title": "ai-harness"})

    def transcribe(self, pdf: bytes) -> tuple[str, float]:
        """Returns the Markdown and what the call cost in dollars."""
        data_url = "data:application/pdf;base64," + base64.b64encode(pdf).decode()
        payload = {
            "model": self.config.model,
            "input": [{"role": "user", "content": [
                {"type": "input_text", "text": PROMPT},
                {"type": "input_file", "filename": "pages.pdf", "file_data": data_url}]}],
            "plugins": [{"id": "file-parser", "pdf": {"engine": "mistral-ocr"}}],
            "reasoning": {"effort": "low"},
            "max_output_tokens": self.max_output_tokens,
        }
        try:
            r = self._http.post("/responses", json=payload)
        except httpx.HTTPError as e:
            raise ToolError(f"OCR request failed: {e}") from e
        if r.status_code >= 400:
            raise ToolError(f"OCR request failed: HTTP {r.status_code}: {r.text[:300]}")
        body = r.json()
        if body.get("status") != "completed":  # e.g. the transcription hit max_output_tokens
            raise ToolError("OCR output was cut off; retry with a later start_page so fewer pages are read at once")
        text = "".join(part.get("text", "") for item in body["output"] if item["type"] == "message"
                       for part in item["content"])
        return text.strip(), (body.get("usage") or {}).get("cost") or 0.0
