"""PDF Field Extractor and Geometry Parser.

Provides high-fidelity extraction of AcroForm widgets, layout prompts,
and page text geometry for administrative PDF documents.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import Any

import fitz  # PyMuPDF
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.field_detection.extraction import extract_native_document_input
from app.field_detection.providers.base import (
    DetectedFieldCandidate,
    DetectionDocumentInput,
    DetectionPageInput,
)
from app.field_detection.providers.local import LocalFieldDetectionProvider
from app.forms.models import (
    FormField,
    FormFieldOption,
    FormFieldOptionTranslation,
    FormFieldTranslation,
)
from app.forms.pdf_structure_detector import (
    _extract_grid_bands,
    _option_value_slug,
    _text_in_rect,
    structure_pdf_page_fields,
)

logger = logging.getLogger(__name__)

# Common government form semantic field patterns for Profile Vault mapping
KEY_PATTERNS: list[tuple[re.Pattern[str], str, str, str]] = [
    (
        re.compile(r"vorname|first_?name|given_?name", re.IGNORECASE),
        "First Name",
        "string",
        "personal.first_name",
    ),
    (
        re.compile(r"nachname|familienname|last_?name|surname|name\b", re.IGNORECASE),
        "Last Name",
        "string",
        "personal.last_name",
    ),
    (
        re.compile(r"geburtsdatum|date_?of_?birth|dob", re.IGNORECASE),
        "Date of Birth",
        "date",
        "personal.date_of_birth",
    ),
    (
        re.compile(r"geburtsort|place_?of_?birth", re.IGNORECASE),
        "Place of Birth",
        "string",
        "personal.place_of_birth",
    ),
    (
        re.compile(r"staatsangeh[oö]rigkeit|nationality|citizenship", re.IGNORECASE),
        "Nationality",
        "country",
        "personal.nationality",
    ),
    (
        re.compile(r"familienstand|marital_?status", re.IGNORECASE),
        "Marital Status",
        "choice",
        "personal.marital_status",
    ),
    (
        re.compile(r"geschlecht|gender|sex", re.IGNORECASE),
        "Gender",
        "choice",
        "personal.gender",
    ),
    (
        re.compile(r"e[-_]?mail|elektronische_?post", re.IGNORECASE),
        "Email Address",
        "email",
        "contact.email",
    ),
    (
        re.compile(r"telefon|phone|mobil|rufnummer", re.IGNORECASE),
        "Phone Number",
        "phone",
        "contact.phone",
    ),
    (
        re.compile(r"anschrift|adresse|address", re.IGNORECASE),
        "Current Address",
        "string",
        "residence.street_and_number",
    ),
    (
        re.compile(r"stra[ßs]e|street", re.IGNORECASE),
        "Street Address",
        "string",
        "address.street",
    ),
    (
        re.compile(r"hausnummer|house_?num", re.IGNORECASE),
        "House / Building Number",
        "string",
        "address.house_number",
    ),
    (
        re.compile(r"postleitzahl|plz|postal_?code|zip", re.IGNORECASE),
        "Postal / ZIP Code",
        "string",
        "address.postal_code",
    ),
    (
        re.compile(r"ort|stadt|city|wohnort", re.IGNORECASE),
        "City / Town",
        "string",
        "address.city",
    ),
    (
        re.compile(r"land|country", re.IGNORECASE),
        "Country",
        "country",
        "address.country",
    ),
    (re.compile(r"iban", re.IGNORECASE), "IBAN / Bank Account", "iban", "finance.iban"),
    (
        re.compile(r"einzugsdatum|move_?in", re.IGNORECASE),
        "Move-in Date",
        "date",
        "residence.move_in_date",
    ),
    (
        re.compile(r"auszugsdatum|move_?out", re.IGNORECASE),
        "Move-out Date",
        "date",
        "residence.move_out_date",
    ),
    (
        re.compile(r"wohnungsgeber|vermieter|landlord", re.IGNORECASE),
        "Landlord / Housing Provider",
        "string",
        "landlord.name",
    ),
    (
        re.compile(r"unterschrift|signature", re.IGNORECASE),
        "Signature",
        "signature",
        "signature.applicant",
    ),
]


def clean_label_text(text: str) -> str:
    """Strips leading/trailing colons, asterisks, hyphens, and redundant whitespace."""
    if not text:
        return ""
    t = text.strip()
    t = re.sub(r"[\s\:\*\-\_]+$", "", t)
    t = re.sub(r"^[\s\:\*\-\_]+", "", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


_GENERIC_WIDGET_TOOLTIPS = frozenset(
    {
        "ja",
        "nein",
        "yes",
        "no",
        "oui",
        "non",
        "datum",
        "date",
        "name",
        "anzahl",
        "text",
        "field",
        "feld",
        "option",
        "checkbox",
        "kontrollkästchen",
    }
)


def _join_wrapped_lines(line1: str, line2: str) -> str:
    if line1.endswith("-") and line2 and line2[0].islower():
        return f"{line1[:-1]}{line2}"
    return f"{line1} {line2}".strip()


def extract_nearby_text_for_widget(
    page: fitz.Page,
    rect: fitz.Rect,
    ftype: str,
    next_widget_x0: float | None = None,
) -> str:
    """Extracts adjacent printed text on the PDF page near the widget rectangle."""
    words = page.get_text("words")
    if not words:
        return ""

    if ftype in ("boolean", "choice"):
        right_limit = (
            min(rect.x1 + 420.0, next_widget_x0 - 2.0)
            if next_widget_x0 is not None and next_widget_x0 > rect.x1
            else rect.x1 + 420.0
        )
        # 1. Words on the same baseline directly to the right of the checkbox
        line1_words = sorted(
            [
                w
                for w in words
                if abs(((w[1] + w[3]) / 2.0) - ((rect.y0 + rect.y1) / 2.0)) <= 7.0
                and rect.x1 - 1.0 <= w[0] < right_limit
            ],
            key=lambda w: float(w[0]),
        )
        if line1_words:
            # Stop if there is a large horizontal gap (> 24pt) before another column
            kept_l1 = [line1_words[0]]
            for w in line1_words[1:]:
                if float(w[0]) - float(kept_l1[-1][2]) > 24.0:
                    break
                kept_l1.append(w)
            l1_text = " ".join(str(w[4]) for w in kept_l1).strip()
            l1_x0 = float(kept_l1[0][0])
            l1_bottom = max(float(w[3]) for w in kept_l1)

            # Check for a wrapped 2nd line directly below line 1 (e.g. "Aufenthalts-" / "erlaubnis")
            line2_words = sorted(
                [
                    w
                    for w in words
                    if 0.0 <= float(w[1]) - l1_bottom <= 10.0
                    and abs(float(w[0]) - l1_x0) <= 12.0
                    and float(w[0]) < right_limit
                ],
                key=lambda w: float(w[0]),
            )
            if line2_words:
                kept_l2 = [line2_words[0]]
                for w in words:
                    if (
                        w is not line2_words[0]
                        and abs(float(w[1]) - float(line2_words[0][1])) <= 3.5
                        and float(w[0]) >= float(kept_l2[-1][2]) - 1.0
                        and float(w[0]) - float(kept_l2[-1][2]) <= 18.0
                        and float(w[0]) < right_limit
                    ):
                        kept_l2.append(w)
                l2_text = " ".join(
                    str(w[4]) for w in sorted(kept_l2, key=lambda x: float(x[0]))
                ).strip()
                if l2_text and len((l1_text + " " + l2_text).split()) <= 5:
                    return _join_wrapped_lines(l1_text, l2_text)
            return l1_text

        # Fallback: text immediately above
        above = [
            w[4]
            for w in words
            if 0 <= rect.y0 - w[3] < 22 and abs(w[0] - rect.x0) < 150
        ]
        if above:
            return " ".join(above)
    else:
        # For text inputs, text is typically directly above or to the left of the input box
        left = [
            w[4]
            for w in words
            if abs(((w[1] + w[3]) / 2.0) - ((rect.y0 + rect.y1) / 2.0)) < 10.0
            and rect.x0 - 160 <= w[0] < rect.x0 - 1.0
        ]
        if left and len(" ".join(left).split()) <= 4:
            return " ".join(left)

        above = [
            w[4]
            for w in words
            if 0 <= rect.y0 - w[3] < 28 and rect.x0 - 50 <= w[0] <= rect.x1 + 50
        ]
        if above:
            return " ".join(above)

        left_wide = [
            w[4]
            for w in words
            if abs(w[1] - rect.y0) < 14 and rect.x0 - 260 <= w[0] < rect.x0
        ]
        if left_wide:
            return " ".join(left_wide)

    return ""


def extract_widget_metadata(
    page: fitz.Page,
    widget: fitz.Widget,
    next_widget_x0: float | None = None,
) -> tuple[str, str, str | None, str] | None:
    """Extracts (label, field_type, question_key, requiredness) for an AcroForm widget.

    Returns None if the widget is a non-input pushbutton (Print, Reset, Submit).
    """
    ftype_raw = (widget.field_type_string or "text").lower()
    field_name = widget.field_name or ""

    # Skip pushbuttons (Print, Reset, Clear, Submit)
    if ftype_raw == "button" or field_name.lower().startswith(
        ("bt", "btn", "button", "cmd")
    ):
        return None

    # Determine baseline field type
    if (
        "check" in ftype_raw
        or "radio" in ftype_raw
        or field_name.lower().startswith(("chk", "rad"))
    ):
        field_type = "boolean"
    elif "signature" in ftype_raw or "sig" in field_name.lower():
        field_type = "signature"
    elif "choice" in ftype_raw:
        field_type = "choice"
    else:
        field_type = "string"

    # 1. Read PDF Alternate Field Name / Tooltip (/TU)
    explicit_label = clean_label_text(
        getattr(widget, "field_label", None)
        or getattr(widget, "field_alt_text", None)
        or ""
    )
    is_generic_tooltip = explicit_label.lower() in _GENERIC_WIDGET_TOOLTIPS

    # 2. Inspect adjacent visual text whenever tooltip is missing, equals field_name,
    #    or is a generic placeholder like "ja", "Datum", or "Name".
    visual_label = ""
    if (
        not explicit_label
        or explicit_label.lower() == field_name.lower()
        or is_generic_tooltip
    ):
        visual_label = clean_label_text(
            extract_nearby_text_for_widget(
                page, widget.rect, field_type, next_widget_x0=next_widget_x0
            )
        )

    if (
        explicit_label
        and explicit_label.lower() != field_name.lower()
        and not is_generic_tooltip
    ):
        detected_label = explicit_label
    elif visual_label:
        detected_label = visual_label
    elif explicit_label and explicit_label.lower() != field_name.lower():
        detected_label = explicit_label
    else:
        # Strip common programmer prefixes (chk, txt, rad) and split camelCase
        name_clean = re.sub(r"^(chk|txt|btn|rad)_?", "", field_name, flags=re.I)
        name_clean = re.sub(r"([a-z])([A-Z])", r"\1 \2", name_clean)
        name_clean = re.sub(r"[_\-]+", " ", name_clean).strip()
        detected_label = name_clean.title() if name_clean else field_name

    # Refine field type for string fields
    if field_type == "string":
        if re.search(r"datum|date|am_?$", detected_label, re.I) or re.search(
            r"datum|date", field_name, re.I
        ):
            field_type = "date"
        elif (
            re.search(r"e[-_]?mail", detected_label, re.I)
            or "mail" in field_name.lower()
        ):
            field_type = "email"
        elif (
            re.search(r"telefon|phone|mobil", detected_label, re.I)
            or "phone" in field_name.lower()
        ):
            field_type = "phone"
        elif re.search(r"iban", detected_label, re.I) or "iban" in field_name.lower():
            field_type = "iban"
        elif re.search(r"unterschrift|signature", detected_label, re.I):
            field_type = "signature"

    # Question key mapping (for Profile Vault prefill)
    question_key: str | None = None
    for pattern, _, expected_type, qkey in KEY_PATTERNS:
        # Only map question key if field types are compatible (e.g. string with string, date with date)
        if field_type == expected_type and (
            pattern.search(detected_label) or pattern.search(field_name)
        ):
            question_key = qkey
            break

    requiredness = (
        "optional" if field_type in ("email", "phone", "iban") else "required"
    )

    return detected_label, field_type, question_key, requiredness


def infer_field_metadata(
    raw_name: str, field_type_str: str
) -> tuple[str, str, str | None, str]:
    """Infers (clean_label, field_type, question_key, requiredness) from prompt text or field name."""
    clean_label = clean_label_text(raw_name)
    ftype = "string"
    if "check" in field_type_str.lower() or "radio" in field_type_str.lower():
        ftype = "boolean"
    elif "choice" in field_type_str.lower():
        ftype = "choice"
    elif "signature" in field_type_str.lower():
        ftype = "signature"

    # Check for question key and type refinements
    qkey: str | None = None
    for pattern, _, expected_type, key in KEY_PATTERNS:
        if pattern.search(clean_label):
            if ftype == "string":
                ftype = expected_type
            qkey = key
            break

    # If raw_name is just an ASCII identifier without spaces (e.g. first_name), humanize it
    if re.match(r"^[a-zA-Z0-9_\-]+$", clean_label):
        clean_label = re.sub(r"[_\-]+", " ", clean_label).strip()
        if clean_label:
            clean_label = clean_label[0].upper() + clean_label[1:]

    req = "optional" if ftype in ("email", "phone", "iban") else "required"
    return clean_label or "Feld", ftype, qkey, req


def slugify(text: str) -> str:
    s = text.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s)
    return s.strip("-") or "form"


def _bbox_overlap_metrics(
    box_a: list[float], box_b: list[float]
) -> tuple[float, float]:
    """Return `(iou, min_containment)` between two `[x0, y0, x1, y1]` boxes."""
    ix0 = max(float(box_a[0]), float(box_b[0]))
    iy0 = max(float(box_a[1]), float(box_b[1]))
    ix1 = min(float(box_a[2]), float(box_b[2]))
    iy1 = min(float(box_a[3]), float(box_b[3]))
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0, 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(
        (float(box_a[2]) - float(box_a[0])) * (float(box_a[3]) - float(box_a[1])), 1.0
    )
    area_b = max(
        (float(box_b[2]) - float(box_b[0])) * (float(box_b[3]) - float(box_b[1])), 1.0
    )
    union = area_a + area_b - inter
    iou = inter / union if union > 0 else 0.0
    containment = inter / min(area_a, area_b)
    return iou, containment


def _extract_native_detection_input_from_doc(
    doc: fitz.Document,
) -> DetectionDocumentInput | None:
    """Delegate geometric primitive & token extraction to `extract_native_document_input` in memory."""
    try:
        return extract_native_document_input(doc=doc)
    except Exception as e:
        logger.warning("Native geometric document input extraction failed: %s", e)
        return None


def _candidate_to_layout_field(
    candidate: DetectedFieldCandidate,
    page: fitz.Page,
    page_input: DetectionPageInput | None,
) -> dict[str, Any] | None:
    """Convert a `DetectedFieldCandidate` into the dict format expected by `structure_pdf_page_fields`."""
    clean_lbl, inferred_ftype, inferred_qkey, inferred_req = infer_field_metadata(
        candidate.label, candidate.field_type
    )
    if not clean_lbl:
        return None

    if candidate.field_type == "checkbox":
        ftype = "boolean"
    elif candidate.field_type in ("radio", "select"):
        ftype = "single_choice" if candidate.options else "boolean"
    elif candidate.field_type == "multiple_choice":
        ftype = "multiple_choice" if candidate.options else "string"
    elif candidate.field_type in ("date", "email", "phone", "signature", "address"):
        ftype = candidate.field_type
    elif candidate.field_type == "number":
        ftype = "integer" if inferred_ftype == "string" else inferred_ftype
    elif candidate.field_type == "currency":
        ftype = "money"
    else:
        if inferred_ftype == "choice":
            ftype = "single_choice" if candidate.options else "string"
        else:
            ftype = inferred_ftype

    if candidate.required is True:
        req = "required"
    elif candidate.required is False:
        req = "optional"
    elif "*" in (candidate.label or ""):
        req = "required"
    else:
        req = inferred_req

    ib = candidate.input_bounding_box or candidate.label_bounding_box
    if ib is not None:
        x0 = float(ib.x)
        y0 = float(ib.y)
        x1 = float(ib.x + ib.width)
        y1 = float(ib.y + ib.height)
        if (y1 - y0) < 6.0:
            # Thin horizontal vector underline: expand upward into a writable line box
            y0 = max(0.0, y0 - 14.0)
            y1 = float(ib.y + max(ib.height, 2.0))
        bbox = [round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1)]
    else:
        bbox = [40.0, 40.0, round(min(float(page.rect.width) - 50.0, 420.0), 1), 64.0]

    options: list[Any] = []
    option_boxes: list[dict[str, Any]] = []
    if candidate.options:
        # When option_groups assigned an English option-set fallback label (e.g.
        # "Marital status", "Gender") despite a printed heading directly above
        # the option markers on the page, recover the printed heading.
        if candidate.input_bounding_box is not None:
            cib = candidate.input_bounding_box
            words = page.get_text("words") or []
            printed_heading = clean_label_text(
                _text_in_rect(
                    words,
                    float(cib.x - 25.0),
                    float(cib.y - 32.0),
                    float(cib.x + cib.width + 35.0),
                    float(cib.y - 2.0),
                )
            )
            if (
                printed_heading
                and len(printed_heading.split()) <= 8
                and clean_lbl.lower()
                in {
                    "marital status",
                    "gender",
                    "employment status",
                    "yes / no",
                    "housing tenure",
                }
            ):
                clean_lbl, inferred_ftype, inferred_qkey, inferred_req = (
                    infer_field_metadata(printed_heading, candidate.field_type)
                )

        marker_tokens = []
        if page_input is not None and candidate.input_bounding_box is not None:
            cib = candidate.input_bounding_box
            for tok in page_input.tokens:
                if tok.text not in ("[_]", "(_)"):
                    continue
                tb = tok.bounding_box
                cx = tb.x + tb.width / 2.0
                cy = tb.y + tb.height / 2.0
                if (
                    cib.x - 12.0 <= cx <= cib.x + cib.width + 12.0
                    and cib.y - 8.0 <= cy <= cib.y + cib.height + 8.0
                ):
                    marker_tokens.append(tok)
            marker_tokens.sort(
                key=lambda t: (round(t.bounding_box.y / 6.0), t.bounding_box.x)
            )

        seen_vals: set[str] = set()
        for idx_opt, raw_opt in enumerate(candidate.options):
            opt_lbl = str(raw_opt).strip()
            if not opt_lbl:
                continue
            val = _option_value_slug(opt_lbl)
            base_val = val
            suffix = 2
            while val in seen_vals:
                val = f"{base_val}_{suffix}"
                suffix += 1
            seen_vals.add(val)
            options.append({"value": val, "label": opt_lbl})
            if len(marker_tokens) == len(candidate.options):
                mt = marker_tokens[idx_opt].bounding_box
                option_boxes.append(
                    {
                        "value": val,
                        "label": opt_lbl,
                        "page": candidate.page_number,
                        "bbox": [
                            round(float(mt.x), 1),
                            round(float(mt.y), 1),
                            round(float(mt.x + mt.width), 1),
                            round(float(mt.y + mt.height), 1),
                        ],
                    }
                )

    item: dict[str, Any] = {
        "key": slugify(candidate.normalized_name or clean_lbl) or "field",
        "label": clean_lbl,
        "field_type": ftype,
        "question_key": inferred_qkey,
        "requiredness": req,
        "options": options,
        "bbox": bbox,
        "page": candidate.page_number,
        "_has_matched_box": candidate.input_bounding_box is not None,
    }
    if option_boxes:
        item["option_boxes"] = option_boxes
    return item


def _merge_layout_candidate(
    fields: list[dict[str, Any]],
    candidate_dict: dict[str, Any],
) -> None:
    """Merge a geometric candidate into `fields`, deduplicating by page + bbox IoU/overlap."""
    page_num = int(candidate_dict.get("page", 1))
    cand_box = candidate_dict["bbox"]
    cand_lbl_norm = slugify(str(candidate_dict.get("label") or ""))

    for existing in fields:
        if int(existing.get("page", 1)) != page_num:
            continue
        ex_box = existing["bbox"]
        iou, containment = _bbox_overlap_metrics(ex_box, cand_box)
        ex_lbl_norm = slugify(str(existing.get("label") or ""))
        same_label_nearby = (
            not (
                existing.get("_has_matched_box")
                and candidate_dict.get("_has_matched_box")
            )
            and bool(cand_lbl_norm)
            and cand_lbl_norm == ex_lbl_norm
            and abs(
                ((ex_box[1] + ex_box[3]) / 2.0) - ((cand_box[1] + cand_box[3]) / 2.0)
            )
            <= 28.0
        )
        if iou >= 0.35 or containment >= 0.70 or same_label_nearby:
            if not existing.get("_has_matched_box") and candidate_dict.get(
                "_has_matched_box"
            ):
                existing["bbox"] = cand_box
                existing["_has_matched_box"] = True
                if candidate_dict.get("field_type"):
                    existing["field_type"] = candidate_dict["field_type"]
            if candidate_dict.get("options"):
                existing["options"] = candidate_dict["options"]
                existing["field_type"] = candidate_dict["field_type"]
            if candidate_dict.get("option_boxes"):
                existing["option_boxes"] = candidate_dict["option_boxes"]
            if candidate_dict.get("question_key") and not existing.get("question_key"):
                existing["question_key"] = candidate_dict["question_key"]
            if existing.get("field_type") in (
                "string",
                "choice",
            ) and candidate_dict.get("field_type") not in ("string", None):
                existing["field_type"] = candidate_dict["field_type"]
            return

    base_key = slugify(
        str(candidate_dict.get("key") or candidate_dict.get("label") or "")
    )
    base_key = base_key or f"field_{len(fields) + 1}"
    existing_keys = {f["key"] for f in fields}
    fkey = base_key
    if fkey in existing_keys:
        fkey = f"{base_key}_{len(fields) + 1}"
    candidate_dict["key"] = fkey
    fields.append(candidate_dict)


def _contiguous_table_bands(
    row_bands: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Return the longest contiguous stack of row bands sharing horizontal borders."""
    if len(row_bands) < 2:
        return []
    runs: list[list[tuple[float, float]]] = [[row_bands[0]]]
    for band in row_bands[1:]:
        if abs(band[0] - runs[-1][-1][1]) <= 3.5:
            runs[-1].append(band)
        else:
            runs.append([band])
    best = max(runs, key=len, default=[])
    return best if len(best) >= 2 else []


