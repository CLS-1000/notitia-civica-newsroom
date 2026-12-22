"""The desk's [Guide] panel: where every story is, what is waiting, how it works.

Read-only by construction. The loader opens its own connection with
``read_only = True``, so PostgreSQL refuses any write the guide might attempt,
and nothing here signs, publishes, holds or edits a record. The stage of each
story is worked out by ``classify``, a pure function the tests drive directly.

Stages, furthest first (each story is counted once, at the furthest it reached):

    live on site  the slug is in the live site checkout's pushed branch
    exported      the slug is in the export file the site is built from
    signed        sign-off wrote a proof hash (sign-off also publishes the row)
    sign-ready    unsigned, and every gate passes on the saved draft
    draft         unsigned, and at least one gate fails (or the draft is held)

"Sync failed" comes from the deploy log (deploy_log), not from memory, so it
survives a desk restart. A signed or exported story that is not live is stuck
that way when a logged deploy that included it failed, or when a successful
deploy finished after it was signed. A run with pushing turned off counts as
neither.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row, tuple_row

from newsroom.dors_venabili.gatekeeper import (
    extract_citations,
    has_reply_record,
    run_all_gates,
    verify_right_of_reply_log,
    verify_uncertainty_disclosures,
)
from newsroom.harlan_eternity.signoff import load_reply_log, load_sources
from newsroom.penfield_desk import source_roles
from newsroom.penfield_desk.deploy import LIVE_BRANCH, run_command
from newsroom.penfield_desk.next_step import NextStep, for_step, for_story

STAGES: Final = ("draft", "sign_ready", "signed", "exported", "live")
STAGE_LABELS: Final = {
    "draft": "[Draft]",
    "sign_ready": "[Sign-Ready]",
    "signed": "[Signed]",
    "exported": "[Exported]",
    "live": "[Live on Site]",
}
REASON_LABELS: Final = {
    "rule_based": "rule_based: a gate still fails",
    "on_hold": "on hold",
    "unsigned": "unsigned",
    "sync_failed": "sync failed",
    "needs_primary_source": "needs primary source",
}
# Where each article route of the public site lives in the built site.
ARTICLE_ROUTE: Final = "citizens-cognisance"

Runner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class StoryState:
    slug: str
    headline: str
    stage: str
    reason: str | None = None
    since: datetime | None = None


@dataclass(frozen=True, slots=True)
class DeployHistory:
    """What the deploy log says, reduced to what "sync failed" needs."""

    failed_ids: frozenset[str] = frozenset()
    last_ok_finished_at: datetime | None = None


@dataclass(slots=True)
class Guide:
    counts: dict[str, int]
    stuck: dict[str, list[StoryState]]
    research_stuck: int
    todo: list[dict[str, Any]]
    live_known: bool = True
    db_ok: bool = True
    deploy_log_known: bool = True
    notes: list[str] = field(default_factory=list)


# --- Pure classification ---------------------------------------------------------


def _moment(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def sync_failed(article_id: Any, signed_at: Any, history: DeployHistory | None) -> bool:
    """True when the deploy log shows this signed story should be live by now.

    Either a logged deploy that included it failed, or a successful deploy
    finished after it was signed. The caller has already ruled out "live".
    """
    if history is None:
        return False
    if article_id is not None and str(article_id) in history.failed_ids:
        return True
    signed = _moment(signed_at)
    finished = history.last_ok_finished_at
    if signed is None or finished is None:
        return False
    return finished >= signed


def classify(
    article: Mapping[str, Any],
    *,
    gates_pass: bool,
    exported: set[str],
    live: set[str],
    history: DeployHistory | None,
) -> StoryState | None:
    """Place one article in its furthest stage. Retracted articles are left out."""
    status = str(article["status"])
    if status == "retracted":
        return None
    slug = str(article["slug"])
    headline = str(article.get("headline") or "")
    signed = status == "published" and bool(article.get("editorial_proof_hash"))
    if signed:
        since = _moment(article.get("signed_at"))
        if slug in live:
            return StoryState(slug, headline, "live", None, since)
        stage = "exported" if slug in exported else "signed"
        reason = (
            "sync_failed"
            if sync_failed(article.get("article_id"), article.get("signed_at"), history)
            else None
        )
        return StoryState(slug, headline, stage, reason, since)
    since = _moment(article.get("since"))
    if status == "compliance_hold":
        return StoryState(slug, headline, "draft", "on_hold", since)
    if gates_pass:
        return StoryState(slug, headline, "sign_ready", "unsigned", since)
    return StoryState(slug, headline, "draft", "rule_based", since)


def summarize(
    states: Iterable[StoryState | None],
) -> tuple[dict[str, int], dict[str, list[StoryState]]]:
    """Count stories per stage and list the stuck ones (those with a reason)."""
    counts = {stage: 0 for stage in STAGES}
    stuck: dict[str, list[StoryState]] = {stage: [] for stage in STAGES}
    for state in states:
        if state is None:
            continue
        counts[state.stage] += 1
        if state.reason is not None:
            stuck[state.stage].append(state)
    for items in stuck.values():
        items.sort(key=_newest_key)
    return counts, stuck


def _newest_key(item: StoryState | Mapping[str, Any]) -> tuple[int, float]:
    moment = item.since if isinstance(item, StoryState) else item.get("since")
    if moment is None:
        return (1, 0.0)
    return (0, -moment.timestamp())


def sort_newest_first(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=_newest_key)


# --- Reading the desk's own data (read-only) -------------------------------------


def exported_slugs(web_public: Path) -> set[str]:
    """Slugs in the export the public site is built from. Missing file: none."""
    path = web_public / "src" / "data" / "articles.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(payload, list):
        return set()
    return {
        str(item["slug"])
        for item in payload
        if isinstance(item, dict) and item.get("slug")
    }


def live_slugs(target: Path, runner: Runner = run_command) -> set[str] | None:
    """Slugs on the live site's pushed branch; None when it cannot be read.

    Reads the remote-tracking branch of the site checkout, so a build that was
    copied but never pushed does not count as live. Only git read commands run.
    """
    ref = f"origin/{LIVE_BRANCH}"
    try:
        result = runner(
            ["git", "ls-tree", "-r", "--name-only", ref, "--", f"{ARTICLE_ROUTE}/"],
            target,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    slugs: set[str] = set()
    for line in result.stdout.splitlines():
        parts = line.strip().split("/")
        if len(parts) == 3 and parts[0] == ARTICLE_ROUTE and parts[2] == "index.html":
            slugs.add(parts[1])
    return slugs


def gates_pass(conn: psycopg.Connection[Any], article: Mapping[str, Any]) -> bool:
    """Every automatic gate sign-off runs, on the saved draft.

    The human checks and the editor's name are given at signing, so they are
    not part of "sign-ready". Uncertainty is judged on the saved draft: it needs
    its disclosures, or the saved no-open-questions confirmation.
    """
    body = str(article.get("body_markdown") or "")
    source_ids = list(article.get("source_ids") or [])
    # Sign-off keeps only the cited sources, so an uncited one is not a failure.
    cited = set(extract_citations(body))
    if not cited or not cited <= set(source_ids):
        return False
    texts, tiers = load_sources(conn, sorted(set(source_ids)))
    urls = conn.cursor(row_factory=tuple_row).execute(
        "SELECT source_id, url FROM source_registry WHERE source_id = ANY(%s)",
        (source_ids,),
    )
    # The desk page fills the same defaults, so the box and the page agree.
    roles = source_roles.with_defaults(article.get("source_roles"), urls.fetchall())
    replies = load_reply_log(conn, article["article_id"])
    gates = run_all_gates(
        headline=str(article.get("headline") or ""),
        body=body,
        source_texts=texts,
        roles=roles,
        is_private_person=bool(article.get("is_private_person")),
        right_of_reply_logged=has_reply_record(replies),
        badge_type=str(article.get("badge_type") or ""),
        source_tiers=tiers,
    )
    if not all(gate.passed for gate in gates):
        return False
    if verify_uncertainty_disclosures(
        list(article.get("uncertainty_disclosures") or []),
        bool(article.get("no_open_questions_confirmed")),
    ):
        return False
    # The no-allegations box sits in the sign-off pane, so an unticked box does
    # not hold a draft back by itself. It still fails wherever the box would be
    # refused at signing: named subjects, an investigation, adverse terms.
    attested = bool(article.get("no_allegations_attested")) or not replies
    return not verify_right_of_reply_log(
        replies,
        [str(item) for item in article.get("allegation_subjects") or []],
        no_allegations_attested=attested,
        body=body,
        badge_type=str(article.get("badge_type") or ""),
    )


_ARTICLES_SQL: Final = """
    SELECT a.article_id, a.slug, a.headline, a.status::text AS status,
           a.analysis_tier::text AS analysis_tier, a.editorial_proof_hash,
           a.signed_at, a.body_markdown, a.source_ids, a.source_roles,
           a.is_private_person, a.badge_type, a.uncertainty_disclosures,
           a.no_open_questions_confirmed, a.allegation_subjects,
           a.no_allegations_attested, t.created_at AS since
    FROM articles a
    LEFT JOIN triage_records t ON t.record_id = a.triage_record_id
    ORDER BY a.slug
