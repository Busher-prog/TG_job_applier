"""Turn a free-form search request (or the CV, when the request is empty) into search parameters."""

from __future__ import annotations

import logging
import re

from app.prompts import load_prompt, untrusted
from app.providers.job_sources.base import SearchTerms
from app.providers.llm import LLMError, get_llm
from app.schemas.cv import ParsedCV
from app.schemas.jobs import JobQuery
from app.services.cv.facts import facts_payload

logger = logging.getLogger(__name__)

MAX_TITLES = 8

# Place names users type in ru/uk/de/en -> names job boards use (lowercase).
_PLACES: dict[str, tuple[str, ...]] = {
    r"берлин|berlin": ("berlin",),
    r"мюнхен|münchen|munich": ("munich", "münchen"),
    r"гамбург|hamburg": ("hamburg",),
    r"франкфурт|frankfurt": ("frankfurt",),
    r"к[её]льн|köln|cologne": ("cologne", "köln"),
    r"дюссельдорф|düsseldorf": ("düsseldorf", "dusseldorf"),
    r"штутгарт|stuttgart": ("stuttgart",),
    r"лейпциг|ляйпциг|leipzig": ("leipzig",),
    r"герман|німеччин|deutschland|germany": ("germany", "deutschland"),
    r"вен[аеуы]\b|відень|wien|vienna": ("vienna", "wien"),
    r"грац|graz": ("graz",),
    r"линц|лінц|linz": ("linz",),
    r"зальцбург|salzburg": ("salzburg",),
    r"инсбрук|інсбрук|innsbruck": ("innsbruck",),
    r"клагенфурт|klagenfurt": ("klagenfurt",),
    r"санкт-п[её]льтен|st\.? ?p[öo]e?lten": ("st. pölten",),
    r"вельс|wels\b": ("wels",),
    r"нижн\w* австри|niederösterreich|lower austria": ("niederösterreich",),
    r"верхн\w* австри|oberösterreich|upper austria": ("oberösterreich",),
    r"штири|steiermark|styria": ("steiermark",),
    r"тирол|tirol|tyrol": ("tirol",),
    r"австри|австрі|österreich|austria": ("austria", "österreich"),
    r"цюрих|zürich|zurich": ("zurich", "zürich"),
    r"швейцари|швейцарі|schweiz|switzerland": ("switzerland", "schweiz"),
    r"варшав|warsaw|warszawa": ("warsaw", "warszawa"),
    r"польш|польщ|poland|polen": ("poland",),
    r"праг[аеуи]|prague|praha": ("prague", "praha"),
    r"амстердам|amsterdam": ("amsterdam",),
    r"нидерланд|нідерланд|netherlands|niederlande": ("netherlands",),
    r"лондон|london": ("london",),
    r"великобритан|united kingdom|\buk\b": ("united kingdom", "uk", "london"),
    r"дублин|дублін|dublin": ("dublin",),
    r"ирланди|ірланді|ireland": ("ireland",),
    r"париж|paris": ("paris",),
    r"барселон|barcelona": ("barcelona",),
    r"мадрид|madrid": ("madrid",),
    r"испани|іспані|spain|spanien": ("spain",),
    r"лиссабон|лісабон|lisbon": ("lisbon",),
    r"португали|португалі|portugal": ("portugal",),
    r"киев|київ|kyiv|kiev": ("kyiv", "kiev"),
    r"украин|україн|ukraine": ("ukraine",),
    r"европ|європ|europe|europa": ("europe", "emea"),
}
_REMOTE = re.compile(r"remote|удал[её]н|удаленк|віддален|дистанц|home ?office|из дома|з дому", re.IGNORECASE)
_ROLE_WORDS: dict[str, str] = {
    "дизайнер": "designer", "разработчик": "developer", "розробник": "developer", "программист": "developer",
    "програміст": "developer", "маркетолог": "marketing", "аналитик": "analyst", "аналітик": "analyst",
    "монтажер": "video editor", "монтажёр": "video editor", "видеомонтажер": "video editor",
    "копирайтер": "copywriter", "копірайтер": "copywriter", "рекрутер": "recruiter", "бухгалтер": "accountant",
    "тестировщик": "qa", "тестувальник": "qa", "смм": "social media", "smm": "social media",
    "контент": "content", "контент-мейкер": "content creator", "контентмейкер": "content creator",
    "продакт": "product manager", "проджект": "project manager", "менеджер": "manager",
    "фотограф": "photographer", "переводчик": "translator", "перекладач": "translator",
    "продажи": "sales", "продаж": "sales", "поддержк": "support", "підтримк": "support",
}
_FILLER = re.compile(
    r"\b(найди|найти|ищу|поищи|подбери|покажи|хочу|мне|мені|для|меня|мене|работу|работа|роботу|робота|ваканси\w*|"
    r"знайди|знайти|шукаю|пожалуйста|будь ласка|please|find|me|a|an|job|jobs|position|positions|role|roles|"
    r"looking|for|search|suche|eine|stelle|stellen|als|job|в|во|у|на|in|im|at|и|та|and|или|or|"
    r"только|тільки|only|full[- ]?time|part[- ]?time|позици\w*|посад\w*)\b",
    re.IGNORECASE,
)
_SENIORITY = re.compile(r"\b(junior|senior|lead|head of|principal|staff|intern|trainee|werkstudent)\b", re.IGNORECASE)