def extract_fields_from_pdf_layout(doc: fitz.Document) -> list[dict[str, Any]]:
    """Extracts field prompts and bounding boxes from flat PDF text and drawn rectangles.

    Delegates and merges geometric candidates from `extract_native_document_input`
    and `LocalFieldDetectionProvider` alongside direct prompt-line extraction,
    deduplicating by bounding-box IoU/overlap.
    """
    fields: list[dict[str, Any]] = []
    doc_input = _extract_native_detection_input_from_doc(doc)
    pages_by_num: dict[int, DetectionPageInput] = (
        {p.page_number: p for p in doc_input.pages} if doc_input is not None else {}
    )

    for page_idx, page in enumerate(doc):
        page_num = page_idx + 1
        page_input = pages_by_num.get(page_num)

        # 1. Collect drawn vector rectangles (including decomposed 4-line boxes and underlines)
        drawings = page.get_drawings()
        rect_boxes: list[fitz.Rect] = []
        for d in drawings:
            r = d.get("rect")
            if (
                r
                and r.width > 40
                and 10 < r.height < 180
                and r.width < page.rect.width * 0.98
            ):
                rect_boxes.append(r)

        if page_input is not None:
            for region in page_input.ruled_regions:
                if region.kind == "box":
                    rb = region.bounding_box
                    rect_boxes.append(
                        fitz.Rect(rb.x, rb.y, rb.x + rb.width, rb.y + rb.height)
                    )
                elif region.kind == "underline":
                    rb = region.bounding_box
                    rect_boxes.append(
                        fitz.Rect(
                            rb.x,
                            max(0.0, rb.y - 14.0),
                            rb.x + rb.width,
                            rb.y + max(rb.height, 2.0),
                        )
                    )

        # 2. Inspect text blocks (or fallback to OCR for scanned documents / raster images)
        grid_bounds = _extract_grid_bands(page)
        page_markers = (
            [t for t in page_input.tokens if t.text in ("[_]", "(_)")]
            if page_input is not None
            else []
        )
        blocks = page.get_text("blocks")
        if not blocks:
            try:
                tp = page.get_textpage_ocr(language="eng+deu+fra+spa", dpi=150)
                blocks = tp.extractBLOCKS()
            except Exception as e:
                logger.warning("OCR fallback on page %d failed: %s", page_idx, e)
                blocks = []
        for b in blocks:
            if b[6] != 0:  # text block only
                continue
            bx0, by0, bx1, by1 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
            if grid_bounds is not None:
                gx0, gx1, g_bands_raw, _g_cols = grid_bounds
                g_bands = _contiguous_table_bands(g_bands_raw)
                if g_bands:
                    gt0, gb1 = g_bands[0][0], g_bands[-1][1]
                    b_cx = (bx0 + bx1) / 2.0
                    b_cy = (by0 + by1) / 2.0
                    if (gx0 - 6.0 <= b_cx <= gx1 + 6.0) and (
                        gt0 - 4.0 <= b_cy <= gb1 + 4.0
                    ):
                        # Inside vector grid table; handled per cell below
                        continue
            text = b[4].strip()
            lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
            for line in lines:
                is_prompt = (
                    line.endswith(":")
                    or line.endswith("*")
                    or line.endswith("*:")
                    or any(p[0].search(line) for p in KEY_PATTERNS)
                )
                if not is_prompt or len(line) > 90:
                    continue

                # Skip choice-group headings that sit directly above vector checkbox/radio markers
                has_markers_below = any(
                    0.0 <= (m.bounding_box.y - by1) <= 32.0
                    and m.bounding_box.x >= bx0 - 30.0
                    for m in page_markers
                )
                if has_markers_below:
                    continue

                label, ftype, qkey, req = infer_field_metadata(line, "text")

                # Match nearest drawn box below or to the right
                matched_box: fitz.Rect | None = None
                min_dist = float("inf")
                for r in rect_boxes:
                    if r.y0 >= by0 - 4 and (r.y0 - by1) < 55 and abs(r.x0 - bx0) < 140:
                        dist = abs(r.y0 - by1)
                        if dist < min_dist:
                            min_dist = dist
                            matched_box = r
                    elif abs(r.y0 - by0) < 25 and r.x0 >= bx0 and (r.x0 - bx1) < 70:
                        dist = r.x0 - bx1
                        if dist < min_dist:
                            min_dist = dist
                            matched_box = r

                if matched_box:
                    bbox = [
                        round(float(matched_box.x0), 1),
                        round(float(matched_box.y0), 1),
                        round(float(matched_box.x1), 1),
                        round(float(matched_box.y1), 1),
                    ]
                else:
                    bbox = [
                        round(float(bx0), 1),
                        round(float(by1 + 2), 1),
                        round(float(min(page.rect.width - 50, bx0 + 380)), 1),
                        round(float(by1 + 26), 1),
                    ]

                clean_lbl = line.rstrip(":* ").strip()
                fkey = slugify(clean_lbl) or f"field_{len(fields) + 1}"
                existing_keys = {f["key"] for f in fields}
                if fkey in existing_keys:
                    fkey = f"{fkey}_{len(fields) + 1}"

                fields.append(
                    {
                        "key": fkey,
                        "label": clean_lbl,
                        "field_type": ftype,
                        "question_key": qkey,
                        "requiredness": req,
                        "options": [],
                        "bbox": bbox,
                        "page": page_num,
                        "_has_matched_box": matched_box is not None,
                    }
                )

    # 3. Delegate to LocalFieldDetectionProvider on the native document input
    if doc_input is not None:
        try:
            flat_input = replace(doc_input, acroform_widgets=())
            detection_result = LocalFieldDetectionProvider().detect(flat_input)
            for cand in detection_result.fields:
                if cand.page_number < 1 or cand.page_number > len(doc):
                    continue
                page = doc[cand.page_number - 1]
                # Skip candidates whose input box sits inside a vector grid table
                # so multi-row table cells & intra-row checkboxes are structured
                # consistently per row without cross-row name deduplication.
                cib = cand.input_bounding_box or cand.label_bounding_box
                grid_on_page = _extract_grid_bands(page)
                if cib is not None and grid_on_page is not None:
                    gx0, gx1, g_bands_raw, _g_cols = grid_on_page
                    g_bands = _contiguous_table_bands(g_bands_raw)
                    if g_bands:
                        gt0, gb1 = g_bands[0][0], g_bands[-1][1]
                        cx = float(cib.x + cib.width / 2.0)
                        cy = float(cib.y + cib.height / 2.0)
                        if (gx0 - 6.0 <= cx <= gx1 + 6.0) and (
                            gt0 - 4.0 <= cy <= gb1 + 4.0
                        ):
                            continue
                page_input = pages_by_num.get(cand.page_number)
                cand_dict = _candidate_to_layout_field(cand, page, page_input)
                if cand_dict is not None:
                    _merge_layout_candidate(fields, cand_dict)
        except Exception as e:
            logger.warning("LocalFieldDetectionProvider merge in layout failed: %s", e)

        # 4. Recover any unclaimed vector checkbox/radio markers (`[_]`, `(_)`)
        #    and unclaimed ruled boxes/underlines/table cells on each page
        for page_idx, page in enumerate(doc):
            page_num = page_idx + 1
            page_input = pages_by_num.get(page_num)
            if page_input is None:
                continue

            words = page.get_text("words") or []

            # 4a. Vector markers (`[_]`, `(_)`)
            marker_toks = [t for t in page_input.tokens if t.text in ("[_]", "(_)")]
            marker_toks.sort(
                key=lambda t: (round(t.bounding_box.y / 6.0), t.bounding_box.x)
            )
            for idx_m, m_tok in enumerate(marker_toks):
                mb = m_tok.bounding_box
                m_box = [
                    round(float(mb.x), 1),
                    round(float(mb.y), 1),
                    round(float(mb.x + mb.width), 1),
                    round(float(mb.y + mb.height), 1),
                ]
                # Skip if already covered by an existing field or option_boxes
                already_covered = False
                for ex in fields:
                    if int(ex.get("page", 1)) != page_num:
                        continue
                    for ob in ex.get("option_boxes") or []:
                        if _bbox_overlap_metrics(ob["bbox"], m_box)[1] >= 0.65:
                            already_covered = True
                            break
                    if already_covered:
                        break
                    if not ex.get("_has_matched_box"):
                        continue
                    iou, cont = _bbox_overlap_metrics(ex["bbox"], m_box)
                    if iou >= 0.35 or cont >= 0.75:
                        already_covered = True
                        break
                if already_covered:
                    continue

                # Determine right boundary up to the next marker on the same line
                next_x0: float | None = None
                for nxt_tok in marker_toks[idx_m + 1 :]:
                    if abs(nxt_tok.bounding_box.y - mb.y) <= 10.0:
                        next_x0 = float(nxt_tok.bounding_box.x)
                        break
                right_limit = (
                    max(next_x0 - 2.0, mb.x + mb.width + 12.0)
                    if next_x0 is not None
                    else float(mb.x + mb.width + 240.0)
                )
                right_txt = clean_label_text(
                    _text_in_rect(
                        words,
                        float(mb.x + mb.width + 1.0),
                        float(mb.y - 4.0),
                        right_limit,
                        float(mb.y + mb.height + 4.0),
                    )
                )
                if not right_txt:
                    right_txt = clean_label_text(
                        extract_nearby_text_for_widget(
                            page,
                            fitz.Rect(m_box[0], m_box[1], m_box[2], m_box[3]),
                            "boolean",
                        )
                    )
                if not right_txt:
                    continue
                _merge_layout_candidate(
                    fields,
                    {
                        "key": slugify(right_txt) or "checkbox",
                        "label": right_txt,
                        "field_type": "boolean",
                        "question_key": None,
                        "requiredness": "optional",
                        "options": [],
                        "bbox": m_box,
                        "page": page_num,
                        "is_radio": m_tok.text == "(_)",
                        "_has_matched_box": True,
                    },
                )

            # 4b. Unclaimed vector grid table data cells (when a table row has
            #     mixed text/checkboxes so grid_tables skipped empty sibling cells)
            grid = _extract_grid_bands(page)
            if grid is not None:
                _tx0, _tx1, raw_row_bands, col_ranges = grid
                row_bands = _contiguous_table_bands(raw_row_bands)
                if len(row_bands) >= 2 and len(col_ranges) >= 2:
                    hdr_y0, hdr_y1 = row_bands[0]
                    col_headers = [
                        clean_label_text(
                            _text_in_rect(words, cx0 + 1.5, hdr_y0, cx1 - 1.5, hdr_y1)
                        )
                        for cx0, cx1 in col_ranges
                    ]
                    if sum(1 for h in col_headers if len(h) >= 2) >= 2:
                        for ry0, ry1 in row_bands[1:]:
                            for col_i, (cx0, cx1) in enumerate(col_ranges):
                                col_hdr = col_headers[col_i]
                                if not col_hdr:
                                    continue
                                cell_box = [
                                    round(float(cx0 + 2.0), 1),
                                    round(float(ry0 + 2.0), 1),
                                    round(float(cx1 - 2.0), 1),
                                    round(float(ry1 - 2.0), 1),
                                ]
                                has_cell_item = any(
                                    int(ex.get("page", 1)) == page_num
                                    and (cx0 - 2.0)
                                    <= ((ex["bbox"][0] + ex["bbox"][2]) / 2.0)
                                    <= (cx1 + 2.0)
                                    and (ry0 - 2.0)
                                    <= ((ex["bbox"][1] + ex["bbox"][3]) / 2.0)
                                    <= (ry1 + 2.0)
                                    for ex in fields
                                )
                                if has_cell_item:
                                    continue
                                clean_lbl, ftype, qkey, req = infer_field_metadata(
                                    col_hdr, "text"
                                )
                                _merge_layout_candidate(
                                    fields,
                                    {
                                        "key": slugify(clean_lbl) or "cell",
                                        "label": clean_lbl,
                                        "field_type": ftype,
                                        "question_key": qkey,
                                        "requiredness": req,
                                        "options": [],
                                        "bbox": cell_box,
                                        "page": page_num,
                                        "_has_matched_box": True,
                                    },
                                )

    for f in fields:
        f.pop("_has_matched_box", None)
    fields.sort(
        key=lambda item: (int(item.get("page", 1)), item["bbox"][1], item["bbox"][0])
    )
    return fields


