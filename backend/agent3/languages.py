"""Which languages to offer for a lead, based on where the business is.

The WhatsApp desk offered English and Roman Urdu for every lead, which is
right for Pakistan and wrong everywhere else — a clinic in Jubail was being
messaged in Roman Urdu, and one in Mexico in a language nobody there reads.

Business language, not official language: Gulf businesses conduct a great deal
of work in English, so it stays on the list alongside Arabic rather than being
replaced by it. The aim is to offer the two or three a business owner there
would actually accept a message in, not to be exhaustive.

Every country gets its own language first and English second, so a lead in
Turkey offers Turkish and English and one in Brazil Brazilian Portuguese and
English. Where English is the everyday business language (India, Nigeria, the
Philippines, Singapore…) English comes first and the local language second.

Where the business is, best evidence first:
  1. the country recorded on the lead,
  2. the country code of its phone number (+90 is Turkey whatever the lead
     says — and most leads carry a phone),
  3. the city, for the leads collected with neither.
An unknown place falls back to English, which is never wrong, only sometimes
suboptimal.
"""

from __future__ import annotations

import re
import unicodedata

_PRODUCT_WORDS = ("Keep product words in English where that is normal there "
                  "(website, software, system, marketing).")


def _local(name: str, how: str = "") -> str:
    """The standard instruction for a language written the usual way."""
    how = f" {how}" if how else ""
    return (f"Write in {name.upper()}{how}, in the polite but natural business "
            f"register people actually use on WhatsApp — not a stiff "
            f"word-for-word translation. {_PRODUCT_WORDS}")


