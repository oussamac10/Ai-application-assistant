"""Unit tests for unified flat-PDF extraction and continual schema learning loop."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

import fitz
import pytest
from sqlalchemy import text

import app.main  # noqa: F401
from app.database.session import SessionLocal
from app.documents.service import SourceDocumentService
from app.field_detection.providers.base import DetectedFieldCandidate
from app.field_detection.providers.mock import MockFieldDetectionProvider
from app.field_detection.service import FieldDetectionService
from app.forms.learning_models import LearnedFormPattern
from app.forms.pdf_field_extractor import extract_fields_from_pdf_bytes
from app.sessions.repositories import SessionRepository
from app.translation.base import (
    TranslationRequest,
    TranslationResponse,
    TranslationUsage,
)
from app.translation.service import clear_translation_cache


@pytest.fixture(autouse=True)
def clean_db() -> Generator[None, None, None]:
    clear_translation_cache()
    db = SessionLocal()
    try:
        db.execute(text("TRUNCATE TABLE source_documents CASCADE"))
        db.execute(text("TRUNCATE TABLE form_templates CASCADE"))
        db.execute(text("TRUNCATE TABLE form_sessions CASCADE"))
        db.execute(text("TRUNCATE TABLE learned_form_patterns CASCADE"))
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()
    yield
    clear_translation_cache()


def _draw_four_line_box(
    page: fitz.Page, x0: float, y0: float, x1: float, y1: float
) -> None:
    """Draws a closed rectangle as 4 consecutive line segments in one compound path."""
    shape = page.new_shape()
    shape.draw_line((x0, y0), (x1, y0))
    shape.draw_line((x0, y1), (x1, y1))
    shape.draw_line((x0, y0), (x0, y1))
    shape.draw_line((x1, y0), (x1, y1))
    shape.finish(color=(0, 0, 0), fill=None, width=0.8)
    shape.commit()


def _build_flattened_municipal_pdf() -> bytes:
    """Create a flattened PDF (zero AcroForm widgets) with:
    - Non-colon label 'Aktenzeichen der Behörde' above a compound 4-line rectangle
    - Non-colon label 'Berufliche Tätigkeit' above a horizontal vector underline
    - Non-colon label 'Familienstand' with drawn vector checkbox squares ([_])
    - A 2-row vector grid table ('2 Haushaltsangehörige') with columns and intra-row checkboxes
    """
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    # 1. Non-colon label + compound 4-line box (not in KEY_PATTERNS, no colon/asterisk)
    page.insert_text((50, 82), "Aktenzeichen der Behörde", fontsize=10)
    _draw_four_line_box(page, 50, 88, 185, 108)

    # 2. Non-colon label + vector underline (not in KEY_PATTERNS, no colon/asterisk)
    page.insert_text((300, 82), "Berufliche Tätigkeit", fontsize=10)
    page.draw_line((300, 106), (435, 106), color=(0, 0, 0), width=1.0)

    # 3. Drawn vector checkboxes for choice group: Familienstand
    page.insert_text((50, 145), "Familienstand", fontsize=10)
    for opt_lbl, x_pos in [("ledig", 55), ("verheiratet", 140), ("geschieden", 240)]:
        _draw_four_line_box(page, x_pos, 155, x_pos + 11, 166)
        page.insert_text((x_pos + 15, 164), opt_lbl, fontsize=9)

    # 4. Flattened vector grid table (2 data rows, 4 columns, intra-row vector checkboxes)
    page.insert_text((50, 220), "2 Haushaltsangehörige", fontsize=10)
    x_cols = [50, 210, 310, 420, 545]
    y_rows = [235, 258, 286, 314]
    for y in y_rows:
        page.draw_line((x_cols[0], y), (x_cols[-1], y))
    for x in x_cols:
        page.draw_line((x, y_rows[0]), (x, y_rows[-1]))

    headers = [
        ("Name, Vorname", 54),
        ("Geburtsdatum", 214),
        ("Staatsangehörigkeit", 314),
        ("eigenes Einkommen", 424),
    ]
    for h_text, hx in headers:
        page.insert_text((hx, 250), h_text, fontsize=8)

    for row_idx in range(1, 3):
        ry0 = y_rows[row_idx]
        for inc_lbl, ix in [("ja", 430), ("nein", 480)]:
            _draw_four_line_box(page, ix, ry0 + 8, ix + 10, ry0 + 18)
            page.insert_text((ix + 14, ry0 + 17), inc_lbl, fontsize=8)

    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def test_extract_fields_from_flattened_pdf_unifies_geometric_candidates() -> None:
    """Verifies that `extract_fields_from_pdf_bytes` on a flattened PDF (no AcroForm
    widgets) extracts compound 4-line boxes, vector underlines, drawn checkboxes,
    non-colon labels, and multi-row table cells and structures them properly."""
    pdf_bytes = _build_flattened_municipal_pdf()
    fields = extract_fields_from_pdf_bytes(pdf_bytes)

    # 1. Compound 4-line box with non-colon non-KEY_PATTERNS label
    akten = next(
        (f for f in fields if "aktenzeichen" in f["label"].lower()),
        None,
    )
    assert akten is not None
    assert akten["field_type"] == "string"
    assert akten["bbox"][0] == pytest.approx(50.0, abs=3.0)
    assert akten["bbox"][2] == pytest.approx(185.0, abs=3.0)

    # 2. Vector underline with non-colon non-KEY_PATTERNS label
    beruf = next(
        (f for f in fields if "berufliche" in f["label"].lower()),
        None,
    )
    assert beruf is not None
    assert beruf["field_type"] == "string"
    assert beruf["bbox"][0] == pytest.approx(300.0, abs=3.0)
    assert beruf["bbox"][2] == pytest.approx(435.0, abs=3.0)
    assert (beruf["bbox"][3] - beruf["bbox"][1]) >= 10.0

    # 3. Drawn vector checkbox choice group: Familienstand
    fam = next(
        (f for f in fields if "familienstand" in f["label"].lower()),
        None,
    )
    assert fam is not None
    assert fam["field_type"] in ("single_choice", "multiple_choice")
    opt_values = [
        o["value"] if isinstance(o, dict) else str(o) for o in fam.get("options", [])
    ]
    assert opt_values == ["ledig", "verheiratet", "geschieden"]
    assert len(fam.get("option_boxes") or []) == 3

    # 4. Flattened vector grid table structured per row
    table_fields = [f for f in fields if isinstance(f.get("table"), dict)]
    row1 = [f for f in table_fields if f["table"]["row_index"] == 1]
    row2 = [f for f in table_fields if f["table"]["row_index"] == 2]
    assert len(row1) == 4
    assert len(row2) == 4
    assert row1[0]["table"]["row_role"] == "applicant"
    assert row2[0]["table"]["row_role"] == "member"

    row1_nat = next(f for f in row1 if "staatsangeh" in f["label"].lower())
    row2_nat = next(f for f in row2 if "staatsangeh" in f["label"].lower())
    assert row1_nat["field_type"] == "country"
    assert row1_nat["question_key"] == "personal.nationality"
    assert row2_nat["question_key"] is None

    row1_inc = next(f for f in row1 if "einkommen" in f["label"].lower())
    assert row1_inc["field_type"] == "single_choice"
    assert len(row1_inc.get("option_boxes") or []) == 2


class _CountingTranslationProvider:
    """Deterministic test translation provider that counts calls per text."""

    provider_name = "counting-translator"

    def __init__(self, detected_source: str = "de") -> None:
        self.calls = 0
        self.translated_texts: list[str] = []
        self._detected_source = detected_source

    async def translate_batch(self, request: TranslationRequest) -> TranslationResponse:
        self.calls += 1
        self.translated_texts.extend(item.text for item in request.items)
        return TranslationResponse(
            translations_by_id={item.id: f"[EN] {item.text}" for item in request.items},
            usage=TranslationUsage(
                provider_name=self.provider_name,
                target_language=request.target_language,
                request_count=1,
                translated_character_count=sum(len(i.text) for i in request.items),
                status_class="2xx",
                detected_source_languages=(self._detected_source,)
                * max(len(request.items), 1),
                source_language_is_detected=True,
            ),
        )

    async def health_check(self) -> bool:
        return True


def _upload_test_pdf(tmp_path: Path, name: str) -> tuple[Any, Any, str]:
    pdf_bytes = _build_flattened_municipal_pdf()
    pdf_path = tmp_path / name
    pdf_path.write_bytes(pdf_bytes)

    db = SessionLocal()
    doc, token = SourceDocumentService(db).upload_and_analyze(
        filename=name,
        content_type="application/pdf",
        file_chunks=[pdf_bytes],
        privacy_accepted=True,
        user_language="en",
        output_language="de",
    )
    doc.detected_source_language = "de"
    db.commit()
    return db, doc, token


@pytest.mark.asyncio
async def test_edited_detected_field_records_global_pattern_and_enriches_next_document(
    tmp_path: Path,
) -> None:
    """Verifies that editing a detected field (`review_status='edited'`) and creating
    a session records a global Zero-PII `LearnedFormPattern`, and a subsequent
    document with that label automatically inherits the learned `field_type`,
    `question_key`, `options`, and translations without redundant AI translation."""
    db, doc1, token1 = _upload_test_pdf(tmp_path, "doc1.pdf")
    try:
        # Document 1 has two fields: one string field that the user edits into a
        # country field with a nationality label, and one choice field that is edited.
        cand_nat = DetectedFieldCandidate(
            candidate_key="c-nat",
            page_number=1,
            label="Staatsangehörigkeit des Hauptantragstellers",
            normalized_name="staatsangehoerigkeit_hauptantragsteller",
            field_type="text",
            confidence=0.75,
            source="native",
        )
        cand_choice = DetectedFieldCandidate(
            candidate_key="c-emp",
            page_number=1,
            label="Erwerbsstatus im Haushalt",
            normalized_name="erwerbsstatus_haushalt",
            field_type="radio",
            confidence=0.80,
            source="native",
            options=("Vollzeit", "Teilzeit", "Selbstständig"),
        )
        translator1 = _CountingTranslationProvider(detected_source="de")
        service1 = FieldDetectionService(
            db,
            provider=MockFieldDetectionProvider(candidates=[cand_nat, cand_choice]),
            translation_provider=translator1,
        )
        result1 = service1.request_detection(doc1.public_id, token1)

        # User edits both fields in the dynamic review flow -> review_status becomes "edited"
        service1.update_field(
            doc1.public_id,
            token1,
            result1.fields[0].public_id,
            label="Staatsangehörigkeit des Hauptantragstellers",
            field_type="date",
            review_status="edited",
        )
        service1.update_field(
            doc1.public_id,
            token1,
            result1.fields[1].public_id,
            label="Erwerbsstatus im Haushalt",
            review_status="edited",
        )
        db.refresh(result1)
        assert result1.fields[0].review_status == "edited"
        assert result1.fields[1].review_status == "edited"

        session1, _ = await service1.create_session_from_confirmed_fields(
            doc1.public_id,
            token1,
            user_language="en",
            output_language="de",
        )
        assert session1.status == "session_created"
        assert translator1.calls == 1

        # Verify global Zero-PII LearnedFormPattern rows were recorded
        patterns = (
            db.query(LearnedFormPattern)
            .filter(LearnedFormPattern.scope == "global")
            .all()
        )
        assert len(patterns) == 2
        nat_pattern = next(
            p for p in patterns if "staatsangehorigkeit" in p.normalized_signature
        )
        choice_pattern = next(p for p in patterns if p.pattern_type == "choice_group")
        assert nat_pattern.canonical_field_type == "date"
        assert nat_pattern.canonical_question_key == "personal.nationality"
        assert (nat_pattern.translations_json or {}).get("en", {}).get(
            "label"
        ) == "[EN] Staatsangehörigkeit des Hauptantragstellers"
        assert choice_pattern.canonical_field_type == "single_choice"
        assert len(choice_pattern.canonical_options_json or []) == 3
    finally:
        db.close()

    # Clear in-memory translation cache so Document 2 must rely on LearnedFormPattern
    clear_translation_cache()

    # Document 2 arrives with the same labels (and a Jaccard >= 0.75 variant),
    # initially detected as plain "text" with no options or question_key!
    db2, doc2, token2 = _upload_test_pdf(tmp_path, "doc2.pdf")
    try:
        cand2_nat = DetectedFieldCandidate(
            candidate_key="c2-nat",
            page_number=1,
            label="Staatsangehörigkeit des Hauptantragstellers",
            normalized_name="field_1",
            field_type="text",
            confidence=0.92,
            source="native",
        )
        cand2_choice = DetectedFieldCandidate(
            candidate_key="c2-emp",
            page_number=1,
            label="Erwerbsstatus im Haushalt",
            normalized_name="field_2",
            field_type="text",
            confidence=0.92,
            source="native",
        )
        translator2 = _CountingTranslationProvider(detected_source="de")
        service2 = FieldDetectionService(
            db2,
            provider=MockFieldDetectionProvider(candidates=[cand2_nat, cand2_choice]),
            translation_provider=translator2,
        )
        service2.request_detection(doc2.public_id, token2)
        session2, _ = await service2.create_session_from_confirmed_fields(
            doc2.public_id,
            token2,
            user_language="en",
            output_language="de",
            include_auto_usable=True,
        )

        # Learned translations were applied from LearnedFormPattern -> 0 AI translator calls!
        assert translator2.calls == 0

        stored2 = SessionRepository(db2).get_session_by_public_id(session2.public_id)
        assert stored2 is not None
        f_nat = next(f for f in stored2.version.fields if f.key == "field_1")
        f_choice = next(f for f in stored2.version.fields if f.key == "field_2")

        # Inherited field_type, question_key, and translations on field 1
        assert f_nat.field_type == "date"
        assert f_nat.question_key == "personal.nationality"
        nat_tr = {t.language: t.label for t in f_nat.translations}
        assert nat_tr["en"] == "[EN] Staatsangehörigkeit des Hauptantragstellers"

        # Inherited single_choice field_type, options, and translations on field 2
        assert f_choice.field_type == "single_choice"
        assert [o.value for o in f_choice.options] == [
            "Vollzeit",
            "Teilzeit",
            "Selbstständig",
        ]
        choice_tr = {t.language: t.label for t in f_choice.translations}
        assert choice_tr["en"] == "[EN] Erwerbsstatus im Haushalt"
        opt0_tr = {t.language: t.label for t in f_choice.options[0].translations}
        assert opt0_tr["en"] == "[EN] Vollzeit"
    finally:
        db2.close()


def test_hybrid_two_page_pdf_extracts_acroform_page1_and_flat_layout_page2() -> None:
    """Verifies that a hybrid multi-page PDF (Page 1 has AcroForm widgets,
    Page 2 has 0 widgets and only flat vector boxes/underlines) extracts
    fields from BOTH pages without skipping Page 2."""
    doc = fitz.open()

    # Page 1: Interactive AcroForm widget
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((50, 82), "Vorname", fontsize=10)
    w = fitz.Widget()
    w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    w.field_name = "txt_vorname"
    w.rect = fitz.Rect(50, 88, 220, 108)
    p1.add_widget(w)

    # Page 2: Flat vector layout (0 AcroForm widgets, compound 4-line box + underline)
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((50, 82), "Aktenzeichen der Behörde", fontsize=10)
    _draw_four_line_box(p2, 50, 88, 185, 108)
    p2.insert_text((300, 82), "Berufliche Tätigkeit", fontsize=10)
    p2.draw_line((300, 106), (435, 106), color=(0, 0, 0), width=1.0)

    pdf_bytes = doc.tobytes()
    doc.close()

    fields = extract_fields_from_pdf_bytes(pdf_bytes)
    p1_fields = [f for f in fields if f.get("page") == 1]
    p2_fields = [f for f in fields if f.get("page") == 2]

    assert len(p1_fields) == 1
    assert "vorname" in p1_fields[0]["label"].lower()
    assert len(p2_fields) >= 2
    p2_labels = [f["label"].lower() for f in p2_fields]
    assert any("aktenzeichen" in lbl for lbl in p2_labels)
    assert any("berufliche" in lbl for lbl in p2_labels)


def test_cross_tenant_update_and_delete_field_returns_404() -> None:
    """Verifies that an organization editor in Org B cannot mutate, delete, or
    reorder a `field_id` belonging to Org A (`404 Not Found`)."""
    from fastapi import HTTPException

    from app.auth.models import User
    from app.forms.organization_service import OrganizationFormService
    from app.forms.schemas import FieldCreate, FieldUpdate
    from app.organizations.services import OrganizationService

    db = SessionLocal()
    try:
        db.execute(text("TRUNCATE TABLE organizations CASCADE"))
        db.execute(text("TRUNCATE TABLE users CASCADE"))
        db.commit()

        user_a = User(
            email="admin-org-a@example.com",
            normalized_email="admin-org-a@example.com",
            password_hash="hashed",
        )
        user_b = User(
            email="admin-org-b@example.com",
            normalized_email="admin-org-b@example.com",
            password_hash="hashed",
        )
        db.add_all([user_a, user_b])
        db.commit()
        db.refresh(user_a)
        db.refresh(user_b)

        org_svc = OrganizationService(db)
        org_svc.ensure_default_organization(user_a)
        org_svc.ensure_default_organization(user_b)

        form_svc = OrganizationFormService(db)
        pdf_bytes = _build_flattened_municipal_pdf()
        review_a = form_svc.upload_and_ingest_form(
            user=user_a,
            pdf_bytes=pdf_bytes,
            filename="org_a.pdf",
            name="Org A Form",
            auto_extract=False,
        )
        field_a = form_svc.add_field(
            user_a,
            review_a.template_id,
            FieldCreate(
                key="secret_field",
                field_type="string",
                label="Org A Field",
            ),
        )

        review_b = form_svc.upload_and_ingest_form(
            user=user_b,
            pdf_bytes=pdf_bytes,
            filename="org_b.pdf",
            name="Org B Form",
            auto_extract=False,
        )

        # Org B tries to update Org A's field_id under Org B's template_id -> 404
        with pytest.raises(HTTPException) as exc_update:
            form_svc.update_field(
                user_b,
                review_b.template_id,
                field_a.id,
                FieldUpdate(key="hijacked_key"),
            )
        assert exc_update.value.status_code == 404

        # Org B tries to delete Org A's field_id under Org B's template_id -> 404
        with pytest.raises(HTTPException) as exc_delete:
            form_svc.delete_field(
                user_b,
                review_b.template_id,
                field_a.id,
            )
        assert exc_delete.value.status_code == 404

        # Org B tries to reorder Org A's field_id under Org B's template_id -> 404
        with pytest.raises(HTTPException) as exc_reorder:
            form_svc.reorder_fields(
                user_b,
                review_b.template_id,
                [field_a.id],
            )
        assert exc_reorder.value.status_code == 404
    finally:
        db.close()
