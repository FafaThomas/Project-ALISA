"""Runs one specialist: its folder definition, a model and a context provider.

A specialist folder can change how it works in two places:

- ``agent.py``: a ``UnitAgent`` subclass overriding ``extra_context``,
  ``review`` and ``after_output`` (see core/hooks.py);
- ``tools.py`` (older, function-based) can define:

- ``extra_context(query: str, workspace_root: Path) -> str | None``
      added to the specialist's context before the model is called
- ``review(files: list[tuple[str, str]]) -> list[dict]``
      deterministic findings over (path, content) pairs; each dict has
      ``severity``, ``issue`` and optionally ``file`` and ``suggestion``.
      These run even if the model call fails.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from .blackboard import Blackboard
from .context.base import ContextProvider
from .hooks import load_hooks
from .llm import LLMError, ModelRouter, OutputLimitError
from .models import Answer, CodingRequest, FileChange, Finding, RoleOutput, WorkItem
from .projectdocs import facts_for_files, requirements
from .projectfacts import ProjectView
from .prompts import (
    ANSWER_SCHEMA, ASK_INSTRUCTIONS, SCHEMA_BY_KIND, TEST_PLAN_INSTRUCTIONS, TEST_PLAN_SCHEMA, WORK_ITEMS_SCHEMA,
    conversation_md, system_prompt,
)
from .pyinterface import signatures
from .registry import RoleSpec, Tree
from .workspace import ChangeSet, WorkspaceError

LOGGER = logging.getLogger(__name__)
# A work item (or repair) touching this many files is written one file per model call.
SPLIT_AT = 3
# Roughly 3 characters per token leaves room for output in a 16k-token window.
DEFAULT_PROMPT_BUDGET = 36_000
SEVERITIES = ("info", "low", "medium", "high", "critical")
# Chat turns a specialist sees when answering a follow-up question.
ASK_HISTORY_TURNS = 8


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if isinstance(v, (str, int, float)) and str(v).strip()]


def request_md(request: CodingRequest) -> str:
    parts = [f"# Task\n{request.task.strip()}", conversation_md(request.history)]
    if request.target_environment:
        parts.append(f"## Target environment\n{request.target_environment}. The code must run there: use only "
                     "modules and APIs available on this platform unless the task says otherwise.")
    if request.constraints:
        parts.append("## Constraints\n" + "\n".join(f"- {c}" for c in request.constraints))
    if request.acceptance_criteria:
        parts.append("## Acceptance criteria\n" + "\n".join(f"- {c}" for c in request.acceptance_criteria))
    return "\n\n".join(p for p in parts if p)


def unit_context_md(role: RoleSpec, tree: Tree) -> str:
    """The division (and team) a specialist works in, from their unit.md briefs."""
    parts = []
    division = tree.division_of(role)
    if division is not None and division.mission:
        parts.append(f"## Your division: {division.name}\n{division.mission}")
    team = tree.team_of(role)
    if team is not None:
        parts.append(f"## Your team: {team.name}\n{team.responsibility}")
    return "\n\n".join(parts)


def _finding(role: str, raw: Any) -> Finding | None:
    if not isinstance(raw, dict) or not str(raw.get("issue") or "").strip():
        return None
    severity = str(raw.get("severity") or "info").lower()
    return Finding(
        role=role,
        severity=severity if severity in SEVERITIES else "info",  # type: ignore[arg-type]
        issue=str(raw["issue"]).strip(),
        file=str(raw.get("file") or "").strip(),
        suggestion=str(raw.get("suggestion") or "").strip(),
    )


def project_facts(changes: ChangeSet, files: list[str]) -> str:
    """Requirements from earlier runs, and facts read from the code about the project around ``files``
    (routes, dependencies, known problems)."""
    try:
        return facts_for_files(ProjectView.of(changes), files, required=requirements(changes.workspace))
    except Exception:  # a parsing surprise must never stop a build
        LOGGER.warning("could not collect project facts for %s", files, exc_info=True)
        return ""


def current_files(changes: ChangeSet) -> list[str]:
    """The project's files as the run sees them now: on disk, plus the ones it created, minus the ones it
    deleted. With ``changes.current`` as the reader, this is what a prompt's context must show."""
    return sorted(ProjectView.of(changes).files)


