import logging
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.ai.errors import AIProviderMalformedResponseError, AIProviderValidationError
from app.ai.mock_provider import AIProvider, MockAIProvider
from app.ai.schemas import ExtractionRequest, ExtractionResult
from app.ai.text_translation import translate_text
from app.answers.consistency import evaluate_consistency_warnings
from app.answers.errors import FieldProblem, SummaryNotConfirmableError
from app.answers.explanations import (
    build_submission_checklist,
    resolve_field_explanation,
)
from app.answers.models import FormAnswer
from app.answers.normalization.context import (
    apply_currency_context,
    format_boolean_output,
    format_money_output,
    is_proper_noun_field,
)
from app.answers.normalization.countries import normalize_country_value
from app.answers.normalization.normalization import normalize_value
from app.answers.repositories import AnswerRepository
from app.answers.signatures import (
    SignatureValidationError,
    digital_signature_required,
    parse_signature,
    signature_requirement_from_field,
)
from app.answers.states import (
    ANSWERED,
    INVALID,
    PENDING_MANUAL_SIGNATURE,
    REQUIRED,
    SKIPPED,
    UNANSWERED,
    UNREACHED,
    answer_state,
    field_requiredness,
    is_declaration,
    is_skippable,
)
from app.answers.validation.validation import validate_value
from app.core.config import settings
from app.forms.models import FormField
from app.forms.repositories import FormRepository
from app.pdf.dynamic_overlay import (
    extract_table_context_for_page,
    get_all_field_boxes_for_session,
    get_field_location_for_session,
    render_session_page_preview_png,
)
from app.questions.resolver import QuestionResolver
from app.sessions.services import (
    ResourceNotFoundError,
    SessionService,
    StateConflictError,
    ValidationError,
)
from app.translation.backfill import backfill_language
from app.translation.errors import TranslationError
from app.translation.factory import (
    build_fallback_translation_provider,
    build_translation_provider,
)
from app.translation.service import translate_texts

logger = logging.getLogger(__name__)


def _source_label(field: FormField) -> str:
    """The field's label in the form's own language.

    Deliberately the *source* label, not the translated one: currency words
    and proper-noun keywords are matched against the wording the document
    actually used, which is stable, rather than against a translation that
    varies with the interface language.
    """
    version = getattr(field, "version", None)
    source_language = getattr(version, "source_language", None)
    translations = list(getattr(field, "translations", []) or [])
    if source_language:
        for translation in translations:
            if translation.language == source_language and translation.label:
                return str(translation.label)
    return str(translations[0].label) if translations else ""


# Choice fields are rendered by the frontend as a <select>/checkbox group
# bound directly to each option's canonical value — the submitted answer is
# already the exact canonical value(s), never free text needing AI
# interpretation. Per the "deterministic validation over AI" domain rule,
# these are validated deterministically against the field's own configured
# options and never routed through the AI provider: an AI call would need
# the option set repeated in its prompt context (which submit_answer never
# populated) just to reproduce a membership check plain code already does
# reliably, and — for a dynamically detected field with no other AI-visible
# description of its options — could not answer at all.
_DETERMINISTIC_CHOICE_TYPES = ("single_choice", "multiple_choice", "choice")
_DETERMINISTIC_BYPASS_TYPES = (
    "email",
    "phone",
    "iban",
    "date",
    "integer",
    "decimal",
    "number",
)
_STRICT_FORMAT_BYPASS_TYPES = ("email", "phone", "iban")
_IBAN_CLEAN_RE = re.compile(r"[\s\-]+")
_IBAN_FORMAT_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")
_NATURAL_LANGUAGE_WORD_RE = re.compile(
    r"[A-Za-z\u00C0-\u024F\u0400-\u04FF\u0600-\u06FF]{2,}"
)


def _normalize_iban_value(raw_iban: str) -> str:
    return _IBAN_CLEAN_RE.sub("", raw_iban.strip().upper())


def _is_valid_iban_value(raw_iban: str) -> bool:
    compact = _normalize_iban_value(raw_iban)
    if not _IBAN_FORMAT_RE.match(compact):
        return False
    rearranged = compact[4:] + compact[:4]
    digits = "".join(str(ord(ch) - 55) if "A" <= ch <= "Z" else ch for ch in rearranged)
    try:
        return int(digits) % 97 == 1
    except ValueError:
        return False


def _contains_natural_language_words(text: str) -> bool:
    return bool(_NATURAL_LANGUAGE_WORD_RE.search(text))


# Why an answered value cannot be accepted, by field type. A stable code the
# frontend can translate — never a sentence, and never the value itself.
_INVALID_REASON_BY_TYPE: dict[str, str] = {
    "date": "invalid_date",
    "email": "invalid_email",
    "phone": "invalid_phone",
    "number": "invalid_number",
    "integer": "invalid_number",
    "decimal": "invalid_number",
    "money": "invalid_currency",
    "currency": "invalid_currency",
    "country": "invalid_country",
    "iban": "invalid_iban",
    "boolean": "invalid_boolean",
    "choice": "invalid_choice",
    "single_choice": "invalid_choice",
    "multiple_choice": "invalid_choice",
}


def _invalid_reason(field: FormField, answer: FormAnswer) -> str:
    """The stable reason code for an answer that failed."""
    if answer.requires_clarification:
        return "needs_clarification"
    return _INVALID_REASON_BY_TYPE.get(field.field_type, "invalid_value")