# code -> (label, prompt instruction). The instruction is what the writer is
# told; "write in X" alone produces stilted translation, so each says how the
# language is actually used on WhatsApp.
#
# The first five codes are stored on drafts already written, so they must
# never be renamed.
LANGUAGES: dict[str, tuple[str, str]] = {
    "english": ("English", "Write in simple, clear English."),
    "roman_urdu": (
        "Roman Urdu",
        "Write in ROMAN URDU — Urdu typed in English letters, the way Pakistanis "
        "actually message on WhatsApp. NOT English, and not Urdu script. Keep "
        "product words in English (website, system, software, portal)."),
    "arabic": (
        "Arabic",
        "Write in ARABIC script, in the polite business register used on WhatsApp "
        "in the Arab world. Keep product words in English (website, system, "
        "software) — that is how they are said there. Begin with السلام عليكم."),
    "spanish": (
        "Spanish",
        "Write in SPANISH, in the polite 'usted' business register used in Spain "
        "and Latin America. Keep product words in English where that is normal "
        "(website, software, marketing)."),
    "french": (
        "French",
        "Write in FRENCH, in the polite 'vous' business register. Keep product "
        "words in English where that is normal (website, software)."),

    # Americas and Europe
    "portuguese_br": ("Portuguese (Brazil)", _local(
        "Brazilian Portuguese", "(the 'você' register used in Brazil, not European Portuguese)")),
    "portuguese": ("Portuguese", _local("European Portuguese")),
    "german": ("German", _local("German", "(the polite 'Sie' form)")),
    "italian": ("Italian", _local("Italian", "(the polite 'Lei' form)")),
    "dutch": ("Dutch", _local("Dutch")),
    "turkish": ("Turkish", _local("Turkish", "(the polite 'siz' form)")),
    "greek": ("Greek", _local("Greek", "in Greek script")),
    "polish": ("Polish", _local("Polish", "(the polite 'Pan/Pani' form)")),
    "romanian": ("Romanian", _local("Romanian", "with correct diacritics")),
    "russian": ("Russian", _local("Russian", "in Cyrillic script, polite 'Вы' form")),
    "ukrainian": ("Ukrainian", _local("Ukrainian", "in Cyrillic script, polite 'Ви' form")),
    "czech": ("Czech", _local("Czech")),
    "slovak": ("Slovak", _local("Slovak")),
    "hungarian": ("Hungarian", _local("Hungarian")),
    "bulgarian": ("Bulgarian", _local("Bulgarian", "in Cyrillic script")),
    "serbian": ("Serbian", _local("Serbian", "in Latin script")),
    "croatian": ("Croatian", _local("Croatian")),
    "bosnian": ("Bosnian", _local("Bosnian", "in Latin script")),
    "slovenian": ("Slovenian", _local("Slovenian")),
    "macedonian": ("Macedonian", _local("Macedonian", "in Cyrillic script")),
    "albanian": ("Albanian", _local("Albanian")),
    "swedish": ("Swedish", _local("Swedish")),
    "norwegian": ("Norwegian", _local("Norwegian (Bokmål)")),
    "danish": ("Danish", _local("Danish")),
    "finnish": ("Finnish", _local("Finnish")),
    "icelandic": ("Icelandic", _local("Icelandic")),
    "estonian": ("Estonian", _local("Estonian")),
    "latvian": ("Latvian", _local("Latvian")),
    "lithuanian": ("Lithuanian", _local("Lithuanian")),

    # Middle East, Caucasus and Central Asia
    "hebrew": ("Hebrew", _local("Hebrew", "in Hebrew script")),
    "persian": ("Persian", _local("Persian (Farsi/Dari)", "in Persian script")),
    "azerbaijani": ("Azerbaijani", _local("Azerbaijani", "in Latin script")),
    "georgian": ("Georgian", _local("Georgian", "in Georgian script")),
    "armenian": ("Armenian", _local("Armenian", "in Armenian script")),
    "kazakh": ("Kazakh", _local("Kazakh", "in Cyrillic script")),
    "uzbek": ("Uzbek", _local("Uzbek", "in Latin script")),

    # South Asia
    "roman_hindi": (
        "Hinglish",
        "Write in ROMAN HINDI (Hinglish) — Hindi typed in English letters, mixed "
        "with English the way Indians actually message on WhatsApp. Not Devanagari "
        "script. Keep product words in English (website, software, system)."),
    "bengali": ("Bengali", _local("Bengali (Bangla)", "in Bengali script")),
    "nepali": ("Nepali", _local("Nepali", "in Devanagari script")),
    "sinhala": ("Sinhala", _local("Sinhala", "in Sinhala script")),

    # East and South-East Asia
    "indonesian": ("Indonesian", _local("Indonesian (Bahasa Indonesia)")),
    "malay": ("Malay", _local("Malay (Bahasa Melayu)")),
    "thai": ("Thai", _local("Thai", "in Thai script, with polite particles (ครับ/ค่ะ)")),
    "vietnamese": ("Vietnamese", _local("Vietnamese", "with full tone marks")),
    "filipino": (
        "Taglish",
        "Write in TAGLISH — Filipino (Tagalog) mixed with English, the way "
        "Filipino business owners actually message on WhatsApp/Viber. Polite "
        "('po'). Keep product words in English (website, software, system)."),
    "khmer": ("Khmer", _local("Khmer", "in Khmer script")),
    "burmese": ("Burmese", _local("Burmese", "in Myanmar script")),
    "lao": ("Lao", _local("Lao", "in Lao script")),
    "mongolian": ("Mongolian", _local("Mongolian", "in Cyrillic script")),
    "chinese_simplified": ("Chinese (Simplified)",
                           _local("Mandarin Chinese", "in Simplified characters")),
    "chinese_traditional": ("Chinese (Traditional)",
                            _local("Chinese", "in Traditional characters")),
    "japanese": ("Japanese", _local("Japanese", "in polite keigo (です/ます)")),
    "korean": ("Korean", _local("Korean", "in Hangul, polite 존댓말")),

    # Africa
    "swahili": ("Swahili", _local("Swahili")),
    "amharic": ("Amharic", _local("Amharic", "in Ge'ez (Ethiopic) script")),
}

