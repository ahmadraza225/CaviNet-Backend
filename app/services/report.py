"""Diagnostic PDF report (M-07, FR-07.1 and FR-07.2), drawn with ReportLab.

The layout follows a clinical-laboratory report (IDC style): a letterhead with the patient
block and a QR code, a "Visit date / Final Report / Report date" strip, then result tables with
Test Name, Results, Reference Ranges and Unit columns. Out-of-range values are printed in red
with a diamond marker, and the page ends with Comments, the Disclaimer, a signature line and a
"System Generated Report" footer.

The report is built in memory each time it is downloaded and never written to disk, so the
patient's name and MR number stay only in the patients table (NFR-3). Everything shown comes
from the stored case and the same `results.result_for` the result page uses, so the report
and the screen always agree. The QR code holds only the case reference, never patient identity.
"""

import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import reportlab
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    Flowable,
    Image,
    KeepInFrame,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app import __version__
from app.core.clock import as_utc, utcnow
from app.models import Case, Patient
from app.schemas.cases import ResultOut
from app.services import storage

TITLE = "CaviNet"
SUBTITLE = "Decision-support report: pulmonary TB vs NTM lung disease on chest CT"
BAND_LEGEND = (
    "Confidence bands: High 80% or more; Moderate 65% to 79.9%; Low below 65%, reported as "
    "Inconclusive."
)
DEMO_NOTE = (
    "This result comes from a demo model trained on synthetic data. It says nothing about "
    "this patient."
)
NOT_MEASURED = "Not yet measured on real patients."
SLICE_CAPTIONS = ("Upper lung zone", "Middle lung zone", "Lower lung zone")
REPORT_KIND = "Final Report"
FOOTER_NOTE = "This is a system generated report. It is decision support, not a diagnosis."

# Bitstream Vera ships with ReportLab and is embedded in the PDF, so names with accents
# (é, ü, ł, ...) print the same on every computer.
_FONT_DIR = Path(reportlab.__file__).parent / "fonts"
FONT, FONT_BOLD = "CaviNetSans", "CaviNetSans-Bold"
_fonts_registered = False

BRAND = colors.HexColor("#1d4ed8")
ACCENT = colors.HexColor("#dc2626")
DEMO_RED = colors.HexColor("#b91c1c")
FLAG_RED = colors.HexColor("#c81e1e")
MUTED = colors.HexColor("#475569")
RULE = colors.HexColor("#cbd5e1")
PANEL = colors.HexColor("#f1f5f9")
GROUP_BG = colors.HexColor("#e5e7eb")
ROW_RULE = colors.HexColor("#e2e8f0")

PAGE_MARGIN = 12 * mm
CONTENT_W = 180 * mm  # the frame is 186 mm wide minus its padding
# Test Name | Results | Reference Ranges | Unit
TABLE_COLS = [50 * mm, 50 * mm, 62 * mm, 18 * mm]

_TZ_NAME = re.compile(r"^[A-Za-z0-9_+\-/]{1,64}$")


def _register_fonts() -> None:
    global _fonts_registered
    if not _fonts_registered:
        pdfmetrics.registerFont(TTFont(FONT, str(_FONT_DIR / "Vera.ttf")))
        pdfmetrics.registerFont(TTFont(FONT_BOLD, str(_FONT_DIR / "VeraBd.ttf")))
        _fonts_registered = True


def timezone_or_utc(name: str | None) -> ZoneInfo:
    """The doctor's time zone (an IANA name from the browser) for the report date, or UTC."""
    if name and _TZ_NAME.match(name):
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return ZoneInfo("UTC")


def age_on(born: date, on: date) -> int:
    """Whole years from `born` to `on`."""
    return on.year - born.year - ((on.month, on.day) < (born.month, born.day))


def _date(value: date | None) -> str:
    return value.strftime("%d %b %Y") if value else "Not recorded"


def _datetime(value: datetime | None, zone: ZoneInfo) -> str:
    if value is None:
        return "Not recorded"
    return as_utc(value).astimezone(zone).strftime("%d %b %Y, %H:%M")


def _number(value: float | None, digits: int = 2) -> str:
    return "Not recorded" if value is None else f"{value:.{digits}f}"


