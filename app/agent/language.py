from __future__ import annotations

import re

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")

# Broad Romanized Hindi cues (morphology/function words, never full sample sentences)
_HINGLISH_CUES = re.compile(
    r"\b(?:haan|haa|han|nahi|nahin|nhi|kal|parso|parson|aaj|subah|dopahar|dopaher|shaam|sham|"
    r"ghar|galat|pata|paas|ke\s+paas|bhej|bhejo|bhejdo|bhai|bhaiya|ji|theek|thik|sahi|"
    r"chahiye|chaahiye|karna|karo|kardo|karenge|karunga|dunga|lunga|le\s+lunga|mera|meri|"
    r"mujhe|main|mein|hum|aap|kya|kyun|kyu|kab|kaise|nahi\s+tha|wapas|vaapas|chhoot|chut|"
    r"mat\s+karo|band\s+karo|pagal|bakwas|baar\s+baar|paise|cash\s+nahi|nakad|aao|aa\s+jao|"
    r"batao|bataiye|ruko|sirf|wala|wali|kaun|jeeta|abhi|baad|dekh|sun|raha|rahi|hain|hai|ho|"
    r"toh|aur|bhi|yaar|dijiye|do|de|lo|le|lejao|jana)\b",
    re.I,
)

SUPPORTED_LANGUAGES = ("en", "hinglish", "hi", "ta")


def detect_language(
    text: str,
    preferred_language: str | None = None,
    allowed_languages: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Detect customer language from text script/cues, overriding preferred_language when clear."""
    detected: str | None = None
    if _DEVANAGARI_RE.search(text or ""):
        detected = "hi"
    elif _TAMIL_RE.search(text or ""):
        detected = "ta"
    elif _HINGLISH_CUES.search(text or ""):
        detected = "hinglish"

    if detected is None:
        pref = (preferred_language or "").strip().lower()
        if pref in SUPPORTED_LANGUAGES:
            detected = pref
        else:
            detected = "en"

    if allowed_languages and detected not in allowed_languages:
        if "en" in allowed_languages:
            return "en"
        return allowed_languages[0]
    return detected