def extract_fields_from_pdf_bytes(pdf_bytes: bytes) -> list[dict[str, Any]]:
    """Extracts candidate fields from interactive AcroForms or layout text, structured per table row and choice group."""
    extracted_fields: list[dict[str, Any]] = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        layout_by_page: dict[int, list[dict[str, Any]]] | None = None
        for page_idx, page in enumerate(doc):
            p_num = page_idx + 1
            raw_page_fields: list[dict[str, Any]] = []
            page_widgets = [w for w in (page.widgets() or []) if w.field_name]
            for w in page_widgets:
                rect = w.rect
                same_row_right_x0 = [
                    float(other.rect.x0)
                    for other in page_widgets
                    if other is not w
                    and abs(
                        ((other.rect.y0 + other.rect.y1) / 2.0)
                        - ((rect.y0 + rect.y1) / 2.0)
                    )
                    <= 10.0
                    and float(other.rect.x0) > float(rect.x1)
                ]
                next_w_x0 = min(same_row_right_x0) if same_row_right_x0 else None
                meta = extract_widget_metadata(page, w, next_widget_x0=next_w_x0)
                if not meta:
                    continue  # e.g. pushbuttons like Print or Reset
                label, ftype, qkey, req = meta

                options: list[str] = []
                if hasattr(w, "choice_values") and w.choice_values:
                    options = list(w.choice_values)

                bbox = [
                    round(float(rect.x0), 1),
                    round(float(rect.y0), 1),
                    round(float(rect.x1), 1),
                    round(float(rect.y1), 1),
                ]

                raw_page_fields.append(
                    {
                        "key": slugify(w.field_name),
                        "label": label,
                        "field_type": ftype,
                        "question_key": qkey,
                        "requiredness": req,
                        "options": options,
                        "bbox": bbox,
                        "page": p_num,
                        "is_radio": w.field_type == fitz.PDF_WIDGET_TYPE_RADIOBUTTON,
                        "raw_field_name": w.field_name,
                    }
                )
            if raw_page_fields:
                extracted_fields.extend(
                    structure_pdf_page_fields(
                        page, raw_page_fields, p_num, infer_field_metadata
                    )
                )
            else:
                if layout_by_page is None:
                    raw_layout = extract_fields_from_pdf_layout(doc)
                    layout_by_page = {}
                    for item in raw_layout:
                        layout_by_page.setdefault(int(item.get("page", 1)), []).append(
                            item
                        )
                p_items = layout_by_page.get(p_num, [])
                if p_items:
                    extracted_fields.extend(
                        structure_pdf_page_fields(
                            page, p_items, p_num, infer_field_metadata
                        )
                    )
        doc.close()
    except Exception as e:
        logger.warning("PyMuPDF field extraction encountered an error: %s", e)

    return extracted_fields


