"""Cosmic Market Insights: optional astrology for entertainment and personal reflection.

Isolation rule (enforced by tests/test_v25_cosmic.py): nothing outside this package and webapp/cosmic_api.py may import
it, and it imports nothing from the forecasting, risk, portfolio or trading code. It can therefore never influence a
forecast, a confidence value, a risk limit or an order.

  profile.py         the optional birth profile: validation, storage, deletion
  ephemeris.py       where the Sun, Moon and planets are (astronomy-engine)
  chart.py           birth chart from a profile, including what is NOT known
  interpretation.py  the symbolic texts
  insights.py        daily and weekly readings
"""

DISCLAIMER = (
    "Astrology-based insights are for entertainment and personal reflection only. They are not scientifically validated "
    "financial signals, investment research, or a substitute for financial analysis. Do not make investment decisions "
    "based on these insights.")