def _percent_value(value: float | None) -> str:
    """A 0..1 fraction as a percentage number without the sign (the unit has its own column)."""
    return "Not measured" if value is None else f"{value * 100:.1f}"


def safe_filename_part(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]+", "-", text).strip("-")[:40] or "patient"


def report_filename(patient: Patient, generated_at: datetime) -> str:
    return f"CaviNet-report-{safe_filename_part(patient.mr_number)}-{generated_at:%Y-%m-%d}.pdf"


@dataclass(frozen=True)
class ReportInput:
    case: Case
    patient: Patient
    result: ResultOut
    generated_by: str
    generated_at: datetime  # timezone-aware, in the doctor's time zone


def _styles() -> dict[str, ParagraphStyle]:
    base = ParagraphStyle("base", fontName=FONT, fontSize=9, leading=12)
    return {
        "base": base,
        "title": ParagraphStyle(
            "title", base, fontName=FONT_BOLD, fontSize=23, leading=26, textColor=BRAND
        ),
        "tagline": ParagraphStyle("tagline", base, fontSize=7.5, leading=9.5, textColor=MUTED),
        "section": ParagraphStyle(
            "section", base, fontName=FONT_BOLD, fontSize=14, leading=17, spaceBefore=2
        ),
        "h2": ParagraphStyle(
            "h2", base, fontName=FONT_BOLD, fontSize=10.5, leading=13, spaceBefore=4, spaceAfter=2
        ),
        "label": ParagraphStyle("label", base, fontSize=7.5, leading=9, textColor=MUTED),
        "value": ParagraphStyle("value", base, fontName=FONT_BOLD, fontSize=9, leading=11.5),
        "pt_label": ParagraphStyle("pt_label", base, fontSize=8, leading=10.5, textColor=MUTED),
        "pt_value": ParagraphStyle(
            "pt_value", base, fontName=FONT_BOLD, fontSize=8.5, leading=10.5
        ),
        "strip": ParagraphStyle("strip", base, fontSize=8.5, leading=11),
        "strip_mid": ParagraphStyle(
            "strip_mid", base, fontName=FONT_BOLD, fontSize=11, leading=13, alignment=TA_CENTER
        ),
        "strip_right": ParagraphStyle(
            "strip_right", base, fontSize=8.5, leading=11, alignment=TA_RIGHT
        ),
        "th": ParagraphStyle("th", base, fontName=FONT_BOLD, fontSize=8.5, leading=11),
        "group": ParagraphStyle("group", base, fontName=FONT_BOLD, fontSize=9, leading=11.5),
        "group_date": ParagraphStyle(
            "group_date", base, fontSize=7.5, leading=9.5, textColor=MUTED
        ),
        "cell_name": ParagraphStyle("cell_name", base, fontSize=8.5, leading=10.5),
        "cell_value": ParagraphStyle(
            "cell_value", base, fontName=FONT_BOLD, fontSize=8.5, leading=10.5
        ),
        "cell_ref": ParagraphStyle("cell_ref", base, fontSize=7.5, leading=9.5, textColor=MUTED),
        "cell_unit": ParagraphStyle("cell_unit", base, fontSize=7.5, leading=9.5, textColor=MUTED),
        "small": ParagraphStyle("small", base, fontSize=7.5, leading=9.5, textColor=MUTED),
        "comment": ParagraphStyle("comment", base, fontSize=8.5, leading=11),
        "group_title": ParagraphStyle(
            "group_title", base, fontName=FONT_BOLD, fontSize=8.5, leading=11, alignment=TA_CENTER
        ),
        "caption": ParagraphStyle(
            "caption", base, fontSize=7.5, leading=9.5, textColor=MUTED, alignment=TA_CENTER
        ),
        "banner": ParagraphStyle(
            "banner", base, fontName=FONT_BOLD, fontSize=12, leading=15, textColor=colors.white
        ),
        "banner_note": ParagraphStyle("banner_note", base, fontSize=8.5, textColor=colors.white),
        "disclaimer": ParagraphStyle(
            "disclaimer", base, fontName=FONT_BOLD, fontSize=9.5, leading=12
        ),
    }


def _p(text: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(text), style)