# Country -> languages to offer, best first. The first entry becomes the
# default button on each row. English is added at the end of any list that
# lacks it, so a list naming only the local language still offers English.
_BY_COUNTRY: dict[str, tuple[str, ...]] = {
    # South Asia
    "pakistan": ("roman_urdu", "english"),
    "india": ("english", "roman_hindi"),
    "bangladesh": ("bengali", "english"),
    "nepal": ("nepali", "english"),
    "sri lanka": ("english", "sinhala"),
    "maldives": ("english",),
    "afghanistan": ("persian", "english"),

    # Arab world. The Maghreb does business in French first.
    "saudi arabia": ("arabic", "english"),
    "ksa": ("arabic", "english"),
    "united arab emirates": ("arabic", "english"),
    "uae": ("arabic", "english"),
    "qatar": ("arabic", "english"),
    "kuwait": ("arabic", "english"),
    "oman": ("arabic", "english"),
    "bahrain": ("arabic", "english"),
    "egypt": ("arabic", "english"),
    "jordan": ("arabic", "english"),
    "iraq": ("arabic", "english"),
    "syria": ("arabic", "english"),
    "yemen": ("arabic", "english"),
    "libya": ("arabic", "english"),
    "sudan": ("arabic", "english"),
    "palestine": ("arabic", "english"),
    "lebanon": ("arabic", "french", "english"),
    "morocco": ("french", "arabic", "english"),
    "algeria": ("french", "arabic", "english"),
    "tunisia": ("french", "arabic", "english"),
    "mauritania": ("arabic", "french", "english"),

    # Middle East, Caucasus, Central Asia
    "turkey": ("turkish", "english"),
    "turkiye": ("turkish", "english"),
    "iran": ("persian", "english"),
    "israel": ("hebrew", "english"),
    "cyprus": ("greek", "english"),
    "azerbaijan": ("azerbaijani", "english"),
    "republic of georgia": ("georgian", "english"),
    "armenia": ("armenian", "english"),
    "kazakhstan": ("russian", "kazakh", "english"),
    "uzbekistan": ("uzbek", "russian", "english"),
    "kyrgyzstan": ("russian", "english"),
    "tajikistan": ("russian", "english"),
    "turkmenistan": ("russian", "english"),

    # Latin America and Iberia
    "brazil": ("portuguese_br", "english"),
    "brasil": ("portuguese_br", "english"),
    "portugal": ("portuguese", "english"),
    "mexico": ("spanish", "english"),
    "spain": ("spanish", "english"),
    "argentina": ("spanish", "english"),
    "colombia": ("spanish", "english"),
    "chile": ("spanish", "english"),
    "peru": ("spanish", "english"),
    "venezuela": ("spanish", "english"),
    "ecuador": ("spanish", "english"),
    "bolivia": ("spanish", "english"),
    "paraguay": ("spanish", "english"),
    "uruguay": ("spanish", "english"),
    "guatemala": ("spanish", "english"),
    "honduras": ("spanish", "english"),
    "el salvador": ("spanish", "english"),
    "nicaragua": ("spanish", "english"),
    "costa rica": ("spanish", "english"),
    "panama": ("spanish", "english"),
    "cuba": ("spanish", "english"),
    "dominican republic": ("spanish", "english"),
    "puerto rico": ("spanish", "english"),

    # Europe
    "france": ("french", "english"),
    "monaco": ("french", "english"),
    "belgium": ("french", "dutch", "english"),
    "luxembourg": ("french", "german", "english"),
    "switzerland": ("german", "french", "italian", "english"),
    "germany": ("german", "english"),
    "austria": ("german", "english"),
    "liechtenstein": ("german", "english"),
    "italy": ("italian", "english"),
    "san marino": ("italian", "english"),
    "netherlands": ("dutch", "english"),
    "holland": ("dutch", "english"),
    "greece": ("greek", "english"),
    "poland": ("polish", "english"),
    "romania": ("romanian", "english"),
    "moldova": ("romanian", "russian", "english"),
    "russia": ("russian", "english"),
    "russian federation": ("russian", "english"),
    "ukraine": ("ukrainian", "english"),
    "belarus": ("russian", "english"),
    "czech republic": ("czech", "english"),
    "czechia": ("czech", "english"),
    "slovakia": ("slovak", "english"),
    "hungary": ("hungarian", "english"),
    "bulgaria": ("bulgarian", "english"),
    "serbia": ("serbian", "english"),
    "montenegro": ("serbian", "english"),
    "croatia": ("croatian", "english"),
    "bosnia and herzegovina": ("bosnian", "english"),
    "bosnia": ("bosnian", "english"),
    "slovenia": ("slovenian", "english"),
    "north macedonia": ("macedonian", "english"),
    "macedonia": ("macedonian", "english"),
    "albania": ("albanian", "english"),
    "kosovo": ("albanian", "english"),
    "sweden": ("swedish", "english"),
    "norway": ("norwegian", "english"),
    "denmark": ("danish", "english"),
    "finland": ("finnish", "english"),
    "iceland": ("icelandic", "english"),
    "estonia": ("estonian", "english"),
    "latvia": ("latvian", "english"),
    "lithuania": ("lithuanian", "english"),
    "malta": ("english",),
    "ireland": ("english",),
    "united kingdom": ("english",),
    "uk": ("english",),
    "great britain": ("english",),
    "britain": ("english",),
    "england": ("english",),
    "scotland": ("english",),
    "wales": ("english",),
    "northern ireland": ("english",),

    # North America and the English-speaking world
    "united states": ("english",),
    "united states of america": ("english",),
    "usa": ("english",),
    "us": ("english",),
    "america": ("english",),
    "canada": ("english", "french"),
    "australia": ("english",),
    "new zealand": ("english",),
    "jamaica": ("english",),
    "trinidad and tobago": ("english",),
    "bahamas": ("english",),
    "barbados": ("english",),
    "haiti": ("french", "english"),

    # East and South-East Asia
    "indonesia": ("indonesian", "english"),
    "malaysia": ("english", "malay"),
    "brunei": ("malay", "english"),
    "singapore": ("english", "chinese_simplified"),
    "philippines": ("english", "filipino"),
    "thailand": ("thai", "english"),
    "vietnam": ("vietnamese", "english"),
    "viet nam": ("vietnamese", "english"),
    "cambodia": ("khmer", "english"),
    "myanmar": ("burmese", "english"),
    "burma": ("burmese", "english"),
    "laos": ("lao", "english"),
    "mongolia": ("mongolian", "english"),
    "china": ("chinese_simplified", "english"),
    "taiwan": ("chinese_traditional", "english"),
    "hong kong": ("chinese_traditional", "english"),
    "macau": ("chinese_traditional", "english"),
    "macao": ("chinese_traditional", "english"),
    "japan": ("japanese", "english"),
    "south korea": ("korean", "english"),
    "korea": ("korean", "english"),
    "republic of korea": ("korean", "english"),

    # Africa
    "nigeria": ("english",),
    "ghana": ("english",),
    "south africa": ("english",),
    "zimbabwe": ("english",),
    "zambia": ("english",),
    "botswana": ("english",),
    "namibia": ("english",),
    "malawi": ("english",),
    "sierra leone": ("english",),
    "liberia": ("english",),
    "gambia": ("english",),
    "mauritius": ("english", "french"),
    "kenya": ("english", "swahili"),
    "uganda": ("english", "swahili"),
    "tanzania": ("swahili", "english"),
    "rwanda": ("english", "french"),
    "ethiopia": ("amharic", "english"),
    "cameroon": ("french", "english"),
    "senegal": ("french", "english"),
    "ivory coast": ("french", "english"),
    "cote d'ivoire": ("french", "english"),
    "cote divoire": ("french", "english"),
    "mali": ("french", "english"),
    "burkina faso": ("french", "english"),
    "niger": ("french", "english"),
    "guinea": ("french", "english"),
    "benin": ("french", "english"),
    "togo": ("french", "english"),
    "gabon": ("french", "english"),
    "chad": ("french", "arabic", "english"),
    "madagascar": ("french", "english"),
    "congo": ("french", "english"),
    "democratic republic of the congo": ("french", "english"),
    "drc": ("french", "english"),
    "angola": ("portuguese", "english"),
    "mozambique": ("portuguese", "english"),
    "cape verde": ("portuguese", "english"),
}

