"""Deterministic pre-publication gates.

Nothing here calls a model, and every issue a gate returns blocks publication.
Each check works from text alone, so the same draft always gets the same verdict.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import unescape
from typing import Any, Final

_TEASERS: Final = ("here is why", "here's why", "what to know")
_BANNED_HEADLINE_TOKENS: Final = (
    "slams",
    "blasts",
    "destroys",
    "bombshell",
    "shocking",
    "quietly",
    "exposed",
    "radical",
    "extremist",
)
_WEASEL_PHRASES: Final = ("critics say", "experts say")
_LOADED_TERMS: Final = ("admits", "concedes")
# Agenda, scheme, and plot are ordinary civic words, so only adversarial framing is
# flagged. "Committee agenda" and "plot of land" pass.
_LOADED_FRAMING: Final = (
    re.compile(r"\b(hidden|secret|political)\s+agenda\b", re.IGNORECASE),
    re.compile(r"\b(kickback|fraudulent|nefarious|corrupt)\s+scheme\b", re.IGNORECASE),
    re.compile(r"\bplott?(ing|s|ed)?\s+to\b", re.IGNORECASE),
)
_ALLEGATION_TERMS: Final = (
    "bribed",
    "defrauded",
    "embezzled",
    "embezzlement",
    "extorted",
    "forged",
    "fraud",
    "fraudulent",
    "laundered",
    "laundering",
    "stole",
    "theft",
)

_TAG: Final = re.compile(r"\[S-\d+\]")
_TAG_LIKE: Final = re.compile(r"\[\s*[Ss]\s*-[^\]]*\]")
_QUOTE: Final = re.compile(r'"([^"]*)"')
_CURLY_QUOTES: Final = str.maketrans({"“": '"', "”": '"'})
_SSN: Final = re.compile(r"\b\d{3}[- ]\d{2}[- ]\d{4}\b")
_PHONE: Final = re.compile(
    r"(?<![\d-])(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b"
)
_ADDRESS: Final = re.compile(
    r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Z][a-z]+\s+){1,3}"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Court|Ct|Boulevard|Blvd|"
    r"Way|Place|Pl|Terrace|Ter)\b"
)
_BUSINESS_ADDRESS: Final = re.compile(
    r"\b(?:suite|ste\.?|floor|headquarters|offices?|capitol|courthouse|city hall)\b",
    re.IGNORECASE,
)
_ADDRESS_CONTEXT_CHARS: Final = 40
_MAX_ROLE_SHARE: Final = 0.60
PRIMARY_TIER: Final = "tier_1_primary"
SINGLE_SOURCE_BADGE: Final = "FACT BRIEF"
EDITORIAL_BADGE: Final = "EDITORIAL"
# Badges whose records-only form may cite several Tier 1 records without the role
# ceiling. Each source still needs a role.
RECORDS_ONLY_BADGES: Final = frozenset({SINGLE_SOURCE_BADGE, EDITORIAL_BADGE})
EDITORIAL_LABEL: Final = "Editorial:"
EDITORIAL_SOURCE_TIERS: Final = frozenset({PRIMARY_TIER, "tier_2_institutional"})
STEELMAN_LEAD: Final = re.compile(
    r"^\s*(?:\*\*steelman:\*\*|\*\*steelman\*\*:|steelman:)\s*", re.IGNORECASE
)


def _contains_term(text: str, term: str) -> bool:
    return re.search(rf"\b{re.escape(term)}\b", text, re.IGNORECASE) is not None


def normalize_text(text: str) -> str:
    """Collapse whitespace and straighten double quotes for comparison."""
    return " ".join(text.translate(_CURLY_QUOTES).split())


def split_paragraphs(body: str) -> list[str]:
    """Return prose blocks. Markdown headings and rules are not paragraphs."""
    blocks = (block.strip() for block in re.split(r"\n\s*\n", body))
    return [
        block
        for block in blocks
        if block and not block.startswith("#") and set(block) - set("-*_ ")
    ]


def extract_citations(body: str) -> list[str]:
    """Return every source ID cited in body, in order, with repeats."""
    return [tag[1:-1] for tag in _TAG.findall(body)]


def _without_quotes(text: str) -> str:
    return _QUOTE.sub(" ", text.translate(_CURLY_QUOTES))


def audit_headline(headline: str) -> list[str]:
    """Return every reason this headline may not run."""
    issues: list[str] = []
    if not headline.strip():
        issues.append("headline is empty")
    if "?" in headline:
        issues.append("headline contains a question mark")
    lowered = headline.translate({0x2019: "'"}).lower()
    issues.extend(
        f"forward-referencing teaser: {teaser!r}"
        for teaser in _TEASERS
        if teaser in lowered
    )
    issues.extend(
        f"banned headline token: {token!r}"
        for token in _BANNED_HEADLINE_TOKENS
        if _contains_term(headline, token)
    )
    return issues


def audit_loaded_language(body: str) -> list[str]:
    """Flag the paper's own loaded wording. Verified direct quotes are exempt."""
    prose = _without_quotes(body)
    issues = [
        f"weasel words: {phrase!r}"
        for phrase in _WEASEL_PHRASES
        if _contains_term(prose, phrase)
    ]
    issues.extend(
        f"loaded framing: {term!r}"
        for term in _LOADED_TERMS
        if _contains_term(prose, term)
    )
    issues.extend(
        f"loaded framing: {match.group()!r}"
        for pattern in _LOADED_FRAMING
        for match in pattern.finditer(prose)
    )
    return issues