class _Diamond(Flowable):
    """A small red diamond, the marker lab reports put beside a value outside its range."""

    def __init__(self, size: float = 2.6 * mm):
        super().__init__()
        self.width = self.height = size

    def draw(self) -> None:
        half = self.width / 2
        path = self.canv.beginPath()
        path.moveTo(half, 0)
        path.lineTo(self.width, half)
        path.lineTo(half, self.height)
        path.lineTo(0, half)
        path.close()
        self.canv.setFillColor(FLAG_RED)
        self.canv.drawPath(path, stroke=0, fill=1)


def _flagged(text: str, style: ParagraphStyle, width: float) -> Table:
    """A value outside its reference range: red and bold with a diamond, as lab reports do."""
    red = ParagraphStyle("flag", style, fontName=FONT_BOLD, textColor=FLAG_RED)
    cell = Table([[_Diamond(), _p(text, red)]], colWidths=[4 * mm, width - 4 * mm - 6])
    cell.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return cell


# --- Letterhead ------------------------------------------------------------------------------


def _grow(value: float) -> float:
    """Enlarge the emblem artwork (drawn in a 0..1 box) about its centre so it fills the badge."""
    return 0.5 + (value - 0.5) * 1.2


class _Logo(Flowable):
    """The CaviNet mark: a blue badge with two white lungs and a red cavity, then the wordmark."""

    def __init__(self, width: float = 62 * mm, height: float = 15 * mm):
        super().__init__()
        self.width, self.height = width, height

    def _lung(self, size: float, mirror: bool):
        """One lung as a path in a 0..1 box (mirrored for the right lung), scaled to `size`."""

        def point(x: float, y: float) -> tuple[float, float]:
            x = (1 - x) if mirror else x
            return _grow(x) * size, _grow(y) * size

        path = self.canv.beginPath()
        path.moveTo(*point(0.44, 0.71))
        path.curveTo(*point(0.30, 0.73), *point(0.17, 0.56), *point(0.17, 0.35))
        path.curveTo(*point(0.17, 0.22), *point(0.26, 0.17), *point(0.34, 0.19))
        path.curveTo(*point(0.42, 0.21), *point(0.46, 0.28), *point(0.46, 0.38))
        path.lineTo(*point(0.46, 0.62))
        path.curveTo(*point(0.46, 0.67), *point(0.45, 0.70), *point(0.44, 0.71))
        path.close()
        return path

    def draw(self) -> None:
        c = self.canv
        size = 14 * mm
        c.saveState()
        c.translate(0, 0.5 * mm)
        c.setFillColor(BRAND)
        c.roundRect(0, 0, size, size, 3 * mm, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.drawPath(self._lung(size, mirror=False), stroke=0, fill=1)
        c.drawPath(self._lung(size, mirror=True), stroke=0, fill=1)
        # windpipe and the two main bronchi
        c.setStrokeColor(colors.white)
        c.setLineWidth(1.1)
        c.setLineCap(1)
        c.line(0.5 * size, _grow(0.84) * size, 0.5 * size, _grow(0.6) * size)
        c.line(0.5 * size, _grow(0.6) * size, _grow(0.4) * size, _grow(0.5) * size)
        c.line(0.5 * size, _grow(0.6) * size, _grow(0.6) * size, _grow(0.5) * size)
        # the cavity: a red dot inside the left lung
        c.setFillColor(ACCENT)
        c.circle(_grow(0.31) * size, _grow(0.38) * size, 0.08 * size, stroke=0, fill=1)
        c.restoreState()
        left = size + 3.5 * mm
        c.setFillColor(BRAND)
        c.setFont(FONT_BOLD, 21)
        c.drawString(left, 7.2 * mm, TITLE)
        c.setFillColor(MUTED)
        c.setFont(FONT, 6.4)
        c.drawString(left, 3.4 * mm, "AI DECISION SUPPORT  |  CHEST CT")
        c.setStrokeColor(ACCENT)
        c.setLineWidth(1.4)
        c.line(left, 1.9 * mm, left + 9 * mm, 1.9 * mm)


def _qr(info: ReportInput, size: float = 21 * mm) -> Drawing:
    """The case reference as a QR code. No patient identity is encoded."""
    widget = QrCodeWidget(f"CaviNet case {info.case.id}")
    x0, y0, x1, y1 = widget.getBounds()
    drawing = Drawing(size, size, transform=[size / (x1 - x0), 0, 0, size / (y1 - y0), 0, 0])
    drawing.add(widget)
    return drawing


def _patient_block(info: ReportInput, styles) -> Table:
    patient, case = info.patient, info.case
    scan_day = case.study_date or as_utc(case.created_at).date()
    age = age_on(patient.date_of_birth, scan_day)

    def label(text: str) -> Paragraph:
        return _p(f"{text}:", styles["pt_label"])

    def value(text: str) -> Paragraph:
        return _p(text, styles["pt_value"])

    data = [
        [
            label("MR number"),
            value(patient.mr_number),
            label("Case No"),
            value(str(case.id)[:8].upper()),
        ],
        [label("Name"), value(patient.full_name), "", ""],
        [label("Age"), value(f"{age} years"), label("Sex"), value(patient.sex.capitalize())],
        [label("Ref By"), value(info.generated_by), "", ""],
    ]
    table = Table(data, colWidths=[19 * mm, 37 * mm, 14 * mm, 24 * mm], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("SPAN", (1, 1), (3, 1)),
                ("SPAN", (1, 3), (3, 3)),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2),
                ("TOPPADDING", (0, 0), (-1, -1), 0.8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0.8),
            ]
        )
    )
    return table


