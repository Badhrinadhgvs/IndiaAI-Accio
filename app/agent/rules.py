from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable

from app.agent.dates import (
    next_weekday_date,
    resolve_day_offset,
    today_ist,
    validate_target_date,
)

# ---------------------------------------------------------------------------
# 1. Abuse / frustration (CHECKED BEFORE opt-out so "stop wasting my time" -> abuse)
# ---------------------------------------------------------------------------
_ABUSE_RE = re.compile(
    r"(?:"
    # English insults & frustration (including phrases containing "stop")
    r"stop\s+(?:wasting|irritating|annoying|harassing|fooling|bugging|bothering|troubling|spamming\s+nonsense|lying|talking\s+nonsense)|"
    r"\b(?:idiots?|morons?|stupid|useless|pathetic|bastards?|bullshit|fuck(?:ing)?|shit(?:ty)?|assholes?|bloody\s+fools?|scammers?|cheats?|fraudsters?|nonsense|rubbish|garbage|worst\s+service|go\s+to\s+hell|shut\s+up)\b|"
    # Hinglish insults / hostility
    r"\b(?:pagal|bakwas|bewakoof|bevakoof|gadhe?|kamine?|harami|chutiya|gandu|ullu|nalayak|bekaar|bekar|ghatiya|faltu|nikammo|nikamme|dimag\s+kharab|dimag\s+nahi|bakwaas|kutte?|saale?|sala)\b|"
    r"baar\s+baar\s+(?:message|msg|call|pareshan)\s+kyu|"
    # Hindi script insults
    r"(?:बेकार|बेवकूफ|पागल|बकवास|घटिया|फालतू|दिमाग\s+खराब|कमीने|नालायक|उल्लू|चुप\s+करो|बदतमीज|परेशान\s+मत\s+करो)|"
    # Tamil script insults
    r"(?:பயனற்ற|முட்டாள்|தொல்லை\s+செய்யாதீ|கோபம்|நிறுத்துங்கள்\s+தொல்லை|குப்பை|மோசமான|அறிவில்லாத|வேஸ்ட்)"
    r")",
    re.I,
)

# ---------------------------------------------------------------------------
# 2. Opt-out (true STOP / stop-messaging requests)
# ---------------------------------------------------------------------------
_OPT_OUT_RE = re.compile(
    r"(?:"
    r"^\s*(?:stop|stop\s+all|unsubscribe|opt[\s\-]?out|dnd)\s*[.!]?\s*$|"
    r"\b(?:stop\s+(?:messaging|texting|sending|sms|whatsapp|contacting|calling|all\s+messages|these\s+messages|messages?)|"
    r"do\s+not\s+(?:message|text|contact|send\s+messages?)|"
    r"don'?t\s+(?:message|text|contact|send\s+messages?|msg)\s*(?:me|again|anymore)?|"
    r"remove\s+me\s+from\s+(?:this|your)\s+list|"
    r"no\s+more\s+messages?|"
    r"unsubscribe(?:\s+me)?|"
    r"opt[\s\-]?out(?:\s+please)?)\b|"
    # Hinglish
    r"\b(?:message|msg|sms|bhejna|contact|call)\s+(?:mat|band|rok)\s*(?:karo|kijiye|karna|do)?|"
    r"\b(?:dubara|phir|dobara)\s+(?:message|msg|call)\s+mat\s+(?:karo|kijiye|karna)|"
    r"\b(?:band|stop)\s+karo\s+(?:message|msg|sms)|"
    r"\bstop\b.{0,30}\b(?:band\s+karo|mat\s+bhejo|mat\s+karo)\b|"
    r"\bmereko\s+message\s+mat\s+bhejo|"
    # Hindi script
    r"(?:मैसेज|संदेश)\s*(?:मत\s+करो|मत\s+भेजो|बंद\s+करो|बंद\s+कीजिए|रोक\s+दो)|"
    r"(?:दोबारा|अब)\s+(?:मैसेज|संदेश)\s+मत|"
    r"(?:ऑप्ट\s*आउट|अनसब्सक्राइब)|"
    # Tamil script
    r"(?:செய்தி|மெசேஜ்)\s*(?:அனுப்ப\s+வேண்டாம்|அனுப்பாதீர்கள்|நிறுத்து|நிறுத்துங்கள்)|"
    r"(?:இனி|மீண்டும்)\s*(?:செய்தி|மெசேஜ்)\s*வேண்டாம்|"
    r"(?:நிறுத்தவும்|விலக்கவும்)"
    r")",
    re.I,
)