"""


_ARTICLE_SQL: Final = _ARTICLES_SQL.replace("ORDER BY a.slug", "WHERE a.slug = %s")


def story_next_step(
    conn: psycopg.Connection[Any],
    slug: str,
    *,
    web_public: Path,
    target: Path,
    runner: Runner = run_command,
) -> NextStep | None:
    """The [Next Step] box for one article, from the same rules as the panel."""
    with conn.cursor(row_factory=dict_row) as cursor:
        article = cursor.execute(_ARTICLE_SQL, (slug,)).fetchone()
        if article is None:
            return None
        pending = cursor.execute(
            """
            SELECT 1 FROM article_reply_records
            WHERE article_id = %s AND response_status = 'pending' LIMIT 1
            """,
            (article["article_id"],),
        ).fetchone()
    signed = article["status"] == "published" and bool(article["editorial_proof_hash"])
    passing = (
        not signed
        and article["status"] not in {"retracted", "compliance_hold"}
        and gates_pass(conn, article)
    )
    state = classify(
        article,
        gates_pass=passing,
        exported=exported_slugs(web_public) if signed else set(),
        live=(live_slugs(target, runner) or set()) if signed else set(),
        history=read_deploy_history(conn) if signed else None,
    )
    if state is None:
        return None
    return for_story(state.stage, state.reason, reply_pending=pending is not None)


_DEPLOY_LOG_SQL: Final = """
    SELECT
        (SELECT coalesce(array_agg(DISTINCT id::text), '{}')
         FROM deploy_log, unnest(article_ids) AS id
         WHERE result = 'failed') AS failed_ids,
        (SELECT max(finished_at) FROM deploy_log WHERE result = 'ok')
            AS last_ok_finished_at
