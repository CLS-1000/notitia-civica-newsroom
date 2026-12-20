"""Turn one Field Dossier lead into a Case File draft, and check a draft before it moves on.

The draft fills in only what the sealed record proves: its evidence and hashes,
its custody, its fields and the verifier's note. Every part that needs judgment
is left as a marked blank, and a box at the top says what each blank needs.
Machine-filled sections are tagged MACHINE; blanks are tagged NEEDS YOU.

`check` refuses a draft that still has a blank, or whose evidence no longer
matches the hash it was sealed with. It is the same list the box at the top
shows, so the instructions and the check cannot drift apart.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any, Final

from field_dossier.store import REPO_ROOT
from field_dossier.titles import bracket

TEMPLATE: Final = REPO_ROOT / "docs" / "templates" / "case-file.html"
DRAFTS_DIR: Final = REPO_ROOT / "drafts" / "case-files"

# A blank the reporter must fill. The checker counts these; filling one in
# means replacing the whole span with your own text.
_BLANK: Final = re.compile(r'<span class="f" data-fill="([^"]+)">')
# A blank with what is written in it: the text inside the marker, up to its own close.
_MARKED: Final = re.compile(
    r'<span class="f" data-fill="([^"]+)">((?:(?!<span).)*?)</span>', re.DOTALL
)
_EVIDENCE: Final = re.compile(
    r'<script type="application/json" id="case-evidence">(.*?)</script>', re.DOTALL
)

_EXTRA_CSS: Final = """
.tag{display:inline-block;font:8.5px/1 "IBM Plex Mono",monospace;letter-spacing:.08em;
  text-transform:uppercase;padding:2px 5px;margin:0 0 6px;border:1px solid var(--rule)}
.tag.m{background:var(--ink);color:var(--paper)}
.tag.y{border-style:dashed}
.todo{border:2px solid var(--rule);padding:10px 12px;margin:12px 0}
.todo .boxh{font:700 11px/1 "Playfair Display",serif;letter-spacing:.16em;margin-bottom:8px}
.todo ol{margin:0;padding-left:1.3em}
.todo li{margin:0 0 .35em}
.todo code{font:9pt "IBM Plex Mono",monospace;overflow-wrap:anywhere}
.ok{font-weight:700}
.bad{font-weight:700;text-decoration:underline}
"""

_NEXT_BY_TIER: Final = {
    "code_verified": (
        "What the sealed page says is verified: code matched the claim word for word, "
        "and that narrow claim is Tangible Data. Whether what it reports happened is "
        "not: find a second independent source or a primary record before the story "
        "says it did."
    ),
    "llm_verified": (
        "The claim passed the code check and the model. Find an independent record "
        "that confirms it before it carries a story."
    ),
    "llm_rejected": (
        "The model refused the claim. Read the sealed source and decide whether the "
        "claim or the record is wrong."
    ),
    "rule_based": (
        "The record was not confirmed: read the verifier note below. A failed fact "
        "check means the claim and the seal disagree; fix the claim or drop the lead."
    ),
}


@dataclass(frozen=True, slots=True)
class Blank:
    key: str
    section: str
    needs: str


# What each blank asks for. The box at the top is built from this list.
BLANKS: Final = (
    Blank("headline", "Masthead", "A working headline, one line."),
    Blank(
        "summary",
        "Executive Summary",
        "Three to five sentences, conclusion first, and how strong the case is.",
    ),
    Blank(
        "question",
        "The Question",
        "The one question this case file answers. The record's open question is a "
        "starting point, not the answer.",
    ),
    Blank(
        "subquestions",
        "The Question",
        "What must be true for the story to hold, and what would prove it wrong.",
    ),
    Blank(
        "subjects",
        "Subjects and Seats",
        "Who and what it is about. Officials as seats, never named people.",
    ),
    Blank(
        "findings",
        "What the Record Shows",
        "Your findings, one sentence each, each tied to a source number.",
    ),
    Blank(
        "uncertain",
        "What the Record Shows",
        "What the records do not settle, and what would close each gap.",
    ),
    Blank(
        "primary",
        "Needs Primary Source",
        "Any claim resting on press alone, and the record that would confirm it.",
    ),
    Blank("reporter", "Chain of Custody", "Who researched and drafted it."),
    Blank(
        "checked",
        "Chain of Custody",
        "The date you checked the draft against its sources.",
    ),
    Blank(
        "signed",
        "Chain of Custody",
        "The editor and date. Unsigned files stay on the desk.",
    ),
    Blank(
        "destination",
        "Next Steps",
        "Published story, watch item or archive.",
    ),
)
_NEEDS: Final = {item.key: item for item in BLANKS}


class CaseFileError(ValueError):
    """The lead could not be found, or the draft could not be written."""


# --- reading the ledger ---------------------------------------------------------------


def load_record(rows: Iterable[Mapping[str, Any]], record_id: str) -> dict[str, Any]:
    """The latest ledger row for a record id, or a unique id prefix of 6+ characters."""
    if len(record_id) < 6:
        raise CaseFileError("give at least 6 characters of the record id")
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        rid = str(row.get("record_id", ""))
        if rid.startswith(record_id):
            latest[rid] = dict(row)  # later lines are later editions
    if not latest:
        raise CaseFileError(f"no record in the ledger starts with {record_id!r}")
    if len(latest) > 1:
        raise CaseFileError(
            f"{record_id!r} matches {len(latest)} records; give more of the id"
        )
    return next(iter(latest.values()))


def candidate_leads(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each record's latest row a Case File can start from; code_verified first, then score."""
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        latest[str(row.get("record_id", ""))] = dict(row)
    order = {"code_verified": 0, "llm_rejected": 1, "rule_based": 2}
    leads = [r for r in latest.values() if r.get("analysis_tier") != "llm_verified"]
    return sorted(
        leads,
        key=lambda r: (
            order.get(str(r.get("analysis_tier")), 3),
            -float(r.get("score") or 0),
            str(r.get("record_id")),
        ),
    )