# International dialling code -> country, for the second-best evidence: a
# lead's phone number. Longest codes are tried first, so 971 (UAE) beats 97
# and 1 (North America) is only the last resort.
_DIAL_COUNTRY: dict[str, str] = {
    "92": "pakistan", "91": "india", "880": "bangladesh", "977": "nepal",
    "94": "sri lanka", "960": "maldives", "93": "afghanistan",
    "966": "saudi arabia", "971": "united arab emirates", "974": "qatar",
    "965": "kuwait", "968": "oman", "973": "bahrain", "20": "egypt",
    "962": "jordan", "964": "iraq", "963": "syria", "967": "yemen",
    "218": "libya", "249": "sudan", "970": "palestine", "961": "lebanon",
    "212": "morocco", "213": "algeria", "216": "tunisia", "222": "mauritania",
    "90": "turkey", "98": "iran", "972": "israel", "357": "cyprus",
    "994": "azerbaijan", "995": "republic of georgia", "374": "armenia",
    "998": "uzbekistan", "996": "kyrgyzstan", "992": "tajikistan",
    "993": "turkmenistan",
    "55": "brazil", "351": "portugal", "52": "mexico", "34": "spain",
    "54": "argentina", "57": "colombia", "56": "chile", "51": "peru",
    "58": "venezuela", "593": "ecuador", "591": "bolivia", "595": "paraguay",
    "598": "uruguay", "502": "guatemala", "504": "honduras", "503": "el salvador",
    "505": "nicaragua", "506": "costa rica", "507": "panama", "53": "cuba",
    "33": "france", "377": "monaco", "32": "belgium", "352": "luxembourg",
    "41": "switzerland", "49": "germany", "43": "austria", "423": "liechtenstein",
    "39": "italy", "31": "netherlands", "30": "greece", "48": "poland",
    "40": "romania", "373": "moldova", "7": "russia", "380": "ukraine",
    "375": "belarus", "420": "czech republic", "421": "slovakia", "36": "hungary",
    "359": "bulgaria", "381": "serbia", "382": "montenegro", "385": "croatia",
    "387": "bosnia and herzegovina", "386": "slovenia", "389": "north macedonia",
    "355": "albania", "383": "kosovo", "46": "sweden", "47": "norway",
    "45": "denmark", "358": "finland", "354": "iceland", "372": "estonia",
    "371": "latvia", "370": "lithuania", "356": "malta", "353": "ireland",
    "44": "united kingdom",
    "1": "united states", "61": "australia", "64": "new zealand",
    "509": "haiti",
    "62": "indonesia", "60": "malaysia", "673": "brunei", "65": "singapore",
    "63": "philippines", "66": "thailand", "84": "vietnam", "855": "cambodia",
    "95": "myanmar", "856": "laos", "976": "mongolia", "86": "china",
    "886": "taiwan", "852": "hong kong", "853": "macau", "81": "japan",
    "82": "south korea",
    "234": "nigeria", "233": "ghana", "27": "south africa", "263": "zimbabwe",
    "260": "zambia", "267": "botswana", "264": "namibia", "265": "malawi",
    "232": "sierra leone", "231": "liberia", "220": "gambia", "230": "mauritius",
    "254": "kenya", "256": "uganda", "255": "tanzania", "250": "rwanda",
    "251": "ethiopia", "237": "cameroon", "221": "senegal", "225": "ivory coast",
    "223": "mali", "226": "burkina faso", "227": "niger", "224": "guinea",
    "229": "benin", "228": "togo", "241": "gabon", "235": "chad",
    "261": "madagascar", "242": "congo", "243": "democratic republic of the congo",
    "244": "angola", "258": "mozambique", "238": "cape verde",
}
# Kazakhstan shares +7 with Russia; both are offered Russian first, so the
# country code alone is enough.

