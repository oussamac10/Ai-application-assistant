"""Tests for Framework 2 Roo Code Multi-Model Routing & Deterministic AI Bypass."""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from app.ai.embedding.gemini import GeminiEmbeddingProvider
from app.ai.gemini_provider import GeminiAIProvider
from app.ai.mock_provider import MockAIProvider
from app.ai.schemas import ExtractionRequest, ExtractionResult
from app.answers.services import AnswerService
from app.core.config import settings
from app.database.session import SessionLocal
from app.forms.schemas import (
    FieldCreate,
    OptionSchema,
    OptionTranslationSchema,
    TranslationSchema,
)
from app.forms.services import FormService
from app.sessions.services import SessionService


@pytest.fixture(autouse=True)
def clean_db() -> Generator[None, None, None]:
    db = SessionLocal()
    try:
        db.execute(text("TRUNCATE TABLE form_templates CASCADE"))
        db.commit()
        yield
    except Exception:
        db.rollback()
    finally:
        db.close()


class _SpyAIProvider(MockAIProvider):
    """Spy AIProvider that counts calls to extract_value."""

    def __init__(self) -> None:
        super().__init__()
        self.extract_value_calls: int = 0
        self.last_extract_request: ExtractionRequest | None = None

    async def extract_value(self, request: ExtractionRequest) -> ExtractionResult:
        self.extract_value_calls += 1
        self.last_extract_request = request
        return await super().extract_value(request)


def _create_session_with_fields() -> dict[str, Any]:
    db = SessionLocal()
    try:
        form_service = FormService(db)
        session_service = SessionService(db)

        template = form_service.create_template(
            key=f"det-bypass-{uuid.uuid4().hex[:8]}",
            name="Deterministic Bypass Test Form",
        )
        version = form_service.create_draft_version(
            form_template_id=template.id,
            source_language="de",
            supported_output_languages=["de"],
        )

        field_specs = [
            ("email_field", "email", "E-Mail-Adresse"),
            ("phone_field", "phone", "Telefonnummer"),
            ("iban_field", "iban", "IBAN"),
            ("date_field", "date", "Geburtsdatum"),
            ("integer_field", "integer", "Anzahl Kinder"),
            ("decimal_field", "decimal", "Wohnfläche"),
            ("number_field", "number", "Zimmeranzahl"),
        ]
        for idx, (key, ftype, label) in enumerate(field_specs, start=1):
            form_service.add_field_to_draft(
                version.id,
                FieldCreate(
                    key=key,
                    field_type=ftype,
                    required=True,
                    position=idx,
                    translations=[TranslationSchema(language="de", label=label)],
                ),
            )

        form_service.add_field_to_draft(
            version.id,
            FieldCreate(
                key="housing_type",
                field_type="single_choice",
                required=False,
                position=8,
                translations=[TranslationSchema(language="de", label="Wohnungsart")],
                options=[
                    OptionSchema(
                        value="miete",
                        position=1,
                        translations=[
                            OptionTranslationSchema(language="de", label="Mietwohnung")
                        ],
                    ),
                    OptionSchema(
                        value="eigentum",
                        position=2,
                        translations=[
                            OptionTranslationSchema(
                                language="de", label="Eigentumswohnung"
                            )
                        ],
                    ),
                ],
            ),
        )

        form_service.publish_version(version.id)
        session, token = session_service.create_session(
            form_version_id=version.id,
            user_language="en",
            output_language="de",
        )
        db.commit()
        session_service.start_session(session.public_id, token)

        db.refresh(version)
        fields = {f.key: f.id for f in version.fields}
        return {
            "session_id": session.public_id,
            "token": token,
            "field_ids": fields,
        }
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_key", "raw_answer", "expected_norm", "expected_output"),
    [
        (
            "email_field",
            "applicant@example.org",
            "applicant@example.org",
            "applicant@example.org",
        ),
        ("phone_field", "+49 30 1234567", "+49 30 1234567", "+49 30 1234567"),
        (
            "iban_field",
            "DE89 3704 0044 0532 0130 00",
            "DE89370400440532013000",
            "DE89370400440532013000",
        ),
        ("date_field", "1995-04-12", "1995-04-12", "1995-04-12"),
        ("date_field", "12.04.1995", "1995-04-12", "1995-04-12"),
        ("integer_field", "3", 3, "3"),
        ("decimal_field", "72.5", 72.5, "72.5"),
        ("number_field", "4", 4, "4"),
    ],
)
async def test_valid_deterministic_types_make_zero_ai_extract_calls(
    field_key: str,
    raw_answer: str,
    expected_norm: Any,
    expected_output: str,
) -> None:
    setup = _create_session_with_fields()
    spy = _SpyAIProvider()
    db = SessionLocal()
    try:
        service = AnswerService(db, ai_provider=spy)
        answer = await service.submit_answer(
            session_id=setup["session_id"],
            field_id=setup["field_ids"][field_key],
            original_answer=raw_answer,
            raw_token=setup["token"],
        )

        assert spy.extract_value_calls == 0
        assert answer.normalized_value == expected_norm
        assert answer.output_value == expected_output
        assert answer.validation_status == "valid"
        assert answer.status == "awaiting_confirmation"
        assert answer.translation_status == "not_required"
        assert getattr(answer, "requires_confirmation", False) is True
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_key", "invalid_answer"),
    [
        ("iban_field", "DE00 3704 0044 0532 0130 00"),
        ("iban_field", "not-an-iban"),
        ("email_field", "not-an-email-address"),
        ("phone_field", "abc"),
    ],
)
async def test_invalid_strict_format_types_fail_deterministically_with_zero_ai_calls(
    field_key: str,
    invalid_answer: str,
) -> None:
    setup = _create_session_with_fields()
    spy = _SpyAIProvider()
    db = SessionLocal()
    try:
        service = AnswerService(db, ai_provider=spy)
        answer = await service.submit_answer(
            session_id=setup["session_id"],
            field_id=setup["field_ids"][field_key],
            original_answer=invalid_answer,
            raw_token=setup["token"],
        )

        assert spy.extract_value_calls == 0
        assert answer.validation_status == "invalid"
        assert answer.status == "needs_clarification"
        assert bool(getattr(answer, "clarification_question", ""))
    finally:
        db.close()