# --- evidence -------------------------------------------------------------------------


def seal_state(item: Mapping[str, Any]) -> str:
    """'matches', 'missing' or 'mismatch' for one sealed payload on disk."""
    path = Path(str(item.get("archive_path") or ""))
    if not path.is_file():
        return "missing"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return "matches" if digest == item.get("sha256") else "mismatch"


# --- building the draft -------------------------------------------------------------


def _e(value: Any) -> str:
    return escape(str(value if value is not None else ""), quote=True)


def _blank(key: str, text: str | None = None) -> str:
    return f'<span class="f" data-fill="{key}">{_e(text or _NEEDS[key].needs)}</span>'


def _machine() -> str:
    return '<span class="tag m">MACHINE · from sealed record</span>'


def _you() -> str:
    return '<span class="tag y">NEEDS YOU · by hand</span>'


def _template_css() -> str:
    found = re.search(
        r"<style>(.*?)</style>", TEMPLATE.read_text(encoding="utf-8"), re.DOTALL
    )
    if not found:
        raise CaseFileError(f"no <style> in {TEMPLATE}")
    return found.group(1)


def case_id(row: Mapping[str, Any], today: str) -> str:
    beat = str(row.get("beat", "lead")).upper().replace("_", "-")
    return f"CF-{today}-{beat}-{str(row.get('record_id', ''))[:8]}"


def build_case_file(row: Mapping[str, Any], *, now: datetime | None = None) -> str:
    """A Case File draft from one ledger row. Every text value is HTML-escaped."""
    now = now or datetime.now(UTC)
    today = now.strftime("%Y-%m-%d")
    as_of = now.strftime("%d %B %Y")
    cid = case_id(row, today)
    tier = str(row.get("analysis_tier") or "rule_based")
    evidence = [dict(item) for item in row.get("evidence") or []]
    states = [seal_state(item) for item in evidence]
    pulls = [str(p) for p in row.get("records_to_pull") or []]
    title = _e(row.get("title") or "Untitled lead")

    todo = "".join(
        f"<li><strong>{_e(b.section)}</strong>: {_e(b.needs)}</li>" for b in BLANKS
    )
    sources = (
        "".join(
            f"<p><strong>S-{n:02d}</strong> · {_e(item.get('tier'))} · "
            f"{_e(item.get('source_name'))} · {_e(item.get('origin_url'))} · "
            f"sealed {_e(item.get('captured_at'))} · "
            f'<span class="{"ok" if state == "matches" else "bad"}">seal {state}</span></p>'
            for n, (item, state) in enumerate(zip(evidence, states, strict=True), 1)
        )
        or "<p>No sealed evidence on this record.</p>"
    )
    hashes = "\n".join(
        f"S-{n:02d}  sha256:{_e(item.get('sha256'))}  {_e(item.get('source_id'))}"
        for n, item in enumerate(evidence, 1)
    )
    timeline = "".join(
        f"<li>▸ <strong>{_e(str(item.get('captured_at'))[:10])}</strong> "
        f"S-{n:02d} sealed from {_e(item.get('source_name'))}.</li>"
        for n, item in enumerate(evidence, 1)
    )
    if row.get("record_date"):
        timeline = (
            f"<li>▸ <strong>{_e(row['record_date'])}</strong> "
            f"Date the record itself carries (S-01).</li>" + timeline
        )
    leads = (
        "".join(
            f'<div class="lead keep"><h3>{_e(bracket("Request: " + str(p)))}</h3>'
            f'<p class="meta">Named by the record as a record to pull.</p></div>'
            for p in pulls
        )
        or "<p>The record names no further records to pull.</p>"
    )
    nonprimary = [
        f"S-{n:02d} ({_e(item.get('tier'))})"
        for n, item in enumerate(evidence, 1)
        if "primary" not in str(item.get("tier", ""))
    ]
    seal_ok = all(s == "matches" for s in states) and bool(states)
    custody_json = json.dumps(
        [
            {
                "n": n,
                "archive_path": item.get("archive_path"),
                "sha256": item.get("sha256"),
            }
            for n, item in enumerate(evidence, 1)
        ]
    ).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>[Case File · {title}]</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Libre+Caslon+Text:ital,wght@0,400;0,700;1,400&family=Playfair+Display:wght@700;900&family=IBM+Plex+Mono:wght@400&display=swap" rel="stylesheet">