def _header(info: ReportInput, styles) -> Table:
    left = [_Logo()]
    table = Table(
        [[left, _patient_block(info, styles), _qr(info)]],
        colWidths=[62 * mm, 96 * mm, 22 * mm],
    )
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (0, 0), 6 * mm),
                ("RIGHTPADDING", (1, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("ALIGN", (2, 0), (2, 0), "RIGHT"),
            ]
        )
    )
    return table


def _strip(info: ReportInput, styles) -> Table:
    """The "Visit date | Final Report | Report date" line under the letterhead."""
    case, zone = info.case, info.generated_at.tzinfo
    study = _date(case.study_date)
    table = Table(
        [
            [
                _p(f"Study date: {study}", styles["strip"]),
                _p(REPORT_KIND, styles["strip_mid"]),
                [
                    _p(
                        f"Report date: {info.generated_at.strftime('%d %b %Y, %H:%M')}",
                        styles["strip_right"],
                    ),
                    _p(
                        f"Time zone: {zone}",
                        ParagraphStyle("tz", styles["small"], alignment=TA_RIGHT),
                    ),
                ],
            ]
        ],
        colWidths=[62 * mm, 56 * mm, 62 * mm],
    )
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("LINEABOVE", (0, 0), (-1, 0), 0.8, colors.black),
                ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def _banner(styles, text: str) -> Table:
    table = Table(
        [[[_p(text, styles["banner"]), _p(DEMO_NOTE, styles["banner_note"])]]],
        colWidths=[CONTENT_W],
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), DEMO_RED),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    return table


# --- Result tables ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Row:
    name: str
    value: str
    reference: str = ""
    unit: str = ""
    flagged: bool = False


@dataclass(frozen=True)
class _Group:
    title: str
    rows: list[_Row]
    stamp: str = ""  # the date shown at the right of the group bar, as lab reports do


def _section_title(text: str, styles) -> Table:
    """A big bold section name with a rule under it (like "Hematology" on a lab report)."""
    table = Table([[_p(text, styles["section"])]], colWidths=[CONTENT_W])
    table.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("LINEBELOW", (0, 0), (-1, -1), 1.2, colors.black),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return table


def _results_table(groups: list[_Group], styles) -> Table:
    """Test Name | Results | Reference Ranges | Unit, with a shaded bar for each group."""
    data: list[list] = [
        [
            _p("Test Name", styles["th"]),
            _p("Results", styles["th"]),
            _p("Reference Ranges", styles["th"]),
            _p("Unit", styles["th"]),
        ]
    ]
    commands: list[tuple] = [
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 0.9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.1),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black),
    ]
    for group in groups:
        index = len(data)
        data.append(
            [
                _p(group.title, styles["group"]),
                _p(group.stamp, styles["group_date"]),
                "",
                "",
            ]
        )
        commands += [
            ("BACKGROUND", (0, index), (-1, index), GROUP_BG),
            ("SPAN", (1, index), (3, index)),
        ]
        for row in group.rows:
            value_style = styles["cell_value"]
            value = (
                _flagged(row.value, value_style, TABLE_COLS[1])
                if row.flagged
                else _p(row.value, value_style)
            )
            name = _p(row.name, styles["cell_name"])
            data.append(
                [
                    name,
                    value,
                    _p(row.reference, styles["cell_ref"]),
                    _p(row.unit, styles["cell_unit"]),
                ]
            )
            last = len(data) - 1
            commands.append(("LINEBELOW", (0, last), (-1, last), 0.25, ROW_RULE))
    table = Table(data, colWidths=TABLE_COLS, repeatRows=1)
    table.setStyle(TableStyle(commands))
    return table