# City -> country, for leads with neither a country nor a phone code.
_CITY_COUNTRY: dict[str, str] = {
    # Pakistan
    "islamabad": "pakistan", "lahore": "pakistan", "karachi": "pakistan",
    "rawalpindi": "pakistan", "faisalabad": "pakistan", "haripur": "pakistan",
    "abbotabad": "pakistan", "abbottabad": "pakistan", "peshawar": "pakistan",
    "multan": "pakistan", "gujranwala": "pakistan", "sialkot": "pakistan",
    "quetta": "pakistan", "hyderabad": "pakistan", "gujrat": "pakistan",
    # Saudi Arabia
    "jubail": "saudi arabia", "riyadh": "saudi arabia", "jeddah": "saudi arabia",
    "dammam": "saudi arabia", "khobar": "saudi arabia", "mecca": "saudi arabia",
    "medina": "saudi arabia", "dhahran": "saudi arabia", "taif": "saudi arabia",
    # Gulf
    "dubai": "united arab emirates", "abu dhabi": "united arab emirates",
    "sharjah": "united arab emirates", "doha": "qatar", "manama": "bahrain",
    "muscat": "oman", "kuwait city": "kuwait",
    # Turkey
    "istanbul": "turkey", "ankara": "turkey", "izmir": "turkey",
    "antalya": "turkey", "bursa": "turkey",
    # Brazil
    "sao paulo": "brazil", "rio de janeiro": "brazil", "brasilia": "brazil",
    "belo horizonte": "brazil", "salvador": "brazil", "curitiba": "brazil",
    "fortaleza": "brazil", "porto alegre": "brazil", "recife": "brazil",
    # Elsewhere
    "mexico": "mexico", "mexico city": "mexico", "guadalajara": "mexico",
    "monterrey": "mexico", "tijuana": "mexico",
    "dublin": "ireland", "cork": "ireland",
    "london": "united kingdom", "manchester": "united kingdom",
    "birmingham": "united kingdom", "leeds": "united kingdom",
    "cardiff": "united kingdom",
    "paris": "france", "marseille": "france", "lyon": "france",
    "casablanca": "morocco", "rabat": "morocco", "marrakech": "morocco",
    "cairo": "egypt", "alexandria": "egypt",
    "madrid": "spain", "barcelona": "spain", "lisbon": "portugal",
    "berlin": "germany", "munich": "germany", "rome": "italy", "milan": "italy",
    "jakarta": "indonesia", "kuala lumpur": "malaysia", "bangkok": "thailand",
    "dhaka": "bangladesh", "kathmandu": "nepal",
}