<style>{_template_css()}{_EXTRA_CSS}</style></head><body>
<div class="runhead">Notitia Civica Newsroom · Case File · {title}</div>
<header class="mast">
  <div class="org">Notitia Civica Newsroom</div>
  <h1>[Case File]</h1>
  <div class="ed">{title} · As of {_e(as_of)} · Case ID {_e(cid)} · v1 · Draft · not reviewed</div>
  <div class="verb">[{_blank("headline")}]
THE QUESTION · THE SUBJECTS · THE EVIDENCE · THE LEADS</div>
</header>

<div class="todo keep"><div class="boxh">[HOW TO FINISH THIS CASE FILE]</div>
<p>Sections tagged <span class="tag m">MACHINE</span> were filled from the sealed record and
should not be edited. Each grey italic line tagged <span class="tag y">NEEDS YOU</span> is a blank:
replace the whole line with your own words. These are the {len(BLANKS)} blanks:</p>
<ol>{todo}</ol>
<p>When every blank is filled, run:
<code>python scripts/lead_to_case_file.py check drafts/case-files/{_e(cid.lower())}.html</code>.
It refuses the file while any blank is left, or if a sealed source no longer matches its hash.</p>
</div>

<div class="summary"><section class="sec"><h2>[E X E C U T I V E   S U M M A R Y]</h2>
{_you()}
<p class="lede">{_blank("summary")}</p>
<div class="box keep"><div class="boxh">[WHAT THE MACHINE HAS]</div>
{_machine()}
<p><strong>The record's claim:</strong> {_e(row.get("central_finding"))}</p>
<p><strong>Status:</strong> {_e(tier)} · model {_e(row.get("verifier_model") or "none")}</p>
<p><strong>Verifier note:</strong> {_e(row.get("verifier_note") or "none")}</p>
</div>
</section></div>

<main class="cols">

<section class="sec"><h2>[T H E   Q U E S T I O N]</h2>
{_machine()}
<h4 class="kicker">[WHERE THE LEAD CAME FROM]</h4>
<p>Field Dossier, beat {_e(row.get("beat"))}, producer {_e(row.get("producer"))}.
Record {_e(row.get("record_id"))}, edition {_e(row.get("edition"))}, run {_e(row.get("run_id"))}.
Signal {_e(row.get("signal"))}, score {_e(row.get("score"))}.</p>
<p><strong>The record's open question:</strong> {_e(row.get("open_question"))}</p>
{_you()}
<h4 class="kicker">[THE LEAD]</h4>
<h3 class="hed">[{_blank("question")}]</h3>
<h4 class="kicker">[SUB-QUESTIONS]</h4>
<p>{_blank("subquestions")}</p>
</section>

<section class="sec"><h2>[S U B J E C T S   A N D   S E A T S]</h2>
{_machine()}
<p><strong>Reference:</strong> {_e(row.get("reference"))}</p>
<p><strong>Location:</strong> {_e(row.get("location") or "not given")}</p>
{_you()}
<p>{_blank("subjects")}</p>
</section>

<section class="sec"><h2>[E V I D E N C E   R E G I S T E R]</h2>
{_machine()}
<div class="box keep"><div class="boxh">[SEALED SOURCES]</div>{sources}</div>
<pre class="feed">{hashes or "none"}</pre>
</section>

<section class="sec"><h2>[T I M E L I N E]</h2>
{_machine()}
<ul class="watch keep">{timeline or "<li>▸ No dates on this record.</li>"}</ul>
<p class="f">Add events from your own research here, ordered by when they happened.</p>
</section>

<section class="sec"><h2>[W H A T   T H E   R E C O R D   S H O W S]</h2>
{_machine()}
<h4 class="kicker">[EXCERPT FROM THE SEAL]</h4>
<pre class="feed">{_e(row.get("excerpt") or "none")}</pre>
{_you()}
<p>{_blank("findings")}</p>
<h4 class="kicker">[WHAT REMAINS UNCERTAIN]</h4>
<p>{_blank("uncertain")}</p>
</section>