def _check_quotes(
    paragraph: str, cited: list[str], source_texts: dict[str, str]
) -> tuple[list[str], list[str]]:
    """Return unverified quotes and structural problems for one paragraph."""
    straightened = paragraph.translate(_CURLY_QUOTES)
    if straightened.count('"') % 2:
        return [], ["unbalanced double quotes"]

    searchable = [normalize_text(source_texts[source_id]) for source_id in cited]
    failures = []
    for quote in _QUOTE.findall(straightened):
        wanted = normalize_text(_TAG.sub("", quote))
        if wanted and not any(wanted in text for text in searchable):
            failures.append(wanted)
    return failures, []


def verify_grounding(body: str, source_texts: dict[str, str]) -> dict[str, Any]:
    """Check every paragraph's citations, and every quote against what it cites."""
    paragraphs: list[dict[str, Any]] = []
    all_issues: list[str] = []
    unknown_ids: list[str] = []
    quote_failures: list[dict[str, Any]] = []

    for index, paragraph in enumerate(split_paragraphs(body), start=1):
        issues: list[str] = []
        tags = extract_citations(paragraph)
        valid = [tag for tag in tags if tag in source_texts]
        unknown = sorted({tag for tag in tags if tag not in source_texts})
        malformed = [
            item for item in _TAG_LIKE.findall(paragraph) if not _TAG.fullmatch(item)
        ]

        issues.extend(f"unknown source ID {tag}" for tag in unknown)
        issues.extend(f"malformed citation {item}" for item in malformed)
        unknown_ids.extend(unknown)
        if not valid:
            issues.append("no valid [S-XXXX] citation")

        failures, structural = _check_quotes(paragraph, valid, source_texts)
        issues.extend(structural)
        for quote in failures:
            issues.append(f"quote not verbatim in cited source: {quote!r}")
            quote_failures.append({"paragraph": index, "quote": quote, "cited": valid})

        paragraphs.append(
            {
                "index": index,
                "citations": tags,
                "valid_citations": valid,
                "issues": issues,
                "passed": not issues,
            }
        )
        all_issues.extend(f"paragraph {index}: {issue}" for issue in issues)

    if not paragraphs:
        all_issues.append("draft has no paragraphs")

    return {
        "passed": not all_issues,
        "paragraphs": paragraphs,
        "unknown_ids": sorted(set(unknown_ids)),
        "quote_failures": quote_failures,
        "issues": all_issues,
    }


def _home_address_issues(body: str) -> list[str]:
    issues = []
    for match in _ADDRESS.finditer(body):
        start = max(0, match.start() - _ADDRESS_CONTEXT_CHARS)
        context = body[start : match.end() + _ADDRESS_CONTEXT_CHARS]
        if _BUSINESS_ADDRESS.search(context) is None:
            issues.append(f"possible non-business address: {match.group()!r}")
    return issues


def scrub_pii_and_defamation(
    body: str, is_private_person: bool, right_of_reply_logged: bool
) -> list[str]:
    """Flag PII, and allegations against private people who had no reply.

    The desk and the sign-off pass right_of_reply_logged from the reply log
    (has_reply_record), never from a checkbox.
    """
    issues = [f"possible SSN: {match}" for match in _SSN.findall(body)]
    issues.extend(f"possible phone number: {match}" for match in _PHONE.findall(body))
    issues.extend(_home_address_issues(body))

    if is_private_person and not right_of_reply_logged:
        issues.extend(
            f"allegation against a private person without right of reply: {term!r}"
            for term in _ALLEGATION_TERMS
            if _contains_term(body, term)
        )
    return issues