def _norm(value: str) -> str:
    """Lower-case, accents removed, so "Türkiye" and "São Paulo" match."""
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("’", "'").strip().lower()
    return re.sub(r"^the\s+", "", re.sub(r"\s+", " ", text))


# Longest names first, so "south sudan" style names are not matched by a
# shorter one inside them, and "republic of korea" beats "korea".
_NAMES_LONGEST_FIRST = sorted(_BY_COUNTRY, key=len, reverse=True)


def _country_key(country: str) -> str:
    """The _BY_COUNTRY key a free-text country names, or ""."""
    key = _norm(country)
    if not key:
        return ""
    if key in _BY_COUNTRY:
        return key
    # "Seattle, United States" and "Lahore, Pakistan" both arrive.
    if "," in key:
        tail = key.rsplit(",", 1)[1].strip()
        if tail in _BY_COUNTRY:
            return tail
    # A known name inside a longer one ("Republic of Turkey"). Whole words
    # only, and not the two-letter codes, which would match inside anything.
    for name in _NAMES_LONGEST_FIRST:
        if len(name) > 3 and re.search(rf"\b{re.escape(name)}\b", key):
            return name
    return ""


def _country_from_phone(phone: str) -> str:
    """The country an international number belongs to, or ""."""
    phone = (phone or "").strip()
    if not phone.startswith("+") and not phone.startswith("00"):
        return ""     # a local number says nothing about the country
    digits = re.sub(r"\D", "", phone)
    if phone.startswith("00"):
        digits = digits[2:]
    for size in (3, 2, 1):
        country = _DIAL_COUNTRY.get(digits[:size])
        if country:
            return country
    return ""


def country_for(country: str = "", city: str = "", phone: str = "") -> str:
    """Where the lead is, as a lower-case country name, or "" if unknown."""
    return (_country_key(country)
            or _country_from_phone(phone)
            or _CITY_COUNTRY.get(_norm(city), ""))


def languages_for(country: str = "", city: str = "", phone: str = "") -> list[str]:
    """Language codes to offer for a lead, best first. Always includes English."""
    key = country_for(country, city, phone)
    codes = list(_BY_COUNTRY.get(key, ("english",)))
    if "english" not in codes:
        codes.append("english")
    return codes


def label_for(code: str) -> str:
    return LANGUAGES.get(code, LANGUAGES["english"])[0]


def instruction_for(code: str) -> str:
    """The wording handed to the message writer for this language."""
    return LANGUAGES.get(code, LANGUAGES["english"])[1]
