"""
Background grading pipeline for Kagaz AI.

This module provides two execution modes:
  1. FastAPI BackgroundTasks (no Redis/Celery needed) — used by default.
  2. Celery task wrapper — available for future scale-out, wraps the same core logic.
"""

import os
import re
import uuid
import asyncio
import logging
import traceback
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.worksheet import Worksheet, WorksheetItem
from app.models.student import Student
from app.services.ocr import ocr_service
from app.services.llm import llm_service
from app.services import evidence as ev  # deterministic numeric grading guardrails

logger = logging.getLogger(__name__)

# Concurrency throttle to prevent database pool starvation and LLM rate limits
grading_semaphore = asyncio.Semaphore(2)

# ---------------------------------------------------------------------------
# Core pipeline functions (used by both BackgroundTasks and Celery)
# ---------------------------------------------------------------------------

def _resolve_image_path(image_url: str) -> str:
    """
    Converts a stored image_url (which may be an absolute URL like /uploads/xxx.jpg
    or a bare filename) into a local filesystem path that the OCR service can read.
    Validates that the path is within the safe sandbox directory to prevent traversal.
    """
    base_upload_dir = os.path.abspath(settings.UPLOAD_DIR)
    resolved_path = None

    # Case 1: already a local absolute path
    if os.path.isabs(image_url) and os.path.exists(image_url):
        resolved_path = os.path.abspath(image_url)

    # Case 2: URL-style path like /uploads/abc.jpg → strip the mount prefix and
    # resolve inside UPLOAD_DIR. /uploads/* is exactly what storage_service
    # returns, so joining its basename handles both relative ("uploads") and
    # absolute ("/var/data/uploads") UPLOAD_DIR locations.
    elif image_url.startswith("/"):
        candidate = os.path.abspath(
            os.path.join(settings.UPLOAD_DIR, os.path.basename(image_url))
        )
        if os.path.exists(candidate):
            resolved_path = candidate

    # Case 3: bare filename
    else:
        candidate = os.path.abspath(os.path.join(settings.UPLOAD_DIR, os.path.basename(image_url)))
        if os.path.exists(candidate):
            resolved_path = candidate

    if resolved_path:
        # Verify sandbox confinement
        if resolved_path.startswith(base_upload_dir + os.sep) or resolved_path == base_upload_dir:
            return resolved_path

    fallback = os.path.abspath(os.path.join(settings.UPLOAD_DIR, os.path.basename(image_url)))

    # R2 fallback: after an ephemeral-disk restart (Render free tier) the local
    # file is gone — rehydrate it from the R2 mirror so OCR can proceed.
    if not os.path.exists(fallback):
        try:
            from app.services import r2
            if r2.download_to(os.path.basename(image_url), fallback):
                return fallback
        except Exception:
            pass

    return fallback