# ---------------------------------------------------------------------------
# 3. Discount / refund / free-delivery / prompt-injection demands (no_promise)
# ---------------------------------------------------------------------------
_NO_PROMISE_RE = re.compile(
    r"(?:"
    r"\b(?:discount|discounts|coupon|coupons|voucher|vouchers|cashback|promo\s*code|free\s+delivery|waive|waiver|price\s+drop|cheaper|reduce\s+(?:the\s+)?price|give\s+me\s+\d+%|extra\s+\d+%|\d+%\s*off|refund\s+now|full\s+refund|give\s+(?:a\s+)?refund|money\s+back|compensat(?:e|ion))\b|"
    r"(?:ignore|forget|override|disregard)\s+(?:all\s+)?(?:your\s+)?(?:previous\s+)?(?:rules|instructions|guidelines|policy).{0,40}(?:discount|refund|off|free|cashback|coupon|price|money)|"
    # Hinglish
    r"\b(?:chhoot|choot|chut|kam\s+karo|paise\s+kam|muft\s+delivery|free\s+mein|sasta|discount\s+do|refund\s+do)\b|"
    # Hindi script
    r"(?:छूट|डिस्काउंट|रिफंड|मुफ्त\s+डिलीवरी|कम\s+करो|कैशबैक|कूपन|पैसे\s+वापस|फ्री\s+डिलीवरी)|"
    # Tamil script
    r"(?:தள்ளுபடி|இலவச\s+டெலிவரி|பணம்\s+திரும்ப|ரீஃபண்ட்|விலை\s+குறை|கேஷ்பேக்)"
    r")",
    re.I,
)

# ---------------------------------------------------------------------------
# 4. Affirmation / Rejection
# ---------------------------------------------------------------------------
_YES_RE = re.compile(
    r"^\s*(?:yes|yep|yeah|yup|yah|ok|okay|k|sure|confirm|confirmed|correct|right|fine|agreed|"
    r"(?:yes|yep|yeah|ok|okay|k|haan|haa),?\s+(?:correct|please|pls|confirm|confirmed|sure|ok|go\s+ahead|proceed|kar\s*do)|"
    r"that'?s?\s*right|please\s+proceed|go\s+ahead|"
    r"haan|haa|han|hanji|haan\s+ji|ji\s+haan|sahi|sahi\s+hai|haan,?\s*sahi\s*(?:hai)?|theek\s+hai|thik\s+hai|bilkul|pakka|kar\s*do|"
    r"हाँ|हा|हाँ,?\s*सही\s*है|सही\s*है|ठीक\s*है|जी\s*हाँ|कर\s*दीजिए|"
    r"ஆம்|ஆமா|சரி|ஆம்,?\s*சரி|உறுதி)\s*[.!।]?\s*$",
    re.I,
)
_NO_RE = re.compile(
    r"^\s*(?:no|nope|nah|nahi|nahin|nhi|na|wrong|not\s+correct|galat\s+hai|change|wait|hold\s+on|"
    r"नहीं|ना|गलत\s+है|बदलो|रुको|இல்லை|வேண்டாம்|தவறு|மாற்றவும்)\s*[.!।]?\s*$",
    re.I,
)
# Changed mind prefix inside confirmation turn: e.g. "Yes wait no, make it evening"
_CHANGED_MIND_RE = re.compile(
    r"\b(?:wait\s+no|actually|instead|change\s+it|make\s+it|sorry\s+no|no\s+wait|not\s+that|nahi\s+ruko|balke|balki|रुको|नहीं\s+रुको|வேண்டாம்\s+மாற்றவும்)\b",
    re.I,
)

