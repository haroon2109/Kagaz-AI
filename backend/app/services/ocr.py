import os
import logging
from typing import Dict, Any

from app.core.config import settings
from app.services.ai_provider import ai_provider
from app.services.text_ocr import text_ocr_service

logger = logging.getLogger(__name__)

SCHEMA_HINT = """{
  "student_name": "string or empty",
  "roll_no": "string or empty",
  "extracted_items": [
    {
      "question_no": "1",
      "question_text": "e.g. 24 + 17",
      "student_answer": "answer written by student",
      "correct_answer": "mathematically correct answer",
      "confidence": 0.95
    }
  ]
}"""

PROMPT = """
You are an advanced document intelligence system analyzing a student's handwritten math worksheet.
1. Transcribe the handwritten text from this document accurately.
2. Extract the student's name and roll number if present.
3. For each distinct math problem (e.g., column addition, subtraction), extract it as a separate item.
4. The `question_text` should be the mathematical expression (e.g., "24 + 17" or "27 - 14").
5. The `student_answer` should be the result written below the line (e.g., "31" or "13").
6. Solve the mathematical expression and provide the mathematically `correct_answer`.

If no text or problems are visible, return an empty array for extracted_items. Do not make up facts or use placeholder data.
"""

# Used by the backup path: a CPU text OCR engine already read the page, so this
# prompt only structures text into JSON. It must never invent missing answers.
TEXT_PROMPT = """
The text below was read from a student's math worksheet by a CPU OCR engine.
It may contain OCR mistakes and the lines may be out of order.
1. Extract the student's name and roll number if present.
2. For each distinct math problem, extract it as a separate item.
3. `question_text` is the math expression (e.g. "24 + 17" or "27 - 14").
4. `student_answer` is the answer written by the student. If the text does not
   show an answer, leave this empty. Never guess it.
5. `correct_answer` is the mathematically correct result.
6. Set `confidence` between 0 and 1, lower when the OCR text looks unclear.

If no problems are visible, return an empty array for extracted_items.
"""


class OCRService:
    """
    Vision-based worksheet extraction running entirely on free/open models.
    Uses the unified AI provider: Ollama vision model locally, Groq fallback.
    """

    def __init__(self):
        self.configured = True

    def process_worksheet(self, image_path: str) -> Dict[str, Any]:
        """
        Core entrypoint: reads raw image bytes and extracts structured Q&A.
        Raises if no AI engine is reachable.
        """
        if not os.path.exists(image_path):
            raise ValueError(f"[OCR] Image file not found: {image_path}")

        # Verify sandbox confinement to prevent path traversal
        base_upload_dir = os.path.abspath(settings.UPLOAD_DIR)
        image_abs_path = os.path.abspath(image_path)
        if not (image_abs_path.startswith(base_upload_dir + os.sep) or image_abs_path == base_upload_dir):
            raise ValueError("Unauthorized path traversal detected in image processing")

        # Reject a broken/truncated upload here with a clear message. Otherwise
        # every engine fails on it and the teacher sees a misleading
        # "no AI engine available" error.
        try:
            from PIL import Image

            with Image.open(image_abs_path) as img:
                img.verify()
        except Exception as e:
            raise ValueError(f"[OCR] The uploaded image is broken or incomplete. Scan it again. ({e})")

        # Vision requests need a longer window — local models can take a while on CPU
        try:
            raw = ai_provider.chat(
                system_prompt="You are a precise document intelligence engine. Respond with only raw JSON.",
                user_prompt=PROMPT,
                image_path=image_abs_path,
                schema_hint=SCHEMA_HINT,
                temperature=0.1,
                timeout=settings.AI_VISION_TIMEOUT_SECONDS,
            )
            logger.info(f"[OCR] Raw model response: {raw[:500]}")
            parsed = ai_provider.extract_json(raw)
            # An empty {} or a reply without the item list is a failed read, not a
            # blank page — a blank page still returns "extracted_items": [].
            if not isinstance(parsed, dict) or not isinstance(parsed.get("extracted_items"), list):
                raise ValueError("[OCR] Model returned unexpected JSON structure")
            engine = ai_provider.last_engine
        except Exception as e:
            # Backup reader: classic CPU text OCR (PaddleOCR models) + a text
            # model that structures the text. No GPU and no network needed for
            # the text reading step.
            if not settings.LOCAL_OCR_ENABLED:
                raise
            logger.warning(f"[OCR] Vision engine failed ({e}); using the CPU text OCR backup")
            parsed, engine = self._backup_extract(image_abs_path)

        # Clean fallback defaults
        if not parsed.get("student_name"):
            parsed["student_name"] = "Unknown Student"
        if not parsed.get("roll_no"):
            parsed["roll_no"] = "N/A"

        parsed.setdefault("extracted_items", [])
        items = parsed["extracted_items"]
        parsed["ocr_engine"] = engine  # transparency: which engine read the page
        logger.info(f"[OCR] Extracted {len(items)} items via {engine}")
        return parsed

    def _backup_extract(self, image_path: str):
        """
        CPU fallback: read text lines with the PaddleOCR models, then let a text
        model turn the lines into the worksheet JSON. Returns (parsed, engine).
        """
        lines, text_engine = text_ocr_service.extract_lines(image_path)
        text = "\n".join(line["text"] for line in lines).strip()
        if not text:
            raise ValueError(
                "[OCR] The backup reader found no text on this page. "
                "Scan again in better light, or check the Gemini key."
            )
        logger.info(f"[OCR] Backup reader {text_engine} read {len(lines)} lines")

        raw = ai_provider.chat(
            system_prompt="You are a precise document intelligence engine. Respond with only raw JSON.",
            user_prompt=f"{TEXT_PROMPT}\n\nOCR TEXT:\n---\n{text}\n---",
            schema_hint=SCHEMA_HINT,
            temperature=0.1,
            timeout=settings.AI_TIMEOUT_SECONDS,
        )
        logger.info(f"[OCR] Backup structuring response: {raw[:500]}")
        parsed = ai_provider.extract_json(raw)
        if not isinstance(parsed, dict):
            raise ValueError("[OCR] Backup engine returned unexpected JSON structure")
        return parsed, f"{text_engine}+{ai_provider.last_engine}"


ocr_service = OCRService()