def normalize_badge(badge_type: str) -> str:
    """Reduce '[FACT BRIEF]' and 'fact_brief' to one spelling."""
    return " ".join(badge_type.strip("[] ").replace("_", " ").upper().split())


def check_source_diversity(
    citations: list[str],
    roles: dict[str, str],
    *,
    badge_type: str = "",
    source_tiers: dict[str, str] | None = None,
) -> list[str]:
    """Require that no role category exceeds 60% of citations.

    A FACT BRIEF whose every citation is a Tier 1 primary document is one
    exception. Citing a single such document, however many times, passes outright.
    Citing several still needs a role for each, but no role ceiling applies: a
    records-only brief cites records, and its honest roles are all the same. An
    EDITORIAL whose every citation is a Tier 1 primary document is the other: each
    source needs a role and no ceiling applies, because its balance comes from the
    Steelman paragraph the editorial gate requires; a one-record editorial gets no
    outright pass. Every other badge, including ANALYSIS, DEEP EXPLAINER and
    INVESTIGATION, is held to the ceiling however few citations it has, and so is a
    FACT BRIEF or EDITORIAL that cites anything below Tier 1.
    """
    if not citations:
        return ["no citations to assess"]
    tiers = source_tiers or {}
    cited = set(citations)
    badge = normalize_badge(badge_type)
    records_only_brief = badge in RECORDS_ONLY_BADGES and all(
        tiers.get(source_id) == PRIMARY_TIER for source_id in cited
    )
    if records_only_brief and badge == SINGLE_SOURCE_BADGE and len(cited) == 1:
        return []

    issues = sorted(
        f"no role assigned to {source_id}"
        for source_id in cited
        if not roles.get(source_id)
    )
    if records_only_brief:
        return issues
    counts = Counter(roles.get(source_id) or "unassigned" for source_id in citations)
    total = len(citations)
    issues.extend(
        f"role {role!r} is {count / total:.0%} of citations, limit is "
        f"{_MAX_ROLE_SHARE:.0%}"
        for role, count in counts.most_common()
        if count / total > _MAX_ROLE_SHARE
    )
    return issues


def is_editorial(badge_type: str) -> bool:
    return normalize_badge(badge_type) == EDITORIAL_BADGE


def has_editorial_label(headline: str) -> bool:
    return headline.strip().casefold().startswith(EDITORIAL_LABEL.casefold())


def is_steelman(paragraph: str) -> bool:
    """A paragraph the writer marked as the strongest case against the piece."""
    return STEELMAN_LEAD.match(paragraph) is not None


def audit_editorial(
    headline: str,
    body: str,
    *,
    badge_type: str,
    source_tiers: dict[str, str] | None = None,
) -> list[str]:
    """Hold an EDITORIAL to the rules that keep opinion honest. Other badges pass.

    Opinion is labeled where every reader sees it, in the headline. It argues
    from records: every cited source is Tier 1 or Tier 2, and the grounding gate
    already needs a citation in every paragraph, arguments included. It gives the
    other side its best case in a Steelman paragraph. Nothing here judges whether
    the view is right; the editor does that at sign-off.
    """
    if not is_editorial(badge_type):
        return []
    issues: list[str] = []
    if not has_editorial_label(headline):
        issues.append(
            f"an editorial headline must start with {EDITORIAL_LABEL!r}, so readers "
            "know it is opinion"
        )
    if not any(is_steelman(paragraph) for paragraph in split_paragraphs(body)):
        issues.append(
            "an editorial needs a paragraph that starts with 'Steelman:' and makes "
            "the strongest case against its view"
        )
    tiers = source_tiers or {}
    issues.extend(
        f"an editorial argues from records: {source_id} is {tiers[source_id]}, "
        "only Tier 1 and Tier 2 sources may be cited"
        for source_id in sorted(set(extract_citations(body)))
        if source_id in tiers and tiers[source_id] not in EDITORIAL_SOURCE_TIERS
    )
    return issues