def _headline(result) -> str:
    if result.inconclusive:
        return f"Inconclusive (leans towards {result.predicted_class})"
    return result.predicted_class


def _result_rows(result) -> list[_Row]:
    return [
        _Row(
            "Result",
            _headline(result),
            "TB or NTM; Inconclusive below 65%",
            "",
            result.inconclusive,
        ),
        _Row("Probability of TB", f"{result.probability_tb_pct:.1f}", "0 to 100", "%"),
        _Row(
            "Confidence",
            f"{result.confidence_pct:.1f} ({result.band})",
            "High 80+; Moderate 65-79.9; Low under 65",
            "%",
            result.inconclusive,
        ),
    ]


def _combined_inputs(combined) -> str:
    symptoms = ", ".join(combined.symptoms) if combined.symptoms else "none of the 12 listed"
    age = f"{combined.age} years" if combined.age is not None else "unknown"
    sex = combined.sex or "unknown"
    return (
        f"CT + symptoms: the CT result combined with age ({age}), sex ({sex}) and the symptoms "
        f"entered at upload: {symptoms}. Symptom-assisted model {combined.fusion_version}."
    )


def _result_groups(info: ReportInput) -> list[_Group]:
    """FR-06.1 result; with symptoms entered (M-12, FR-12.3), CT-only and combined results."""
    result, stamp = info.result, info.generated_at.strftime("%d-%b-%y")
    combined = result.combined
    if combined:
        return [
            _Group("AI Result: CT only", _result_rows(result), stamp),
            _Group("AI Result: CT + symptoms", _result_rows(combined), stamp),
        ]
    return [_Group("AI Result: CT only", _result_rows(result), stamp)]


def _scan_group(info: ReportInput) -> _Group:
    case, zone = info.case, info.generated_at.tzinfo
    spacing = (
        f"{case.pixel_spacing_row_mm:.2f} × {case.pixel_spacing_col_mm:.2f}"
        if case.pixel_spacing_row_mm is not None and case.pixel_spacing_col_mm is not None
        else "Not recorded"
    )
    scanner = " ".join(p for p in (case.manufacturer, case.manufacturer_model) if p)
    series = "Not recorded"
    if case.series_found:
        series = f"Largest of {case.series_found}" if case.series_found > 1 else "1 series"
    thin = case.slice_thickness_mm
    rows = [
        _Row("Study date", _date(case.study_date)),
        _Row("Uploaded", _datetime(case.created_at, zone)),
        _Row(
            "Slices",
            str(case.num_slices) if case.num_slices else "Not recorded",
            "At least 50",
            "slices",
            flagged=bool(case.num_slices) and case.num_slices < 50,
        ),
        _Row(
            "Slice thickness",
            _number(thin),
            "At most 5",
            "mm",
            flagged=thin is not None and thin > 5,
        ),
        _Row("Pixel spacing", spacing, "", "mm" if spacing != "Not recorded" else ""),
        _Row("Scanner", scanner or "Not recorded"),
        _Row("Kernel", case.convolution_kernel or "Not recorded"),
        _Row("Image series", series),
    ]
    return _Group("Scan Details", rows, _date(case.study_date))