<section class="sec"><h2>[L E A D S   A N D   P I V O T S]</h2>
{_machine()}
{leads}
</section>

<section class="sec"><h2>[N E E D S   P R I M A R Y   S O U R C E]</h2>
{_machine()}
<p>{"Not primary records: " + ", ".join(nonprimary) + "." if nonprimary else "Every sealed source is a primary record."}</p>
{_you()}
<p>{_blank("primary")}</p>
</section>

<section class="sec"><h2>[C H A I N   O F   C U S T O D Y]</h2>
<div class="box keep"><div class="boxh">[FROM LEAD TO CASE FILE]</div>
{_machine()}
<p>1. Harvested by the Field Dossier, edition {_e(row.get("edition"))}, run {_e(row.get("run_id"))}.</p>
<p>2. Sealed: {len(evidence)} source(s); {"all match their hashes" if seal_ok else "NOT all match their hashes"} as of {_e(as_of)}.</p>
<p style="overflow-wrap:anywhere">3. Content hash {_e(row.get("content_hash"))}.</p>
<p>4. Verifier: {_e(tier)}.</p>
<p>5. Case file draft made {_e(now.strftime("%Y-%m-%dT%H:%MZ"))} by lead_to_case_file.</p>
{_you()}
<p>6. Researched and drafted by {_blank("reporter")}</p>
<p>7. Checked against its sealed sources on {_blank("checked")}</p>
<p>8. Signed by {_blank("signed")}</p>
</div>
</section>

<section class="sec"><h2>[N E X T   S T E P S]</h2>
{_machine()}
<ul class="watch keep"><li>▸ {_e(_NEXT_BY_TIER.get(tier, _NEXT_BY_TIER["rule_based"]))}</li>
{"".join(f"<li>▸ Pull {_e(p)}.</li>" for p in pulls)}</ul>
{_you()}
<p>{_blank("destination")}</p>
</section>

</main>
<script type="application/json" id="case-evidence">{custody_json}</script>
<footer>CASE FILE is an internal working file of the Notitia Civica Newsroom
operated by Matthew J. Lakamp · Portland OR
CASE FILE // {title} // AS OF {_e(as_of.upper())} // NOT FOR PUBLICATION UNTIL SIGNED</footer>
</body></html>
"""


def write_case_file(
    row: Mapping[str, Any], out_dir: Path = DRAFTS_DIR, *, now: datetime | None = None
) -> Path:
    """Write the draft; never overwrite an existing case file."""
    now = now or datetime.now(UTC)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{case_id(row, now.strftime('%Y-%m-%d')).lower()}.html"
    if path.exists():
        raise CaseFileError(f"{path} already exists; it may hold your work")
    path.write_text(build_case_file(row, now=now), encoding="utf-8")
    return path


# --- checking a draft ----------------------------------------------------------------


def _still_instruction(key: str, inner: str) -> bool:
    """The blank still holds only its own instruction: nothing has been written in it."""
    if key not in _NEEDS:
        return True
    return " ".join(inner.split()) == _e(_NEEDS[key].needs)


def unmark_case_file(html: str) -> tuple[str, list[str]]:
    """Remove the blank marker from every blank whose text was replaced in place.

    Writing inside the grey line keeps the marker, so the check still counts it as a
    blank. This keeps what was written and drops only the marker. Blanks that still
    hold their instruction are left as they are.
    """
    unmarked: list[str] = []

    def drop(found: re.Match[str]) -> str:
        key, inner = found.group(1), found.group(2)
        if _still_instruction(key, inner):
            return found.group(0)
        unmarked.append(key)
        return inner

    return _MARKED.sub(drop, html), unmarked


def check_case_file(html: str) -> list[str]:
    """Every reason this case file cannot leave the desk. Empty means it passes."""
    written = {
        found.start(): not _still_instruction(found.group(1), found.group(2))
        for found in _MARKED.finditer(html)
    }
    problems = []
    for found in _BLANK.finditer(html):
        key = found.group(1)
        where = f"{_NEEDS[key].section} — {_NEEDS[key].needs}" if key in _NEEDS else key
        if written.get(found.start()):
            problems.append(
                f"written but still marked as a blank: {where} "
                "(run: lead_to_case_file.py unmark <file>)"
            )
        else:
            problems.append(f"blank left: {where}")
    evidence = _EVIDENCE.search(html)
    if not evidence:
        return [*problems, "evidence list missing: the draft was not made by this tool"]
    for item in json.loads(evidence.group(1)):
        state = seal_state(item)
        if state != "matches":
            problems.append(
                f"S-{int(item['n']):02d} seal {state}: {item['archive_path']}"
            )
    return problems