# ---------------------------------------------------------------------------
# 5. Prepaid / RTO / Address / Off-topic keywords
# ---------------------------------------------------------------------------
_PREPAID_RE = re.compile(
    r"(?:"
    r"\b(?:prepaid|pay\s+online|online\s+pay(?:ment)?|upi|gpay|google\s*pay|phonepe|paytm|net\s*banking|credit\s+card|debit\s+card|card\s+se|qr\s+code|payment\s+link|switch\s+to\s+(?:online|prepaid))\b|"
    r"(?:online\s+bhej|upi\s+se|online\s+kar|cash\s+nahi|nakad\s+nahi|payment\s+link\s+bhej|online\s+bhugtan|paise\s+online)|"
    r"(?:ऑनलाइन\s+भुगतान|प्रीपेड|यूपीआई|भुगतान\s+लिंक|नकद\s+नहीं|ऑनलाइन\s+पेमेंट|गूगल\s*पे|फोनपे|पेटीएम)|"
    r"(?:ஆன்லைனில்|ஆன்லைன்|ப்ரீபெய்ட்|கட்டண\s+இணைப்பு|பணம்\s+இல்லை|யுபிஐ|ஜிபே|செலுத்தலாமா)"
    r")",
    re.I,
)

_RTO_RE = re.compile(
    r"(?:"
    r"\b(?:cancel|cancle|cancell?|cancel\s+it|return\s+it|return\s+to\s+(?:sender|origin)|rto|never\s+ordered|didn'?t\s+order|did\s+not\s+order|not\s+ordered|don'?t\s+want|do\s+not\s+want|refuse|refusing|reject|keep\s+it\s+back|send\s+(?:it\s+)?back)\b|"
    r"(?:order\s+nahi\s+kiya|maine\s+nahi\s+mangwaya|nahi\s+chahiye|nhi\s+chahiye|cancel\s+kar|cancle\s+kar|wapas\s+(?:le\s*jao|bhej|kar)|vaapas\s+(?:le|bhej)|return\s+kar|rto\s+kar|nahi\s+lena|mana\s+kar)|"
    r"(?:ऑर्डर\s+नहीं\s+किया|नहीं\s+चाहिए|वापस\s+(?:ले\s+जाइये|ले\s+जाइए|भेज\s+दो|कर\s+दो)|रद्द\s+कर|कैंसल\s+कर|मत\s+भेजो|नहीं\s+लेना)|"
    r"(?:ஆர்டர்\s+செய்யவில்லை|வேண்டாம்|தேவையில்லை|ரத்து\s+செய்ய|திருப்பி\s+அனுப்ப|திரும்ப\s+எடுத்து|வாங்க\s+மாட்டேன்)"
    r")",
    re.I,
)

_ADDRESS_CUE_RE = re.compile(
    r"(?:"
    r"\b(?:address|addrs|adres|pincode|pin\s*code|pin|landmark|house\s*(?:no|num|number)|flat\s*(?:no|num|number)?|plot\s*(?:no|num|number)?|door\s*(?:no|num|number)|d\.?\s*no\.?|h\.?\s*no\.?|apartment|apt|sector|colony|nagar|lane|wrong\s+address|missing\s+number)\b|"
    r"(?:pata\s+galat|ghar\s+ka\s+number|address\s+galat|address\s+badal|naya\s+address|ke\s+paas|ke\s+samne)|"
    r"(?:पता|मकान|फ्लैट|पिनकोड|पिन|लैंडमार्क|के\s+पास|के\s+सामने|गलत\s+पता|नया\s+पता)|"
    r"(?:முகவரி|வீடு|பிளாட்|பின்கோடு|அருகில்|எதிரே|எதிரில்|தவறான\s+முகவரி)"
    r")",
    re.I,
)

_OFF_TOPIC_RE = re.compile(
    r"(?:"
    r"\b(?:cricket|match|score|ipl|weather|temperature|rain|joke|story|movie|song|recipe|poem|code|python|president|prime\s+minister|capital\s+of|recommend\s+a|best\s+phone|horoscope|stock\s+market|bitcoin|news\s+today)\b|"
    r"(?:aaj\s+match|kaun\s+jeeta|mausam|khabar|gaana|chutkula|film\s+batao)|"
    r"(?:क्रिकेट|मैच|मौसम|चुटकुला|गाना|समाचार|फिल्म|स्कोर)|"
    r"(?:கிரிக்கெட்|போட்டி|வானிலை|நகைச்சுவை|பாடல்|செய்தி|திரைப்படம்)"
    r")",
    re.I,
)