def verify_uncertainty_disclosures(
    disclosures: list[str] | None, no_open_questions_confirmed: bool = False
) -> list[str]:
    """Require a draft to name what is still unknown or unverified.

    An empty list passes only when the editor affirms there are no open
    questions, so a missing disclosure has to be an explicit editorial choice.
    """
    if no_open_questions_confirmed:
        return []
    if any(str(item).strip() for item in disclosures or []):
        return []
    return [
        (
            "no uncertainty disclosures: list what is unknown or unverified, "
            "or confirm the draft has no open questions"
        )
    ]


REPLY_SUBJECT_TYPES: Final = ("individual", "institution")
REPLY_CONTACT_METHODS: Final = ("email", "phone", "formal_letter", "spokesperson")
REPLY_STATUSES: Final = (
    "responded",
    "no_response_by_deadline",
    "declined_to_comment",
    "pending",
)


def _subject_key(name: str) -> str:
    return " ".join(name.split()).casefold()


# Wording that signals an adverse finding. Any of it makes a logged reply request
# mandatory, because the "no allegations" attestation would then be false. Unlike
# the loaded-language check, direct quotes count: a quoted allegation still needs
# a reply.
_ADVERSE_TERMS: Final = (
    *_ALLEGATION_TERMS,
    "bribe",
    "bribery",
    "conflict of interest",
    "corrupt",
    "corruption",
    "falsified",
    "illegally",
    "kickback",
    "kickbacks",
    "misappropriated",
    "misappropriation",
    "misconduct",
    "negligence",
    "negligent",
    "unlawfully",
)
ATTESTATION_LOCKED_BADGES: Final = frozenset({"INVESTIGATION"})


def has_reply_record(records: list[dict[str, Any]]) -> bool:
    """Say whether a right-of-reply request is in the log.

    A request still inside its window counts as logged here; the reply gate
    holds publication until that window closes.
    """
    return bool(records)


def adverse_terms(body: str) -> list[str]:
    """Return the adverse-finding terms in body, in list order."""
    return [term for term in _ADVERSE_TERMS if _contains_term(body, term)]


def verify_right_of_reply_log(
    records: list[dict[str, Any]],
    named_subjects: list[str],
    *,
    no_allegations_attested: bool = False,
    body: str = "",
    badge_type: str = "",
    now: datetime | None = None,
) -> list[str]:
    """Require a logged reply request unless the editor attests there is no need.

    An article needs at least one reply record unless the editor attests it
    makes no adverse findings or allegations against any named individual or
    institution. That attestation is refused for an INVESTIGATION and for a
    body with adverse-finding terms, so leaving the subject list blank can never
    bypass the log. Each named subject needs a record of their own. No record
    may still be pending before its deadline: everyone gets the full time they
    were promised. A pending request whose deadline has passed counts as no
    response.
    """
    moment = now or datetime.now(UTC)
    subjects = {_subject_key(name): name.strip() for name in named_subjects}
    subjects.pop("", None)
    issues: list[str] = []

    locked_by = []
    if normalize_badge(badge_type) in ATTESTATION_LOCKED_BADGES:
        locked_by.append(f"badge {normalize_badge(badge_type)}")
    terms = adverse_terms(body)
    if terms:
        locked_by.append("adverse terms " + ", ".join(repr(term) for term in terms))

    if no_allegations_attested and subjects:
        issues.append(
            "the no-allegations attestation contradicts the named subjects: "
            + ", ".join(sorted(subjects.values()))
        )
    elif no_allegations_attested and locked_by:
        issues.append(
            "the no-allegations attestation is not available here ("
            + "; ".join(locked_by)
            + "): log a right-of-reply request"
        )

    if not records:
        if subjects:
            names = ", ".join(sorted(subjects.values()))
            issues.append(
                f"allegations name {names}, but no right-of-reply request is logged"
            )
        elif locked_by or not no_allegations_attested:
            issues.append(
                "no right-of-reply request is logged: log one, or attest the piece "
                "makes no adverse findings or allegations against anyone named"
            )
        return issues

    logged = {_subject_key(str(record["subject_name"])) for record in records}
    issues.extend(
        f"no right-of-reply request logged for {name}"
        for key, name in sorted(subjects.items(), key=lambda item: item[1])
        if key not in logged
    )
    issues.extend(
        f"reply from {record['subject_name']} is pending until "
        f"{record['deadline_at'].astimezone(UTC):%Y-%m-%d %H:%M} UTC"
        for record in records
        if record["response_status"] == "pending" and record["deadline_at"] > moment
    )
    return issues