def _mini_table(group: _Group, styles, widths: list[float]) -> Table:
    """A narrow Name | Result | Note table, so two groups can sit side by side."""
    data: list[list] = [[_p(group.title, styles["group"]), "", ""]]
    for row in group.rows:
        suffix = ""
        note = row.reference
        if row.unit in {"%", "mm", "slices", "cases"}:
            if not row.value.startswith("Not "):
                suffix = row.unit if row.unit == "%" else f" {row.unit}"
        elif row.unit:
            note = f"{note}, {row.unit}" if note else row.unit
        text = f"{row.value}{suffix}"
        value = (
            _flagged(text, styles["cell_value"], widths[1])
            if row.flagged
            else _p(text, styles["cell_value"])
        )
        data.append([_p(row.name, styles["cell_name"]), value, _p(note, styles["cell_ref"])])
    table = Table(data, colWidths=widths)
    commands = [
        ("SPAN", (0, 0), (-1, 0)),
        ("BACKGROUND", (0, 0), (-1, 0), GROUP_BG),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 0.9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.1),
    ]
    for n in range(1, len(data)):
        commands.append(("LINEBELOW", (0, n), (-1, n), 0.25, ROW_RULE))
    table.setStyle(TableStyle(commands))
    return table


def _side_by_side(left: Table, right: Table) -> Table:
    outer = Table([[left, right]], colWidths=[94 * mm, 86 * mm])
    outer.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (0, 0), 3 * mm),
                ("RIGHTPADDING", (1, 0), (1, 0), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return outer


def _model_group(info: ReportInput) -> _Group:
    result = info.result
    model, performance = result.model, result.validated_performance
    trained = model.trained_at[:10] if model.trained_at else "Not recorded"
    ensemble = f"{model.folds} models" if model.folds else "Not recorded"
    where = "Locked test set" if performance.auc is not None else "No real-patient test"
    rows = [
        _Row("Model", model.name),
        _Row("Version", model.version, f"Trained {trained}", ensemble),
        _Row(
            "Test AUC",
            "Not measured" if performance.auc is None else f"{performance.auc:.2f}",
            where,
        ),
        _Row("Sensitivity (TB)", _percent_value(performance.sensitivity), where, "%"),
        _Row("Specificity (NTM)", _percent_value(performance.specificity), where, "%"),
    ]
    if performance.cases:
        rows.append(_Row("Test cases", str(performance.cases), "", "cases"))
    return _Group("Model and Performance", rows, trained)


# --- Slices, comments, closing ---------------------------------------------------------------


def _slice_image(path: Path, width: float) -> Image | None:
    if not path.is_file():
        return None
    image = Image(str(path))
    scale = width / image.imageWidth
    height = min(image.imageHeight * scale, 21 * mm)
    image.drawWidth, image.drawHeight = image.imageWidth * (height / image.imageHeight), height
    return image


SLICE_NOTE = (
    "Lung window, a quarter, half and three quarters of the way down the lungs; "
    "anterior up, the patient's right on the left."
)


def _image_cell(path: Path | None, width: float, caption: str, styles) -> list:
    image = _slice_image(path, width) if path is not None else None
    return [image or _p("Image not available", styles["caption"]), _p(caption, styles["caption"])]


def _slices(info: ReportInput, styles) -> list:
    """FR-05.3 representative slices and, when the case has one, the FR-11.2 heatmap: the 3
    slices with the largest heatmap share, side by side so the report stays one page."""
    details = info.case.result_details or {}
    names = (details.get("previews") or {}).get("representative") or []
    heatmap = details.get("heatmap") or {}
    hot, top = heatmap.get("top_files") or [], heatmap.get("top") or []
    folder = storage.case_dir(info.case.id) / "previews"
    width = 18 * mm if hot else 26 * mm
    cells = [
        _image_cell(folder / names[n] if n < len(names) else None, width, caption, styles)
        for n, caption in enumerate(SLICE_CAPTIONS)
    ]
    if not hot:
        table = Table([cells], colWidths=[CONTENT_W / 3] * 3)
        heading, notes = _p("Representative slices", styles["h2"]), [SLICE_NOTE]
    else:
        count = len(heatmap.get("files") or [])
        cells += [
            _image_cell(folder / name, width, f"Slice {top[n] + 1} of {count}", styles)
            for n, name in enumerate(hot)
        ]
        titles = [
            _p("Representative slices", styles["group_title"]),
            "",
            "",
            _p(
                f"Heatmap: what the model looked at (result {heatmap['target']})",
                styles["group_title"],
            ),
            "",
            "",
        ][: len(cells)]
        table = Table([titles, cells], colWidths=[CONTENT_W / len(cells)] * len(cells))
        heading = _p("Slices", styles["h2"])
        notes = [f"Left: {SLICE_NOTE[0].lower()}{SLICE_NOTE[1:]}", f"Right: {heatmap['label']}"]
    style = [
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1),
    ]
    if hot:
        style += [("SPAN", (0, 0), (2, 0)), ("SPAN", (3, 0), (len(cells) - 1, 0))]
    table.setStyle(TableStyle(style))
    return [heading, table, *(_p(n, styles["small"]) for n in notes)]