def _clean_title(title: str) -> str:
    title = re.sub(r"\(.*?\)|[/|,].*$", "", title)
    return re.sub(r"\s+", " ", _SENIORITY.sub("", title)).strip().lower()


def cv_titles(facts: ParsedCV | None, target_roles: list[str] | None = None) -> list[str]:
    titles = [*(target_roles or [])]
    if facts:
        titles += [e.job_title for e in facts.experience[:3] if e.job_title]
        if facts.headline:
            titles.append(facts.headline)
    out: list[str] = []
    for t in titles:
        c = _clean_title(t)
        if c and len(c) <= 40 and c not in out:
            out.append(c)
    return out[:MAX_TITLES]


def heuristic_query(text: str, facts: ParsedCV | None, target_roles: list[str] | None = None) -> JobQuery:
    low = (text or "").lower()
    locations: list[str] = []
    for pattern, names in _PLACES.items():
        if re.search(pattern, low):
            locations += [n for n in names if n not in locations]
            low = re.sub(pattern + r"\w*", " ", low)
    remote_only = bool(_REMOTE.search(low)) and not locations
    low = _REMOTE.sub(" ", low)
    low = _FILLER.sub(" ", low)
    words = [w for w in re.findall(r"[\w+#-]+", low) if len(w) > 1]
    translated = " ".join(_ROLE_WORDS.get(w, w) for w in words).strip()
    titles = [translated] if translated else []
    if any(not re.match(r"^[a-z0-9 +#.-]+$", t) for t in titles):
        titles = [t for t in titles if re.match(r"^[a-z0-9 +#.-]+$", t)]  # untranslated words cannot match
    if not titles:
        titles = cv_titles(facts, target_roles)
    skills = [*facts.skills.hard, *facts.skills.software, *facts.skills.tools][:10] if facts else []
    summary = ", ".join(titles[:2]) + (" · " + locations[0].title() if locations else "") + (" · remote" if remote_only else "")
    return JobQuery(titles=titles, skills=skills, locations=locations, remote_only=remote_only, summary=summary)


def normalise(query: JobQuery) -> JobQuery:
    locations = list(dict.fromkeys(loc.strip().lower() for loc in query.locations if loc.strip()))[:8]
    place_words = {w for loc in locations for w in loc.split()} | {"remote", "deutschland", "germany"}
    titles: list[str] = []
    for t in query.titles:
        c = _clean_title(t)
        if c and c not in titles and len(c.split()) <= 4 and not place_words & set(c.split()):
            titles.append(c)
    # Latin-script titles first: the boards are searched in English / German.
    titles.sort(key=lambda t: not re.fullmatch(r"[a-z0-9äöüß .+#&/-]+", t))
    return query.model_copy(update={"titles": titles[:MAX_TITLES], "locations": locations})


async def build_query(
    text: str, facts: ParsedCV | None, *, ui_language: str, target_roles: list[str] | None = None
) -> JobQuery:
    fallback = heuristic_query(text, facts, target_roles)
    try:
        query = await get_llm().generate_json(
            task="job_query",
            system=load_prompt("job_query"),
            user="Build the search parameters.\n"
            + untrusted("user_request", (text or "")[:1500])
            + "\n" + untrusted("candidate_facts", facts_payload(facts) if facts else {})
            + "\n" + untrusted("request", {"interface_language": ui_language, "target_roles": target_roles or []}),
            schema=JobQuery,
            context={"text": text, "facts": facts, "target_roles": target_roles or [], "fallback": fallback},
            temperature=0.0,
        )
    except LLMError:
        logger.warning("job query agent unavailable; heuristic query")
        return normalise(fallback)
    query = normalise(query)
    if not query.titles:
        query = query.model_copy(update={"titles": fallback.titles})
    return query


def expand_places(values: list[str]) -> list[str]:
    """User-typed places ("Вена", "Graz", "Österreich") → names the job boards use."""
    found: list[str] = []
    for value in values:
        low = value.strip().lower()
        if not low:
            continue
        matched = False
        for pattern, names in _PLACES.items():
            if re.search(pattern, low):
                found += [n for n in names if n not in found]
                matched = True
        if not matched and low not in found:
            found.append(low)
    return found


def home_places(city: str | None, country: str | None) -> list[str]:
    """Candidate's own city / country in the names job boards use (for region-locked remote jobs)."""
    found: list[str] = []
    for value in (city, country):
        if not value:
            continue
        low = value.lower()
        for pattern, names in _PLACES.items():
            if re.search(pattern, low):
                found += [n for n in names if n not in found]
        if low not in found:
            found.append(low)
    if found:
        found += ["europe", "emea"] if any(n in found for n in _EUROPE) else []
    return found


_EUROPE = {"germany", "austria", "switzerland", "poland", "netherlands", "united kingdom", "ireland", "spain",
           "portugal", "ukraine", "berlin", "munich", "hamburg", "vienna", "warsaw", "prague", "amsterdam", "london",
           "dublin", "paris", "madrid", "barcelona", "lisbon", "kyiv", "zurich", "frankfurt", "cologne"}


def to_terms(query: JobQuery, home: list[str] | None = None) -> SearchTerms:
    return SearchTerms(titles=query.titles, locations=query.locations, remote_only=query.remote_only,
                       home=home or [])
