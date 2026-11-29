"""Unit tests for upgraded raster/scanned PDF and flat-PDF geometric anchor
extraction in `app.field_detection.extraction`:
- 2D table grid `RuledRegion(kind="cell")` detection on scanned/raster PDFs
- Small unfilled square raster checkbox marker (`[_]`) token extraction and
  confirmed-text overlap filtering
- Light-shaded borderless vector input boxes (`dtype in ("f", "fs")`) that do
  not enclose another sub-grid
"""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest
from PIL import Image, ImageDraw

import app.main  # noqa: F401
from app.field_detection.extraction import (
    _extract_raster_ruled_regions,
    extract_native_document_input,
    extract_ocr_document_input,
    extract_raster_markers_and_cells,
)
from app.ocr.models import OCRPage, OCRResult


def _wrap_pil_image_as_a4_pdf(img: Image.Image, pdf_path: Path) -> None:
    png_path = pdf_path.with_suffix(".png")
    img.save(png_path, format="PNG")
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, filename=str(png_path))
    doc.save(str(pdf_path))
    doc.close()


def test_extract_raster_ruled_regions_detects_2d_table_grid_cells(
    tmp_path: Path,
) -> None:
    """When horizontal and vertical rules intersect into multi-column rows on a
    scanned/raster PDF, `_extract_raster_ruled_regions` and
    `extract_raster_markers_and_cells` emit `RuledRegion(kind="cell")` for each
    cell while preserving standalone 1-cell boxes as `kind="box"` and lines as
    `kind="underline"`."""
    w, h = 2480, 3509
    img = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(img)

    # 1. A 2-row x 3-column table grid at y = 400..640 (row height 120px),
    #    x = 200..2200 with interior column dividers at x = 850 and x = 1550.
    table_x0, table_x1 = 200, 2200
    col_dividers = [850, 1550]
    row_ys = [400, 520, 640]
    for ry in row_ys:
        draw.line([(table_x0, ry), (table_x1, ry)], fill=(60, 60, 60), width=4)
    for vx in [table_x0, *col_dividers, table_x1]:
        draw.line([(vx, row_ys[0]), (vx, row_ys[-1])], fill=(60, 60, 60), width=4)

    # 2. A standalone 1-cell input box below the table at y = 900..1010.
    draw.rectangle([200, 900, 2200, 1010], outline=(60, 60, 60), width=4)

    # 3. A standalone horizontal underline at y = 1300.
    draw.line([(200, 1300), (1400, 1300)], fill=(60, 60, 60), width=4)

    pdf_path = tmp_path / "raster_table.pdf"
    _wrap_pil_image_as_a4_pdf(img, pdf_path)

    doc = fitz.open(pdf_path)
    try:
        page = doc.load_page(0)
        regions = _extract_raster_ruled_regions(page, 1, w, h, tokens=[])
    finally:
        doc.close()

    cells = [r for r in regions if r.kind == "cell"]
    boxes = [r for r in regions if r.kind == "box"]
    underlines = [r for r in regions if r.kind == "underline"]

    # 2 rows * 3 columns = 6 grid cells
    assert len(cells) == 6
    assert len(boxes) == 1
    assert len(underlines) == 1

    # Verify the two rows and three columns are spatially distinct in OCR pixel space
    row1_cells = sorted(
        [c for c in cells if abs(c.bounding_box.y - 400) < 30],
        key=lambda c: c.bounding_box.x,
    )
    row2_cells = sorted(
        [c for c in cells if abs(c.bounding_box.y - 520) < 30],
        key=lambda c: c.bounding_box.x,
    )
    assert len(row1_cells) == 3
    assert len(row2_cells) == 3
    assert row1_cells[0].bounding_box.x == pytest.approx(200, abs=25)
    assert row1_cells[1].bounding_box.x == pytest.approx(850, abs=25)
    assert row1_cells[2].bounding_box.x == pytest.approx(1550, abs=25)