class AnswerService:
    def __init__(
        self,
        db: Session,
        ai_provider: AIProvider | None = None,
        current_user_id: str | None = None,
    ):
        self.db = db
        self.repo = AnswerRepository(db)
        self.form_repo = FormRepository(db)
        self.session_service = SessionService(db)
        self.ai_provider: AIProvider = (
            ai_provider if ai_provider is not None else MockAIProvider()
        )
        self.resolver = QuestionResolver(db, self.ai_provider)
        # Resolved from the auth cookie, never trusted from the client body
        # — every session lookup below authorizes against this (or, for
        # anonymous callers, the ownership token) via SessionService.
        self.current_user_id = current_user_id

    def get_progress(self, session: Any) -> dict[str, int]:
        """Progress through the questions the user is actually asked.

        Counted over *answerable* fields, not required ones. Since
        requiredness became evidence-based (Phase 15), a form that marks
        nothing mandatory has zero required fields — and progress read
        "Question 1 of 0 (100%)" before the user had answered anything.
        Completion still checks required fields; only the progress the user
        sees counts every question.
        """
        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            return {
                "confirmedRequiredFields": 0,
                "totalRequiredFields": 0,
                "totalQuestions": 0,
                "answeredQuestions": 0,
                "percentage": 0,
            }

        required_field_ids = {
            f.id for f in version.fields if field_requiredness(f) == REQUIRED
        }
        total_required = len(required_field_ids)

        # Progress the *user* sees is measured over every question they are
        # asked. `totalRequiredFields` keeps its own meaning for completion
        # checks; since requiredness became evidence-based (Phase 15) a form
        # that marks nothing mandatory has zero of them, and the progress bar
        # read "Question 1 of 0 (100%)" before a single answer.
        total_questions = len(version.fields)
        answers = self.repo.get_answers_for_session(session.id)
        # A deliberately skipped question is *dealt with* as far as progress is
        # concerned: the user made a decision about it and must not be shown
        # as having work left on it.
        confirmed_ids = {
            a.field_id for a in answers if a.status in ("confirmed", "skipped")
        }
        answered_questions = sum(1 for f in version.fields if f.id in confirmed_ids)

        if total_required == 0:
            return {
                "confirmedRequiredFields": 0,
                "totalRequiredFields": 0,
                "totalQuestions": total_questions,
                "answeredQuestions": answered_questions,
                "percentage": (
                    int((answered_questions / total_questions) * 100)
                    if total_questions
                    else 100
                ),
            }

        confirmed_required = sum(
            1
            for a in answers
            if a.field_id in required_field_ids and a.status == "confirmed"
        )

        percentage = (
            int((answered_questions / total_questions) * 100) if total_questions else 0
        )
        return {
            "confirmedRequiredFields": confirmed_required,
            "totalRequiredFields": total_required,
            "totalQuestions": total_questions,
            "answeredQuestions": answered_questions,
            "percentage": percentage,
        }

    async def _get_translated_field(
        self, field: FormField, user_lang: str, source_lang: str, output_lang: str
    ) -> dict[str, Any]:
        # Build dictionary of static translations
        static_translations = {}
        for t in field.translations:
            static_translations[t.language] = {
                "label": t.label,
                "help_text": t.help_text,
                "placeholder": t.placeholder,
            }

        use_azure_batch = (
            settings.TRANSLATION_PROVIDER == "azure"
            and bool(settings.AZURE_TRANSLATOR_ENABLED)
            and bool(settings.AZURE_TRANSLATOR_API_KEY)
        )
        batch_map: dict[str, str] = {}
        if use_azure_batch and user_lang != source_lang:
            texts_to_translate: list[str] = []
            source_static = static_translations.get(source_lang) or next(
                (s for s in static_translations.values() if s and s.get("label")),
                None,
            )
            missing_label_text = (
                str(source_static["label"])
                if (
                    user_lang not in static_translations
                    and source_static
                    and source_static.get("label")
                )
                else None
            )
            if missing_label_text:
                texts_to_translate.append(missing_label_text)

            if field.options:
                for opt in field.options:
                    opt_trans = {ot.language: ot for ot in opt.translations}
                    if user_lang in opt_trans:
                        continue
                    source_ot = opt_trans.get(source_lang) or (
                        opt.translations[0] if opt.translations else None
                    )
                    if source_ot and source_ot.label:
                        texts_to_translate.append(source_ot.label)

            if texts_to_translate:
                translation_provider = build_translation_provider(
                    settings.TRANSLATION_PROVIDER, self.ai_provider
                )
                fallback_provider = build_fallback_translation_provider(
                    settings.TRANSLATION_FALLBACK_PROVIDER, self.ai_provider
                )
                batch_map = await translate_texts(
                    texts_to_translate,
                    target_language=user_lang,
                    provider=translation_provider,
                    fallback_provider=fallback_provider,
                    source_language=source_lang,
                )
                if missing_label_text and source_static is not None:
                    static_translations[user_lang] = {
                        "label": batch_map.get(missing_label_text, missing_label_text),
                        "help_text": source_static.get("help_text"),
                        "placeholder": source_static.get("placeholder"),
                    }

        resolved = await self.resolver.resolve_question(
            question_key=field.question_key,
            field_type=field.field_type,
            user_language=user_lang,
            source_language=source_lang,
            output_language=output_lang,
            field_configuration=field.configuration,
            static_translations=static_translations,
            allow_pending=True,
        )

        label = resolved.text
        help_text = resolved.help_text
        placeholder = resolved.placeholder

        # Translate options. The stable `value` is never touched — only
        # the display label. If no translation exists yet for user_lang,
        # translate the best available label via AI rather than silently
        # showing it in whatever language happens to be stored (the same
        # "manually selected forms must not assume form_language ==
        # user_language" guarantee as the question text above).
        translated_options = []
        if field.options:
            for opt in field.options:
                opt_trans = {ot.language: ot for ot in opt.translations}
                ot = opt_trans.get(user_lang)
                if ot:
                    translated_options.append({"value": opt.value, "label": ot.label})
                    continue

                source_ot = opt_trans.get(source_lang) or (
                    opt.translations[0] if opt.translations else None
                )
                if source_ot and source_ot.label:
                    if use_azure_batch and source_ot.label in batch_map:
                        translated_options.append(
                            {"value": opt.value, "label": batch_map[source_ot.label]}
                        )
                    else:
                        translation = await translate_text(
                            self.ai_provider, source_ot.label, source_lang, user_lang
                        )
                        translated_options.append(
                            {"value": opt.value, "label": translation.translated_text}
                        )
                else:
                    translated_options.append({"value": opt.value, "label": opt.value})

        return {
            "id": field.id,
            "key": field.key,
            "field_type": field.field_type,
            "required": field.required,
            # Three states, so the frontend can show "Required", "Optional",
            # or — when the document said nothing — no label at all.
            "requiredness": field_requiredness(field),
            # Electronic signing is never mandatory, whatever the document
            # says about needing a signature.
            "signature_requirement": (
                signature_requirement_from_field(field)
                if field.field_type == "signature"
                else None
            ),
            "digital_signature_required": digital_signature_required(),
            "position": field.position,
            "label": label,
            "help_text": help_text,
            "placeholder": placeholder,
            "options": translated_options if field.options else None,
            "field_explanation": resolve_field_explanation(field, label, user_lang),
        }

    async def get_current_field(
        self,
        session_id: str,
        raw_token: str | None,
        focus_field_id: str | None = None,
    ) -> dict[str, Any]:
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        version = self.form_repo.get_version(session.form_version_id)
        if not version or not version.fields:
            raise ResourceNotFoundError("No fields found for this form version.")

        answers = {a.field_id: a for a in self.repo.get_answers_for_session(session.id)}

        def still_open(field: FormField) -> bool:
            ans = answers.get(field.id)
            # A skipped question is dealt with: the user decided about it and
            # must not be dragged back to it.
            return ans is None or ans.status not in ("confirmed", "skipped")

        fields_by_pos = {f.position: f for f in version.fields}
        focused = (
            next((f for f in version.fields if f.id == focus_field_id), None)
            if focus_field_id
            else None
        )
        stored = fields_by_pos.get(session.current_field_position)

        # Explicit row/field navigation via rows_overview takes precedence; otherwise
        # the stored position wins whenever it still needs attention.
        if focused is not None:
            current_field = focused
        elif stored is not None and still_open(stored):
            current_field = stored
        else:
            # Otherwise resume at the first question that still needs an
            # answer, mandatory ones first.
            first_required_open: FormField | None = next(
                (
                    f
                    for f in version.fields
                    if field_requiredness(f) == REQUIRED and still_open(f)
                ),
                None,
            )
            current_field = first_required_open or stored or version.fields[0]

        # Update session position
        session.current_field_position = current_field.position
        self.db.commit()

        # Build response
        ans = answers.get(current_field.id)
        field_data = await self._get_translated_field(
            current_field,
            session.user_language,
            session.source_language,
            session.output_language,
        )
        field_data["current_answer_id"] = ans.id if ans else None
        field_data["current_answer_status"] = ans.status if ans else None
        field_data["original_answer"] = ans.original_answer if ans else None
        field_data["normalized_value"] = ans.normalized_value if ans else None
        field_data["output_value"] = ans.output_value if ans else None
        field_data["all_field_keys"] = [
            f.key for f in sorted(version.fields, key=lambda f: f.position)
        ]
        field_data["progress"] = self.get_progress(session)
        self._attach_location_metadata(field_data, session, current_field)
        field_data["table_row"] = await self._build_table_row_context(
            session=session,
            version=version,
            current_field=current_field,
            answers=answers,
        )

        return field_data

    async def _build_table_row_context(
        self,
        *,
        session: Any,
        version: Any,
        current_field: FormField,
        answers: dict[str, FormAnswer],
    ) -> dict[str, Any] | None:
        """Group repeated table row cells into a row context (explicit table metadata first, then key pattern or geometry)."""
        import re

        table_key: str = ""
        table_title: str = ""
        table_description: str | None = None
        row_label: str | None = None
        row_index: int = 1
        total_rows: int = 1
        row_bounding_box: dict[str, float] | None = None
        column_headers: dict[str, str] = {}
        row_fields: list[FormField] = []
        rows_by_index: dict[int, list[FormField]] = {}
        row_labels_by_index: dict[int, str | None] = {}

        # Priority 0: Explicit configuration["table"] metadata set by PDF extractor or Review Studio
        cur_cfg = current_field.configuration or {}
        cur_table = cur_cfg.get("table") if isinstance(cur_cfg, dict) else None
        if (
            isinstance(cur_table, dict)
            and cur_table.get("table_key")
            and cur_table.get("row_index") is not None
        ):
            table_key = str(cur_table["table_key"])
            row_index = int(cur_table["row_index"])
            table_title = str(
                cur_table.get("table_title")
                or table_key.replace("_", " ").strip().title()
            )
            table_description = (
                str(cur_table["table_description"])
                if cur_table.get("table_description")
                else None
            )
            row_label = (
                str(cur_table["row_label"]) if cur_table.get("row_label") else None
            )
            for f in sorted(version.fields, key=lambda item: item.position):
                fc = f.configuration or {}
                ft = fc.get("table") if isinstance(fc, dict) else None
                if (
                    isinstance(ft, dict)
                    and str(ft.get("table_key") or "") == table_key
                    and ft.get("row_index") is not None
                ):
                    r_idx = int(ft["row_index"])
                    rows_by_index.setdefault(r_idx, []).append(f)
                    if r_idx not in row_labels_by_index and ft.get("row_label"):
                        row_labels_by_index[r_idx] = str(ft["row_label"])
                    if ft.get("column_header"):
                        column_headers[f.key] = str(ft["column_header"])

            for r_list in rows_by_index.values():
                r_list.sort(
                    key=lambda item: (
                        int(
                            (item.configuration or {})
                            .get("table", {})
                            .get("col_index", item.position)
                        ),
                        item.position,
                    )
                )
            row_fields = rows_by_index.get(row_index, [])
            if row_fields:
                total_rows = max(
                    int(cur_table.get("total_rows") or 0), len(rows_by_index), 1
                )
                bboxes: list[dict[str, Any]] = []
                for f in row_fields:
                    raw_bbox = (f.configuration or {}).get("bbox")
                    if isinstance(raw_bbox, dict):
                        bboxes.append(raw_bbox)
                if bboxes:
                    min_x = min(float(b["x"]) for b in bboxes)
                    min_y = min(float(b["y"]) for b in bboxes)
                    max_r = max(float(b["x"]) + float(b["width"]) for b in bboxes)
                    max_b = max(float(b["y"]) + float(b["height"]) for b in bboxes)
                    row_bounding_box = {
                        "page": int(bboxes[0].get("page", 1)),
                        "x": min_x,
                        "y": min_y,
                        "width": max_r - min_x,
                        "height": max_b - min_y,
                    }

        # Priority 1: {table}_{row}_{col} naming convention
        if not row_fields:
            match = re.match(
                r"^(?P<table>.+?)_(?P<row>\d+)_(?P<col>.+)$", current_field.key
            )
            if match:
                table_key = match.group("table")
                row_index = int(match.group("row"))
                table_pattern = re.compile(rf"^{re.escape(table_key)}_(\d+)_.+$")

                for f in sorted(version.fields, key=lambda item: item.position):
                    m = table_pattern.match(f.key)
                    if m:
                        r_idx = int(m.group(1))
                        rows_by_index.setdefault(r_idx, []).append(f)

                candidate_row = rows_by_index.get(row_index, [])
                if len(candidate_row) >= 2:
                    row_fields = candidate_row
                    table_title = table_key.replace("_", " ").strip().title()
                    total_rows = max(len(rows_by_index), 1)
                else:
                    rows_by_index = {}

        # Priority 2: Geometric PDF grid fallback
        if not row_fields:
            geo = self._detect_geometric_table_row(
                session=session,
                version=version,
                current_field=current_field,
            )
            if geo is None:
                return None
            (
                table_key,
                table_title,
                table_description,
                row_label,
                row_index,
                total_rows,
                row_fields,
                column_headers,
                row_bounding_box,
            ) = geo

        texts_to_translate: list[str] = list(column_headers.values())
        if table_title and not table_title.startswith("Table (Page "):
            texts_to_translate.append(table_title)
        if table_description:
            texts_to_translate.append(table_description)
        if row_label:
            texts_to_translate.append(row_label)
        for rl in row_labels_by_index.values():
            if rl:
                texts_to_translate.append(rl)

        translated_map: dict[str, str] = {}
        if (
            texts_to_translate
            and session.user_language
            and session.source_language
            and session.user_language != session.source_language
        ):
            try:
                translated_map = await translate_texts(
                    texts=list(dict.fromkeys(texts_to_translate)),
                    target_language=session.user_language,
                    provider=build_translation_provider(
                        settings.TRANSLATION_PROVIDER, self.ai_provider
                    ),
                    fallback_provider=build_fallback_translation_provider(
                        settings.TRANSLATION_FALLBACK_PROVIDER, self.ai_provider
                    ),
                    source_language=session.source_language,
                )
            except Exception:
                translated_map = {}

        if table_title:
            table_title = translated_map.get(table_title, table_title)
        if table_description:
            table_description = translated_map.get(table_description, table_description)
        if row_label:
            row_label = translated_map.get(row_label, row_label)

        row_items: list[dict[str, Any]] = []
        for rf in row_fields:
            translated = await self._get_translated_field(
                rf,
                session.user_language,
                session.source_language,
                session.output_language,
            )
            label = translated.get("label") or rf.key
            col_header = column_headers.get(rf.key)
            if col_header:
                label = translated_map.get(col_header, col_header)
            ans = answers.get(rf.id)
            row_items.append(
                {
                    "field_id": rf.id,
                    "field_key": rf.key,
                    "field_type": rf.field_type,
                    "label": label,
                    "required": rf.required,
                    "requiredness": field_requiredness(rf),
                    "placeholder": translated.get("placeholder"),
                    "original_answer": ans.original_answer if ans else None,
                    "current_answer_status": ans.status if ans else None,
                    "options": translated.get("options"),
                }
            )

        rows_overview: list[dict[str, Any]] | None = None
        if rows_by_index:
            rows_overview = []
            for r_idx in sorted(rows_by_index):
                r_fields = rows_by_index[r_idx]
                confirmed_count = sum(
                    1
                    for rf in r_fields
                    if (a := answers.get(rf.id)) is not None
                    and a.status in ("confirmed", PENDING_MANUAL_SIGNATURE)
                )
                skipped_count = sum(
                    1
                    for rf in r_fields
                    if (a := answers.get(rf.id)) is not None and a.status == "skipped"
                )
                draft_count = sum(
                    1
                    for rf in r_fields
                    if (a := answers.get(rf.id)) is not None
                    and a.status
                    in ("awaiting_confirmation", "draft", "needs_clarification")
                )
                if confirmed_count == len(r_fields):
                    row_status = "completed"
                elif (
                    confirmed_count + skipped_count == len(r_fields)
                    and skipped_count > 0
                ):
                    row_status = "skipped"
                elif confirmed_count + skipped_count + draft_count > 0:
                    row_status = "partial"
                else:
                    row_status = "unanswered"

                raw_rl = row_labels_by_index.get(r_idx)
                translated_rl = translated_map.get(raw_rl, raw_rl) if raw_rl else None
                rows_overview.append(
                    {
                        "row_index": r_idx,
                        "row_label": translated_rl,
                        "status": row_status,
                        "first_field_id": r_fields[0].id,
                        "first_field_key": r_fields[0].key,
                        "answered_count": confirmed_count,
                        "total_count": len(r_fields),
                    }
                )

        return {
            "table_key": table_key,
            "table_title": table_title,
            "table_description": table_description,
            "row_label": row_label,
            "row_index": row_index,
            "total_rows": total_rows,
            "row_bounding_box": row_bounding_box,
            "fields": row_items,
            "rows_overview": rows_overview,
        }

    def _detect_geometric_table_row(
        self,
        *,
        session: Any,
        version: Any,
        current_field: FormField,
    ) -> (
        tuple[
            str,
            str,
            str | None,
            str | None,
            int,
            int,
            list[FormField],
            dict[str, str],
            dict[str, float],
        ]
        | None
    ):
        """Detect repeated horizontal table rows on a page using field bounding boxes."""
        all_boxes = get_all_field_boxes_for_session(self.db, session)
        current_loc = all_boxes.get(current_field.key)
        if current_loc is None:
            return None
        current_page, _ = current_loc

        page_items: list[tuple[FormField, dict[str, float], float]] = []
        for f in version.fields:
            loc = all_boxes.get(f.key)
            if loc is None or loc[0] != current_page:
                continue
            box = loc[1]
            cy = box["y"] + box["height"] / 2.0
            page_items.append((f, box, cy))

        if len(page_items) < 4:
            return None

        # Cluster fields on the same page into horizontal rows by y-center.
        page_items.sort(key=lambda item: (item[2], item[1]["x"]))
        rows: list[list[tuple[FormField, dict[str, float], float]]] = []
        for item in page_items:
            if not rows:
                rows.append([item])
                continue
            anchor_cy = rows[-1][0][2]
            if abs(item[2] - anchor_cy) <= 10.0:
                rows[-1].append(item)
            else:
                rows.append([item])

        for r in rows:
            r.sort(key=lambda item: item[1]["x"])

        current_row_idx = next(
            (
                idx
                for idx, r in enumerate(rows)
                if any(item[0].id == current_field.id for item in r)
            ),
            None,
        )
        if current_row_idx is None or len(rows[current_row_idx]) < 2:
            return None

        cur_row = rows[current_row_idx]
        cur_xs = [item[1]["x"] for item in cur_row]

        def _rows_share_columns(
            row_a: list[tuple[FormField, dict[str, float], float]],
            row_b: list[tuple[FormField, dict[str, float], float]],
        ) -> bool:
            if len(row_a) < 2 or len(row_b) < 2:
                return False
            xs_a = [item[1]["x"] for item in row_a]
            xs_b = [item[1]["x"] for item in row_b]
            matched = sum(1 for xa in xs_a if any(abs(xa - xb) <= 22.0 for xb in xs_b))
            return matched >= 2 and matched >= min(len(xs_a), len(xs_b)) - 1

        # Expand upward and downward from current_row_idx to find a contiguous
        # table block of rows sharing the same column x-positions.
        start_idx = current_row_idx
        while start_idx > 0:
            prev_row = rows[start_idx - 1]
            next_row = rows[start_idx]
            y_gap = next_row[0][2] - prev_row[0][2]
            if y_gap <= 60.0 and _rows_share_columns(cur_row, prev_row):
                start_idx -= 1
            else:
                break

        end_idx = current_row_idx
        while end_idx + 1 < len(rows):
            prev_row = rows[end_idx]
            next_row = rows[end_idx + 1]
            y_gap = next_row[0][2] - prev_row[0][2]
            if y_gap <= 60.0 and _rows_share_columns(cur_row, next_row):
                end_idx += 1
            else:
                break

        table_rows = rows[start_idx : end_idx + 1]
        if len(table_rows) < 2:
            return None

        # Guard against short unrelated pairs sharing 2 x-coordinates unless
        # at least 3 columns match or >= 3 rows repeat.
        if len(table_rows) == 2 and len(cur_xs) < 3:
            return None

        table_key = f"table_p{current_page}_{round(table_rows[0][0][1]['y'])}"
        cfg = current_field.configuration or {}
        table_title = (
            str(
                getattr(current_field, "section_name", None)
                or cfg.get("section_title")
                or ""
            ).strip()
            or f"Table (Page {current_page})"
        )
        row_index = (current_row_idx - start_idx) + 1
        total_rows = len(table_rows)
        row_fields = [item[0] for item in cur_row]

        table_top_y = min(item[1]["y"] for item in table_rows[0])
        columns = [(item[1]["x"], item[1]["x"] + item[1]["width"]) for item in cur_row]
        extracted_headers, pdf_title, pdf_description, row_label = (
            extract_table_context_for_page(
                self.db,
                session,
                current_page,
                table_top_y,
                columns,
                row_y_center=cur_row[0][2],
                first_col_x=cur_row[0][1]["x"],
            )
        )
        if pdf_title:
            table_title = pdf_title
        column_headers = {
            item[0].key: header
            for item, header in zip(cur_row, extracted_headers, strict=False)
            if header
        }
        row_boxes = [item[1] for item in cur_row]
        min_x = min(b["x"] for b in row_boxes)
        min_y = min(b["y"] for b in row_boxes)
        max_x = max(b["x"] + b["width"] for b in row_boxes)
        max_y = max(b["y"] + b["height"] for b in row_boxes)
        row_bounding_box = {
            "x": round(min_x, 1),
            "y": round(min_y, 1),
            "width": round(max_x - min_x, 1),
            "height": round(max_y - min_y, 1),
        }
        return (
            table_key,
            table_title,
            pdf_description,
            row_label,
            row_index,
            total_rows,
            row_fields,
            column_headers,
            row_bounding_box,
        )

    def _attach_location_metadata(
        self, field_data: dict[str, Any], session: Any, field: FormField
    ) -> None:
        """Populates optional page and bounding-box location metadata when the
        session originates from an uploaded SourceDocument.
        """
        location, source_doc = get_field_location_for_session(self.db, session, field)
        if location is not None:
            field_data["page_number"] = location.page_number
            field_data["page_width_pt"] = location.page_width_pt
            field_data["page_height_pt"] = location.page_height_pt
            field_data["input_bounding_box"] = (
                location.input_bounding_box or location.label_bounding_box
            )
        if source_doc is not None:
            field_data["source_document_filename"] = source_doc.original_filename
            field_data["source_document_page_count"] = source_doc.page_count

    def get_page_preview_png(
        self, session_id: str, page_number: int, raw_token: str | None
    ) -> bytes:
        """Authorizes session ownership and renders `page_number` of the
        session's uploaded PDF document to PNG bytes.
        """
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        png_bytes = render_session_page_preview_png(self.db, session, page_number)
        if not png_bytes:
            raise ResourceNotFoundError("Document page preview not found.")
        return png_bytes

    async def previous_field(
        self, session_id: str, raw_token: str | None
    ) -> dict[str, Any]:
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        version = self.form_repo.get_version(session.form_version_id)
        if not version or not version.fields:
            raise ResourceNotFoundError("No fields found for this form version.")

        # Find field at position before current
        fields = sorted(version.fields, key=lambda f: f.position)
        current_pos = session.current_field_position

        prev_field = None
        for f in reversed(fields):
            if f.position < current_pos:
                prev_field = f
                break

        if not prev_field:
            raise StateConflictError("Already at the first field.")

        session.current_field_position = prev_field.position
        self.db.commit()

        ans = self.repo.get_answer(session.id, prev_field.id)
        field_data = await self._get_translated_field(
            prev_field,
            session.user_language,
            session.source_language,
            session.output_language,
        )
        field_data["current_answer_id"] = ans.id if ans else None
        field_data["current_answer_status"] = ans.status if ans else None
        field_data["original_answer"] = ans.original_answer if ans else None
        field_data["normalized_value"] = ans.normalized_value if ans else None
        field_data["output_value"] = ans.output_value if ans else None
        field_data["all_field_keys"] = [f.key for f in fields]
        field_data["progress"] = self.get_progress(session)
        self._attach_location_metadata(field_data, session, prev_field)

        return field_data

    async def submit_answer(
        self,
        session_id: str,
        field_id: str,
        original_answer: str,
        raw_token: str | None,
    ) -> FormAnswer:
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        # Find field
        field = next((f for f in version.fields if f.id == field_id), None)
        if not field:
            raise ValidationError(
                "Field does not belong to the session's form version."
            )

        # A blank submission is not an answer, and it is not a skip either.
        # Storing it would send an empty string into normalization, the
        # validators and the AI provider — all of which then report something
        # about a value that does not exist. Skipping is an explicit action
        # with its own endpoint and its own state.
        if not original_answer or not original_answer.strip():
            raise ValidationError(
                "An answer cannot be empty. Skip the question instead to leave "
                "it unanswered."
            )

        # Get or create answer
        answer = self.repo.get_answer(session.id, field_id)
        if not answer:
            answer = FormAnswer(
                session_id=session.id,
                field_id=field_id,
                original_answer=original_answer,
                original_language=session.user_language,
            )

        # Update original properties
        answer.original_answer = original_answer
        answer.original_language = session.user_language
        answer.confirmed_by_user = False
        answer.confirmed_at = None

        if field.field_type in _DETERMINISTIC_CHOICE_TYPES:
            self._apply_choice_answer(answer, field, original_answer)
            self.repo.save_answer(answer)
            return answer

        if field.field_type == "boolean":
            self._apply_boolean_answer(
                answer, field, original_answer, session.output_language
            )
            self.repo.save_answer(answer)
            return answer

        if field.field_type in _DETERMINISTIC_BYPASS_TYPES:
            valid_options = field.options
            det_norm = normalize_value(field.field_type, original_answer)
            det_valid, _det_err = validate_value(
                field.field_type,
                det_norm,
                field.required,
                field.configuration,
                valid_options,
            )
            if field.field_type == "iban":
                det_norm = _normalize_iban_value(original_answer)
                det_valid = _is_valid_iban_value(original_answer)
                _det_err = None if det_valid else "Invalid IBAN format or checksum."
            elif field.field_type == "phone" and det_valid:
                if re.search(r"[A-Za-z]", original_answer) or (
                    sum(c.isdigit() for c in str(det_norm)) < 5
                ):
                    det_valid = False
                    _det_err = "Invalid phone number format."

            if det_valid and det_norm is not None:
                answer.normalized_value = det_norm
                answer.output_value = str(det_norm)
                answer.validation_status = "valid"
                answer.status = "awaiting_confirmation"
                answer.translation_status = "not_required"
                answer.requires_clarification = False
                answer.requires_confirmation = True  # type: ignore[attr-defined]
                self.repo.save_answer(answer)
                return answer

            if field.field_type in _STRICT_FORMAT_BYPASS_TYPES:
                answer.normalized_value = det_norm
                answer.output_value = None
                answer.validation_status = "invalid"
                answer.status = "needs_clarification"
                answer.translation_status = "not_required"
                answer.requires_clarification = False
                answer.clarification_question = (  # type: ignore[attr-defined]
                    self._build_validation_clarification_message(
                        field, _det_err, session.user_language
                    )
                )
                self.repo.save_answer(answer)
                return answer

            if not _contains_natural_language_words(original_answer):
                answer.normalized_value = det_norm
                answer.output_value = None
                answer.validation_status = "invalid"
                answer.status = "draft"
                answer.translation_status = "not_required"
                answer.requires_clarification = False
                answer.clarification_question = (  # type: ignore[attr-defined]
                    self._build_validation_clarification_message(
                        field, _det_err, session.user_language
                    )
                )
                self.repo.save_answer(answer)
                return answer

        # Call AIProvider (with deterministic shortcut for known multilingual countries)
        try:
            det_country = (
                normalize_country_value(original_answer)
                if field.field_type == "country"
                else ""
            )
            if (
                field.field_type == "country"
                and len(det_country) == 2
                and det_country.isascii()
                and det_country.isalpha()
            ):
                result = ExtractionResult(
                    normalizedValue=det_country,
                    outputValue=det_country,
                    requiresClarification=False,
                    uncertainties=[],
                )
            else:
                req = ExtractionRequest(
                    fieldType=field.field_type,
                    answer=original_answer,
                    userLanguage=session.user_language,
                    sourceLanguage=session.source_language,
                    outputLanguage=session.output_language,
                )
                result = await self.ai_provider.extract_value(req)
        except (AIProviderMalformedResponseError, AIProviderValidationError) as exc:
            # The provider *did* respond (and already spent its one bounded
            # repair attempt — see OllamaAIProvider._call_ollama_structured)
            # but never produced a response matching the required schema.
            # Never surface that raw/malformed content, and never lose the
            # user's answer over it: fall back to the same deterministic
            # normalize_value()/validate_value() pipeline used for the
            # AI-success path, seeded with the original, untranslated
            # answer. This never forces a clarification purely because
            # parsing failed — a field that deterministically validates
            # (e.g. free-form text) proceeds normally; a field that doesn't
            # (e.g. an unparseable date) is marked invalid, same as any
            # other invalid answer, letting the user retry.
            #
            # A genuine transport failure (AIProviderTimeoutError,
            # AIProviderUnavailableError — Ollama unreachable/timed out, no
            # response received at all) is deliberately NOT caught here: it
            # propagates as the existing 504/503 error, since there is no
            # response to fall back on and retrying the whole request is
            # the correct recovery, not silently accepting an unverified
            # answer.
            logger.warning(
                "AI extraction returned a malformed/invalid response for "
                "field_type=%s; falling back to deterministic normalization "
                "of the original answer: %s",
                field.field_type,
                type(exc).__name__,
            )
            result = ExtractionResult(
                normalizedValue=original_answer,
                outputValue=None,
                requiresClarification=False,
                uncertainties=[],
            )

        if result.requires_clarification:
            answer.normalized_value = result.normalized_value
            answer.output_value = None
            answer.requires_clarification = True
            answer.status = "needs_clarification"
            answer.validation_status = "not_checked"
            # Attach dynamic property for JSON serializer
            answer._uncertainties = result.uncertainties  # type: ignore[attr-defined]
        else:
            norm_val = normalize_value(field.field_type, result.normalized_value)
            # The label is authoritative about currency. A field reading
            # "Revenu net mensuel en euros" came back as USD; overriding
            # deterministically is more reliable than prompting harder, and
            # when the label names no currency none is invented.
            norm_val, currency_corrected = apply_currency_context(
                norm_val, _source_label(field), original_answer
            )
            if currency_corrected:
                logger.info(
                    "Currency corrected from the field label (field_type=%s)",
                    field.field_type,
                )
            is_valid, err = validate_value(
                field.field_type,
                norm_val,
                field.required,
                field.configuration,
                options=field.options,
            )

            answer.normalized_value = norm_val
            # The *output* value is what gets written into the completed form.
            # For a proper noun that must be the text the user typed: asked to
            # render an answer in the output language, the model returned
            # "stuttgart" transliterated into Arabic, and `domain-rules.md`
            # forbids transliterating a name automatically — a city, an
            # employer or a bank is a proper noun exactly like a person.
            # Structured extraction (normalized_value) is still kept; only the
            # rendered output is pinned.
            if is_proper_noun_field(_source_label(field), field.field_type):
                answer.output_value = original_answer
            elif field.field_type == "money" and isinstance(norm_val, dict):
                answer.output_value = format_money_output(norm_val)
            else:
                answer.output_value = result.output_value
            answer.requires_clarification = False

            if is_valid:
                answer.validation_status = "valid"
                answer.status = "awaiting_confirmation"
            else:
                answer.validation_status = "invalid"
                answer.status = "draft"

        # Save
        self.repo.save_answer(answer)
        return answer

    def _signature_field(self, session: Any, field_id: str) -> tuple[Any, FormField]:
        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")
        field = next((f for f in version.fields if f.id == field_id), None)
        if not field:
            raise ValidationError(
                "Field does not belong to the session's form version."
            )
        if field.field_type != "signature":
            raise ValidationError("This question is not a signature field.")
        return version, field

    def _advance_past(self, session: Any, version: Any, field: FormField) -> None:
        fields = sorted(version.fields, key=lambda f: f.position)
        next_field = next((f for f in fields if f.position > field.position), None)
        if next_field:
            session.current_field_position = next_field.position
        self.db.commit()

    def submit_signature(
        self, session_id: str, field_id: str, payload: Any, raw_token: str | None
    ) -> FormAnswer:
        """Stores a drawn signature as validated vector strokes.

        The payload never reaches normalization, translation or any AI
        provider: a signature is biometric personal data, and none of those
        stages has anything to contribute to it. Validation happens here and
        rejects the payload whole rather than truncating it, so a partial
        signature can never be rendered as though it were complete.
        """
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")
        version, field = self._signature_field(session, field_id)

        try:
            signature = parse_signature(payload)
        except SignatureValidationError as exc:
            # The message names the structural problem only — never a
            # coordinate and never the payload.
            raise ValidationError(str(exc)) from exc

        answer = self.repo.get_answer(session.id, field_id)
        if not answer:
            answer = FormAnswer(
                session_id=session.id,
                field_id=field_id,
                original_answer=None,
                original_language=session.user_language,
            )

        # `original_answer` stays null: the signature is not text, and putting
        # it there would feed it to every code path that handles text.
        answer.original_answer = None
        answer.normalized_value = signature.as_dict()
        answer.output_value = None
        answer.status = "awaiting_confirmation"
        answer.validation_status = "valid"
        answer.requires_clarification = False
        answer.confirmed_by_user = False
        answer.confirmed_at = None
        self.repo.save_answer(answer)

        # Counts only — never a coordinate, never the payload.
        logger.info(
            "Signature captured: session=%s strokes=%d points=%d",
            session.public_id,
            len(signature.strokes),
            signature.point_count,
        )
        return answer

    def defer_signature(
        self, session_id: str, field_id: str, raw_token: str | None
    ) -> FormAnswer:
        """Records that the user will sign the printed form instead.

        Electronic signing is never mandatory. Even when the PDF marks its
        signature box required, that says the *document* must be signed before
        it counts — not that it must be signed inside this application. So this
        is a completion, not a skip: it never blocks confirmation, it is
        refused for no field, and the summary says "Will be signed after
        printing" rather than "Skipped".
        """
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")
        version, field = self._signature_field(session, field_id)

        answer = self.repo.get_answer(session.id, field_id)
        if not answer:
            answer = FormAnswer(
                session_id=session.id,
                field_id=field_id,
                original_answer=None,
                original_language=session.user_language,
            )

        answer.original_answer = None
        answer.normalized_value = None
        answer.output_value = None
        answer.status = PENDING_MANUAL_SIGNATURE
        answer.validation_status = "not_checked"
        answer.requires_clarification = False
        answer.confirmed_by_user = False
        answer.confirmed_at = None
        self.repo.save_answer(answer)

        self._advance_past(session, version, field)
        logger.info(
            "Signature deferred to printed form: session=%s position=%d",
            session.public_id,
            field.position,
        )
        return answer

    def skip_field(
        self, session_id: str, field_id: str, raw_token: str | None
    ) -> FormAnswer:
        """Records that the user chose not to answer an optional question.

        A skip is its own state, not an empty answer: an empty string would be
        validated, normalized and counted as invalid, and would be
        indistinguishable from a field the user simply has not reached. So the
        stored answer carries `status="skipped"` with null values, runs no
        validation and no normalization, and needs no confirmation.

        Skipping is allowed for `optional` **and** `unknown`. Unknown does not
        mean required: when the document carries no marker, the user must be
        able to move past a question the form never asked them to answer. Only
        an explicitly `required` field refuses.
        """
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        field = next((f for f in version.fields if f.id == field_id), None)
        if not field:
            raise ValidationError(
                "Field does not belong to the session's form version."
            )
        if not is_skippable(field):
            raise ValidationError("A required question cannot be skipped.")

        answer = self.repo.get_answer(session.id, field_id)
        if not answer:
            answer = FormAnswer(
                session_id=session.id,
                field_id=field_id,
                original_answer=None,
                original_language=session.user_language,
            )

        answer.original_answer = None
        answer.normalized_value = None
        answer.output_value = None
        answer.status = "skipped"
        answer.validation_status = "not_checked"
        answer.requires_clarification = False
        answer.confirmed_by_user = False
        answer.confirmed_at = None
        self.repo.save_answer(answer)

        # Advance exactly as confirming does, so a skip moves the user on.
        fields = sorted(version.fields, key=lambda f: f.position)
        next_field = next((f for f in fields if f.position > field.position), None)
        if next_field:
            session.current_field_position = next_field.position
            self.db.commit()

        logger.info(
            "Question skipped: session=%s position=%d",
            session.public_id,
            field.position,
        )
        return answer

    def reopen_field(
        self, session_id: str, field_id: str, raw_token: str | None
    ) -> dict[str, Any]:
        """Moves the guided flow back to one question so it can be edited.

        The summary's "Edit" used to re-submit the field's existing answer to
        un-confirm it, which could not work for a question with nothing in it:
        it submitted an empty string, and — now that a blank is refused — would
        fail outright. Editing is a *navigation* action, so it moves the
        session's position and clears confirmation without touching the stored
        value. A skipped question stays skipped until the user answers it.
        """
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        field = next((f for f in version.fields if f.id == field_id), None)
        if not field:
            raise ValidationError(
                "Field does not belong to the session's form version."
            )

        answer = self.repo.get_answer(session.id, field_id)
        if answer is not None and answer.status == "confirmed":
            # Back to the state a valid answer sits in before confirmation —
            # the value is kept, only the user's acceptance of it is withdrawn.
            answer.status = "awaiting_confirmation"
            answer.confirmed_by_user = False
            answer.confirmed_at = None
            self.repo.save_answer(answer)

        session.current_field_position = field.position
        self.db.commit()

        logger.info(
            "Question reopened for editing: session=%s position=%d",
            session.public_id,
            field.position,
        )
        return {"field_id": field.id, "position": field.position}

    @staticmethod
    def _apply_choice_answer(
        answer: FormAnswer, field: FormField, original_answer: str
    ) -> None:
        """Deterministically normalizes and validates a single_choice/
        multiple_choice answer against the field's own configured options
        — no AI call, no clarification. The submitted value(s) either match
        a configured option or they don't; there is nothing for an AI
        provider to interpret or clarify.
        """
        norm_val = normalize_value(field.field_type, original_answer)
        is_valid, _err = validate_value(
            field.field_type,
            norm_val,
            field.required,
            field.configuration,
            options=field.options,
        )

        answer.normalized_value = norm_val
        answer.requires_clarification = False

        if is_valid:
            answer.output_value = (
                ", ".join(norm_val)
                if field.field_type == "multiple_choice"
                else norm_val
            )
            answer.validation_status = "valid"
            answer.status = "awaiting_confirmation"
        else:
            answer.output_value = None
            answer.validation_status = "invalid"
            answer.status = "draft"

    @staticmethod
    def _apply_boolean_answer(
        answer: FormAnswer,
        field: FormField,
        original_answer: str,
        output_language: str,
    ) -> None:
        """Deterministically normalizes and validates a boolean (Yes/No or
        declaration) answer without calling an AI provider, and formats
        `output_value` as a human-readable Yes/No in `output_language`.
        """
        norm_val = normalize_value(field.field_type, original_answer)
        is_valid, _err = validate_value(
            field.field_type,
            norm_val,
            field.required,
            field.configuration,
            options=field.options,
        )

        answer.normalized_value = norm_val
        answer.requires_clarification = False

        if is_valid and isinstance(norm_val, bool):
            answer.output_value = format_boolean_output(norm_val, output_language)
            answer.validation_status = "valid"
            answer.status = "awaiting_confirmation"
        else:
            answer.output_value = None
            answer.validation_status = "invalid"
            answer.status = "draft"

    def _build_validation_clarification_message(
        self,
        field: FormField,
        error_detail: str | None = None,
        user_language: str = "en",
    ) -> str:
        """Builds a deterministic clarification message when format/checksum validation fails."""
        messages_by_type: dict[str, str] = {
            "email": "Please enter a valid email address (for example, name@example.com).",
            "phone": "Please enter a valid phone number using digits and optional country prefix (+49 ...).",
            "iban": "Please enter a valid IBAN with a valid checksum (for example, DE89370400440532013000).",
            "date": "Please enter a valid date (YYYY-MM-DD or DD.MM.YYYY).",
            "integer": "Please enter a valid whole number.",
            "decimal": "Please enter a valid decimal number.",
            "number": "Please enter a valid number.",
        }
        return messages_by_type.get(
            field.field_type,
            error_detail or "Please check the format of your answer and try again.",
        )

    def submit_clarification(
        self,
        session_id: str,
        answer_id: str,
        values: dict[str, Any],
        raw_token: str | None,
    ) -> FormAnswer:
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        answer = self.repo.get_answer_by_id(answer_id)
        if not answer or answer.session_id != session.id:
            raise ResourceNotFoundError("Answer not found.")

        field = answer.field
        # Merge values
        existing = answer.normalized_value or {}
        if field.field_type == "money":
            if isinstance(existing, dict):
                merged: Any = {**existing, **values}
            else:
                merged = values
        else:
            supplied_parts = [
                str(v).strip()
                for v in values.values()
                if v is not None and str(v).strip()
            ]
            additive_keys = {
                "city",
                "ort",
                "stadt",
                "ville",
                "postal_code",
                "plz",
                "zip",
                "street",
                "straße",
                "strasse",
                "house_number",
                "hausnummer",
                "country",
                "land",
                "addition",
                "zusatz",
                "etage",
                "floor",
            }
            all_keys_additive = bool(values) and all(
                str(k).strip().lower().replace(" ", "_") in additive_keys
                for k in values.keys()
            )
            base_orig = str(answer.original_answer or "").strip().rstrip(",")
            if (
                field.field_type in ("address", "string", "multiline_text")
                and all_keys_additive
                and base_orig
            ):
                new_parts = [
                    p for p in supplied_parts if p.lower() not in base_orig.lower()
                ]
                merged = (
                    f"{base_orig}, {', '.join(new_parts)}" if new_parts else base_orig
                )
            elif field.field_type == "person_name":
                merged = " ".join(supplied_parts) if supplied_parts else base_orig
            else:
                merged = ", ".join(supplied_parts) if supplied_parts else base_orig

        # Re-evaluate money clarification
        requires_clar = False
        uncertainties = []
        if field.field_type == "money":
            if "currency" not in merged or not merged["currency"]:
                requires_clar = True
                uncertainties.append("currency")
            if "period" not in merged or not merged["period"]:
                requires_clar = True
                uncertainties.append("period")

        answer.confirmed_by_user = False
        answer.confirmed_at = None

        if requires_clar:
            answer.normalized_value = merged
            answer.output_value = None
            answer.requires_clarification = True
            answer.status = "needs_clarification"
            answer.validation_status = "not_checked"
            answer._uncertainties = uncertainties  # type: ignore[attr-defined]
        else:
            norm_val = normalize_value(field.field_type, merged)
            is_valid, err = validate_value(
                field.field_type,
                norm_val,
                field.required,
                field.configuration,
                options=field.options,
            )

            answer.normalized_value = norm_val
            answer.requires_clarification = False

            if is_valid:
                answer.validation_status = "valid"
                answer.status = "awaiting_confirmation"
                # Construct output value
                if field.field_type == "money" and isinstance(norm_val, dict):
                    answer.output_value = format_money_output(norm_val)
                elif field.field_type == "person_name" and isinstance(norm_val, dict):
                    answer.output_value = str(norm_val.get("fullName", "")).strip()
                else:
                    answer.output_value = str(norm_val)
            else:
                answer.validation_status = "invalid"
                answer.status = "draft"

        self.repo.save_answer(answer)
        return answer

    def confirm_answer(
        self, session_id: str, answer_id: str, raw_token: str | None
    ) -> FormAnswer:
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        answer = self.repo.get_answer_by_id(answer_id)
        if not answer or answer.session_id != session.id:
            raise ResourceNotFoundError("Answer not found.")

        if (
            answer.status != "awaiting_confirmation"
            or answer.validation_status != "valid"
            or answer.requires_clarification
        ):
            raise StateConflictError("Cannot confirm an incomplete or invalid answer.")

        answer.status = "confirmed"
        answer.confirmed_by_user = True
        answer.confirmed_at = datetime.now(UTC)
        self.db.commit()

        # Advance to next field in position order
        version = self.form_repo.get_version(session.form_version_id)
        if version:
            fields = sorted(version.fields, key=lambda f: f.position)
            current_pos = session.current_field_position
            next_field = next((f for f in fields if f.position > current_pos), None)
            if next_field:
                session.current_field_position = next_field.position
                self.db.commit()

        return answer

    async def _backfill_output_language(self, version: Any, language: str) -> None:
        """Replaces deferred source-text placeholders for `language`.

        Failures are swallowed on purpose: a summary must still render when
        the translation provider is unavailable, showing source text rather
        than an error. The placeholder rows are already valid text.
        """
        try:
            await backfill_language(
                self.db,
                version,
                language,
                build_translation_provider(
                    settings.TRANSLATION_PROVIDER, self.ai_provider
                ),
                build_fallback_translation_provider(
                    settings.TRANSLATION_FALLBACK_PROVIDER, self.ai_provider
                ),
            )
        except (TranslationError, ValueError) as exc:
            logger.warning(
                "Deferred translation backfill failed for version=%s language=%s "
                "(%s); the summary falls back to source text",
                version.id,
                language,
                type(exc).__name__,
            )

    async def get_summary(
        self, session_id: str, raw_token: str | None
    ) -> list[dict[str, Any]]:
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        # Question preparation translates only the interface language and
        # leaves other supported languages holding source text (Phase 15).
        # The summary is the first point a user reviews the form as it will be
        # written, so this is where the output language is actually needed.
        # Idempotent and a no-op when nothing was deferred.
        if version.origin == "dynamic_detection":
            await self._backfill_output_language(version, session.output_language)

        answers = {a.field_id: a for a in self.repo.get_answers_for_session(session.id)}
        summary = []

        for field in version.fields:
            ans = answers.get(field.id)
            translated = await self._get_translated_field(
                field,
                session.user_language,
                session.source_language,
                session.output_language,
            )

            summary.append(
                {
                    "field_id": field.id,
                    "field_key": field.key,
                    "field_type": field.field_type,
                    "label": translated["label"],
                    "source_label": _source_label(field) or None,
                    "required": field.required,
                    "requiredness": field_requiredness(field),
                    "original_answer": ans.original_answer if ans else None,
                    "normalized_value": ans.normalized_value if ans else None,
                    "output_value": ans.output_value if ans else None,
                    "status": ans.status if ans else "unanswered",
                    # What the *user* did, independent of requiredness. The
                    # summary needs to tell "skipped" from "never reached"
                    # from "missing a required answer", and `status` alone
                    # cannot: it says "unanswered" for both of the first two.
                    "answer_state": answer_state(ans),
                    "signature_requirement": (
                        signature_requirement_from_field(field)
                        if field.field_type == "signature"
                        else None
                    ),
                    "validation_status": ans.validation_status
                    if ans
                    else "not_checked",
                    "confirmed_by_user": ans.confirmed_by_user if ans else False,
                }
            )

        return summary

    def get_submission_checklist(
        self, session_id: str, raw_token: str | None
    ) -> list[dict[str, Any]]:
        """Builds the personalized final submission & supporting document checklist."""
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        answers = {a.field_id: a for a in self.repo.get_answers_for_session(session.id)}
        return build_submission_checklist(version, answers, session.user_language)

    def get_summary_metadata(
        self, session_id: str, raw_token: str | None
    ) -> dict[str, Any]:
        """Returns session language metadata and deterministic cross-field warnings."""
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")
        answers = {a.field_id: a for a in self.repo.get_answers_for_session(session.id)}
        return {
            "source_language": session.source_language,
            "user_language": session.user_language,
            "output_language": session.output_language,
            "export_supported": session.export_supported,
            "consistency_warnings": evaluate_consistency_warnings(
                version, answers, session.user_language
            ),
        }

    @staticmethod
    def _log_confirmation_diagnostics(
        session: Any,
        version: Any,
        answers: dict[str, FormAnswer],
        missing: list[FieldProblem],
        invalid: list[FieldProblem],
    ) -> None:
        """One line saying why a session is or is not confirmable.

        Counts only. No label, no key, no submitted value and no token — the
        question "why is this form stuck?" is answerable from shape alone, and
        answers are private (`.agents/AGENTS.md`).
        """
        by_requiredness = {REQUIRED: 0, "optional": 0, "unknown": 0}
        unanswered_optional = unanswered_unknown = skipped = 0
        for field in version.fields:
            state = field_requiredness(field)
            by_requiredness[state] = by_requiredness.get(state, 0) + 1
            answer = answers.get(field.id)
            answer_status = answer_state(answer)
            if answer_status == SKIPPED:
                skipped += 1
            elif answer_status in (UNREACHED, UNANSWERED):
                if state == "optional":
                    unanswered_optional += 1
                elif state == "unknown":
                    unanswered_unknown += 1

        logger.info(
            "Summary confirmation check: session=%s confirmable=%s "
            "required_fields=%d optional_fields=%d unknown_requiredness_fields=%d "
            "missing_required_fields=%d unanswered_optional_fields=%d "
            "unanswered_unknown_fields=%d skipped_fields=%d "
            "invalid_answered_fields=%d",
            session.public_id,
            not (missing or invalid),
            by_requiredness[REQUIRED],
            by_requiredness["optional"],
            by_requiredness["unknown"],
            len(missing),
            unanswered_optional,
            unanswered_unknown,
            skipped,
            len(invalid),
        )

    def _missing_required_fields(
        self, version: Any, answers: dict[str, FormAnswer]
    ) -> list[FieldProblem]:
        """Explicitly required questions with nothing usable in them.

        Only `requiredness == "required"` is considered. A question the
        document never marked cannot be "missing" — there was nothing to
        supply.
        """
        problems: list[FieldProblem] = []
        for field in version.fields:
            if field_requiredness(field) != REQUIRED:
                continue
            ans = answers.get(field.id)
            state = answer_state(ans)
            if state == PENDING_MANUAL_SIGNATURE:
                # The user chose to sign the printed form. That is a completed
                # decision about a required field, not a missing answer: a
                # required signature box means the *document* must be signed
                # eventually, never that it must be signed electronically here.
                continue
            if state in (UNREACHED, UNANSWERED):
                problems.append(
                    FieldProblem(
                        field.key,
                        "declaration_not_accepted"
                        if is_declaration(field)
                        else "missing_required",
                    )
                )
            elif state == SKIPPED:
                # Skip is refused for required fields, so this is only
                # reachable if requiredness changed after the skip.
                problems.append(FieldProblem(field.key, "required_question_skipped"))
            elif state == ANSWERED and ans is not None and ans.status != "confirmed":
                problems.append(FieldProblem(field.key, "not_confirmed"))
        return problems

    def _invalid_answer_fields(
        self, version: Any, answers: dict[str, FormAnswer]
    ) -> list[FieldProblem]:
        """Questions the user *did* answer whose value cannot be accepted.

        Requiredness is irrelevant here: a wrong date is wrong on an optional
        field too. Absence is equally irrelevant — an unanswered or skipped
        question has no value to be invalid, which is precisely what the old
        single-pass check got wrong.
        """
        problems: list[FieldProblem] = []
        for field in version.fields:
            ans = answers.get(field.id)
            if answer_state(ans) != INVALID or ans is None:
                continue
            problems.append(FieldProblem(field.key, _invalid_reason(field, ans)))
        return problems

    def confirm_summary(self, session_id: str, raw_token: str | None) -> Any:
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        answers = {a.field_id: a for a in self.repo.get_answers_for_session(session.id)}

        # Two independent questions, asked separately and reported together, so
        # the user sees everything blocking them at once instead of fixing one
        # field per round trip.
        missing = self._missing_required_fields(version, answers)
        invalid = self._invalid_answer_fields(version, answers)

        self._log_confirmation_diagnostics(session, version, answers, missing, invalid)

        if missing or invalid:
            raise SummaryNotConfirmableError(missing, invalid)

        # Transition: in_progress -> awaiting_final_confirmation -> ready_for_export
        session.status = "awaiting_final_confirmation"
        self.db.commit()

        session.status = "ready_for_export"
        session.completed_at = datetime.now(UTC)

        from app.organizations.repositories import CaseRepository

        linked_case = CaseRepository(self.db).get_by_form_session_id(session.id)
        if linked_case and linked_case.status in ("invited", "in_progress"):
            linked_case.status = "awaiting_review"
            self.db.add(linked_case)

        self.db.commit()

        return session

    async def submit_table_row(
        self,
        session_id: str,
        items: list[tuple[str, str]],
        raw_token: str | None,
    ) -> dict[str, Any]:
        """Atomically validate, normalize, submit, and confirm one table row's fields."""
        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        fields_by_id = {f.id: f for f in version.fields}
        for field_id, _ in items:
            if field_id not in fields_by_id:
                raise ValidationError(
                    "One or more fields do not belong to this form version."
                )

        existing_answers = {
            a.field_id: a for a in self.repo.get_answers_for_session(session.id)
        }
        field_errors: list[dict[str, str]] = []
        clarification_field_ids: list[str] = []
        submitted_count = 0
        skipped_count = 0
        blank_optional_fields: list[FormField] = []

        for field_id, raw_val in items:
            field = fields_by_id[field_id]
            trimmed = raw_val.strip()
            translated = await self._get_translated_field(
                field,
                session.user_language,
                session.source_language,
                session.output_language,
            )
            col_header = (
                ((field.configuration or {}).get("table") or {}).get("column_header")
                if isinstance(field.configuration, dict)
                else None
            )
            label = str(col_header or translated.get("label") or field.key)

            if not trimmed:
                existing = existing_answers.get(field_id)
                if existing and existing.status in ("confirmed", "skipped"):
                    continue
                if field_requiredness(field) == REQUIRED:
                    field_errors.append(
                        {
                            "field_id": field.id,
                            "field_key": field.key,
                            "label": label,
                            "reason_code": "missing_required",
                        }
                    )
                else:
                    blank_optional_fields.append(field)
                continue

            ans = await self.submit_answer(session_id, field.id, trimmed, raw_token)
            if ans.validation_status == "invalid":
                field_errors.append(
                    {
                        "field_id": field.id,
                        "field_key": field.key,
                        "label": label,
                        "reason_code": _invalid_reason(field, ans),
                    }
                )
            elif ans.status == "needs_clarification":
                clarification_field_ids.append(field.id)
            elif ans.status == "awaiting_confirmation":
                self.confirm_answer(session_id, ans.id, raw_token)
                submitted_count += 1
            elif ans.status == "confirmed":
                submitted_count += 1

        if field_errors:
            return {
                "status": "validation_error",
                "submitted_count": submitted_count,
                "skipped_count": skipped_count,
                "field_errors": field_errors,
                "clarification_field_ids": clarification_field_ids,
            }

        if clarification_field_ids:
            return {
                "status": "needs_clarification",
                "submitted_count": submitted_count,
                "skipped_count": skipped_count,
                "field_errors": [],
                "clarification_field_ids": clarification_field_ids,
            }

        for field in blank_optional_fields:
            if is_skippable(field):
                self.skip_field(session_id, field.id, raw_token)
                skipped_count += 1

        return {
            "status": "ok",
            "submitted_count": submitted_count,
            "skipped_count": skipped_count,
            "field_errors": [],
            "clarification_field_ids": [],
        }

    def skip_table_row(
        self,
        session_id: str,
        field_ids: list[str],
        raw_token: str | None,
        skip_remaining_empty_rows: bool = False,
        table_key: str | None = None,
        from_row_index: int | None = None,
    ) -> dict[str, Any]:
        """Skip one table row or all remaining empty skippable rows of a table."""
        import re

        session = self.session_service.get_session(
            session_id, raw_token, self.current_user_id
        )
        if session.status != "in_progress":
            raise StateConflictError("Session is not in progress.")

        version = self.form_repo.get_version(session.form_version_id)
        if not version:
            raise ResourceNotFoundError("Form version not found.")

        fields_by_id = {f.id: f for f in version.fields}
        answers = {a.field_id: a for a in self.repo.get_answers_for_session(session.id)}

        target_ids: list[str] = []
        seen_ids: set[str] = set()
        for fid in field_ids:
            if fid not in fields_by_id:
                raise ValidationError(
                    "One or more fields do not belong to this form version."
                )
            if fid not in seen_ids:
                seen_ids.add(fid)
                target_ids.append(fid)

        if skip_remaining_empty_rows and table_key:
            rows_map: dict[int, list[FormField]] = {}
            table_pattern = re.compile(rf"^{re.escape(table_key)}_(\d+)_.+$")
            for f in sorted(version.fields, key=lambda item: item.position):
                fc = f.configuration or {}
                ft = fc.get("table") if isinstance(fc, dict) else None
                if (
                    isinstance(ft, dict)
                    and str(ft.get("table_key") or "") == table_key
                    and ft.get("row_index") is not None
                ):
                    rows_map.setdefault(int(ft["row_index"]), []).append(f)
                else:
                    m = table_pattern.match(f.key)
                    if m:
                        rows_map.setdefault(int(m.group(1)), []).append(f)

            min_row = from_row_index if from_row_index is not None else 1
            for r_idx in sorted(rows_map):
                if r_idx < min_row:
                    continue
                r_fields = rows_map[r_idx]
                has_answered = any(
                    (a := answers.get(rf.id)) is not None
                    and a.status not in ("skipped",)
                    and bool((a.original_answer or "").strip())
                    for rf in r_fields
                )
                if has_answered:
                    continue
                for rf in r_fields:
                    if rf.id not in seen_ids:
                        seen_ids.add(rf.id)
                        target_ids.append(rf.id)

        skipped_count = 0
        field_errors: list[dict[str, str]] = []
        for fid in target_ids:
            field = fields_by_id[fid]
            existing = answers.get(fid)
            if existing and existing.status in ("confirmed", "skipped"):
                continue
            if not is_skippable(field):
                field_errors.append(
                    {
                        "field_id": field.id,
                        "field_key": field.key,
                        "label": field.key,
                        "reason_code": "missing_required",
                    }
                )
                continue
            self.skip_field(session_id, field.id, raw_token)
            skipped_count += 1

        return {
            "status": "validation_error"
            if field_errors and skipped_count == 0
            else "ok",
            "submitted_count": 0,
            "skipped_count": skipped_count,
            "field_errors": field_errors,
            "clarification_field_ids": [],
        }