def insert_extracted_fields(
    db: Session,
    version_id: str,
    extracted_fields: list[dict[str, Any]],
    source_language: str = "de",
) -> None:
    """Inserts extracted fields into database with unique keys and source translation."""
    current_max_pos = (
        db.query(func.max(FormField.position))
        .filter(FormField.form_version_id == version_id)
        .scalar()
        or 0
    )
    existing_keys = {
        f.key
        for f in db.query(FormField.key)
        .filter(FormField.form_version_id == version_id)
        .all()
    }

    for idx, f in enumerate(extracted_fields):
        base_key = f["key"]
        candidate_key = base_key
        suffix = 2
        while candidate_key in existing_keys:
            candidate_key = f"{base_key}_{suffix}"
            suffix += 1
        existing_keys.add(candidate_key)

        cfg: dict[str, Any] = {"bbox": f.get("bbox"), "page": f.get("page", 1)}
        if f.get("table"):
            cfg["table"] = f["table"]
        if f.get("option_boxes"):
            cfg["option_boxes"] = f["option_boxes"]
        if f.get("learned_pattern_id"):
            cfg["learned_pattern_id"] = f["learned_pattern_id"]
        if f.get("learned_confidence") is not None:
            cfg["learned_confidence"] = f["learned_confidence"]

        form_field = FormField(
            form_version_id=version_id,
            key=candidate_key,
            field_type=f["field_type"],
            required=f["requiredness"] == "required",
            requiredness=f["requiredness"],
            position=current_max_pos + idx + 1,
            question_key=f["question_key"],
            configuration=cfg,
        )
        db.add(form_field)
        db.flush()

        # Translation for source language (e.g. de) + any learned language rows
        learned_tr: dict[str, Any] = f.get("learned_translations") or {}
        src_learned = (
            learned_tr.get(source_language) if isinstance(learned_tr, dict) else None
        )
        trans = FormFieldTranslation(
            form_field_id=form_field.id,
            language=source_language,
            label=f["label"],
            help_text=(src_learned or {}).get("help_text")
            if isinstance(src_learned, dict)
            else None,
            placeholder=(src_learned or {}).get("placeholder")
            if isinstance(src_learned, dict)
            else None,
        )
        db.add(trans)
        if isinstance(learned_tr, dict):
            for lang_code, tr_data in learned_tr.items():
                if lang_code == source_language or not isinstance(tr_data, dict):
                    continue
                lbl = str(tr_data.get("label") or "").strip()
                if not lbl:
                    continue
                db.add(
                    FormFieldTranslation(
                        form_field_id=form_field.id,
                        language=str(lang_code),
                        label=lbl,
                        help_text=tr_data.get("help_text"),
                        placeholder=tr_data.get("placeholder"),
                    )
                )

        # Options + localized option labels if choice field
        for opt_idx, opt_item in enumerate(f.get("options", [])):
            if isinstance(opt_item, dict):
                opt_val = str(opt_item.get("value") or "").strip()
                if not opt_val:
                    continue
                opt_tr_map: dict[str, str] = {}
                if isinstance(opt_item.get("translations"), dict):
                    opt_tr_map = {
                        str(k): str(v) for k, v in opt_item["translations"].items() if v
                    }
                elif opt_item.get("label"):
                    opt_tr_map = {source_language: str(opt_item["label"])}
            else:
                opt_val = str(opt_item).strip()
                if not opt_val:
                    continue
                opt_tr_map = {source_language: opt_val}

            opt = FormFieldOption(
                form_field_id=form_field.id,
                value=opt_val,
                position=opt_idx + 1,
            )
            db.add(opt)
            db.flush()

            if source_language not in opt_tr_map:
                opt_tr_map[source_language] = opt_val
            for o_lang, o_lbl in opt_tr_map.items():
                db.add(
                    FormFieldOptionTranslation(
                        form_field_option_id=opt.id,
                        language=o_lang,
                        label=o_lbl,
                    )
                )


def get_pdf_page_dimensions(pdf_bytes: bytes) -> tuple[int, list[dict[str, Any]]]:
    """Reads page count and width/height dimensions for each page in the PDF."""
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        page_count = len(doc)
        page_dimensions = [
            {
                "page": idx + 1,
                "width": round(float(p.rect.width), 1),
                "height": round(float(p.rect.height), 1),
            }
            for idx, p in enumerate(doc)
        ]
        doc.close()
        return page_count, page_dimensions
    except Exception as e:
        logger.warning("Could not read PDF page dimensions: %s", e)
        return 1, []


def render_pdf_page_png(pdf_bytes: bytes, page_number: int, dpi: int = 150) -> bytes:
    """Renders a specific page of a PDF document to a PNG image byte string."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if page_number < 1 or page_number > len(doc):
        doc.close()
        raise ValueError(
            f"Invalid page number {page_number}. Document has {len(doc)} pages."
        )

    page = doc[page_number - 1]
    pix = page.get_pixmap(dpi=dpi)
    png_bytes: bytes = bytes(pix.tobytes("png"))
    doc.close()
    return png_bytes
