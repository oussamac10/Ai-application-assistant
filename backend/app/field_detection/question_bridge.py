"""Bridges confirmed detected fields into the existing guided-session
workflow.

Confirmed DetectedField rows are materialized into a synthetic, published
FormTemplate/FormVersion/FormField set — reusing FormService's own
validation (choice fields need options, published versions are immutable,
labels required for the source language, ...) rather than re-implementing
any of it. SessionService.create_session then starts a real guided session
completely unmodified. Only user-confirmed fields are ever used; pending or
rejected candidates never generate a question.

Language handling: the field-detection pipeline (native PDF text / OCR)
does not perform document-language detection, so a detected label/option's
own language is unknown to the system — it is assumed to be
`_DEFAULT_SOURCE_LANGUAGE` (see constant below). That assumed source
language is kept strictly separate from the session's languages: the
original detected text is always stored under the source language (for
mapping/audit — never discarded), and a translation is produced via the AI
provider for every *other* language the version supports.

Crucially that means **both** `user_language` (what the guided questions
are displayed in) and `output_language` (what the completed form is written
in) — see `_target_languages`. Generating only the user-language rows
produces a version that claims to support an output language it has no text
for, which `FormService.publish_version` rejects for any choice field, and
which therefore silently turned every document containing a choice group
into "no usable questions" whenever the two languages differed.

Stable option `value`s are never translated, only the display label shown
to the user.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.ai.mock_provider import AIProvider
from app.core.config import settings
from app.documents.models import SourceDocument
from app.field_detection.confidence import AUTO_USABLE_REVIEW_STATUSES
from app.field_detection.errors import FieldDetectionValidationError
from app.field_detection.models import DetectedField, FieldDetectionResult
from app.field_detection.requiredness import (
    detect_requiredness,
    strip_requiredness_markers,
)
from app.forms.learning_service import FormPatternLearningService
from app.forms.schemas import (
    FieldCreate,
    OptionSchema,
    OptionTranslationSchema,
    TranslationSchema,
)
from app.forms.services import FormService
from app.forms.services import ValidationError as FormValidationError
from app.language.detector import UNDETERMINED
from app.language.service import dominant_language
from app.questions.repositories import QuestionRepository
from app.sessions.models import FormSession
from app.sessions.services import SessionService
from app.translation.base import TranslationProvider
from app.translation.factory import (
    build_fallback_translation_provider,
    build_translation_provider,
)
from app.translation.service import TranslationStats, translate_texts

logger = logging.getLogger(__name__)

# Assumed language of detected label/option text — see module docstring.
# Kept independent of `user_language` so the resolver's static-translation
# step is never satisfied by untranslated source text mislabeled as the
# user's language.
_DEFAULT_SOURCE_LANGUAGE = "en"

# Maps a DetectedField.field_type to the form-model's own field_type
# vocabulary (see app/forms/validation/config_validation.py). Types with no
# direct guided-question equivalent (signature) or with unresolved evidence
# (unknown) safely degrade to a plain text question rather than blocking
# question generation.
_FIELD_TYPE_MAP: dict[str, str] = {
    "text": "string",
    "multiline_text": "multiline_text",
    "date": "date",
    "email": "email",
    "phone": "phone",
    "address": "address",
    "number": "integer",
    "currency": "money",
    "checkbox": "boolean",
    "radio": "single_choice",
    "select": "single_choice",
    "multiple_choice": "multiple_choice",
    "signature": "signature",
    "unknown": "string",
}

_CHOICE_TYPES = ("single_choice", "multiple_choice")


def _map_field_type(detected_field: DetectedField) -> str:
    mapped = _FIELD_TYPE_MAP.get(detected_field.field_type, "string")
    if mapped in _CHOICE_TYPES and not detected_field.options:
        # A choice type with no known options can't be rendered — the
        # existing FormService.publish_version would reject it outright.
        return "string"
    if mapped == "signature" and not detected_field.input_bounding_box:
        return "string"
    return mapped


def _unique_key(base: str, used_keys: set[str]) -> str:
    candidate = base or "field"
    suffix = 2
    while candidate in used_keys:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used_keys.add(candidate)
    return candidate


def _supported_languages(
    source_language: str, user_language: str, output_language: str
) -> list[str]:
    """Every language the generated version claims to support.

    `FormService.publish_version` enforces an option translation for each of
    them, so a version claiming a language it has no rows for cannot be
    published — which is exactly how a document containing any choice field
    silently failed whenever the user and output languages differed.

    All three are needed for different reasons: the source language holds the
    original text (audit and PDF mapping), the user language is what the
    guided questions display, and the output language is what the completed
    form is written in — `SessionService.create_session` rejects a version
    that does not list it.
    """
    return sorted({source_language, user_language, output_language})


_TRAILING_LABEL_COLON = re.compile(r"\s*[:：]\s*$")


def _display_label(raw_label: str) -> str:
    """Strips requiredness markers (`*`, `(*)`, `(Optional)`) and trailing
    colons from a field label for translation and display, while preserving
    `DetectedField.label` untouched for audit and `_resolve_requiredness`."""
    cleaned = _TRAILING_LABEL_COLON.sub(
        "", strip_requiredness_markers(raw_label)
    ).strip()
    return cleaned if cleaned else raw_label.strip()


def _approved_catalog_labels(
    db: Session, fields: list[DetectedField], language: str
) -> dict[str, str]:
    """`{detected label: approved catalog label}` for every detected field
    whose normalized name matches an approved reusable question in `language`.

    Per `.agents/AGENTS.md`, approved human text wins over anything
    the AI would produce, and the AI must not be called when it exists. This
    is a lookup by semantic key (the detected field's normalized name), not by
    displayed text, which is exactly how the catalog is meant to be addressed.
    """
    repo = QuestionRepository(db)
    approved: dict[str, str] = {}
    for detected in fields:
        display = _display_label(detected.label) if detected.label else ""
        if not display or display in approved:
            continue
        translation = repo.get_approved_translation(detected.normalized_name, language)
        if translation is not None and translation.text:
            approved[display] = _display_label(translation.text)
    return approved


def _persisted_catalog_labels(
    db: Session, fields: list[DetectedField], language: str
) -> dict[str, str]:
    """Translations already stored for these semantic keys but not yet
    approved. Lower precedence than approved text and higher than the
    provider: text translated once and persisted must not be paid for again."""
    repo = QuestionRepository(db)
    persisted: dict[str, str] = {}
    for detected in fields:
        display = _display_label(detected.label) if detected.label else ""
        if not display or display in persisted:
            continue
        translation = repo.get_pending_translation(detected.normalized_name, language)
        if translation is not None and translation.text:
            persisted[display] = _display_label(translation.text)
    return persisted


def _log_question_shape(document_public_id: str, fields: list[DetectedField]) -> None:
    """One line describing what kinds of questions a document produced.

    Answers "did the option rows become one question or twenty?" without
    opening a debugger, and without putting a single label in a log.
    """
    counts = _requiredness_counts(fields)
    choice_types = {"single_choice", "multiple_choice", "radio", "select"}
    logger.info(
        "Question shape: document=%s total=%d boolean=%d single_choice=%d "
        "multiple_choice=%d text=%d option_group_options=%d "
        "required=%d optional=%d unknown_required_state=%d",
        document_public_id,
        len(fields),
        sum(1 for f in fields if f.field_type == "boolean"),
        sum(1 for f in fields if f.field_type in ("single_choice", "radio")),
        sum(1 for f in fields if f.field_type in ("multiple_choice", "select")),
        sum(1 for f in fields if f.field_type not in choice_types | {"boolean"}),
        sum(len(f.options or []) for f in fields if f.field_type in choice_types),
        counts["required"],
        counts["optional"],
        counts["unknown"],
    )


def _resolve_requiredness(detected_field: DetectedField) -> str:
    """What the *document* said about this field: required, optional, unknown.

    A detection carrying an explicit flag (an AcroForm field says so outright)
    is trusted; otherwise the label is inspected for a marker. Absence of a
    marker is recorded as `unknown` and stays that way — it is not resolved to
    either answer, because the document gave neither.
    """
    return detect_requiredness(
        detected_field.label or "", acroform_required=detected_field.required
    ).state


def _requiredness_counts(fields: list[DetectedField]) -> dict[str, int]:
    """Counts by resolved state, for the diagnostics line. Counts only — no
    label ever reaches a log through this."""
    counts = {"required": 0, "optional": 0, "unknown": 0}
    for detected in fields:
        counts[_resolve_requiredness(detected)] += 1
    return counts


def _translatable_texts(fields: list[DetectedField]) -> list[str]:
    """Every distinct string the document needs rendered in another language:
    field labels and choice-option display labels.

    Option *values* appear here only as the source of their display label —
    the stable value written to the form is never translated.
    """
    texts: list[str] = []
    for detected in fields:
        if detected.label:
            texts.append(_display_label(detected.label))
        for option in detected.options:
            if option.value:
                texts.append(option.value)
    return texts


@dataclass(frozen=True)
class _PreparedTranslations:
    """Everything the version builder needs about language.

    `source_language` is the language the document's labels are *actually* in,
    as reported by the provider — not the assumption the detection pipeline
    had to make. Carrying it here is what lets the generated version record the
    original text under its true language instead of mislabelling German text
    as English.
    """

    source_language: str
    by_language: dict[str, dict[str, str]]
    deferred_languages: tuple[str, ...]
    detection_confidence: float | None = None


def _resolve_source_language(
    document_language: str | None, stats: TranslationStats
) -> str:
    """The language the document is actually written in.

    Precedence (see `app/language/service.py`): the dedicated document-language
    detector's persisted answer first, then a translation provider's
    `detectedLanguage` as a fallback, then `und`. The detector outranks the
    provider because it runs on the whole document and exists even when no
    translation is needed, whereas provider metadata only appears as a side
    effect of translating.

    `_DEFAULT_SOURCE_LANGUAGE` is *not* in this chain. Falling back to "en"
    is exactly what mislabelled every German and Arabic document.
    """
    if document_language and document_language != UNDETERMINED:
        return document_language

    provider_detected = dominant_language(stats.detected_source_languages)
    if len(set(stats.detected_source_languages)) > 1:
        counts: dict[str, int] = {}
        for language in stats.detected_source_languages:
            counts[language] = counts.get(language, 0) + 1
        # Counts only — never the text that produced them.
        logger.info(
            "Mixed source languages in one batch (%s); dominant-language policy "
            "chose %s",
            ",".join(f"{k}={v}" for k, v in sorted(counts.items())),
            provider_detected,
        )
    return provider_detected


async def _prepare_translations(
    db: Session,
    fields: list[DetectedField],
    user_language: str,
    output_language: str,
    stats: TranslationStats,
    provider: TranslationProvider,
    fallback_provider: TranslationProvider | None,
    document_language: str | None = None,
) -> _PreparedTranslations:
    """Resolves the document's source language and translates it into the
    interface language, in a single batched provider call.

    Ordering matters: translation happens *before* the form version is created,
    because the provider's detected source language is what the version should
    record. Field detection cannot detect a document's language, so before this
    phase every generated version claimed `en` regardless — which both
    mislabelled the original text and sent German labels on a pointless
    `en -> de` round trip.

    Only the interface language is translated here. Other supported languages
    get source-text placeholders that `app/translation/backfill.py` replaces
    when review or export needs them.
    """
    texts = _translatable_texts(fields)

    # A determined document language is trusted and passed through, so the
    # provider does not re-detect what we already know. When it is unknown
    # (`und` or missing) the source language is left as None so the provider
    # detects it — never coerced to "en", which would send `from=en` for a
    # German document.
    trusted_source = (
        document_language
        if document_language and document_language != UNDETERMINED
        else None
    )

    learning_service = FormPatternLearningService(db)
    global_candidates = learning_service.load_candidates(
        organization_id=None, source_language=trusted_source or _DEFAULT_SOURCE_LANGUAGE
    )
    approved_map = dict(_approved_catalog_labels(db, fields, user_language))
    for df in fields:
        display_lbl = _display_label(df.label) if df.label else ""
        if display_lbl:
            hit = learning_service.match_field_or_choice(
                label=display_lbl,
                option_labels=[o.value for o in (df.options or [])] or None,
                source_language=trusted_source or _DEFAULT_SOURCE_LANGUAGE,
                organization_id=None,
                candidates=global_candidates,
            )
            if hit:
                pat, score = hit
                if score >= 0.75 and user_language != pat.source_language:
                    tr_entry = (pat.translations_json or {}).get(user_language)
                    if isinstance(tr_entry, dict) and tr_entry.get("label"):
                        tr_lbl = str(tr_entry["label"]).strip()
                        if tr_lbl and tr_lbl.lower() != display_lbl.strip().lower():
                            if display_lbl not in approved_map:
                                approved_map[display_lbl] = tr_lbl
                            if df.label and df.label not in approved_map:
                                approved_map[df.label] = tr_lbl
                    for opt_item in pat.canonical_options_json or []:
                        if not isinstance(opt_item, dict):
                            continue
                        o_val = str(opt_item.get("value") or "").strip()
                        o_tr = str(
                            (opt_item.get("translations") or {}).get(user_language)
                            or ""
                        ).strip()
                        if (
                            o_val
                            and o_tr
                            and o_tr.lower() != o_val.lower()
                            and o_val not in approved_map
                        ):
                            approved_map[o_val] = o_tr

    translated = await translate_texts(
        texts,
        user_language,
        provider,
        fallback_provider,
        source_language=trusted_source,
        assumed_source_language=trusted_source or _DEFAULT_SOURCE_LANGUAGE,
        stats=stats,
        approved_lookup=approved_map,
        persisted_lookup=_persisted_catalog_labels(db, fields, user_language),
    )

    source_language = _resolve_source_language(document_language, stats)
    if source_language == UNDETERMINED:
        # A form version's source_language is a real language code by
        # construction (translations, PDF mapping and export all key off it),
        # so an undetermined document falls back here — and *only* here, at
        # the point where the data model genuinely requires a code. The
        # honest `und` stays recorded on the source document.
        logger.info(
            "Document language undetermined; generated version falls back to %s",
            _DEFAULT_SOURCE_LANGUAGE,
        )
        source_language = _DEFAULT_SOURCE_LANGUAGE

    by_language: dict[str, dict[str, str]] = {}

    # When the document is already in the interface language, the source rows
    # carry the text and no second set is needed.
    if user_language != source_language:
        by_language[user_language] = translated

    deferred = [
        language
        for language in {output_language} - {source_language, user_language}
        if language
    ]
    for language in sorted(deferred):
        by_language[language] = {text: text for text in texts}

    return _PreparedTranslations(
        source_language=source_language,
        by_language=by_language,
        deferred_languages=tuple(sorted(deferred)),
    )


def _translations_for(
    text: str, by_language: dict[str, dict[str, str]]
) -> dict[str, str]:
    """Narrows the document-wide map to one text. A text missing for a
    language falls back to itself, never to another field's translation."""
    return {
        language: translations.get(text, text)
        for language, translations in by_language.items()
    }


def _label_translations(
    source_text: str,
    source_language: str,
    translations_by_language: dict[str, str],
) -> list[TranslationSchema]:
    """Builds the field-label rows: the cleaned display label is kept under the
    document's own (detected) language, plus one row per other language.
    `translations_by_language` never contains the source language, so no row is
    ever emitted twice."""
    clean_source = _display_label(source_text)
    rows = [TranslationSchema(language=source_language, label=clean_source)]
    rows.extend(
        TranslationSchema(language=language, label=_display_label(label))
        for language, label in translations_by_language.items()
        if language != source_language
    )
    return rows


def _option_translations(
    source_text: str,
    source_language: str,
    translations_by_language: dict[str, str],
) -> list[OptionTranslationSchema]:
    rows = [OptionTranslationSchema(language=source_language, label=source_text)]
    rows.extend(
        OptionTranslationSchema(language=language, label=label)
        for language, label in translations_by_language.items()
        if language != source_language
    )
    return rows


_CHOICE_FIELD_TYPES = frozenset({"radio", "select", "multiple_choice"})


def build_review_metadata(
    detection_result: FieldDetectionResult,
) -> dict[str, int | str]:
    """Safe, non-sensitive counters persisted on the detection result for
    later Phase 14 admin/content-review consumption. Never includes answer
    values, labels, or document text — counts and status only.

    The `*ExcludedCount` breakdown gives Phase 14 a meaningful reason for
    each "needs_clarification" field without storing any of its actual
    content: an unclassifiable type, a choice group missing its options,
    or (the remainder) confidence below the clarification threshold.
    """
    fields = detection_result.fields
    needs_clarification = [
        f for f in fields if f.review_status == "needs_clarification"
    ]
    unknown_type_excluded = sum(
        1 for f in needs_clarification if f.field_type == "unknown"
    )
    missing_options_excluded = sum(
        1
        for f in needs_clarification
        if f.field_type in _CHOICE_FIELD_TYPES and not f.options
    )
    low_confidence_excluded = (
        len(needs_clarification) - unknown_type_excluded - missing_options_excluded
    )
    return {
        "autoConfirmedCount": sum(1 for f in fields if f.review_status == "confirmed"),
        "mediumConfidenceCount": sum(
            1 for f in fields if f.review_status == "pending_review"
        ),
        "needsClarificationCount": len(needs_clarification),
        "rejectedCount": sum(1 for f in fields if f.review_status == "rejected"),
        "totalFieldCount": len(fields),
        "unknownTypeExcludedCount": unknown_type_excluded,
        "missingOptionsExcludedCount": missing_options_excluded,
        "lowConfidenceExcludedCount": max(low_confidence_excluded, 0),
    }


async def create_session_from_confirmed_fields(
    db: Session,
    doc: SourceDocument,
    detection_result: FieldDetectionResult,
    user_language: str,
    output_language: str,
    ai_provider: AIProvider,
    current_user_id: str | None = None,
    include_auto_usable: bool = False,
    translation_provider: TranslationProvider | None = None,
    fallback_translation_provider: TranslationProvider | None = None,
    document_language: str | None = None,
) -> tuple[FormSession, str]:
    """Builds guided-session questions from the fields on `detection_result`
    that are safe to use.

    `include_auto_usable=False` (default) preserves the exact Phase 11
    contract: only fields a human explicitly marked "confirmed" via the
    review UI are used — this is what the admin/debug review screen calls.

    `include_auto_usable=True` is used by the Phase 13 automatic upload
    flow: it additionally includes fields the deterministic confidence
    router (`app/field_detection/confidence.py`) already judged safe
    ("pending_review" in auto mode means medium-confidence-but-usable, not
    "awaiting human review" — see that module's docstring). Fields the
    router marked "needs_clarification", and any "rejected" field, are
    never included either way.
    """
    usable_statuses = (
        AUTO_USABLE_REVIEW_STATUSES
        if include_auto_usable
        else frozenset({"confirmed", "edited"})
    )
    confirmed_fields = [
        field
        for field in detection_result.fields
        if field.review_status in usable_statuses
    ]
    logger.info(
        "Question generation input: document=%s detected=%d usable=%d "
        "(mode=%s, accepted_statuses=%s) user_language=%s output_language=%s",
        doc.public_id,
        len(detection_result.fields),
        len(confirmed_fields),
        "auto" if include_auto_usable else "manual",
        ",".join(sorted(usable_statuses)),
        user_language,
        output_language,
    )
    if not confirmed_fields:
        raise FieldDetectionValidationError(
            "No confirmed fields to generate questions from.",
            "field_detection_invalid_result",
        )

    # Translation is its own provider family (Phase 15). `ai_provider` is
    # still required for everything else, and is what the Ollama translation
    # provider delegates to when it is the selected or fallback backend.
    if translation_provider is None:
        translation_provider = build_translation_provider(
            settings.TRANSLATION_PROVIDER, ai_provider
        )
    if fallback_translation_provider is None:
        fallback_translation_provider = build_fallback_translation_provider(
            settings.TRANSLATION_FALLBACK_PROVIDER, ai_provider
        )

    form_service = FormService(db)
    template_key = f"dynamic-doc-{doc.public_id}"
    template = form_service.repo.get_template_by_key(template_key)
    if template is None:
        template = form_service.create_template(
            key=template_key,
            name=f"Dynamic form — {doc.sanitized_filename}",
            description="Auto-generated from user-confirmed detected fields.",
        )

    # Translation runs *before* the version is created, because the provider's
    # detected source language is what the version must record — see
    # `_prepare_translations`. One batched provider call for the whole
    # document; other supported languages get placeholders that
    # `app/translation/backfill.py` replaces on demand.
    translation_stats = TranslationStats()
    translation_started = time.perf_counter()
    prepared = await _prepare_translations(
        db,
        confirmed_fields,
        user_language,
        output_language,
        translation_stats,
        provider=translation_provider,
        fallback_provider=fallback_translation_provider,
        # Detected once per document and persisted; see app/language/.
        document_language=(
            document_language
            if document_language is not None
            else doc.detected_source_language
        ),
    )
    translation_duration = time.perf_counter() - translation_started
    source_language = prepared.source_language
    translations_by_language = prepared.by_language

    version = form_service.create_draft_version(
        form_template_id=template.id,
        # The detected language, not an assumption: the original label text is
        # stored under the language it is actually written in.
        source_language=source_language,
        # Must include output_language itself, not just the source/user
        # languages — otherwise a user who picks an output language that
        # differs from both (e.g. English interface, German output) makes
        # SessionService.create_session() below reject its own freshly
        # created version with "output language is not supported", an
        # unhandled-looking failure for a perfectly normal selection.
        supported_output_languages=_supported_languages(
            source_language, user_language, output_language
        ),
        origin="dynamic_detection",
        pdf_template_key=None,
    )

    learning_service = FormPatternLearningService(db)
    learning_service.record_confirmed_detection_curations(
        detection_result,
        source_language=source_language,
        translations_by_language=translations_by_language,
    )
    global_candidates = learning_service.load_candidates(
        organization_id=None, source_language=source_language
    )
    used_keys: set[str] = set()
    added_field_count = 0
    skipped_field_count = 0
    position = 0
    for detected_field in confirmed_fields:
        key = _unique_key(detected_field.normalized_name, used_keys)
        try:
            field_type = _map_field_type(detected_field)
            learned_question_key: str | None = None
            learned_options_raw: list[dict[str, Any]] | None = None
            learned_translations_raw: dict[str, dict[str, Any]] | None = None
            learned_source_lang: str | None = None
            learned_match = learning_service.match_field_or_choice(
                label=_display_label(detected_field.label or ""),
                option_labels=[o.value for o in (detected_field.options or [])] or None,
                source_language=source_language,
                organization_id=None,
                candidates=global_candidates,
            )
            if learned_match:
                pat, score = learned_match
                if score >= 0.75:
                    learned_source_lang = pat.source_language
                    if pat.canonical_question_key:
                        learned_question_key = pat.canonical_question_key
                    if pat.translations_json:
                        learned_translations_raw = dict(pat.translations_json)
                    if field_type in (
                        "string",
                        "text",
                    ) and pat.canonical_field_type in (
                        "country",
                        "date",
                        "email",
                        "phone",
                        "iban",
                        "number",
                        "integer",
                        "money",
                        "address",
                        "multiline_text",
                        "boolean",
                    ):
                        field_type = (
                            "integer"
                            if pat.canonical_field_type == "number"
                            else pat.canonical_field_type
                        )
                    elif (
                        field_type
                        in ("string", "text", "single_choice", "multiple_choice")
                        and pat.canonical_field_type
                        in ("single_choice", "multiple_choice", "choice")
                        and pat.canonical_options_json
                    ):
                        field_type = (
                            "multiple_choice"
                            if pat.canonical_field_type == "multiple_choice"
                            else "single_choice"
                        )
                        learned_options_raw = list(pat.canonical_options_json)

            display_source_label = _display_label(detected_field.label)
            label_translations = _translations_for(
                display_source_label, translations_by_language
            )
            if learned_translations_raw:
                supported_langs = set(
                    _supported_languages(
                        source_language, user_language, output_language
                    )
                )
                for lang_code, tr_data in learned_translations_raw.items():
                    if (
                        lang_code != source_language
                        and lang_code != learned_source_lang
                        and lang_code in supported_langs
                        and isinstance(tr_data, dict)
                        and tr_data.get("label")
                    ):
                        tr_lbl = str(tr_data["label"]).strip()
                        if (
                            tr_lbl
                            and tr_lbl.lower() != display_source_label.strip().lower()
                        ):
                            label_translations[lang_code] = tr_lbl

            # Options live exclusively in the FormFieldOption rows created
            # via `options=` below (config_validation.py's strict per-type
            # allowlist rejects an "options" key inside `configuration` for
            # choice fields) — both answer validation and the frontend read
            # the real `field.options` relationship, never `configuration`.
            # The stable `value` is always the original detected text
            # (never translated); only the display label is.
            options: list[OptionSchema] = []
            if field_type in _CHOICE_TYPES:
                if detected_field.options:
                    learned_opt_tr_by_val: dict[str, dict[str, str]] = {}
                    for l_opt in learned_options_raw or []:
                        if isinstance(l_opt, dict) and l_opt.get("value"):
                            learned_opt_tr_by_val[
                                str(l_opt["value"]).strip().lower()
                            ] = l_opt.get("translations") or {}
                    for option in detected_field.options:
                        option_translations = _translations_for(
                            option.value, translations_by_language
                        )
                        l_tr = (
                            learned_opt_tr_by_val.get(option.value.strip().lower())
                            or {}
                        )
                        for lang_k, lang_v in l_tr.items():
                            if (
                                lang_k != source_language
                                and lang_k != learned_source_lang
                                and lang_k in option_translations
                                and lang_v
                            ):
                                option_translations[lang_k] = str(lang_v)
                        options.append(
                            OptionSchema(
                                value=option.value,
                                position=option.position,
                                translations=_option_translations(
                                    option.value, source_language, option_translations
                                ),
                            )
                        )
                elif learned_options_raw:
                    for opt_idx, opt_item in enumerate(learned_options_raw, start=1):
                        o_val = str(opt_item.get("value") or "").strip()
                        if not o_val:
                            continue
                        tr_dict = opt_item.get("translations") or {}
                        src_lbl = str(tr_dict.get(source_language) or o_val)
                        option_translations = _translations_for(
                            src_lbl, translations_by_language
                        )
                        for lang_k, lang_v in tr_dict.items():
                            if lang_k != source_language and lang_v:
                                option_translations[lang_k] = str(lang_v)
                        options.append(
                            OptionSchema(
                                value=o_val,
                                position=opt_idx,
                                translations=_option_translations(
                                    src_lbl, source_language, option_translations
                                ),
                            )
                        )

            form_service.add_field_to_draft(
                version.id,
                FieldCreate(
                    key=key,
                    field_type=field_type,
                    # Requiredness comes from evidence, never from habit.
                    # Defaulting an unmarked field to required blocked users
                    # on fields the form never insisted on; `unknown` is
                    # recorded honestly and does not block. See
                    # app/field_detection/requiredness.py. `required` is
                    # derived from this by FormService.
                    requiredness=_resolve_requiredness(detected_field),
                    position=position,
                    question_key=learned_question_key,
                    configuration={},
                    translations=_label_translations(
                        display_source_label, source_language, label_translations
                    ),
                    options=options,
                ),
            )
            added_field_count += 1
            position += 1
        except FormValidationError:
            # One bad candidate (e.g. a choice group whose config still
            # can't be validated) must not fail the whole document when
            # other usable fields exist — skip only this field and keep
            # going. Never logs field content (label/options), only that a
            # skip happened and the detected field_type.
            skipped_field_count += 1
            logger.warning(
                "Skipping one detected field that failed form validation "
                "(field_type=%s); %d field(s) already added, continuing.",
                detected_field.field_type,
                added_field_count,
            )
            continue

    if added_field_count == 0:
        raise FieldDetectionValidationError(
            "No confirmed fields could be turned into usable questions.",
            "field_detection_invalid_result",
        )

    try:
        form_service.publish_version(version.id)
    except FormValidationError as e:
        raise FieldDetectionValidationError(
            str(e), "field_detection_invalid_result"
        ) from e

    logger.info(
        "Question generation result: document=%s questions=%d skipped=%d "
        "version=%s supported_output_languages=%s source_language=%s "
        "detected_source=%s detection_confidence=%s eager_language=%s "
        "deferred_languages=%s unique_texts=%d protected_skipped=%d "
        "catalog_hits=%d persisted_hits=%d cache_hits=%d "
        "primary_provider=%s primary_request_count=%d primary_retry_count=%d "
        "primary_duration=%.2fs primary_status_class=%s "
        "fallback_provider=%s fallback_request_count=%d fallback_duration=%.2fs "
        "fallback_reason=%s translation_total_duration=%.2fs "
        "translated_character_count=%d untranslated_item_count=%d",
        doc.public_id,
        added_field_count,
        skipped_field_count,
        version.status,
        ",".join(version.supported_output_languages or []),
        source_language,
        ",".join(translation_stats.detected_source_languages) or "-",
        (
            f"{translation_stats.detection_confidence:.2f}"
            if translation_stats.detection_confidence is not None
            else "-"
        ),
        user_language,
        ",".join(prepared.deferred_languages) or "-",
        translation_stats.unique_texts,
        translation_stats.protected_skipped,
        translation_stats.catalog_hits,
        translation_stats.persisted_hits,
        translation_stats.cache_hits,
        translation_stats.primary_provider or "-",
        translation_stats.primary_request_count,
        translation_stats.primary_retry_count,
        translation_stats.primary_duration_seconds,
        translation_stats.primary_status_class,
        translation_stats.fallback_provider or "-",
        translation_stats.fallback_request_count,
        translation_stats.fallback_duration_seconds,
        translation_stats.fallback_reason or "-",
        translation_duration,
        translation_stats.translated_character_count,
        translation_stats.unresolved,
    )

    # Question-shape diagnostics: counts only, never a label or an answer.
    _log_question_shape(doc.public_id, confirmed_fields)

    session_service = SessionService(db)
    return session_service.create_session(
        form_version_id=version.id,
        user_language=user_language,
        output_language=output_language,
        current_user_id=current_user_id,
        source_document_id=doc.id,
    )
