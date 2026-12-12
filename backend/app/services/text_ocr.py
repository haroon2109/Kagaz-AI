"""
Classic CPU text OCR — the backup reader for image parsing.

It reads text with the PaddleOCR PP-OCR models. Two ways to run those models:

  1. `paddleocr` package — needs `paddlepaddle`. There is no paddlepaddle build
     for Python 3.14 yet, so this import fails on new Pythons.
  2. `rapidocr-onnxruntime` — the SAME PP-OCR models on ONNX Runtime. Pure CPU,
     no GPU, ~20 MB of packages. This is the working path today.

The first engine that imports wins, so the same code runs on old and new Python.
Output is plain lines: (text, confidence). Structuring into JSON is the caller's
job (see ocr.py fallback), because a text model is much cheaper on CPU than a
vision model.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class TextOCRService:
    """Lazy CPU text OCR. Loads the model only on first use (slow first call)."""

    def __init__(self):
        self._engine: Optional[str] = None
        self._reader: Any = None
        self._tried = False

    # ── Engine loading ─────────────────────────────────────────────────────

    def _load(self) -> bool:
        """Try PaddleOCR first, then RapidOCR. Returns True if a reader is ready."""
        if self._tried:
            return self._reader is not None
        self._tried = True

        # 1. Real PaddleOCR — only works where paddlepaddle is installable.
        try:
            from paddleocr import PaddleOCR  # type: ignore

            self._reader = PaddleOCR(use_angle_cls=True, lang="en", show_log=False)
            self._engine = "paddleocr"
            logger.info("[OCR] Backup text engine: paddleocr")
            return True
        except Exception as e:
            logger.info(f"[OCR] paddleocr not usable ({e}); trying rapidocr")

        # 2. RapidOCR — same PP-OCR models, ONNX Runtime, CPU-first.
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            self._reader = RapidOCR()
            self._engine = "rapidocr(pp-ocr models)"
            logger.info("[OCR] Backup text engine: rapidocr (PP-OCR models on ONNX)")
            return True
        except Exception as e:
            logger.warning(f"[OCR] No local text OCR engine available: {e}")
            return False

    @property
    def available(self) -> bool:
        return self._load()

    @property
    def engine_name(self) -> str:
        return self._engine or "none"

    # ── Inference ──────────────────────────────────────────────────────────

    def extract_lines(self, image_path: str) -> Tuple[List[Dict[str, Any]], str]:
        """
        Read text lines from an image. Returns (lines, engine_name).
        Each line: {"text": str, "confidence": float}.
        Raises RuntimeError when no engine is installed.
        """
        if not self._load():
            raise RuntimeError(
                "No local text OCR engine. Install one with: "
                "pip install rapidocr-onnxruntime"
            )

        if self._engine == "paddleocr":
            return self._run_paddle(image_path), self.engine_name
        return self._run_rapid(image_path), self.engine_name

    def _run_rapid(self, image_path: str) -> List[Dict[str, Any]]:
        # RapidOCR returns (results, timings); results is [[box, text, score], ...]
        result, _ = self._reader(image_path)
        lines: List[Dict[str, Any]] = []
        for row in result or []:
            try:
                box, text, score = row[0], row[1], row[2]
                if not text or not str(text).strip():
                    continue
                lines.append({"text": str(text).strip(), "confidence": float(score)})
            except (IndexError, TypeError, ValueError):
                continue
        return lines

    def _run_paddle(self, image_path: str) -> List[Dict[str, Any]]:
        # PaddleOCR v2: ocr() -> [[ [box, (text, score)], ... ]]
        # PaddleOCR v3: predict() -> list of dicts with "rec_texts"/"rec_scores"
        raw = None
        if hasattr(self._reader, "predict"):
            try:
                raw = self._reader.predict(image_path)
            except Exception:
                raw = None
        if raw is None:
            raw = self._reader.ocr(image_path, cls=True)

        lines: List[Dict[str, Any]] = []
        if isinstance(raw, list) and raw and isinstance(raw[0], dict):
            for page in raw:
                texts = page.get("rec_texts") or []
                scores = page.get("rec_scores") or []
                for i, text in enumerate(texts):
                    if text and str(text).strip():
                        score = float(scores[i]) if i < len(scores) else 0.0
                        lines.append({"text": str(text).strip(), "confidence": score})
            return lines

        for page in raw or []:
            for item in page or []:
                try:
                    text, score = item[1][0], item[1][1]
                    if text and str(text).strip():
                        lines.append({"text": str(text).strip(), "confidence": float(score)})
                except (IndexError, TypeError, ValueError):
                    continue
        return lines


text_ocr_service = TextOCRService()