"""


def read_deploy_history(conn: psycopg.Connection[Any]) -> DeployHistory | None:
    """Read the deploy log. None when the table is not there yet (migration 012)."""
    with conn.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(
            "SELECT to_regclass('deploy_log') IS NOT NULL AS found"
        ).fetchone()
        if not found or not found["found"]:
            return None
        row = cursor.execute(_DEPLOY_LOG_SQL).fetchone()
    if row is None:
        return DeployHistory()
    return DeployHistory(
        failed_ids=frozenset(str(item) for item in row["failed_ids"] or []),
        last_ok_finished_at=_moment(row["last_ok_finished_at"]),
    )


def _todo(
    conn: psycopg.Connection[Any],
    states: list[StoryState],
    *,
    include_research: bool = False,
) -> list[dict[str, Any]]:
    """Items waiting on the editor, newest first.

    Research leads are left out unless asked for: there can be thousands, and
    they would push every other item off the list. The panel shows their count
    on one line with a [Show Research] link instead.
    """
    items: list[dict[str, Any]] = []
    for state in states:
        if state.stage == "sign_ready":
            items.append(
                {
                    "kind": "[Sign]",
                    "text": f"Review and sign {state.headline or state.slug}",
                    "href": f"/?article={state.slug}",
                    "since": state.since,
                    "next": for_story(state.stage, state.reason),
                }
            )
        elif state.reason == "on_hold":
            items.append(
                {
                    "kind": "[Held]",
                    "text": f"Decide whether to release {state.headline or state.slug}",
                    "href": f"/?article={state.slug}",
                    "since": state.since,
                    "next": for_story(state.stage, state.reason),
                }
            )
        elif state.stage in {"signed", "exported"}:
            verb = "Check the last deploy for" if state.reason else "Deploy"
            items.append(
                {
                    "kind": "[Deploy]",
                    "text": f"{verb} {state.headline or state.slug}",
                    "href": "/publish",
                    "since": state.since,
                    "next": for_story(state.stage, state.reason),
                }
            )
    with conn.cursor(row_factory=dict_row) as cursor:
        for row in cursor.execute(
            """
            SELECT candidate_id, title, built_at FROM story_candidates
            WHERE decision = 'new' ORDER BY built_at DESC LIMIT 50
            """
        ).fetchall():
            items.append(
                {
                    "kind": "[Candidate]",
                    "text": f"Promote, hold or kill: {row['title']}",
                    "href": f"/candidates/{row['candidate_id']}",
                    "since": _moment(row["built_at"]),
                    "next": NextStep("not_promoted"),
                }
            )
        research_rows = (
            cursor.execute(
                """
                SELECT lead_id, public_question, subject_domain, created_at
                FROM research_leads WHERE status = 'needs_primary_source'
                ORDER BY created_at DESC LIMIT 50
                """
            ).fetchall()
            if include_research
            else []
        )
        for row in research_rows:
            question = row["public_question"] or row["subject_domain"]
            items.append(
                {
                    "kind": "[Research]",
                    "text": f"Find a primary source: {question}",
                    "href": "/triage/research",
                    "since": _moment(row["created_at"]),
                    "next": NextStep("needs_primary_source"),
                }
            )
        for row in cursor.execute(
            """
            SELECT a.slug, a.headline, r.subject_name, r.deadline_at, r.created_at
            FROM article_reply_records r JOIN articles a USING (article_id)
            WHERE r.response_status = 'pending'
              AND a.status NOT IN ('published', 'retracted')
            ORDER BY r.created_at DESC LIMIT 50
            """
        ).fetchall():
            deadline = _moment(row["deadline_at"])
            due = f" (reply due {deadline:%b %-d})" if deadline else ""
            items.append(
                {
                    "kind": "[Reply]",
                    "text": f"Waiting on {row['subject_name']} for {row['headline']}{due}",
                    "href": f"/?article={row['slug']}",
                    "since": _moment(row["created_at"]),
                    "next": NextStep("waiting_on_reply"),
                }
            )
    items.extend(_claude_step_items(conn))
    return sort_newest_first(items)


def _claude_step_items(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    """Claude steps waiting on the editor, with the same box as their page."""
    from newsroom.penfield_desk import claude_steps

    if not claude_steps.tables_ready(conn):
        return []
    items: list[dict[str, Any]] = []
    for row in claude_steps.waiting_steps(conn, limit=50):
        step = claude_steps._step(row)
        box = for_step(step, claude_steps.last_problems(conn, step))
        items.append(
            {
                "kind": "[Claude Step]",
                "text": f"Do the Claude step for {row['label'] or 'an untitled record'}",
                "href": f"/claude-steps/{step.step_id}",
                "since": _moment(row["updated_at"]),
                "next": box,
            }
        )
    return items


def load_guide(
    dsn: str,
    *,
    web_public: Path,
    target: Path,
    runner: Runner = run_command,
    include_research: bool = False,
) -> Guide:
    """Read everything the panel shows. A down database is shown, never raised."""
    exported = exported_slugs(web_public)
    live = live_slugs(target, runner)
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.read_only = True
            with conn.cursor(row_factory=dict_row) as cursor:
                articles = cursor.execute(_ARTICLES_SQL).fetchall()
                research = cursor.execute(
                    "SELECT count(*) AS n FROM research_leads "
                    "WHERE status = 'needs_primary_source'"
                ).fetchone()
            history = read_deploy_history(conn)
            states: list[StoryState] = []
            for article in articles:
                signed = article["status"] == "published" and bool(
                    article["editorial_proof_hash"]
                )
                passing = (
                    not signed
                    and article["status"] not in {"retracted", "compliance_hold"}
                    and gates_pass(conn, article)
                )
                state = classify(
                    article,
                    gates_pass=passing,
                    exported=exported,
                    live=live or set(),
                    history=history,
                )
                if state is not None:
                    states.append(state)
            todo = _todo(conn, states, include_research=include_research)
    except psycopg.Error:
        return Guide(
            counts={stage: 0 for stage in STAGES},
            stuck={stage: [] for stage in STAGES},
            research_stuck=0,
            todo=[],
            live_known=live is not None,
            db_ok=False,
        )
    counts, stuck = summarize(states)
    return Guide(
        counts=counts,
        stuck=stuck,
        research_stuck=int(research["n"]) if research else 0,
        todo=todo,
        live_known=live is not None,
        deploy_log_known=history is not None,
    )


# --- Route -----------------------------------------------------------------------


def register(
    app: FastAPI, templates: Jinja2Templates, *, runner: Runner = run_command
) -> None:
    """GET /guide: the panel as an HTML fragment. There is no write route.

    Nothing is read from the deployer's memory: the deploy history comes from
    the deploy log, so the panel is the same before and after a restart.
    """

    @app.get("/guide", response_class=HTMLResponse)
    def guide_panel(request: Request, research: bool = False) -> HTMLResponse:
        deployer = request.app.state.deployer
        guide = load_guide(
            request.app.state.dsn,
            web_public=deployer.config.web_public,
            target=deployer.config.target,
            runner=runner,
            include_research=research,
        )
        return templates.TemplateResponse(
            request,
            "_guide.html",
            {
                "guide": guide,
                "stages": STAGES,
                "stage_labels": STAGE_LABELS,
                "reason_labels": REASON_LABELS,
                "show_research": research,
            },
        )