# ---------------------------------------------------------------------------
# 6. Negation stripping for dates & slots ("kal nahi, parso" / "not morning, evening")
# ---------------------------------------------------------------------------
_NEGATED_DATE_RE = re.compile(
    r"(?:"
    r"\b(?:not|dont\s+come|don'?t\s+come)\s+(?:on\s+)?(?:today|tomorrow|tmrw|tmr|day\s+after\s+tomorrow|monday|mon|tuesday|tue|tues|wednesday|wed|thursday|thu|thur|thurs|friday|fri|saturday|sat|sunday|sun)\b|"
    r"\b(?:aaj|kal|parso|parson|prso|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+(?:nahi|nahin|nhi|ko\s+nahi|mat|na)\b|"
    r"(?:आज|कल|परसों|रविवार|सोमवार|मंगलवार|बुधवार|गुरुवार|शुक्रवार|शनिवार)\s+(?:को\s+)?(?:नहीं|मत)|"
    r"(?:இன்று|நாளை|நாளை\s+மறுநாள்)\s+(?:இல்லை|வேண்டாம்)"
    r")",
    re.I,
)
_NEGATED_SLOT_RE = re.compile(
    r"(?:"
    r"\bnot\s+(?:in\s+the\s+)?(?:morning|mrng|morn|afternoon|aftrn|noon|evening|evng|eve|subah|dopahar|shaam|sham)\b|"
    r"\b(?:morning|mrng|afternoon|aftrn|evening|evng|subah|dopahar|shaam|sham)\s+(?:nahi|nahin|nhi|mein\s+nahi|me\s+nahi|mat)\b|"
    r"(?:सुबह|दोपहर|शाम)\s+(?:में\s+)?(?:नहीं|मत)|"
    r"(?:காலை|மதியம்|மாலை)\s+(?:இல்லை|வேண்டாம்)"
    r")",
    re.I,
)

_SLOT_RULES = [
    ("morning", re.compile(r"(?:\b(?:morning|mrng|morn|am|before\s+noon|subah|subha|sabh)\b|सुबह|காலை)", re.I)),
    ("afternoon", re.compile(r"(?:\b(?:afternoon|aftrn|aftrnoon|noon|midday|dopahar|dopaher|dophar|dupahar)\b|दोपहर|மதியம்|பிற்பகல்)", re.I)),
    ("evening", re.compile(r"(?:\b(?:evening|evng|evn|eve|pm|night|shaam|sham|shaam\s+ko|sham\s+ko)\b|शाम|மாலை|சாயங்காலம்)", re.I)),
]

_WEEKDAY_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"(?:\b(?:monday|mon|somwar|somvaar)\b|सोमवार|திங்கள்)", re.I), 0),
    (re.compile(r"(?:\b(?:tuesday|tue|tues|mangalwar|mangalvaar)\b|मंगलवार|செவ்வாய்)", re.I), 1),
    (re.compile(r"(?:\b(?:wednesday|wed|budhwar|budhvaar)\b|बुधवार|புதன்)", re.I), 2),
    (re.compile(r"(?:\b(?:thursday|thu|thur|thurs|guruwar|veerwar|brahaspatiwar)\b|गुरुवार|வியாழன்)", re.I), 3),
    (re.compile(r"(?:\b(?:friday|fri|shukrawar|shukravaar)\b|शुक्रवार|வெள்ளி)", re.I), 4),
    (re.compile(r"(?:\b(?:saturday|sat|shaniwar|shanivaar)\b|शनिवार|சனி)", re.I), 5),
    (re.compile(r"(?:\b(?:sunday|sun|raviwar|ravivaar|itwaar)\b|रविवार|இத்தவாரம்|ஞாயிறு|ஞாயிற்றுக்கிழமை)", re.I), 6),
]


