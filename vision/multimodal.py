"""Optional multimodal provider routed through FRIDAY's shared API manager."""

from __future__ import annotations

from typing import Any

from config.models import MODEL_FLASH


class MultimodalVision:
    """Use managed Gemini failover for explicit image-captioning/VQA requests."""

    def __init__(self, model: str = MODEL_FLASH):
        self.model = model
        self.error: str | None = None

    def ask(self, frame: Any, question: str = "Describe this image in detail.") -> str:
        if frame is None:
            return "Multimodal provider unavailable."
        try:
            import cv2
            from google.genai import types
            from api_keys import generate_with_retry

            ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if not ok:
                return "Could not encode the camera frame."
            response = generate_with_retry(
                model=self.model,
                contents=[
                    types.Part.from_bytes(data=encoded.tobytes(), mime_type="image/jpeg"),
                    question,
                ],
            )
            self.error = None
            return (response.text or "No visual answer returned.").strip()
        except Exception as exc:
            from api_keys import safe_error_message
            self.error = f"Multimodal inference failed: {safe_error_message(exc)}"
            return self.error
