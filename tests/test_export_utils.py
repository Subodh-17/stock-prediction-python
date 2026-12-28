"""Regression tests for safe lazy PDF/CSV exports."""

from webapp import export_utils


def test_build_pdf_handles_none_xml_special_chars_and_unicode():
    result = {
        "ticker": "R&D <script>\"' ₹€",
        "lr_eval": {"rmse": None, "mae": float("nan"), "r2": 0.1234, "mape": None, "accuracy_pct": float("inf")},
        "lstm_eval": {"rmse": 1.234, "mae": None, "r2": None, "mape": 2.345, "accuracy_pct": 55.5},
        "final_ensemble": {
            "current_price": None,
            "final_predicted_price": 105.5,
            "predicted_pct_change": None,
        },
        "final_signal": {
            "action": "BUY & HOLD <now>",
            "reasoning": "Signal uses <tags> & \"quotes\" 'apostrophe' — café ₹100 €20",
        },
        "charts": {},
        "export_rows": [],
    }
    pdf = export_utils.build_pdf(result)
    assert isinstance(pdf, bytes) and pdf.startswith(b"%PDF-") and len(pdf) > 500
