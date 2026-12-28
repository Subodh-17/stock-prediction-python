"""
webapp/export_utils.py
-------------------------
Builds downloadable CSV and PDF exports of a prediction result. Kept
separate from app.py so the route handlers stay thin -- these functions
take the same cached result payload the results page renders from and
return raw bytes ready to send as a file download.
"""

import base64
import csv
import io
import logging
import os
from datetime import datetime
from xml.sax.saxutils import escape


def _fmt(value, spec: str = ".4f") -> str:
    """
    Formats a metric value, degrading to a readable placeholder instead of
    raising when the value isn't a number at all (a missing metric key, or a
    None). A report with one blank cell is strictly better than a download
    that 500s.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    # NaN/inf reach here as perfectly valid floats, but "nan" in a report cell
    # reads as a broken export rather than an absent metric.
    if number != number or number in (float("inf"), float("-inf")):
        return "n/a"
    return format(number, spec)


def build_csv(result: dict) -> str:
    """
    Returns CSV text: a metrics summary block, the final signal, then the
    full date-aligned actual/predicted table.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)

    writer.writerow(["Stock Prediction Ensemble -- Export"])
    writer.writerow(["Ticker", result["ticker"]])
    writer.writerow(["Generated", datetime.now().isoformat(timespec="seconds")])
    writer.writerow([])

    writer.writerow(["Metric", "Linear Regression", "LSTM"])
    for label, key in [
        ("RMSE", "rmse"), ("MAE", "mae"), ("R2 Score", "r2"),
        ("MAPE (%)", "mape"), ("Directional Accuracy (%)", "accuracy_pct"),
    ]:
        # float("nan") as the default, NOT "" -- an absent metric key used to
        # reach the :.4f format spec as an empty STRING and raise ValueError,
        # turning a missing metric into a failed CSV download (build_pdf
        # already did this correctly; the CSV path did not).
        writer.writerow([label,
                          _fmt(result["lr_eval"].get(key, float("nan"))),
                          _fmt(result["lstm_eval"].get(key, float("nan")))])
    writer.writerow([])

    final = result["final_ensemble"]
    writer.writerow(["Current Price", _fmt(final.get("current_price"), ".2f")])
    writer.writerow(["Predicted Next Price (Ensemble)", _fmt(final.get("final_predicted_price"), ".2f")])
    writer.writerow(["Predicted % Change", _fmt_cell(final.get("predicted_pct_change"), ".2f", "%")])
    writer.writerow(["Signal", result["final_signal"]["action"]])
    writer.writerow([])

    writer.writerow(["Date", "Actual", "LR Predicted", "LSTM Predicted"])
    for row in result["export_rows"]:
        writer.writerow([
            row["date"],
            _fmt_optional(row.get("actual"), ".4f"),
            _fmt_optional(row.get("lr_predicted"), ".4f"),
            _fmt_optional(row.get("lstm_predicted"), ".4f"),
        ])

    return buf.getvalue()


def _fmt_optional(value, spec: str = ".4f") -> str:
    """Formats an optional table cell, returning '' for None/NaN/inf/non-numeric."""
    formatted = _fmt(value, spec)
    return "" if formatted == "n/a" else formatted


def _fmt_cell(value, spec: str, suffix: str = "") -> str:
    """Formats a metric cell with an optional suffix, leaving 'n/a' bare."""
    formatted = _fmt(value, spec)
    return formatted if formatted == "n/a" else formatted + suffix


