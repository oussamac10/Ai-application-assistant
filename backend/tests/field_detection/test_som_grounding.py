"""Tests for Set-of-Mark (SoM) Visual & Structural Grounding.

Covers:
1. Deterministic `[#1]..[#N]` anchor collection across AcroForm widgets,
   `box`/`underline`/`cell` ruled regions, and `[_]`/`(_)` selection marks.
2. Unclaimed `underline` sub-caption-below-line (`(Name, Vorname)`), `box`,
   table/grid `cell`, and selection-mark cluster recovery via
   `SetOfMarkGroundingEngine` / `resolve_unclaimed_anchors`.
3. Multimodal Gemini Vision SoM JSON response parsing, strict Pydantic
   `ConfigDict(extra="forbid")` schema validation (rejecting invented
   coordinates or confidence scores), `render_som_annotated_page_png` badge
   rendering, and mocked `httpx` integration (zero paid AI calls).
4. `HybridFieldDetectionProvider` recovering low-coverage pages via SoM
   grounding at zero Azure cost.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path

import fitz
import httpx
import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.field_detection.providers.base import (
    AcroFormWidgetInput,
    BoundingBox,
    DetectedFieldCandidate,
    DetectionDocumentInput,
    DetectionPageInput,
    DetectionResult,
    DetectionToken,
    RuledRegion,
)
from app.field_detection.providers.hybrid import (
    REASON_LOCAL_SUFFICIENT,
    HybridFieldDetectionProvider,
)
from app.field_detection.providers.local import LocalFieldDetectionProvider
from app.field_detection.som_grounding import (
    SetOfMarkGroundingEngine,
    SoMAnchor,
    parse_som_grounding_response,
    render_som_annotated_page_png,
    resolve_unclaimed_anchors,
)


@pytest.fixture(autouse=True)
def _restore_som_settings() -> Generator[None, None, None]:
    orig = (
        settings.HYBRID_SOM_GROUNDING_ENABLED,
        settings.HYBRID_SOM_MAX_PAGES,
        settings.HYBRID_LOCAL_QUALITY_THRESHOLD,
        settings.HYBRID_MIN_LABEL_COVERAGE,
        settings.HYBRID_MIN_MARK_COVERAGE,
        settings.GEMINI_API_KEY,
        settings.AI_PROVIDER,
    )
    yield
    (
        settings.HYBRID_SOM_GROUNDING_ENABLED,
        settings.HYBRID_SOM_MAX_PAGES,
        settings.HYBRID_LOCAL_QUALITY_THRESHOLD,
        settings.HYBRID_MIN_LABEL_COVERAGE,
        settings.HYBRID_MIN_MARK_COVERAGE,
        settings.GEMINI_API_KEY,
        settings.AI_PROVIDER,
    ) = orig


def _tok(
    text: str,
    x: float,
    y: float,
    width: float | None = None,
    height: float = 10.0,
) -> DetectionToken:
    w = width if width is not None else max(float(len(text) * 5), 8.0)
    return DetectionToken(
        text=text,
        confidence=0.98,
        bounding_box=BoundingBox(x=x, y=y, width=w, height=height),
        source="native",
    )


def _line_tokens(text: str, x_start: float, y: float) -> list[DetectionToken]:
    out: list[DetectionToken] = []
    cursor = x_start
    for word in text.split():
        w = max(float(len(word) * 5), 8.0)
        out.append(_tok(word, cursor, y, width=w))
        cursor += w + 4.0
    return out


# ---------------------------------------------------------------------------
# 1. Deterministic Set-of-Mark Anchor Collection
# ---------------------------------------------------------------------------


def test_collect_page_anchors_assigns_deterministic_1_based_marks() -> None:
    widget = AcroFormWidgetInput(
        field_name="txtAntragsteller",
        field_type="text",
        rect=BoundingBox(120.0, 80.0, 160.0, 18.0),
        page_number=1,
    )
    underline = RuledRegion(
        kind="underline",
        page_number=1,
        bounding_box=BoundingBox(120.0, 140.0, 180.0, 1.0),
    )
    cell = RuledRegion(
        kind="cell",
        page_number=1,
        bounding_box=BoundingBox(60.0, 200.0, 200.0, 32.0),
    )
    mark_tok = _tok("[_]", 60.0, 260.0, width=10.0, height=10.0)

    page = DetectionPageInput(
        page_number=1,
        width=595.0,
        height=842.0,
        tokens=(mark_tok,),
        ruled_regions=(cell, underline),
    )
    claimed_candidate = DetectedFieldCandidate(
        candidate_key="c1",
        page_number=1,
        label="Antragsteller",
        normalized_name="antragsteller",
        field_type="text",
        confidence=0.9,
        source="acroform",
        input_bounding_box=BoundingBox(120.0, 80.0, 160.0, 18.0),
    )

    engine = SetOfMarkGroundingEngine()
    anchors = engine.collect_page_anchors(
        page,
        acroform_widgets=(widget,),
        existing_candidates=(claimed_candidate,),
    )

    assert [a.anchor_id for a in anchors] == [1, 2, 3, 4]
    assert [a.mark_tag for a in anchors] == ["[#1]", "[#2]", "[#3]", "[#4]"]
    assert [a.kind for a in anchors] == [
        "acroform_widget",
        "underline",
        "cell",
        "checkbox_mark",
    ]
    assert anchors[0].claimed is True
    assert anchors[1].claimed is False
    assert anchors[2].claimed is False
    assert anchors[3].claimed is False
    assert anchors[1].bounding_box == underline.bounding_box


# ---------------------------------------------------------------------------
# 2. Deterministic Unclaimed Anchor Recovery (Sub-Caption Below, Cells, Boxes)
# ---------------------------------------------------------------------------


def test_resolve_unclaimed_anchors_recovers_caption_below_line_and_long_box_label() -> (
    None
):
    """Forms frequently place `(Name, Vorname)` or `(Ort, Datum)` directly
    *below* an underline, or place a >9-word label above a box that
    `visual_fields.py` drops. `resolve_unclaimed_anchors` recovers both while
    preserving the exact anchor coordinates.
    """
    underline_name = RuledRegion(
        kind="underline",
        page_number=1,
        bounding_box=BoundingBox(60.0, 120.0, 200.0, 1.0),
    )
    underline_date = RuledRegion(
        kind="underline",
        page_number=1,
        bounding_box=BoundingBox(300.0, 120.0, 160.0, 1.0),
    )
    long_caption_box = RuledRegion(
        kind="box",
        page_number=1,
        bounding_box=BoundingBox(60.0, 220.0, 320.0, 40.0),
    )

    tokens = [
        # Sub-captions placed directly *below* the underlines (y = 126 > 120)
        *_line_tokens("(Name, Vorname)", 65.0, 126.0),
        *_line_tokens("(Geburtsdatum)", 305.0, 126.0),
        # 11-word caption above the box (exceeds MAX_LABEL_WORDS=9 in visual_fields.py)
        *_line_tokens(
            "Vollständige Anschrift und Kontaktdaten des derzeitigen Arbeitgebers oder der Bildungseinrichtung *",
            60.0,
            202.0,
        ),
    ]
    page = DetectionPageInput(
        page_number=1,
        width=595.0,
        height=842.0,
        tokens=tuple(tokens),
        ruled_regions=(underline_name, underline_date, long_caption_box),
    )

    recovered = resolve_unclaimed_anchors(page, existing_candidates=())
    by_label = {c.label: c for c in recovered}

    assert "Name, Vorname" in by_label
    assert "Geburtsdatum" in by_label
    assert by_label["Geburtsdatum"].field_type == "date"

    long_field = next(c for c in recovered if "Arbeitgebers" in c.label)
    assert long_field.field_type == "multiline_text"
    assert long_field.required is True
    assert long_field.input_bounding_box == long_caption_box.bounding_box


def test_resolve_unclaimed_anchors_recovers_table_cells_with_headers_and_row_context() -> (
    None
):
    """A 2-column or row-labelled grid table skipped by `grid_tables.py`
    (which requires >=3 columns and zero printed words in data rows) is
    recovered by pairing empty data cells with their column header and row
    context.
    """
    # Row 0: Header cells
    hdr_col0 = RuledRegion("cell", 1, BoundingBox(50.0, 100.0, 120.0, 24.0))
    hdr_col1 = RuledRegion("cell", 1, BoundingBox(170.0, 100.0, 150.0, 24.0))
    hdr_col2 = RuledRegion("cell", 1, BoundingBox(320.0, 100.0, 140.0, 24.0))

    # Row 1: Data row 1 with pre-printed row label in col 0 ("Kind 1") and empty input cells in col 1 & 2
    r1_col0 = RuledRegion("cell", 1, BoundingBox(50.0, 124.0, 120.0, 24.0))
    r1_col1 = RuledRegion("cell", 1, BoundingBox(170.0, 124.0, 150.0, 24.0))
    r1_col2 = RuledRegion("cell", 1, BoundingBox(320.0, 124.0, 140.0, 24.0))

    tokens = [
        *_line_tokens("Person", 56.0, 106.0),
        *_line_tokens("Vorname", 176.0, 106.0),
        *_line_tokens("Geburtsdatum", 326.0, 106.0),
        *_line_tokens("Kind 1", 56.0, 130.0),
    ]
    page = DetectionPageInput(
        page_number=1,
        width=595.0,
        height=842.0,
        tokens=tuple(tokens),
        ruled_regions=(hdr_col0, hdr_col1, hdr_col2, r1_col0, r1_col1, r1_col2),
    )

    recovered = resolve_unclaimed_anchors(page, existing_candidates=())
    labels = {c.label: c for c in recovered}

    assert "Kind 1 – Vorname" in labels
    assert "Kind 1 – Geburtsdatum" in labels
    assert labels["Kind 1 – Geburtsdatum"].field_type == "date"
    # Coordinates come strictly from the unclaimed cell bounding box (with 2pt inset)
    in_box = labels["Kind 1 – Vorname"].input_bounding_box
    assert in_box is not None
    assert in_box.x == pytest.approx(172.0)
    assert in_box.y == pytest.approx(125.5)


# ---------------------------------------------------------------------------
# 3. Multimodal SoM JSON Parsing, Strict Pydantic Validation & Coordinate Lock
# ---------------------------------------------------------------------------


def test_parse_som_grounding_response_preserves_exact_anchor_coordinates_and_groups() -> (
    None
):
    anchors = [
        SoMAnchor(
            anchor_id=1,
            page_number=1,
            kind="box",
            bounding_box=BoundingBox(100.0, 150.0, 220.0, 22.0),
            source="native",
        ),
        SoMAnchor(
            anchor_id=2,
            page_number=1,
            kind="checkbox_mark",
            bounding_box=BoundingBox(100.0, 210.0, 12.0, 12.0),
            source="native",
        ),
        SoMAnchor(
            anchor_id=3,
            page_number=1,
            kind="checkbox_mark",
            bounding_box=BoundingBox(180.0, 210.0, 12.0, 12.0),
            source="native",
        ),
        SoMAnchor(
            anchor_id=4,
            page_number=1,
            kind="cell",
            bounding_box=BoundingBox(100.0, 280.0, 140.0, 24.0),
            source="native",
        ),
    ]

    llm_json = json.dumps(
        {
            "anchors": [
                {
                    "anchor_id": 1,
                    "label": "Familienname *",
                    "field_type": "text",
                    "required": True,
                    "group_id": None,
                    "option_label": None,
                    "table_key": None,
                    "row_index": None,
                    "column_header": None,
                },
                {
                    "anchor_id": 2,
                    "label": "Aufenthaltszweck",
                    "field_type": "radio",
                    "required": True,
                    "group_id": "purpose_group",
                    "option_label": "Erwerbstätigkeit",
                    "table_key": None,
                    "row_index": None,
                    "column_header": None,
                },
                {
                    "anchor_id": 3,
                    "label": "Aufenthaltszweck",
                    "field_type": "radio",
                    "required": True,
                    "group_id": "purpose_group",
                    "option_label": "Studium",
                    "table_key": None,
                    "row_index": None,
                    "column_header": None,
                },
                {
                    "anchor_id": 4,
                    "label": "Geburtsdatum",
                    "field_type": "date",
                    "required": False,
                    "group_id": None,
                    "option_label": None,
                    "table_key": "kinder",
                    "row_index": 1,
                    "column_header": "Geburtsdatum",
                },
            ]
        }
    )

    candidates = parse_som_grounding_response(llm_json, anchors, page_number=1)
    by_name = {c.normalized_name: c for c in candidates}

    assert "familienname" in by_name
    fam = by_name["familienname"]
    assert fam.label == "Familienname"
    assert fam.required is True
    # Exact geometric anchor coordinates preserved verbatim
    assert fam.input_bounding_box == anchors[0].bounding_box

    assert "aufenthaltszweck" in by_name
    grp = by_name["aufenthaltszweck"]
    assert grp.field_type == "radio"
    assert grp.options == ("Erwerbstätigkeit", "Studium")
    assert grp.input_bounding_box == BoundingBox(100.0, 210.0, 92.0, 12.0)

    assert "kinder_1_geburtsdatum" in by_name
    tbl = by_name["kinder_1_geburtsdatum"]
    assert tbl.field_type == "date"
    assert tbl.input_bounding_box == anchors[3].bounding_box


def test_parse_som_grounding_response_rejects_invented_coordinates_or_confidence() -> (
    None
):
    """Strict `ConfigDict(extra='forbid')` ensures the LLM can never inject
    `bounding_box`, `confidence`, or unknown keys.
    """
    anchors = [
        SoMAnchor(
            anchor_id=1,
            page_number=1,
            kind="box",
            bounding_box=BoundingBox(50.0, 50.0, 100.0, 20.0),
            source="native",
        )
    ]

    with pytest.raises(ValidationError):
        parse_som_grounding_response(
            {
                "anchors": [
                    {
                        "anchor_id": 1,
                        "label": "Vorname",
                        "field_type": "text",
                        "confidence": 0.99,  # Forbidden extra field
                    }
                ]
            },
            anchors,
            page_number=1,
        )

    with pytest.raises(ValidationError):
        parse_som_grounding_response(
            {
                "anchors": [
                    {
                        "anchor_id": 1,
                        "label": "Vorname",
                        "field_type": "text",
                        "bounding_box": {"x": 1, "y": 2, "width": 3, "height": 4},
                    }
                ]
            },
            anchors,
            page_number=1,
        )


def test_ground_page_with_vision_uses_x_goog_api_key_header_and_renders_badges(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "som_test.pdf"
    doc = fitz.open()
    p = doc.new_page(width=595, height=842)
    p.insert_text(fitz.Point(60, 100), "Antragsteller:")
    p.draw_rect(fitz.Rect(60, 110, 240, 132), color=(0, 0, 0), width=1)
    doc.save(pdf_path)
    doc.close()

    anchor = SoMAnchor(
        anchor_id=1,
        page_number=1,
        kind="box",
        bounding_box=BoundingBox(60.0, 110.0, 180.0, 22.0),
        source="native",
    )

    png_bytes = render_som_annotated_page_png(pdf_path, 1, [anchor])
    assert png_bytes.startswith(b"\x89PNG")

    captured_requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "anchors": [
                                                {
                                                    "anchor_id": 1,
                                                    "label": "Antragsteller",
                                                    "field_type": "text",
                                                    "required": True,
                                                    "group_id": None,
                                                    "option_label": None,
                                                    "table_key": None,
                                                    "row_index": None,
                                                    "column_header": None,
                                                }
                                            ]
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    mock_client = httpx.Client(transport=httpx.MockTransport(_handler))
    engine = SetOfMarkGroundingEngine(
        api_key="test-gemini-som-key",
        http_client=mock_client,
        vision_enabled=True,
    )
    page_input = DetectionPageInput(
        page_number=1,
        width=595.0,
        height=842.0,
        tokens=tuple(_line_tokens("Antragsteller:", 60.0, 92.0)),
        ruled_regions=(RuledRegion("box", 1, anchor.bounding_box),),
    )

    grounded = engine.ground_page_with_vision(
        page_input, [anchor], source_pdf_path=pdf_path
    )

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.headers.get("x-goog-api-key") == "test-gemini-som-key"
    assert "key=" not in str(req.url)
    assert len(grounded) == 1
    assert grounded[0].label == "Antragsteller"
    assert grounded[0].input_bounding_box == anchor.bounding_box


# ---------------------------------------------------------------------------
# 4. HybridFieldDetectionProvider Recovering Low-Coverage Pages Without Azure
# ---------------------------------------------------------------------------


class _SpyAzureProvider:
    provider_name = "azure"
    provider_version = "1"

    def __init__(self) -> None:
        self.calls = 0

    def detect(self, document: DetectionDocumentInput) -> DetectionResult:
        self.calls += 1
        return DetectionResult("azure", "1", ())


def test_hybrid_provider_recovers_low_coverage_page_via_som_without_calling_azure() -> (
    None
):
    """When a page has label lines and unclaimed geometric anchors that the
    strict local pass dropped (e.g. >9-word required labels above boxes or
    sub-captions below underlines), `HybridFieldDetectionProvider` runs SoM
    grounding, recovers all fields, satisfies quality & coverage thresholds,
    and avoids calling paid Azure (`azure.calls == 0`).
    """
    tokens: list[DetectionToken] = []
    regions: list[RuledRegion] = []

    # 8 fields whose labels have 10 words + trailing '*', so `coverage.py`
    # counts all 8 as label lines (<=12 words, trailing '*'), while
    # `visual_fields.py` drops all 8 because `MAX_LABEL_WORDS = 9`!
    for i in range(8):
        y_label = 60.0 + i * 70.0
        y_box = y_label + 14.0
        label_text = (
            f"Feld Nummer {i + 1} vollständige Angaben zur Person und Anschrift hier *"
        )
        tokens.extend(_line_tokens(label_text, 50.0, y_label))
        regions.append(
            RuledRegion(
                kind="box",
                page_number=1,
                bounding_box=BoundingBox(50.0, y_box, 300.0, 22.0),
            )
        )

    page = DetectionPageInput(
        page_number=1,
        width=595.0,
        height=842.0,
        tokens=tuple(tokens),
        ruled_regions=tuple(regions),
    )
    document = DetectionDocumentInput(page_count=1, pages=(page,))

    # Verify the raw local pass alone drops these 8 fields (0 candidates -> 0.0 coverage)
    local_provider = LocalFieldDetectionProvider()
    raw_local = local_provider.detect(document)
    assert len(raw_local.fields) == 0

    # Now run through HybridFieldDetectionProvider with a spy Azure provider
    azure_spy = _SpyAzureProvider()
    hybrid = HybridFieldDetectionProvider(
        local_provider=local_provider,
        azure_provider=azure_spy,
    )
    result = hybrid.detect(document)

    assert azure_spy.calls == 0
    assert len(result.fields) == 8
    assert hybrid.last_decision is not None
    assert hybrid.last_decision.reason == REASON_LOCAL_SUFFICIENT
    assert hybrid.last_decision.escalated is False


def test_is_vision_enabled_requires_explicit_hybrid_som_grounding_enabled_flag() -> (
    None
):
    """Multimodal Gemini Vision HTTP calls must be strictly opt-in via
    `HYBRID_SOM_GROUNDING_ENABLED=True`, never implicitly triggered just because
    `AI_PROVIDER='gemini'`.
    """
    settings.AI_PROVIDER = "gemini"
    settings.GEMINI_API_KEY = "test-gemini-key"
    settings.HYBRID_SOM_GROUNDING_ENABLED = False

    engine = SetOfMarkGroundingEngine()
    assert engine._is_vision_enabled() is False

    settings.HYBRID_SOM_GROUNDING_ENABLED = True
    assert engine._is_vision_enabled() is True

    settings.GEMINI_API_KEY = None
    assert engine._is_vision_enabled() is False


def test_hybrid_provider_adopts_som_result_when_coverage_improves_despite_slight_confidence_dip() -> (
    None
):
    """When the local pass finds 8 high-confidence (0.95) fields out of 16
    required fields on a page (label_coverage = 0.50 < 0.60), its weighted
    quality score is 0.9925. When SoM grounding recovers the remaining 8 fields
    at deterministic confidence 0.78, average confidence slightly dips (quality
    score ~0.9798 >= 0.55) while label_coverage jumps from 0.50 to 1.00.
    `HybridFieldDetectionProvider` must adopt `som_result` and avoid Azure.
    """
    tokens: list[DetectionToken] = []
    regions: list[RuledRegion] = []
    pre_detected: list[DetectedFieldCandidate] = []

    for i in range(16):
        y_label = 40.0 + i * 45.0
        y_box = y_label + 12.0
        box = BoundingBox(50.0, y_box, 260.0, 18.0)
        regions.append(RuledRegion("box", 1, box))
        if i < 8:
            short_label = f"Kurzfeld {i + 1} *"
            tokens.extend(_line_tokens(short_label, 50.0, y_label))
            pre_detected.append(
                DetectedFieldCandidate(
                    candidate_key=f"pre-{i}",
                    page_number=1,
                    label=f"Kurzfeld {i + 1}",
                    normalized_name=f"kurzfeld_{i + 1}",
                    field_type="text",
                    confidence=0.95,
                    source="native",
                    required=True,
                    input_bounding_box=box,
                )
            )
        else:
            # 10-word label dropped by visual_fields.py (MAX_LABEL_WORDS=9)
            long_label = f"Langfeld Nummer {i + 1} mit ausführlicher Beschreibung für den Antragsteller *"
            tokens.extend(_line_tokens(long_label, 50.0, y_label))

    page = DetectionPageInput(
        page_number=1,
        width=595.0,
        height=842.0,
        tokens=tuple(tokens),
        ruled_regions=tuple(regions),
    )
    document = DetectionDocumentInput(page_count=1, pages=(page,))

    class _HighConfPartialLocalProvider:
        provider_name = "local"
        provider_version = "1"

        def detect(self, doc: DetectionDocumentInput) -> DetectionResult:
            return DetectionResult("local", "1", tuple(pre_detected))

    azure_spy = _SpyAzureProvider()
    hybrid = HybridFieldDetectionProvider(
        local_provider=_HighConfPartialLocalProvider(),
        azure_provider=azure_spy,
    )
    result = hybrid.detect(document)

    assert azure_spy.calls == 0
    assert len(result.fields) == 16
    assert hybrid.last_decision is not None
    assert hybrid.last_decision.reason == REASON_LOCAL_SUFFICIENT
    assert hybrid.last_decision.local_coverage is not None
    assert hybrid.last_decision.local_coverage.label_coverage == 1.0