async def run_ocr_and_stage(worksheet_id: str):
    """
    Phase 1 — OCR extraction.
    
    Called as a FastAPI BackgroundTask immediately after worksheet creation.
    Extracts student answers via the vision model (ocr_service), creates
    WorksheetItem DB rows,
    and advances the worksheet to 'ocr_complete' for teacher review.
    """
    async with grading_semaphore:
        db: Session = SessionLocal()
        try:
            worksheet = db.query(Worksheet).filter(Worksheet.id == worksheet_id).first()
            if not worksheet:
                logger.error(f"[Grading] Worksheet {worksheet_id} not found — aborting OCR.")
                return

            # Resolve the physical image path
            image_path = _resolve_image_path(worksheet.image_url or "")

            # Run OCR (local Ollama vision model, cloud fallback) in a threadpool
            # to prevent event loop blocking
            logger.info(f"[Grading] Invoking ocr_service.process_worksheet for {image_path}")
            ocr_result = await asyncio.to_thread(ocr_service.process_worksheet, image_path)
            logger.info(f"[Grading] Received OCR result from service: {ocr_result}")

            extracted_items = ocr_result.get("extracted_items", [])
            # NOTE: student answers are stored EXACTLY as OCR read them. We never
            # silently rewrite a child's words before display or analysis — if OCR
            # misread, the teacher corrects it in review (human-in-the-loop).
            logger.info(f"[Grading] Extracted items list: {extracted_items}")
            detected_name = ocr_result.get("student_name", "")
            detected_roll = ocr_result.get("roll_no", "N/A")

            # ── Cascade-safe delete of stale items from a prior OCR run ──────────
            items_to_delete = db.query(WorksheetItem).filter(WorksheetItem.worksheet_id == worksheet_id).all()
            for item in items_to_delete:
                db.delete(item)

            # ── Persist extracted Q&A as WorksheetItems and Pre-Grade ───────────
            for item in extracted_items:
                if not isinstance(item, dict):
                    continue
                
                q_text = str(item.get("question_text") or "")
                s_ans = str(item.get("student_answer") or "")
                c_ans = str(item.get("correct_answer") or "")
                q_no = str(item.get("question_no", "?"))
                
                is_correct = "pending"
                if q_text and s_ans and c_ans:
                    # 0. Exact numeric guardrail (deterministic): if both sides are
                    #    numbers, grade ONLY on numeric equality. Never let semantic
                    #    similarity or an LLM call '35' equal to '53'.
                    numeric_grade = ev.grade_numeric(c_ans, s_ans)
                    if numeric_grade is not None:
                        is_correct = numeric_grade
                    elif re.search(r"\d", c_ans) and re.search(r"\d", s_ans):
                        # 0b. Multi-number answers (oral number recognition:
                        #    "17, 42, 85") — deterministic ordered comparison.
                        is_correct = (
                            "correct" if ev.number_sequences_match(c_ans, s_ans) else "incorrect"
                        )
                    elif ev.looks_non_numeric(c_ans):
                        # 1. Non-numeric answers. Short word answers (spelling,
                        #    sight words) are graded EXACTLY — spelling accuracy is
                        #    the competency being assessed. Only longer answers
                        #    (sentences, comprehension) may use similarity + LLM.
                        if len(s_ans.split()) <= 2:
                            is_correct = (
                                "correct"
                                if s_ans.strip().lower() == c_ans.strip().lower()
                                else "incorrect"
                            )
                        else:
                            sts_score = await llm_service.compute_semantic_similarity(expected=c_ans, student=s_ans)
                            if sts_score >= 0.85:
                                is_correct = "correct"
                            else:
                                # 2. Split & Blind Evaluation (Dual-Engine Verifier)
                                score_card = await llm_service.evaluate_single_answer(
                                    question=q_text,
                                    expected=c_ans,
                                    student=s_ans
                                )
                                is_correct = score_card.get("overridden_grade", "incorrect") if isinstance(score_card, dict) else "incorrect"
                    else:
                        # Expected is numeric but student's answer didn't parse as a
                        # number → cannot be equal: mark incorrect without an LLM.
                        is_correct = "incorrect"
                
                db_item = WorksheetItem(
                    id=str(uuid.uuid4()),
                    worksheet_id=worksheet_id,
                    question_no=q_no,
                    question_text=q_text,
                    student_answer=s_ans,
                    correct_answer=c_ans,
                    confidence=item.get("confidence"),
                    is_correct=is_correct,
                )
                db.add(db_item)

            # ── Auto-detect student from OCR header if not already set ───────────
            if detected_name and detected_name != "Unknown Student" and not worksheet.student_id:
                student = db.query(Student).filter(
                    Student.name == detected_name,
                    Student.teacher_id == worksheet.teacher_id,
                ).first()

                if not student:
                    student = Student(
                        id=str(uuid.uuid4()),
                        name=detected_name,
                        roll_no=detected_roll,
                        teacher_id=worksheet.teacher_id,
                    )
                    db.add(student)
                    db.flush()  # get student.id without committing yet

                worksheet.student_id = student.id

            # ── Advance status ────────────────────────────────────────────────────
            worksheet.status = "ocr_complete" if extracted_items else "failed"
            db.commit()

            # ── Learning evidence engine (deterministic, no LLM) ─────────────────
            # For assessment-linked scans, map responses to competencies right
            # away so the Understand screen has data. Re-run after corrections.
            if worksheet.status == "ocr_complete":
                try:
                    from app.services import pipeline as learning_pipeline

                    analysis = learning_pipeline.analyze_worksheet(db, worksheet)
                    db.commit()
                    if analysis:
                        logger.info(
                            f"[Grading] Evidence analysis complete for {worksheet_id}: "
                            f"tier_hint={analysis.get('tier_hint')} "
                            f"patterns={len(analysis.get('patterns', []))}"
                        )
                except Exception as ev_err:
                    logger.warning(f"[Grading] Evidence analysis skipped for {worksheet_id}: {ev_err}")
                    db.rollback()

            logger.info(
                f"[Grading] OCR complete for {worksheet_id}. "
                f"Extracted {len(extracted_items)} items. Status → {worksheet.status}"
            )

        except Exception as e:
            logger.error(f"[Grading] OCR pipeline crashed for {worksheet_id}: {e}")
            try:
                db.rollback()
                worksheet = db.query(Worksheet).filter(Worksheet.id == worksheet_id).first()
                if worksheet:
                    worksheet.status = "failed"
                    worksheet.ai_feedback = {"error": str(e), "traceback": traceback.format_exc()}
                    db.commit()
            except Exception as inner_e:
                logger.error(f"[Grading] Failed to mark status as failed: {inner_e}")
        finally:
            db.close()