def _register_unicode_fonts() -> tuple[str, str]:
    """Registers DejaVuSans (regular + bold) from matplotlib if available so glyphs
    such as '₹' (U+20B9) render in PDFs. Falls back to built-in Helvetica otherwise."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFError, TTFont

    reg_name, bold_name = "DejaVuSans", "DejaVuSans-Bold"
    if reg_name in pdfmetrics.getRegisteredFontNames() and bold_name in pdfmetrics.getRegisteredFontNames():
        return reg_name, bold_name
    try:
        import matplotlib
        ttf_dir = os.path.join(os.path.dirname(matplotlib.__file__), "mpl-data", "fonts", "ttf")
        reg_path = os.path.join(ttf_dir, "DejaVuSans.ttf")
        bold_path = os.path.join(ttf_dir, "DejaVuSans-Bold.ttf")
        if os.path.isfile(reg_path) and os.path.isfile(bold_path):
            pdfmetrics.registerFont(TTFont(reg_name, reg_path))
            pdfmetrics.registerFont(TTFont(bold_name, bold_path))
            pdfmetrics.registerFontFamily(reg_name, normal=reg_name, bold=bold_name, italic=reg_name, boldItalic=bold_name)
            return reg_name, bold_name
    except (ImportError, OSError, TTFError) as e:  # TTFError: a damaged font file must not cost the user the report
        logging.getLogger(__name__).warning("PDF export falls back to Helvetica, amounts show INR: %s", e)
    return "Helvetica", "Helvetica-Bold"


def _pdf_text(text: object, has_unicode_font: bool) -> str:
    """Escapes XML entities and substitutes 'INR ' for '₹' only when using Helvetica."""
    raw = str(text)
    if not has_unicode_font:
        raw = raw.replace("\u20b9", "INR ")
    return escape(raw)


def build_pdf(result: dict) -> bytes:
    """Returns PDF bytes: a one-page summary report plus the chart images."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.units import inch
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, PageBreak,
    )

    font_reg, font_bold = _register_unicode_fonts()
    has_unicode_font = font_reg == "DejaVuSans"

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter,
                             topMargin=0.6 * inch, bottomMargin=0.6 * inch)
    styles = getSampleStyleSheet()
    styles["Title"].fontName = font_bold
    styles["Heading2"].fontName = font_bold
    styles["Normal"].fontName = font_reg
    muted = ParagraphStyle("muted", parent=styles["Normal"], fontName=font_reg, textColor=colors.grey, fontSize=9)
    story = []

    ticker_safe = _pdf_text(result.get("ticker", ""), has_unicode_font)
    story.append(Paragraph(f"Stock Prediction Report &mdash; {ticker_safe}", styles["Title"]))
    story.append(Paragraph(f"Generated {datetime.now().strftime('%Y-%m-%d %H:%M')}", muted))
    story.append(Spacer(1, 16))

    final = result["final_ensemble"]
    signal_safe = _pdf_text(result["final_signal"].get("action", ""), has_unicode_font)
    reasoning_safe = _pdf_text(result["final_signal"].get("reasoning", ""), has_unicode_font)
    story.append(Paragraph(
        f"Current price: <b>{_fmt(final.get('current_price'), '.2f')}</b> &nbsp;&nbsp; "
        f"Predicted next: <b>{_fmt(final.get('final_predicted_price'), '.2f')}</b> "
        f"({_fmt_cell(final.get('predicted_pct_change'), '+.2f', '%')}) &nbsp;&nbsp; "
        f"Signal: <b>{signal_safe}</b>", styles["Normal"]))
    story.append(Spacer(1, 6))
    story.append(Paragraph(reasoning_safe, muted))
    story.append(Spacer(1, 16))

    story.append(Paragraph("Price Error &amp; Directional Accuracy", styles["Heading2"]))
    table_data = [["Metric", "Linear Regression", "LSTM"]]
    for label, key, spec, suffix in [
        ("RMSE", "rmse", ".3f", ""), ("MAE", "mae", ".3f", ""),
        ("R2 Score", "r2", ".3f", ""), ("MAPE (%)", "mape", ".2f", "%"),
        ("Directional Accuracy (%)", "accuracy_pct", ".1f", "%"),
    ]:
        table_data.append([
            label,
            _fmt_cell(result["lr_eval"].get(key), spec, suffix),
            _fmt_cell(result["lstm_eval"].get(key), spec, suffix),
        ])
    t = Table(table_data, colWidths=[200, 150, 150])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1A2133")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), font_bold),
        ("FONTNAME", (0, 1), (-1, -1), font_reg),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F5F5")]),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(t)
    story.append(Spacer(1, 20))

    if result["charts"].get("comparison"):
        story.append(Paragraph("Actual vs Predicted", styles["Heading2"]))
        img_bytes = base64.b64decode(result["charts"]["comparison"])
        story.append(Image(io.BytesIO(img_bytes), width=6.5 * inch, height=3.25 * inch))
        story.append(Spacer(1, 12))

    if result["charts"].get("ensemble"):
        story.append(PageBreak())
        story.append(Paragraph("Ensemble Comparison", styles["Heading2"]))
        img_bytes = base64.b64decode(result["charts"]["ensemble"])
        story.append(Image(io.BytesIO(img_bytes), width=5 * inch, height=3.1 * inch))

    story.append(Spacer(1, 24))
    story.append(Paragraph(
        "Educational tool, not investment advice. Predictions come from statistical "
        "models and LLM opinions -- none of them can reliably predict markets.", muted))

    doc.build(story)
    return buf.getvalue()
