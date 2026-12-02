"""Which countries a remote posting's stated location names, for the remote-country filter.

"Remote - Portugal", "Remote (US)", "EMEA", "Anywhere": a remote posting usually says where it
may be done from. `countries_named` reads that as ISO codes, with regions expanded to their
countries; `remote_country_ok` checks it against the countries the user chose
(`SearchQuery.remote_countries`, user's decision 2026-12-02). A location naming no country or
region we know is accepted: the advert does not say, and the job_matcher is told the rule.
"""

from __future__ import annotations

import re

from src.jobs.sources.base import COUNTRY_ALIASES, COUNTRY_CODES, country_code

ANYWHERE = "*"

# Countries beyond the ones a search can target, so a remote posting based there is recognised.
_MORE_COUNTRIES: dict[str, str] = {
    "portugal": "pt", "sweden": "se", "norway": "no", "denmark": "dk", "finland": "fi",
    "iceland": "is", "czech republic": "cz", "czechia": "cz", "slovakia": "sk", "slovenia": "si",
    "hungary": "hu", "romania": "ro", "bulgaria": "bg", "croatia": "hr", "serbia": "rs",
    "greece": "gr", "cyprus": "cy", "malta": "mt", "luxembourg": "lu", "estonia": "ee",
    "latvia": "lv", "lithuania": "lt", "ukraine": "ua", "turkey": "tr", "türkiye": "tr",
    "israel": "il", "united arab emirates": "ae", "uae": "ae", "saudi arabia": "sa",
    "egypt": "eg", "nigeria": "ng", "kenya": "ke", "argentina": "ar", "chile": "cl",
    "colombia": "co", "peru": "pe", "uruguay": "uy", "costa rica": "cr", "japan": "jp",
    "china": "cn", "hong kong": "hk", "taiwan": "tw", "south korea": "kr", "korea": "kr",
    "philippines": "ph", "indonesia": "id", "malaysia": "my", "thailand": "th",
    "vietnam": "vn", "pakistan": "pk", "bangladesh": "bd",
}  # fmt: skip
# Parts of a country that ATS location lists name without the country ("Remote - Texas").
# Longer names win, so "New Mexico", "New England" and "New South Wales" are not misread.
# Names shared with UK places (Washington, Tyne and Wear; Georgia is also a country) are left
# out: such a posting counts as naming no country and is kept.
_SUBDIVISIONS: dict[str, str] = {
    **{s: "us" for s in (
        "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
        "delaware", "florida", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas",
        "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota",
        "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
        "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
        "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota",
        "tennessee", "texas", "utah", "vermont", "virginia", "west virginia",
        "wisconsin", "wyoming", "new england",
    )},
    **{s: "ca" for s in (
        "ontario", "quebec", "british columbia", "alberta", "manitoba", "saskatchewan",
        "nova scotia", "new brunswick",
    )},
    "new south wales": "au", "queensland": "au", "western australia": "au",
}  # fmt: skip

_EU = frozenset({
    "at", "be", "bg", "hr", "cy", "cz", "dk", "ee", "fi", "fr", "de", "gr", "hu", "ie",
    "it", "lv", "lt", "lu", "mt", "nl", "pl", "pt", "ro", "sk", "si", "es", "se",
})  # fmt: skip
EUROPE = _EU | {"gb", "ch", "no", "is", "rs", "ua"}
_MIDDLE_EAST = frozenset({"ae", "sa", "il", "eg", "tr"})
_AFRICA = frozenset({"za", "ng", "ke", "eg"})
_LATAM = frozenset({"mx", "br", "ar", "cl", "co", "pe", "cr", "uy"})
_APAC = frozenset({
    "au", "nz", "sg", "in", "jp", "cn", "hk", "tw", "kr", "ph", "id", "my", "th", "vn", "pk",
    "bd",
})  # fmt: skip
_REGIONS: dict[str, frozenset[str]] = {
    "eu": _EU,
    "european union": _EU,
    "europe": EUROPE,
    "emea": EUROPE | _MIDDLE_EAST | _AFRICA,
    "middle east": _MIDDLE_EAST,
    "africa": _AFRICA,
    "north america": frozenset({"us", "ca", "mx"}),
    "americas": _LATAM | {"us", "ca"},
    "latam": _LATAM,
    "latin america": _LATAM,
    "south america": _LATAM - {"mx", "cr"},
    "apac": _APAC,
    "asia pacific": _APAC,
    "asia": _APAC - {"au", "nz"},
    "anz": frozenset({"au", "nz"}),
    "dach": frozenset({"de", "at", "ch"}),
    "benelux": frozenset({"be", "nl", "lu"}),
    "nordics": frozenset({"se", "no", "dk", "fi", "is"}),
    **{w: frozenset({ANYWHERE}) for w in ("worldwide", "anywhere", "global", "international")},
}


def _table() -> dict[str, frozenset[str]]:
    names: dict[str, frozenset[str]] = {k: frozenset({v}) for k, v in COUNTRY_CODES.items()}
    for code, aliases in COUNTRY_ALIASES.items():
        names.update({a: frozenset({code}) for a in aliases})
    names.update({k: frozenset({v}) for k, v in {**_MORE_COUNTRIES, **_SUBDIVISIONS}.items()})
    return {**names, **_REGIONS}


_NAMES = _table()
_NAME_RE = re.compile(
    r"\b(?:" + "|".join(map(re.escape, sorted(_NAMES, key=len, reverse=True))) + r")\b",
    re.IGNORECASE,
)


def countries_named(location: str | None) -> set[str] | None:
    """ISO codes of the countries (and regions' countries) a location names; `{ANYWHERE}` for
    "worldwide" and the like; None when it names none we know."""
    found: set[str] = set()
    for match in _NAME_RE.finditer(location or ""):
        found |= _NAMES[match.group(0).lower()]
    return found or None


def remote_country_ok(location: str | None, allowed: list[str]) -> bool:
    """Whether a remote posting stated at `location` may be done from one of `allowed`
    (country names; empty = any). Unknown or unstated locations are accepted."""
    if not allowed:
        return True
    named = countries_named(location)
    if named is None or ANYWHERE in named:
        return True
    return bool(named & {country_code(c) or c.strip().lower() for c in allowed})