def source_review_warnings(citations: list[str], flags: dict[str, str]) -> list[str]:
    """Warn about each cited source flagged for a tier review, in citation order.

    flags maps a flagged source ID to its review reason. A warning never blocks
    publication, because a flagged source may still be right; it tells the editor
    to check the source against what went wrong before.
    """
    warnings = []
    for source_id in dict.fromkeys(citations):
        if source_id in flags:
            reason = flags[source_id].strip().rstrip(".")
            warnings.append(
                f"Warning: Source [{source_id}] was flagged for tier review following "
                f"a previous factual correction or retraction: {reason}."
            )
    return warnings


@dataclass(frozen=True, slots=True)
class GateResult:
    name: str
    label: str
    issues: list[str] = field(default_factory=list)
    # Shown to the editor, but never a reason to refuse publication.
    warnings: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.issues


def run_all_gates(
    *,
    headline: str,
    body: str,
    source_texts: dict[str, str],
    roles: dict[str, str],
    is_private_person: bool,
    right_of_reply_logged: bool,
    badge_type: str = "",
    source_tiers: dict[str, str] | None = None,
) -> list[GateResult]:
    """Run the five gates, and the editorial gate for an EDITORIAL.

    Both the desk and the sign-off call this.
    """
    gates = [
        GateResult("headline", "Headline standards", audit_headline(headline)),
        GateResult("language", "Loaded language", audit_loaded_language(body)),
        GateResult(
            "grounding",
            "Citations and verbatim quotes",
            verify_grounding(body, source_texts)["issues"],
        ),
        GateResult(
            "pii_defamation",
            "PII and defamation",
            scrub_pii_and_defamation(body, is_private_person, right_of_reply_logged),
        ),
        GateResult(
            "diversity",
            "Source diversity",
            check_source_diversity(
                extract_citations(body),
                roles,
                badge_type=badge_type,
                source_tiers=source_tiers,
            ),
        ),
    ]
    if is_editorial(badge_type):
        gates.append(
            GateResult(
                "editorial",
                "Editorial labeling",
                audit_editorial(
                    headline, body, badge_type=badge_type, source_tiers=source_tiers
                ),
            )
        )
    return gates


# --- Field Dossier editions -------------------------------------------------------
# A dossier edition is a separate product from an article, with its own gates.
# Like the article gates these work from data alone and never call a model.

_COORDINATE_PAIR: Final = re.compile(r"-?\d{1,3}\.\d{2,}\s*[,;/ ]\s*-?\d{1,3}\.\d{2,}")


def dossier_gates(
    *,
    banner: str,
    redact_sensitive_coords: bool,
    records: list[dict[str, Any]],
    html: str,
    html_run_id: str | None,
    run_id: str,
    custody: dict[str, str],
) -> list[dict[str, Any]]:
    """Every gate a Field Dossier edition must pass before sign-off can publish it."""
    # code_verified records (field_dossier.records.PUBLISHABLE_TIERS) can be published
    # beside llm_verified ones, but cannot carry an edition alone: sign-off stamps the
    # edition row llm_verified, so at least one record must have earned that tier.
    verified = [r for r in records if r.get("analysis_tier") == "llm_verified"]
    fixtures = [r for r in records if r.get("is_fixture")]
    broken = sorted(sid for sid, state in custody.items() if state != "match")
    leaked = _COORDINATE_PAIR.findall(html) if redact_sensitive_coords else []

    def gate(name: str, passed: bool, reason: str) -> dict[str, Any]:
        return {"gate": name, "passed": passed, "reason": "" if passed else reason}

    return [
        gate(
            "broadsheet_matches_ledger",
            bool(html) and html_run_id == run_id,
            "the rendered broadsheet is missing or is not this run's",
        ),
        gate(
            "llm_verified_records",
            bool(verified),
            "no record was verified by the local model; nothing can be promoted",
        ),
        gate(
            "custody",
            not broken,
            "sealed payloads missing or changed: " + ", ".join(broken[:8]),
        ),
        gate(
            "live_sources",
            not fixtures,
            f"{len(fixtures)} records were replayed from offline fixtures",
        ),
        gate(
            "quarantine_banner",
            not banner or normalize_text(banner) in normalize_text(unescape(html)),
            "the beat's quarantine banner is missing from the broadsheet",
        ),
        gate(
            "coordinates_redacted",
            not leaked,
            f"{len(leaked)} coordinate pairs appear in a redacted beat",
        ),
    ]