def _comments(info: ReportInput, styles) -> list:
    """The "Comments:" paragraph of a lab report: the plain-language explanation."""
    result = info.result
    text = f"Confidence band: {result.band}. {result.explanation}"
    parts = [
        Paragraph(f"<b>Comments:</b> {escape(text)}", styles["comment"]),
        Spacer(1, 2),
    ]
    combined = result.combined
    if combined:
        parts.append(_p(_combined_inputs(combined), styles["small"]))
    elif result.combined_note:
        parts.append(_p(result.combined_note, styles["small"]))
    parts += [Spacer(1, 1), _p(BAND_LEGEND, styles["small"])]
    if result.warnings:
        parts += [Spacer(1, 2), _p("Warnings: " + " ".join(result.warnings), styles["small"])]
    return parts


def _assessment(info: ReportInput, styles) -> list:
    """The doctor's clinical assessment of this case, kept apart from the AI result."""
    case = info.case
    reviewer = getattr(case, "_reviewer_name", None) or "Not available"
    reviewed = _datetime(case.reviewed_at, info.generated_at.tzinfo)
    feedback = case.doctor_feedback or "No doctor assessment has been entered for this case."
    return [
        _p("Doctor's Clinical Assessment", styles["h2"]),
        _p(feedback, styles["comment"]),
        Spacer(1, 2),
        _p(f"Reviewed by: {reviewer}    Date: {reviewed}", styles["small"]),
    ]


def _closing(info: ReportInput, styles) -> list:
    disclaimer = Table(
        [[Paragraph(f"Disclaimer: {escape(info.result.disclaimer)}", styles["disclaimer"])]],
        colWidths=[CONTENT_W],
    )
    disclaimer.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 1, colors.black),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    line = "_" * 34
    signature = Table(
        [
            [
                _p("Reviewing doctor (name)", styles["label"]),
                _p("Signature", styles["label"]),
                _p("Date", styles["label"]),
            ],
            [_p(line, styles["base"]), _p(line, styles["base"]), _p("_" * 18, styles["base"])],
        ],
        colWidths=[70 * mm, 70 * mm, 40 * mm],
        hAlign="LEFT",
    )
    signature.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 1), (-1, 1), 12),
            ]
        )
    )
    return [
        Spacer(1, 5),
        disclaimer,
        Spacer(1, 4),
        *_assessment(info, styles),
        Spacer(1, 4),
        signature,
    ]


# --- Page furniture --------------------------------------------------------------------------