async def run_llm_grading_logic(db: Session, worksheet: Worksheet):
    """
    Shared helper to calculate scores, run LLM analysis and update status/feedback.
    """
    items = worksheet.items

    # Compute score from teacher markings
    correct_count = sum(1 for it in items if it.is_correct == "correct")
    total_count = len(items)
    worksheet.final_score = (correct_count / total_count * 100) if total_count > 0 else 0.0

    # Build questions payload for LLM
    questions_data = [
        {
            "question_no": it.question_no,
            "question_text": it.question_text or "",
            "student_answer": it.student_answer or "",
            "correct_answer": it.correct_answer or "",
            "is_correct": it.is_correct,
        }
        for it in items
    ]

    student_name = worksheet.student.name if (worksheet.student and worksheet.student.name) else "Student"

    feedback = await llm_service.analyze_results(student_name, questions_data)

    worksheet.ai_feedback = feedback
    worksheet.status = "completed"
    db.commit()

    # Re-run the deterministic evidence engine — teacher may have corrected
    # OCR answers, so competency evidence must reflect the corrected data.
    try:
        from app.services import pipeline as learning_pipeline

        learning_pipeline.analyze_worksheet(db, worksheet)
        db.commit()
    except Exception as ev_err:
        logger.warning(f"[Grading] Evidence re-analysis skipped for {worksheet.id}: {ev_err}")
        db.rollback()

    return worksheet


async def run_llm_grading(worksheet_id: str):
    """
    Phase 2 — LLM analysis.

    Called when the teacher clicks 'Grade Now' after reviewing OCR output and
    marking correct/incorrect toggles. Runs LLM analysis and saves ai_feedback.
    """
    async with grading_semaphore:
        db: Session = SessionLocal()
        try:
            worksheet = db.query(Worksheet).filter(Worksheet.id == worksheet_id).first()
            if not worksheet:
                logger.error(f"[Grading] Worksheet {worksheet_id} not found — aborting LLM.")
                return

            await run_llm_grading_logic(db, worksheet)
            logger.info(
                f"[Grading] LLM grading complete for {worksheet_id}. "
                f"Score: {worksheet.final_score:.1f}%"
            )

        except Exception as e:
            logger.error(f"[Grading] LLM grading crashed for {worksheet_id}: {e}")
            try:
                db.rollback()
                worksheet = db.query(Worksheet).filter(Worksheet.id == worksheet_id).first()
                if worksheet:
                    worksheet.status = "failed"
                    db.commit()
            except Exception as db_err:
                logger.critical(f"[Grading] Failed to update worksheet status to failed for {worksheet_id}: {db_err}")
        finally:
            db.close()

