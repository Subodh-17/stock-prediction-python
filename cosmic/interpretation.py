"""Symbolic texts, written for this project from common Western (tropical) astrology themes.

They speak about mood and reflection only. No text may mention buying, selling, holding, prices or returns, or suggest what
a market or a stock will do (tests/test_v25_cosmic.py checks the wording).
"""

SIGN_TRAITS = {
    "Aries": "Direct, quick to start and happiest with a clear challenge.",
    "Taurus": "Patient, practical and drawn to comfort and steady routines.",
    "Gemini": "Curious, talkative and at home with several ideas at once.",
    "Cancer": "Protective, intuitive and closely tied to home and memory.",
    "Leo": "Warm, expressive and glad to be seen giving its best.",
    "Virgo": "Observant, precise and quietly helpful.",
    "Libra": "Fair-minded, sociable and always weighing both sides.",
    "Scorpio": "Private, intense and determined to reach the root of things.",
    "Sagittarius": "Restless, optimistic and hungry for the wider view.",
    "Capricorn": "Disciplined, realistic and ready to build slowly.",
    "Aquarius": "Independent, inventive and interested in the group as a whole.",
    "Pisces": "Imaginative, compassionate and sensitive to atmosphere.",
}

RULERS = {"Aries": "Mars", "Taurus": "Venus", "Gemini": "Mercury", "Cancer": "Moon", "Leo": "Sun", "Virgo": "Mercury",
          "Libra": "Venus", "Scorpio": "Pluto", "Sagittarius": "Jupiter", "Capricorn": "Saturn", "Aquarius": "Uranus",
          "Pisces": "Neptune"}

BODY_THEMES = {"Sun": "identity", "Moon": "feelings", "Mercury": "thinking and talking", "Venus": "taste and relationships",
               "Mars": "drive", "Jupiter": "growth", "Saturn": "limits and patience", "Uranus": "change",
               "Neptune": "imagination", "Pluto": "deep change"}

ASPECT_TEXT = {"conjunction": "blends with", "sextile": "supports", "square": "pulls against", "trine": "flows with",
               "opposition": "faces"}
FLOWING, TENSE = ("sextile", "trine"), ("square", "opposition")

# The Moon counted from your Sun sign (solar houses): 1 = same sign.
MOON_HOUSE = {
    1: "The Moon is in your own sign. Feelings sit close to the surface, so start with what you need today.",
    2: "The day leans toward what you value. Notice which small comforts really matter to you.",
    3: "Conversation carries the day. A short message you have put off may be easier than you think.",
    4: "Home and rest come first. Tidy one corner, or call someone who knows you well.",
    5: "Play is the theme. Make something for no reason other than enjoying it.",
    6: "Daily habits are in focus. Pick one routine and make it a little kinder.",
    7: "Other people act as a mirror today. Listen for what you usually miss.",
    8: "A deeper mood runs through the day. It suits honest questions better than small talk.",
    9: "Your view wants to widen. Read, walk somewhere new, or ask how someone else sees it.",
    10: "Your public role is in the light. Decide what you would like to be known for this month.",
    11: "Friends and shared plans take the lead. Ask for company as well as offering it.",
    12: "A quieter day by nature. Leave some space empty and see what comes up.",
}

SUN_HOUSE = {
    1: "This is your season: a good week to begin a new personal chapter.",
    2: "The week turns to self-worth and what you already have.",
    3: "The week is busy with errands, messages and learning.",
    4: "The week draws you home, toward family and foundations.",
    5: "The week asks for creativity and a lighter heart.",
    6: "The week is about order, health and useful work.",
    7: "The week centres on partners and close agreements.",
    8: "The week favours trust, endings and honest depth.",
    9: "The week opens outward, to travel, study and belief.",
    10: "The week puts your work and reputation in view.",
    11: "The week belongs to friends, groups and hopes.",
    12: "The week slows down. Rest and reflection come before the next start.",
}

MOODS = {
    "Flowing": "More of today's planetary angles are the easy kind. Symbolically, a day of cooperation.",
    "Mixed": "Easy and difficult angles are close to balance. Symbolically, a day of give and take.",
    "Tense": "More of today's planetary angles are the difficult kind. Symbolically, a day that asks for patience.",
}

# Traditional associations between industries and planets. Keys are the provider's sector names.
SECTOR_PLANETS = {
    "Technology": "Uranus", "Communication Services": "Mercury", "Financial Services": "Jupiter", "Healthcare": "Neptune",
    "Consumer Cyclical": "Venus", "Consumer Defensive": "Moon", "Energy": "Mars", "Industrials": "Saturn",
    "Real Estate": "Saturn", "Basic Materials": "Pluto", "Utilities": "Sun",
}

# Concise symbolic themes per sector. Same text applies to every company inside a sector (never ranked).
SECTOR_NOTES = {
    "Technology": "Inventions, digital systems and sudden shifts in how people connect.",
    "Communication Services": "Messages, media platforms and the pace of everyday exchange.",
    "Financial Services": "Shared trust, institutions and broad cycles of expansion.",
    "Healthcare": "Care, quiet resilience and attention to wellbeing.",
    "Consumer Cyclical": "Personal taste, leisure, aesthetics and discretionary choices.",
    "Consumer Defensive": "Household habits, everyday comfort and familiar routines.",
    "Energy": "Momentum, physical force and how effort moves through systems.",
    "Industrials": "Structure, engineering, logistics and patient execution.",
    "Real Estate": "Foundations, boundaries, land and long horizons.",
    "Basic Materials": "Raw resources, transformation and deep cycles beneath the surface.",
    "Utilities": "Essential light, continuity and steady public infrastructure.",
}

# Illustrative, non-ranked example tickers grouped by sector for entertainment display only.
SECTOR_EXAMPLES = {
    "Technology": ("AAPL", "MSFT", "NVDA", "NSE:TCS"),
    "Communication Services": ("GOOG", "META"),
    "Financial Services": ("JPM", "V", "NSE:HDFCBANK"),
    "Healthcare": ("JNJ", "PFE"),
    "Consumer Cyclical": ("AMZN", "TSLA"),
    "Consumer Defensive": ("PG", "KO"),
    "Energy": ("XOM", "NSE:RELIANCE"),
    "Industrials": ("CAT", "HON"),
    "Real Estate": ("AMT", "PLD"),
    "Basic Materials": ("LIN", "BHP"),
    "Utilities": ("NEE", "DUK"),
}


def aspect_sentence(a: str, aspect: str, b: str) -> str:
    return f"{a} ({BODY_THEMES[a]}) {ASPECT_TEXT[aspect]} {b} ({BODY_THEMES[b]})."


def tone(aspect: str) -> str:
    return "flowing" if aspect in FLOWING else "tense" if aspect in TENSE else "focused"