def test_extract_ocr_document_input_detects_raster_checkboxes_and_filters_text_overlap(
    tmp_path: Path,
) -> None:
    """Small unfilled square raster checkboxes (8-28px at 150 DPI, i.e. ~16-56px
    at 300 DPI, empty interior, squareness within 0.35) are emitted as
    `DetectionToken(text="[_]", confidence=0.9, source="ocr")`, while squares
    overlapping confirmed text tokens or filled squares are ignored."""
    w, h = 2480, 3509
    img = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(img)

    # Two valid unfilled 32x32px checkboxes at 300 DPI (~16x16px at 150 DPI)
    draw.rectangle([240, 600, 272, 632], outline=(40, 40, 40), width=4)
    draw.rectangle([740, 600, 772, 632], outline=(40, 40, 40), width=4)

    # One small square overlapping a confirmed OCR text token ("1") -> must be filtered out
    draw.rectangle([240, 800, 272, 832], outline=(40, 40, 40), width=4)

    # One solid filled square -> must be filtered out (non-empty interior)
    draw.rectangle([240, 1000, 272, 1032], fill=(40, 40, 40), outline=(40, 40, 40))

    pdf_path = tmp_path / "raster_checkboxes.pdf"
    _wrap_pil_image_as_a4_pdf(img, pdf_path)

    ocr_result = OCRResult(language="de")
    ocr_result.pages = [
        OCRPage(
            page_number=1,
            width=w,
            height=h,
            text="Ledig Verheiratet 1",
            average_confidence=95.0,
            lines=[
                {
                    "text": "Ledig Verheiratet",
                    "confidence": 95.0,
                    "boundingBox": {"x": 290, "y": 598, "width": 700, "height": 36},
                    "words": [
                        {
                            "text": "Ledig",
                            "confidence": 96.0,
                            "boundingBox": {
                                "x": 290,
                                "y": 598,
                                "width": 120,
                                "height": 36,
                            },
                        },
                        {
                            "text": "Verheiratet",
                            "confidence": 95.0,
                            "boundingBox": {
                                "x": 790,
                                "y": 598,
                                "width": 210,
                                "height": 36,
                            },
                        },
                    ],
                },
                {
                    "text": "1",
                    "confidence": 94.0,
                    "boundingBox": {"x": 244, "y": 804, "width": 24, "height": 24},
                    "words": [
                        {
                            "text": "1",
                            "confidence": 94.0,
                            "boundingBox": {
                                "x": 244,
                                "y": 804,
                                "width": 24,
                                "height": 24,
                            },
                        }
                    ],
                },
            ],
        )
    ]

    doc_input = extract_ocr_document_input(ocr_result, source_pdf_path=pdf_path)
    page = doc_input.pages[0]

    checkbox_tokens = [t for t in page.tokens if t.text == "[_]"]
    assert len(checkbox_tokens) == 2
    for tok in checkbox_tokens:
        assert tok.source == "ocr"
        assert tok.confidence == pytest.approx(0.9)
        assert tok.bounding_box.y == pytest.approx(600, abs=12)

    xs = sorted(t.bounding_box.x for t in checkbox_tokens)
    assert xs[0] == pytest.approx(240, abs=12)
    assert xs[1] == pytest.approx(740, abs=12)

    # Also verify direct helper call
    fitz_doc = fitz.open(pdf_path)
    try:
        non_marker_tokens = [t for t in page.tokens if t.text != "[_]"]
        _regions, helper_markers = extract_raster_markers_and_cells(
            fitz_doc.load_page(0), 1, w, h, non_marker_tokens
        )
        assert len(helper_markers) == 2
    finally:
        fitz_doc.close()


def test_extract_native_document_input_detects_light_shaded_vector_input_boxes(
    tmp_path: Path,
) -> None:
    """Borderless light-shaded vector rectangles (`dtype in ("f", "fs")` with
    non-white light fill color, width >= 40pt, height 10..120pt) are extracted
    as candidate `"box"` regions, while pure-white backgrounds, dark header
    banners, and outer shaded panels that enclose a sub-grid are excluded."""
    pdf_path = tmp_path / "shaded_boxes.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    # 1. Pure white full-width background rect -> must NOT become a box
    page.draw_rect(
        fitz.Rect(20, 20, 575, 90),
        color=None,
        fill=(1.0, 1.0, 1.0),
    )

    # 2. Dark navy header banner -> must NOT become a box
    page.draw_rect(
        fitz.Rect(40, 100, 555, 130),
        color=None,
        fill=(0.15, 0.2, 0.35),
    )

    # 3. Two borderless light-tint input boxes (`dtype == "f"`)
    page.insert_text((40, 165), "Vorname:", fontsize=11)
    page.draw_rect(
        fitz.Rect(140, 150, 380, 174),
        color=None,
        fill=(0.93, 0.94, 0.96),
    )

    page.insert_text((40, 215), "Familienname:", fontsize=11)
    page.draw_rect(
        fitz.Rect(140, 200, 380, 224),
        color=None,
        fill=(0.91, 0.91, 0.91),
    )

    # 4. Outer light-shaded container (height 100pt) that encloses a 2-column
    #    stroked sub-grid -> outer container must NOT be emitted as a box,
    #    while the sub-grid cells ARE emitted.
    outer_rect = fitz.Rect(40, 300, 520, 400)
    page.draw_rect(outer_rect, color=None, fill=(0.94, 0.94, 0.94))
    # Stroked 2x2 table inside the shaded container
    page.draw_rect(fitz.Rect(50, 310, 510, 390), color=(0.2, 0.2, 0.2), fill=None)
    page.draw_line(fitz.Point(50, 350), fitz.Point(510, 350), color=(0.2, 0.2, 0.2))
    page.draw_line(fitz.Point(280, 310), fitz.Point(280, 390), color=(0.2, 0.2, 0.2))

    doc.save(str(pdf_path))
    doc.close()

    doc_input = extract_native_document_input(pdf_path)
    p = doc_input.pages[0]

    boxes = [r for r in p.ruled_regions if r.kind == "box"]
    cells = [r for r in p.ruled_regions if r.kind == "cell"]

    assert len(boxes) == 2
    box_ys = sorted(round(b.bounding_box.y) for b in boxes)
    assert box_ys == [150, 200]
    for b in boxes:
        assert b.bounding_box.x == pytest.approx(140.0, abs=1.0)
        assert b.bounding_box.width == pytest.approx(240.0, abs=1.0)
        assert b.bounding_box.height == pytest.approx(24.0, abs=1.0)

    # The 2x2 sub-grid inside the shaded container is extracted as 4 cells
    assert len(cells) == 4