@pytest.mark.asyncio
async def test_natural_language_numeric_or_date_answer_falls_through_to_ai_provider() -> (
    None
):
    setup = _create_session_with_fields()
    spy = _SpyAIProvider()
    db = SessionLocal()
    try:
        service = AnswerService(db, ai_provider=spy)
        await service.submit_answer(
            session_id=setup["session_id"],
            field_id=setup["field_ids"]["integer_field"],
            original_answer="around 50",
            raw_token=setup["token"],
        )
        assert spy.extract_value_calls == 1

        await service.submit_answer(
            session_id=setup["session_id"],
            field_id=setup["field_ids"]["date_field"],
            original_answer="next May",
            raw_token=setup["token"],
        )
        assert spy.extract_value_calls == 2
    finally:
        db.close()


@pytest.mark.asyncio
async def test_gemini_embedding_provider_batches_into_single_batch_embed_contents_post() -> (
    None
):
    assert settings.GEMINI_EMBEDDING_MODEL == "gemini-embedding-001"
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key")
    assert provider._model == "gemini-embedding-001"

    texts = ["Vorname", "Nachname", "Geburtsdatum", "IBAN Bankverbindung"]
    fake_embeddings = [
        {"values": [float(i + 1)] + [0.0] * (provider.DIMENSIONS - 1)}
        for i in range(len(texts))
    ]

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"embeddings": fake_embeddings}

    with patch.object(
        provider._client, "post", new_callable=AsyncMock, return_value=mock_response
    ) as mock_post:
        vectors = await provider.get_embeddings(texts)

        assert mock_post.call_count == 1
        called_url = mock_post.call_args.args[0]
        called_payload = mock_post.call_args.kwargs["json"]
        called_headers = mock_post.call_args.kwargs["headers"]

        assert called_url.endswith("/models/gemini-embedding-001:batchEmbedContents")
        assert called_headers["x-goog-api-key"] == "test-gemini-key"
        assert len(called_payload["requests"]) == 4
        assert called_payload["requests"][0] == {
            "model": "models/gemini-embedding-001",
            "content": {"parts": [{"text": "Vorname"}]},
        }
        assert len(vectors) == 4
        assert all(len(v) == provider.DIMENSIONS for v in vectors)

        # Second call with same texts hits in-memory cache (0 additional HTTP requests)
        cached_vectors = await provider.get_embeddings(texts)
        assert mock_post.call_count == 1
        assert cached_vectors == vectors


@pytest.mark.asyncio
async def test_gemini_ai_provider_exposes_last_usage_token_metering() -> None:
    provider = GeminiAIProvider(
        api_key="test-gemini-key",
        model="gemini-3.5-flash",
        timeout_seconds=5,
        max_retries=0,
    )
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "normalizedValue": "Berlin",
                                    "outputValue": "Berlin",
                                    "requiresClarification": False,
                                    "uncertainties": [],
                                }
                            )
                        }
                    ],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 142,
            "candidatesTokenCount": 28,
            "totalTokenCount": 170,
        },
    }

    with patch.object(
        provider._client, "post", new_callable=AsyncMock, return_value=resp
    ):
        await provider.extract_value(
            ExtractionRequest(
                fieldType="string",
                answer="Berlin",
                userLanguage="en",
                sourceLanguage="de",
                outputLanguage="de",
            )
        )

    assert provider.last_usage == {
        "promptTokenCount": 142,
        "candidatesTokenCount": 28,
        "totalTokenCount": 170,
    }


@pytest.mark.asyncio
async def test_get_translated_field_batches_label_and_options_when_azure_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _create_session_with_fields()
    monkeypatch.setattr(settings, "TRANSLATION_PROVIDER", "azure")
    monkeypatch.setattr(settings, "AZURE_TRANSLATOR_ENABLED", True)
    monkeypatch.setattr(settings, "AZURE_TRANSLATOR_API_KEY", "test-azure-key")

    batch_calls: list[list[str]] = []

    async def _fake_translate_texts(
        texts: Any,
        target_language: str,
        provider: Any,
        fallback_provider: Any = None,
        source_language: str | None = None,
        **kwargs: Any,
    ) -> dict[str, str]:
        text_list = list(texts)
        batch_calls.append(text_list)
        return {t: f"[Azure {target_language}] {t}" for t in text_list}

    db = SessionLocal()
    try:
        with patch(
            "app.answers.services.translate_texts", side_effect=_fake_translate_texts
        ):
            service = AnswerService(db, ai_provider=_SpyAIProvider())
            field_data = await service.get_current_field(
                setup["session_id"],
                setup["token"],
                focus_field_id=setup["field_ids"]["housing_type"],
            )

        assert len(batch_calls) == 1
        assert set(batch_calls[0]) == {
            "Wohnungsart",
            "Mietwohnung",
            "Eigentumswohnung",
        }
        assert field_data["label"] == "[Azure en] Wohnungsart"
        assert field_data["options"] == [
            {"value": "miete", "label": "[Azure en] Mietwohnung"},
            {"value": "eigentum", "label": "[Azure en] Eigentumswohnung"},
        ]
    finally:
        db.close()