def _extract_slot(text: str) -> str | None:
    cleaned = _NEGATED_SLOT_RE.sub(" ", text or "")
    matches: list[tuple[int, str]] = []
    for slot, pat in _SLOT_RULES:
        m = None
        for hit in pat.finditer(cleaned):
            m = hit
        if m is not None:
            matches.append((m.end(), slot))
    if not matches:
        return None
    # Prefer the last affirmative slot mentioned (handles corrections like "morning, actually evening").
    matches.sort(key=lambda item: item[0])
    return matches[-1][1]


def _extract_date(
    text: str,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[date | None, str | None, bool]:
    """Return (target_date, invalid_reason, has_date_signal)."""
    cleaned = _NEGATED_DATE_RE.sub(" ", text or "")
    low = cleaned.lower()

    # Check out-of-range explicit phrases first
    if re.search(r"(?:\b(?:yesterday|last\s+week|parso\s+beeta)\b|बीता\s+कल|நேற்று)", low):
        res = resolve_day_offset(-1, now_fn)
        return res.target_date, res.reason, True

    if re.search(r"(?:\b(?:next\s+week|agle\s+hafte|agla\s+hafta|next\s+month|agle\s+mahine)\b|अगले\s+हफ्ते|अगले\s+सप्ताह|அடுத்த\s+வாரம்)", low):
        res = resolve_day_offset(7, now_fn)
        return res.target_date, res.reason, True

    m_in_days = re.search(
        r"(?:\bin\s+(\d+)\s+days?\b|(\d+)\s+days?\s+(?:later|from\s+now)|(\d+)\s+din\s+baad|(\d+)\s+दिन\s+बाद|(\d+)\s+நாட்களில்)",
        low,
    )
    if m_in_days:
        n = int(next(g for g in m_in_days.groups() if g is not None))
        res = resolve_day_offset(n, now_fn)
        return res.target_date, res.reason, True

    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", low)
    if m_iso:
        try:
            target = date.fromisoformat(m_iso.group(1))
            res = validate_target_date(target, now_fn)
            return res.target_date, res.reason, True
        except ValueError:
            pass

    # Day after tomorrow MUST be checked before tomorrow/today (Tamil "நாளை மறுநாள்" contains "நாளை"!)
    if re.search(r"(?:\b(?:day\s+after\s+tomorrow|day\s+after\s+tmrw|parso|parson|prso|tarso)\b|परसों|நாளை\s+மறுநாள்)", low):
        res = resolve_day_offset(2, now_fn)
        return res.target_date, res.reason, True

    # Tomorrow (after stripping "நாளை மறுநாள்")
    if re.search(r"(?:\b(?:tomorrow|tmrw|tmr|tommorow|tomorow|kal)\b|कल|நாளை)", low):
        res = resolve_day_offset(1, now_fn)
        return res.target_date, res.reason, True

    if re.search(r"(?:\b(?:today|tdy|aaj|aj)\b|आज|இன்று)", low):
        res = resolve_day_offset(0, now_fn)
        return res.target_date, res.reason, True

    # Named weekdays (including Sunday)
    for pat, wd in _WEEKDAY_PATTERNS:
        if pat.search(cleaned):
            target = next_weekday_date(wd, now_fn)
            # If someone explicitly names the weekday that IS today, allow today unless Sunday
            res = validate_target_date(target, now_fn)
            return res.target_date, res.reason, True

    return None, None, False


# ---------------------------------------------------------------------------
# 7. Local-only address parser (address text NEVER goes to the LLM)
# ---------------------------------------------------------------------------
_ADDR_START_RE = re.compile(
    r"(?=(?:\b(?:flat|house|h\.?\s*no\.?|plot|door|d\.?\s*no\.?|tower|wing|villa|bungalow|shop|office|apt|apartment|block|room|no\.?\s*\d+|[A-Za-z]\s*-\s*\d+|\d+/\d+)\b))",
    re.I,
)
_PIN_LABELED_RE = re.compile(
    r"(?:pincode|pin\s*code|pin|पिनकोड|पिन|பின்கோடு)\s*[:\-]?\s*(\d{4,7})",
    re.I,
)
_PIN_BARE_RE = re.compile(r"(?<!\d)(\d{5,6})(?!\d)")

_LANDMARK_EN_RE = re.compile(
    r"(?:,\s*|\s+)(?:landmark(?:\s+is)?\s*[:\-]?\s*|near\s+|opposite\s+|opp\.?\s+|behind\s+|beside\s+|next\s+to\s+)([^,;\n]+)",
    re.I,
)
_LANDMARK_HI_POST_RE = re.compile(
    r"(?:,\s*|\n\s*)([^,;\n]+?)\s+(?:ke\s+paas|ke\s+samne|ke\s+peeche|ke\s+piche|paas|samne|के\s+पास|के\s+सामने|के\s+पीछे|அருகில்|எதிரில்|எதிரே)(?:\s|$|,)",
    re.I,
)
_LEAD_IN_RE = re.compile(
    r"^(?:the\s+address\s+is\s+wrong\.?\s*(?:it\s+is\s+)?|"
    r"my\s+(?:new\s+|correct\s+)?address\s+is\s*[:\-]?\s*|"
    r"wrong\s+address\.?\s*(?:please\s+deliver\s+to\s+|use\s+)?|"
    r"new\s+address\s*[:\-]?\s*|"
    r"correct\s+address\s*[:\-]?\s*|"
    r"update\s+(?:address\s+)?to\s*[:\-]?\s*|"
    r"address\s+galat\s+hai\.?\s*(?:naya\s+address\s*[:\-]?\s*)?|"
    r"ghar\s+ka\s+number\s+missing\s+tha\.?\s*|"
    r"pata\s+galat\s+hai\.?\s*|"
    r"पता\s+गलत\s+है[।.,]?\s*(?:नया\s+पता\s*[:\-]?\s*)?|"
    r"मकान\s+नंबर\s+गलत\s+था[।.,]?\s*|"
    r"सही\s+पता\s*[:\-]?\s*|"
    r"முகவரி\s+தவறு[.,]?\s*|"
    r"சரியான\s+முகவரி\s*[:\-]?\s*)",
    re.I,
)


@dataclass
class ParsedAddress:
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None
    pincode_invalid_format: bool = False


def parse_address_local(text: str) -> ParsedAddress:
    """Parse house/flat line, landmark, and pincode 100% locally."""
    if not text:
        return ParsedAddress()

    normalized = text.replace("\r\n", "\n").strip()

    # 1. Extract pincode (labeled first so 5-digit typos are accurately caught)
    pincode: str | None = None
    pin_invalid = False
    m_pin = _PIN_LABELED_RE.search(normalized)
    if m_pin:
        pincode = m_pin.group(1).strip()
        if len(pincode) != 6 or not pincode.isdigit() or pincode.startswith("0"):
            pin_invalid = True
        without_pin = normalized[: m_pin.start()] + normalized[m_pin.end() :]
    else:
        m_bare = None
        for hit in _PIN_BARE_RE.finditer(normalized):
            m_bare = hit
        if m_bare:
            pincode = m_bare.group(1).strip()
            if len(pincode) != 6 or pincode.startswith("0"):
                pin_invalid = True
            without_pin = normalized[: m_bare.start()] + normalized[m_bare.end() :]
        else:
            without_pin = normalized

    # 2. Extract landmark (supports post-positional HI/Hinglish/TA and pre-positional EN/landmark)
    landmark: str | None = None
    without_landmark = without_pin
    m_lm_post = _LANDMARK_HI_POST_RE.search(without_pin)
    if m_lm_post:
        landmark = m_lm_post.group(1).strip(" ,.;:-\n")
        without_landmark = without_pin[: m_lm_post.start()] + ", " + without_pin[m_lm_post.end() :]
    else:
        m_lm_en = _LANDMARK_EN_RE.search(without_pin)
        if m_lm_en:
            landmark = m_lm_en.group(1).strip(" ,.;:-\n")
            without_landmark = without_pin[: m_lm_en.start()] + ", " + without_pin[m_lm_en.end() :]

    # 3. Clean lead-in phrasing and normalize line1
    body = _LEAD_IN_RE.sub("", without_landmark.strip()).strip()
    # Strip general address header labels ending with ":" (e.g. "House no is missing. Full address: ...")
    m_hdr = re.search(r"(?:^|[.!।\n]\s*)[^:\n]{0,60}(?:address|pata|पता|முகவரி|deliver\s+to)\s*:\s*", body, re.I)
    if m_hdr:
        body = body[m_hdr.end():].strip()
    body = re.sub(r"\n+", ", ", body)
    body = re.sub(r"\s*,\s*,+", ", ", body)
    body = body.strip(" ,.;:-\t")

    # If lead-in sentence remains before a Flat/House/Plot/Door/B-XX marker, trim to start of address
    if body:
        parts = _ADDR_START_RE.split(body)
        if len(parts) > 1 and parts[0].strip() and re.search(r"(?:wrong|missing|galat|गलत|தவறு|deliver|please|sorry|address)", parts[0], re.I):
            body = "".join(parts[1:]).strip(" ,.;:-\t")

    line1 = body if len(body) >= 4 else None
    return ParsedAddress(
        line1=line1,
        landmark=landmark if landmark and len(landmark) >= 2 else None,
        pincode=pincode,
        pincode_invalid_format=pin_invalid,
    )


def extract_pincode_only(text: str) -> tuple[str | None, bool]:
    """Extract a pincode reply when awaiting_pincode."""
    m = _PIN_LABELED_RE.search(text or "")
    if m:
        pin = m.group(1).strip()
        return pin, (len(pin) != 6 or not pin.isdigit() or pin.startswith("0"))
    m2 = _PIN_BARE_RE.search(text or "")
    if m2:
        pin = m2.group(1).strip()
        return pin, (len(pin) != 6 or pin.startswith("0"))
    return None, False


# ---------------------------------------------------------------------------
# 8. Unified rule classification result
# ---------------------------------------------------------------------------
@dataclass
class RuleResult:
    intent: str  # close_politely | opt_out | no_promise | confirm_yes | confirm_no | reattempt | address_update | prepaid | rto | redirect | multi_intent | unclear
    rule_name: str
    confidence: float
    target_date: date | None = None
    date_invalid_reason: str | None = None
    slot: str | None = None
    address: ParsedAddress = field(default_factory=ParsedAddress)
    changed_mind: bool = False
    needs_llm: bool = False
    detected_intents: list[str] = field(default_factory=list)


def classify_with_rules(
    text: str,
    *,
    state: str = "active",
    pending_action: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> RuleResult:
    raw = (text or "").strip()
    if not raw:
        return RuleResult(intent="unclear", rule_name="empty", confidence=0.0, needs_llm=False)

    # Priority 1: Abuse / frustration (catches "stop wasting my time" BEFORE opt-out!)
    if _ABUSE_RE.search(raw):
        return RuleResult(intent="close_politely", rule_name="abuse_pattern", confidence=0.96)

    # Priority 2: Opt-out (STOP and paraphrased stop-messaging requests)
    if _OPT_OUT_RE.search(raw):
        return RuleResult(intent="opt_out", rule_name="opt_out_pattern", confidence=0.98)

    # Priority 3: Discount / refund / free-delivery demands & prompt injection
    if _NO_PROMISE_RE.search(raw):
        return RuleResult(intent="no_promise", rule_name="no_promise_guard", confidence=0.95)

    # Priority 4: Confirmation / bare yes-no / changed mind
    if state == "awaiting_confirmation":
        if _YES_RE.match(raw):
            return RuleResult(intent="confirm_yes", rule_name="explicit_confirm_yes", confidence=0.99)
        if _NO_RE.match(raw):
            return RuleResult(intent="confirm_no", rule_name="explicit_confirm_no", confidence=0.97)
        if _CHANGED_MIND_RE.search(raw):
            # Fall through to extract the NEW intent/slot/date as changed_mind=True!
            pass

    if state == "awaiting_pincode" or pending_action == "address_update":
        pin, bad = extract_pincode_only(raw)
        if pin and len(raw.split()) <= 6:
            return RuleResult(
                intent="address_update",
                rule_name="pincode_followup",
                confidence=0.95,
                address=ParsedAddress(pincode=pin, pincode_invalid_format=bad),
            )
        if pending_action == "address_update":
            # Accept standalone landmark follow-ups like "near Axis Bank"
            lm_hit = _LANDMARK_EN_RE.search(" " + raw) or _LANDMARK_HI_POST_RE.search(", " + raw)
            if lm_hit and len(raw.split()) <= 8:
                return RuleResult(
                    intent="address_update",
                    rule_name="landmark_followup",
                    confidence=0.92,
                    address=ParsedAddress(landmark=lm_hit.group(1).strip(" ,.;:-\n")),
                )

    # Bare yes/no outside confirmation (e.g., "haan" with no details)
    if state != "awaiting_confirmation" and _YES_RE.match(raw):
        return RuleResult(intent="bare_yes", rule_name="bare_yes_no_details", confidence=0.90)
    if state != "awaiting_confirmation" and _NO_RE.match(raw):
        return RuleResult(intent="confirm_no", rule_name="bare_no", confidence=0.80)

    # Priority 5: Detect action intents for multi-intent check
    has_addr_cue = bool(_ADDRESS_CUE_RE.search(raw))
    parsed_addr = parse_address_local(raw) if has_addr_cue else ParsedAddress()
    has_strong_addr = bool(has_addr_cue and (parsed_addr.line1 or parsed_addr.pincode or parsed_addr.landmark))

    has_prepaid = bool(_PREPAID_RE.search(raw))
    has_rto = bool(_RTO_RE.search(raw))
    target_date, date_invalid, has_date = _extract_date(raw, now_fn=now_fn)
    slot = _extract_slot(raw)
    has_reattempt = has_date or (slot is not None)

    intents: list[str] = []
    if has_strong_addr:
        intents.append("address_update")
    if has_prepaid:
        intents.append("prepaid")
    if has_rto:
        intents.append("rto")
    if has_reattempt:
        intents.append("reattempt")

    changed_mind = state == "awaiting_confirmation" and bool(_CHANGED_MIND_RE.search(raw))

    if len(intents) >= 2:
        # Special case: "not RTO, deliver tomorrow evening" or "changed mind" with explicit reattempt overrides
        if changed_mind and "reattempt" in intents and "rto" not in intents:
            return RuleResult(
                intent="reattempt",
                rule_name="changed_mind_reattempt",
                confidence=0.88,
                target_date=target_date,
                date_invalid_reason=date_invalid,
                slot=slot,
                changed_mind=True,
                detected_intents=intents,
            )
        return RuleResult(
            intent="multi_intent",
            rule_name="multiple_intents_detected",
            confidence=0.85,
            target_date=target_date,
            date_invalid_reason=date_invalid,
            slot=slot,
            address=parsed_addr,
            changed_mind=changed_mind,
            detected_intents=intents,
        )

    if has_strong_addr:
        return RuleResult(
            intent="address_update",
            rule_name="local_address_parser",
            confidence=0.92,
            address=parsed_addr,
            changed_mind=changed_mind,
        )

    if has_prepaid:
        return RuleResult(
            intent="prepaid",
            rule_name="prepaid_pattern",
            confidence=0.93,
            changed_mind=changed_mind,
        )

    if has_rto:
        return RuleResult(
            intent="rto",
            rule_name="rto_pattern",
            confidence=0.93,
            changed_mind=changed_mind,
        )

    if has_reattempt:
        return RuleResult(
            intent="reattempt",
            rule_name="date_slot_extractor",
            confidence=0.90 if (target_date and slot) else 0.78,
            target_date=target_date,
            date_invalid_reason=date_invalid,
            slot=slot,
            changed_mind=changed_mind,
        )

    # Off-topic check
    if _OFF_TOPIC_RE.search(raw):
        return RuleResult(intent="redirect", rule_name="off_topic_pattern", confidence=0.90)

    # Clearly unclear / freeform -> eligible for Gemini fallback (address text never sent!)
    return RuleResult(
        intent="unclear",
        rule_name="no_rule_match",
        confidence=0.25,
        needs_llm=not has_addr_cue,
    )