def produced_interfaces(changes: ChangeSet, exclude: set[str], budget: int = 5000) -> str:
    """What teammates already wrote this run: Python files with their signatures, others by name."""
    blocks: list[str] = []
    used = 0
    for path in changes.paths():
        if path in exclude:
            continue
        content = changes.current(path)
        if content is None:
            continue
        if path.endswith(".py"):
            block = f"- {path}\n" + "\n".join(f"    {line}" for line in signatures(content))
        else:
            block = f"- {path}"
        if used + len(block) > budget:
            blocks.append(f"- ... {len(changes.paths()) - len(blocks)} more file(s)")
            break
        blocks.append(block)
        used += len(block)
    return "\n".join(blocks) or "(none yet)"


class Specialist:
    def __init__(
        self, role: RoleSpec, tree: Tree, router: ModelRouter, provider: ContextProvider, *,
        workspace_root: Path | None = None, prompt_budget: int = DEFAULT_PROMPT_BUDGET,
    ) -> None:
        self.role = role
        self.tree = tree
        self.router = router
        self.provider = provider
        self.workspace_root = workspace_root
        self.prompt_budget = prompt_budget
        self.last_model = ""
        self.last_model_source = ""
        self.last_tokens: dict[str, int] = {}
        self.hooks = load_hooks(role.folder)

    # ------------------------------------------------------------------ core
    def _tool(self, name: str):
        try:
            tools = self.role.tools()
        except Exception as exc:  # a broken tools.py must not break the run
            LOGGER.warning("tools.py for %s failed to load: %s", self.role.id, exc)
            return None
        return getattr(tools, name, None) if tools else None

    def _extensions(self, name: str) -> list:
        """The unit's own implementations of ``name``: tools.py function, then agent.py hook."""
        found = [self._tool(name)]
        if self.hooks is not None:
            found.append(getattr(self.hooks, name, None))
        return [f for f in found if f is not None]

    def _after(self, output: RoleOutput, action: str) -> RoleOutput:
        if self.hooks is None:
            return output
        try:
            result = self.hooks.after_output(output, action)
        except Exception as exc:
            LOGGER.warning("after_output for %s failed: %s", self.role.id, exc)
            output.concerns.append(f"after_output hook failed: {exc}")
            return output
        return result if isinstance(result, RoleOutput) else output

    def _ask(
        self, request: CodingRequest, sections: list[str], *, query: str,
        focus_files: list[str] | None = None, reader=None, files: list[str] | None = None,
        as_lead: bool = False, schema_override: dict[str, Any] | None = None, instructions: str | None = None,
    ) -> dict[str, Any]:
        """One model call. During a run, pass ``reader`` and ``files`` (see ``current_files``) so the context
        shows the project as the run has changed it, not as it was on disk."""
        fixed_parts = [request_md(request), unit_context_md(self.role, self.tree), *sections]
        for extra in self._extensions("extra_context") if self.workspace_root is not None else []:
            try:
                text = extra(query, self.workspace_root)
            except Exception as exc:
                LOGGER.warning("extra_context for %s failed: %s", self.role.id, exc)
                text = None
            if text:
                fixed_parts.append(f"## {self.role.name} tools\n{text}")
        fixed = "\n\n".join(p for p in fixed_parts if p)
        bundle = self.provider.gather(query, self.role, focus_files=focus_files, reader=reader, files=files)
        budget = max(2000, self.prompt_budget - len(fixed))
        prompt = f"{fixed}\n\n## Context ({bundle.strategy})\n{bundle.render(budget)}"
        schema = schema_override or (WORK_ITEMS_SCHEMA if as_lead else SCHEMA_BY_KIND[self.role.kind])
        model, model_source = self.tree.effective_model(self.role)
        tier = "planning" if as_lead else self.role.tier
        client, source = self.router.resolve(tier, model, model_source)
        self.last_model, self.last_model_source = client.model, source
        think, _ = self.tree.effective_think(self.role)
        temperature, _ = self.tree.effective_temperature(self.role)
        self.last_tokens = {}
        system = system_prompt(self.role, self.tree, as_lead=as_lead, instructions=instructions)
        reply = client.generate_json(system, prompt, schema=schema, think=think, temperature=temperature)
        self.last_tokens = dict(getattr(client, "last_usage", {}) or {})
        used = getattr(client, "used_model", None)
        if used and used != client.model:  # a hosted model was unavailable and a local one answered
            self.last_model = used
            hosted = getattr(client, "fallback_kind", "") == "hosted"
            target = f"the hosted fallback {used}" if hosted else f"the {tier} default"
            self.last_model_source = (f"{source}; {client.model} unavailable, fell back to "
                                      f"{target} ({getattr(client, 'fallback_reason', '')[:80]})")
        return reply

    def _output(self, phase: str, reply: dict[str, Any]) -> RoleOutput:
        return RoleOutput(
            role=self.role.id,
            phase=phase,
            summary=str(reply.get("summary") or "").strip(),
            decisions=_str_list(reply.get("decisions")),
            concerns=_str_list(reply.get("concerns")),
            model=self.last_model, model_source=self.last_model_source, tokens=dict(self.last_tokens),
        )

    def _failed(self, phase: str, exc: Exception) -> RoleOutput:
        return RoleOutput(role=self.role.id, phase=phase, summary="", error=str(exc),
                          model=self.last_model, model_source=self.last_model_source)

    # --------------------------------------------------------------- actions
    def _do_consult(self, request: CodingRequest, board: Blackboard) -> RoleOutput:
        """Notes and decisions, no files (analysts, planners, designers)."""
        phase = "plan" if self.role.kind == "coordinator" else self.role.phase
        try:
            reply = self._ask(request, [f"## Team notes so far\n{board.render()}"], query=request.task)
        except LLMError as exc:
            return self._failed(phase, exc)
        output = self._output(phase, reply)
        if self.role.kind == "coordinator":  # a Tech Lead consulted alone reports its plan as decisions
            for raw in reply.get("work_items") or []:
                if isinstance(raw, dict) and raw.get("title"):
                    output.decisions.append(f"{raw.get('title')}: {', '.join(_str_list(raw.get('files')))}")
        return output

    def _do_coordinate(
        self, request: CodingRequest, board: Blackboard, builders: list[RoleSpec], changes: ChangeSet,
        elsewhere: list[RoleSpec] | None = None,
    ) -> RoleOutput:
        """Division lead: split the division's work into owned work items."""
        roster = "\n".join(f"- {b.id}: {b.name} ({b.responsibility})" for b in builders)
        produced = "\n".join(f"- {p}" for p in changes.paths()) or "(none yet)"
        sections = [
            f"## Team notes so far\n{board.render()}",
            f"## Files other divisions already produced this run\n{produced}",
            f"## Specialists you can assign (owner_role must be one of these ids)\n{roster}",
        ]
        brief = getattr(self.provider, "project_brief", None)
        if callable(brief) and self.role.kind not in ("analyst", "planner", "designer", "coordinator"):
            text = brief().text  # coordinators already get it through their context
            if text:
                sections.insert(0, "## Project brief (read from the code; issues and history from earlier runs)\n"
                                + text[:9000])
        if elsewhere:
            def division_name(role: RoleSpec) -> str:
                division = self.tree.division_of(role)
                return division.name if division else "-"
            others = "\n".join(f"- {r.name} ({division_name(r)} division): {r.responsibility}" for r in elsewhere)
            sections.append(
                "## Other divisions building on this run\n"
                f"{others}\n\nLeave every part of the request that falls under their responsibilities to them "
                "(for example containers, Dockerfiles, deployment and CI to DevOps): do not create work items or "
                "claim files for it. Plan only your division's part.")
        try:
            reply = self._ask(request, sections, query=request.task, as_lead=True)
        except LLMError as exc:
            return self._failed("build", exc)
        output = self._output("build", reply)
        valid = {b.id for b in builders}
        seen_files: set[str] = set()
        raw_items = reply.get("work_items") if isinstance(reply.get("work_items"), list) else []
        for index, raw in enumerate(raw_items, start=1):
            if not isinstance(raw, dict):
                continue
            owner = str(raw.get("owner_role") or "").strip()
            if owner not in valid:
                output.concerns.append(f"work item {index} owner {owner!r} is not in this division's team; reassigned")
                owner = builders[0].id
            files = []
            for path in _str_list(raw.get("files")):
                if path not in seen_files:  # one owner per file
                    seen_files.add(path)
                    files.append(path)
            output.work_items.append(WorkItem(
                id=str(raw.get("id") or f"W{index}").strip() or f"W{index}",
                title=str(raw.get("title") or f"Work item {index}").strip(),
                owner_role=owner,
                description=str(raw.get("description") or "").strip(),
                files=files,
            ))
        return output

    def _do_build(
        self, request: CodingRequest, board: Blackboard, item: WorkItem, all_items: list[WorkItem],
        changes: ChangeSet,
    ) -> RoleOutput:
        """Write the files for one work item.

        Items with SPLIT_AT or more files are written one file per call, and so is any item whose
        single answer ran out of output tokens: a small model cannot fit several pages in one reply.
        """
        if len(item.files) >= SPLIT_AT:
            return self._build_per_file(request, board, item, all_items, changes)
        try:
            reply = self._build_call(request, board, item, all_items, changes)
        except OutputLimitError as exc:
            if len(item.files) > 1:
                LOGGER.warning("%s ran out of output on %s; writing its files one at a time", self.role.id, item.id)
                return self._build_per_file(request, board, item, all_items, changes)
            return self._failed("build", exc)
        except LLMError as exc:
            return self._failed("build", exc)
        return self._collect_files("build", reply, changes, item.id)

    def _build_call(self, request: CodingRequest, board: Blackboard, item: WorkItem, all_items: list[WorkItem],
                    changes: ChangeSet, only: str | None = None) -> dict[str, Any]:
        others = "\n".join(
            f"- {w.id} ({self.tree.by_id[w.owner_role].name if w.owner_role in self.tree.by_id else w.owner_role}): "
            f"{w.title} [{', '.join(w.files)}]"
            for w in all_items if w is not item
        ) or "(none)"
        produced = produced_interfaces(changes, exclude={only} if only else set(item.files))
        scope = (f"Files you own: {', '.join(item.files) or 'choose sensible paths'}. Write only these, or new "
                 "files no work item owns; changes to files owned by teammates' work items are rejected.")
        if only:
            scope += (f"\n\nIn THIS response write only {only}, completely. The other files of your work item are "
                      "written in separate responses; import from them by the names the description gives.")
        sections = [
            f"## Your work item {item.id}: {item.title}\n{item.description}\n\n{scope}",
            f"## Other work items (owned by teammates)\n{others}",
            f"## Files teammates already produced this run (use these exact names when you import them)\n"
            f"{produced}",
        ]
        facts = project_facts(changes, [only] if only else item.files)
        if facts:
            sections.append(f"## Project facts (read from the code, not guessed)\n{facts}")
        sections.append(f"## Team decisions\n{board.render()}")
        query = f"{request.task}\n{item.title}\n{item.description}"
        return self._ask(request, sections, query=query, focus_files=[only] if only else item.files,
                         reader=changes.current, files=current_files(changes))

    def _build_per_file(self, request: CodingRequest, board: Blackboard, item: WorkItem,
                        all_items: list[WorkItem], changes: ChangeSet) -> RoleOutput:
        parts: list[RoleOutput] = []
        for path in item.files:
            try:
                reply = self._build_call(request, board, item, all_items, changes, only=path)
            except LLMError as exc:
                parts.append(self._failed("build", RuntimeError(f"{path}: {exc}")))
                continue
            parts.append(self._collect_files("build", reply, changes, item.id))
        return merge_parts(self.role.id, "build", parts)

    def _do_repair(
        self, request: CodingRequest, problems: list[dict[str, str]], changes: ChangeSet, board: Blackboard,
    ) -> RoleOutput:
        files = sorted({p["path"] for p in problems})
        if len(files) >= SPLIT_AT:
            return self._repair_per_file(request, problems, changes, board)
        try:
            reply = self._repair_call(request, problems, changes, board)
        except OutputLimitError as exc:
            if len(files) > 1:
                LOGGER.warning("%s ran out of output repairing %d files; repairing one at a time",
                               self.role.id, len(files))
                return self._repair_per_file(request, problems, changes, board)
            return self._failed("repair", exc)
        except LLMError as exc:
            return self._failed("repair", exc)
        return self._collect_files("repair", reply, changes, "repair")

    def _repair_per_file(self, request: CodingRequest, problems: list[dict[str, str]], changes: ChangeSet,
                         board: Blackboard) -> RoleOutput:
        parts: list[RoleOutput] = []
        for path in sorted({p["path"] for p in problems}):
            mine = [p for p in problems if p["path"] == path]
            try:
                reply = self._repair_call(request, mine, changes, board, others=len(problems) - len(mine))
            except LLMError as exc:
                parts.append(self._failed("repair", RuntimeError(f"{path}: {exc}")))
                continue
            parts.append(self._collect_files("repair", reply, changes, "repair"))
        return merge_parts(self.role.id, "repair", parts)

    def _repair_call(self, request: CodingRequest, problems: list[dict[str, str]], changes: ChangeSet,
                     board: Blackboard, others: int = 0) -> dict[str, Any]:
        listing = "\n".join(
            f"- {p['path']} [{p['check']}]"
            + (f" STILL FAILING {p['repeated']}: the change made then did not fix it. Change the code the error "
               "points at; a comment changes nothing" if p.get("repeated") else "")
            + f": {p['detail']}" for p in problems)
        files = sorted({p["path"] for p in problems})
        note = (f"\n\nIn THIS response write only {', '.join(files)}, completely. {others} problem(s) in other "
                "files are fixed in separate responses." if others else "")
        sections = [f"## Problems to fix\n{listing}{note}",
                    "## Project files written this run\n" + produced_interfaces(changes, exclude=set(files))]
        facts = project_facts(changes, files)
        if facts:
            sections.append(f"## Project facts (read from the code, not guessed)\n{facts}")
        sections.append(f"## Team decisions\n{board.render()}")
        for path in sorted({p["path"] for p in problems if p.get("check") == "removed-code"}):
            before = changes.workspace.read_text(path)
            if before is not None:
                sections.append(f"## {path} before this run (restore what was dropped, merged with the new code)\n"
                                f"```\n{before[:12000]}\n```")
        # Also show the files that point at a problem file (settings.py for a missing wsgi.py).
        related = sorted({p["related"] for p in problems if p.get("related")} - set(files))
        return self._ask(request, sections, query=listing, focus_files=files + related, reader=changes.current,
                         files=current_files(changes))

    def _do_review(
        self, request: CodingRequest, board: Blackboard, subject: list[tuple[str, str, str]], *,
        limit: int = 6000, label: str = "Proposed changes",
    ) -> RoleOutput:
        """Review ``subject``: (action, path, content) triples."""
        blocks = []
        for action, path, content in subject:
            body = content if len(content) <= limit else content[:limit] + "\n... [truncated]"
            blocks.append(f"### {action} {path}\n```\n{body}\n```")
        sections = [f"## Team decisions\n{board.render()}", f"## {label}\n" + ("\n\n".join(blocks) or "(none)")]
        try:
            reply = self._ask(request, sections, query=request.task)
            output = self._output("review", reply)
            raw_findings = reply.get("findings") or []
        except LLMError as exc:
            output, raw_findings = self._failed("review", exc), []
        output.findings.extend(f for f in (_finding(self.role.id, r) for r in raw_findings) if f)

        files = [(path, content) for action, path, content in subject if action != "delete"]
        for tool in self._extensions("review"):
            try:
                tool_findings = tool(files)
            except Exception as exc:
                LOGGER.warning("review tool for %s failed: %s", self.role.id, exc)
                tool_findings = []
            output.findings.extend(f for f in (_finding(self.role.id, r) for r in tool_findings or []) if f)
        return output

    def _collect_files(self, phase: str, reply: dict[str, Any], changes: ChangeSet, work_item: str) -> RoleOutput:
        output = self._output(phase, reply)
        output.decisions += _str_list(reply.get("notes"))
        foreign: list[str] = []
        for raw in reply.get("files") or []:
            if not isinstance(raw, dict):
                continue
            action = str(raw.get("action") or "create").lower()
            if action not in ("create", "modify", "delete"):
                action = "create"
            content = raw.get("content") if isinstance(raw.get("content"), str) else ""
            try:
                change = changes.add(FileChange(
                    path=str(raw.get("path") or ""), action=action,  # type: ignore[arg-type]
                    content=_strip_fence(content), author_role=self.role.id, work_item_id=work_item,
                ))
            except WorkspaceError as exc:
                if " belongs to work item " in str(exc):
                    foreign.append(str(raw.get("path") or ""))
                else:
                    output.concerns.append(f"rejected file: {exc}")
                continue
            output.changes.append(change)
        if foreign:  # one line, not one per file
            output.concerns.append(f"rejected {len(foreign)} file(s) owned by other work items: {', '.join(foreign)}")
        return output

    def fix_own(self, request: CodingRequest, board: Blackboard, item: WorkItem, problems: list[dict[str, str]],
                changes: ChangeSet) -> RoleOutput:
        """Self-check: the builder fixes problems found in the files it just wrote. Ownership still applies:
        it can change its own work item's files (and unclaimed ones), not teammates'."""
        try:
            reply = self._repair_call(request, problems, changes, board)
        except LLMError as exc:
            return self._after(self._failed("self-check", exc), "repair")
        return self._after(self._collect_files("self-check", reply, changes, item.id), "repair")

    def plan_test_run(self, request: CodingRequest, changes: ChangeSet) -> tuple[list[dict[str, str]], RoleOutput]:
        """Commands that exercise the program the team wrote (run by core/testrun.py)."""
        entry_points = [p for p in changes.paths()
                        if p.endswith(".py") and "__main__" in (changes.current(p) or "")][:2]
        sections = [
            "## Project files written this run\n" + produced_interfaces(changes, exclude=set(), budget=6000),
            "## Entry points (full content below): " + (", ".join(entry_points) or "none found"),
        ]
        try:
            reply = self._ask(request, sections, query=request.task, focus_files=entry_points,
                              reader=changes.current, files=current_files(changes), schema_override=TEST_PLAN_SCHEMA,
                              instructions=TEST_PLAN_INSTRUCTIONS)
        except LLMError as exc:
            return [], self._failed("test-plan", exc)
        commands = [{"command": str(c.get("command", "")).strip(), "purpose": str(c.get("purpose", "")).strip()}
                    for c in reply.get("commands") or [] if isinstance(c, dict) and str(c.get("command", "")).strip()]
        output = self._output("test-plan", reply)
        output.decisions = [f"{c['command']}  ({c['purpose']})" for c in commands]
        return commands, output

    # ------------------------------------------------- public actions (+ hooks)
    def consult(self, request: CodingRequest, board: Blackboard) -> RoleOutput:
        return self._after(self._do_consult(request, board), "consult")

    def coordinate(self, request: CodingRequest, board: Blackboard, builders: list[RoleSpec],
                   changes: ChangeSet, elsewhere: list[RoleSpec] | None = None) -> RoleOutput:
        return self._after(self._do_coordinate(request, board, builders, changes, elsewhere), "coordinate")

    def build(self, request: CodingRequest, board: Blackboard, item: WorkItem, all_items: list[WorkItem],
              changes: ChangeSet) -> RoleOutput:
        return self._after(self._do_build(request, board, item, all_items, changes), "build")

    def repair(self, request: CodingRequest, problems: list[dict[str, str]], changes: ChangeSet,
               board: Blackboard) -> RoleOutput:
        return self._after(self._do_repair(request, problems, changes, board), "repair")

    def review(self, request: CodingRequest, board: Blackboard, subject: list[tuple[str, str, str]], *,
               limit: int = 6000, label: str = "Proposed changes") -> RoleOutput:
        return self._after(self._do_review(request, board, subject, limit=limit, label=label), "review")

    def answer(self, request: CodingRequest, history: list[dict[str, str]] | None = None,
               focus_files: list[str] | None = None) -> Answer:
        """Answer the question in ``request.task`` (chat). Proposes nothing; hooks do not apply."""
        sections = []
        if history:
            turns = [f"**{'User' if turn['role'] == 'user' else self.role.name}:** {turn['text']}"
                     for turn in history[-ASK_HISTORY_TURNS:]]
            sections.append("## Conversation so far\n" + "\n\n".join(turns))
        try:
            reply = self._ask(request, sections, query=request.task, focus_files=focus_files or None,
                              schema_override=ANSWER_SCHEMA, instructions=ASK_INSTRUCTIONS)
        except LLMError as exc:
            return Answer(role=self.role.id, answer="", error=str(exc), model=self.last_model,
                          model_source=self.last_model_source)
        return Answer(role=self.role.id, answer=str(reply.get("answer") or "").strip(),
                      files=_str_list(reply.get("files")), model=self.last_model,
                      model_source=self.last_model_source, tokens=dict(self.last_tokens))


def merge_parts(role: str, phase: str, parts: list[RoleOutput]) -> RoleOutput:
    """One output from several calls of the same specialist (a work item written file by file)."""
    merged = RoleOutput(role=role, phase=phase, summary=" ".join(p.summary for p in parts if p.summary))
    for part in parts:
        merged.decisions += part.decisions
        merged.concerns += part.concerns
        merged.changes += part.changes
        for key, value in part.tokens.items():
            merged.tokens[key] = merged.tokens.get(key, 0) + value
        if part.model:
            merged.model, merged.model_source = part.model, part.model_source
    failed = [p.error for p in parts if p.error]
    if failed and len(failed) == len(parts):
        merged.error = "; ".join(failed)[:600]
    else:
        merged.concerns += [f"failed: {e}" for e in failed]
    return merged


_FENCE = re.compile(r"^```[\w.+-]*\n(.*)\n```\s*$", re.DOTALL)


def _strip_fence(content: str) -> str:
    match = _FENCE.match(content.strip())
    text = match.group(1) if match else content
    return text if text.endswith("\n") or not text else text + "\n"