class _NumberedCanvas(canvas.Canvas):
    """Draws the footer (and a demo watermark) with "Page n of N" once the page count is known."""

    printed_by = ""
    printed_at = ""
    demo = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pages: list[dict] = []

    def showPage(self):  # noqa: N802 (ReportLab API)
        self._pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._pages)
        for state in self._pages:
            self.__dict__.update(state)
            if self.demo:
                self._watermark()
            self._footer(total)
            super().showPage()
        super().save()

    def _watermark(self) -> None:
        width, height = A4
        self.saveState()
        self.setFillColor(DEMO_RED)
        self.setFillAlpha(0.07)
        self.setFont(FONT_BOLD, 58)
        self.translate(width / 2, height / 2)
        self.rotate(38)
        self.drawCentredString(0, 0, "DEMO MODEL")
        self.restoreState()

    def _footer(self, total: int) -> None:
        width, _ = A4
        left, right = PAGE_MARGIN, width - PAGE_MARGIN
        self.setStrokeColor(RULE)
        self.line(left, 17 * mm, right, 17 * mm)
        self.setFillColor(MUTED)
        self.setFont(FONT, 7)
        self.drawString(left, 13.2 * mm, FOOTER_NOTE)
        self.drawString(left, 9.8 * mm, f"Printed by: {self.printed_by}   {self.printed_at}")
        # "System Generated Report" badge, centre right (like the "System Verified Report" mark)
        cx = width / 2 + 28 * mm
        self.setFillColor(BRAND)
        self.circle(cx - 17 * mm, 11.6 * mm, 2.1 * mm, stroke=0, fill=1)
        self.setStrokeColor(colors.white)
        self.setLineWidth(0.9)
        self.line(cx - 18.1 * mm, 11.5 * mm, cx - 17.3 * mm, 10.7 * mm)
        self.line(cx - 17.3 * mm, 10.7 * mm, cx - 15.9 * mm, 12.5 * mm)
        self.setLineWidth(1)
        self.setFillColor(BRAND)
        self.setFont(FONT_BOLD, 7)
        self.drawString(cx - 14 * mm, 12.4 * mm, "System Generated")
        self.drawString(cx - 14 * mm, 9.6 * mm, "Report")
        self.setFillColor(MUTED)
        self.setFont(FONT, 7.5)
        self.drawRightString(right, 11.5 * mm, f"Page {self._pageNumber} of {total}")
        if self.demo:
            self.setFillColor(DEMO_RED)
            self.setFont(FONT_BOLD, 7.5)
            self.drawCentredString(width / 2, 5.6 * mm, "DEMO MODEL: NOT FOR CLINICAL USE")


def build_report(info: ReportInput) -> bytes:
    """The FR-07.2 report as PDF bytes."""
    _register_fonts()
    styles = _styles()
    story: list = [
        _header(info, styles),
        Paragraph(escape(SUBTITLE), ParagraphStyle("sub", styles["tagline"], leftIndent=1 * mm)),
        Spacer(1, 2),
        _strip(info, styles),
        Spacer(1, 5),
    ]
    if info.result.is_demo and info.result.demo_banner:
        story += [_banner(styles, info.result.demo_banner), Spacer(1, 4)]
    story.append(_section_title("Chest CT Analysis", styles))
    story.append(Spacer(1, 2))
    story.append(_results_table(_result_groups(info), styles))
    story.append(Spacer(1, 4))
    story.append(
        _side_by_side(
            _mini_table(_scan_group(info), styles, [26 * mm, 44 * mm, 22 * mm]),
            _mini_table(_model_group(info), styles, [28 * mm, 34 * mm, 24 * mm]),
        )
    )
    story.append(Spacer(1, 5))
    story += _slices(info, styles)
    story.append(Spacer(1, 3))
    story += _comments(info, styles)
    story += _closing(info, styles)

    printed_by = info.generated_by
    printed_at = f"{info.generated_at:%d %b %Y %H:%M}"

    class Footer(_NumberedCanvas):
        pass

    Footer.printed_by = printed_by
    Footer.printed_at = printed_at
    Footer.demo = info.result.is_demo

    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=PAGE_MARGIN,
        rightMargin=PAGE_MARGIN,
        topMargin=12 * mm,
        bottomMargin=21 * mm,
        title="CaviNet diagnostic report",
        author="CaviNet",
        subject=SUBTITLE,
        creator=f"CaviNet {__version__}",
    )
    # Frame padding is 6 pt on each side. Shrinking is only a safety net for very long text
    # (a long doctor assessment, say); normal reports fit at full size.
    body = KeepInFrame(
        document.width - 12, document.height - 12, story, mode="shrink", hAlign="LEFT"
    )
    document.build([body], canvasmaker=Footer)
    return buffer.getvalue()


def report_for(
    case: Case,
    patient: Patient,
    result: ResultOut,
    doctor_name: str,
    zone: ZoneInfo,
    *,
    previous_case: Case | None = None,
    previous_doctor_name: str | None = None,
) -> tuple[bytes, str]:
    """The PDF and its download file name.

    `previous_case` and `previous_doctor_name` are still accepted because the cases route passes
    them, but the report no longer prints a previous-scan comparison, so they are ignored.
    """
    del previous_case, previous_doctor_name
    generated_at = utcnow().astimezone(zone)
    info = ReportInput(case, patient, result, doctor_name, generated_at)
    return build_report(info), report_filename(patient, generated_at)
