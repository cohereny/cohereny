"""
api/v1/workflows.py

REST endpoints for workflow definitions and their graphs (CHY-82).

A workflow is a **directed graph**, not a DAG and not an ordered list: cycles
are allowed and every back edge carries an iteration limit (ADR-026). The
execution order follows from traversal, not from a position in a row.

Workflow-as-data is the product feature: workflows live in the database and
change at runtime without a deployment. A configuration file would move the
whole thing back into the release cycle.

A released workflow changes by a **new version** (CHY-291): `POST
/{id}/versions` copies the whole graph into a draft, the draft is edited like
any other — `POST /nodes`, `PUT /nodes/{id}`, `POST`/`DELETE /connections` —
and its activation retires the version before it (E9). The versions of one
workflow share `lineage_id`; `GET /{id}/versions` lists them and
`GET /{id}/compare/{other}` says what differs. A released graph is frozen in
the database, not only here (migration 052), and the audit entry of every
activation carries the SHA-256 of the definition that was validated.

The runner that executes these graphs is `contexts/orchestration/runner.py`
(ADR-028, CHY-127); its routes are the second half of this file.

Called by:
  - Clients building workflow structures (architects)

Dependencies:
  - api.deps · contexts.orchestration.service · core.db
"""
import functools
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field

from api.deps import CurrentUser, require_auth
from api.v1._responses import (
    FORBIDDEN,
    NOT_FOUND,
    REVIEW_DECISION,
    SELF_APPROVAL_HEADER,
    SIGN_IN_REQUIRED,
    UNPROCESSABLE,
)
from api.config import settings
from contexts.orchestration import service
from contexts.orchestration.errors import (
    DocumentTooLarge,
    NodeExecutionFailed,
    NodeTypeNotExecutable,
)
from contexts.orchestration.service import (
    RUN_INPUT,
    ExecutorRegistry,
    NodeContext,
    NodeResult,
)
from core import completion
from contexts.orchestration.schema import (
    ConnectionCreate,
    OversightDecision,
    NodeCreate,
    NodeUpdate,
    RunCancelRequest,
    RunDocumentsOut,
    RunNodesOut,
    RunResolvedOut,
    RunResolveRequest,
    SigningRequestCreate,
    SigningRequestOut,
    ValidationOut,
    WorkflowComparisonOut,
    WorkflowConnection,
    WorkflowCreate,
    WorkflowDefinition,
    WorkflowListOut,
    WorkflowNode,
    WorkflowRunOut,
    WorkflowRunStart,
    WorkflowStatusPut,
    WorkflowVersionCreate,
    WorkflowVersionsOut,
    # finding runs (CHY-286)
    RunFilter,
    RunListOut,
    RunStatus,
    # the readable report of a run (CHY-287)
    ReportFormat,
    RunReportOut,
)
from contexts.orchestration import report as report_page
from contexts.repository import service as repository
from contexts.repository.schema import ComposeRequest
from core.db import get_pool, get_system_pool
from core.cooldown import ModelCooldown
from core.redis import get_redis
from api.v1._redaction import mapping_keys, policy_or_shipped, redaction_policy_for
from api.v1._routing import route_for, router_config
from kernel import current_call
from kernel.audit import ACTION_ROUTING_FELL_BACK, target_ref, write_audit
from kernel.errors import InvalidIdentifiers, MalformedRedactionRule, ScopeNotFound
from kernel.redaction import Rule, identifiers_from, identifiers_in, merged
from router.config import RoutingConfigError
from router.errors import RoutingError

router = APIRouter()

# A graph may only be changed while its workflow is a draft, and activation is
# refused for a graph that does not validate. Both arrive as 409 — the caller
# is allowed to do this in principle, the state of the workflow is what
# refuses. The same reading as the block lifecycle (CHY-32).
_GRAPH_CONFLICT = {
    409: {"description": "The workflow is not a draft, or its graph does not "
                         "validate (CHY-82) — or, on activation, it counts as "
                         "high-risk and its scope keeps logs for less than six "
                         "months (AI Act Art. 26(6), CHY-266)."}
}

#: What a decision at a gate meets beyond the review rules, now that it may be
#: a signature (CHY-281, CHY-282). Its own 409: the graph conflict above says
#: nothing about a gate.
_GATE_CONFLICT = {
    409: {"description": "The run is not waiting at a gate, this person or area "
                         "has decided there already, the gate is below its "
                         "minimum (CHY-223) — or the decision is a signature "
                         "that cannot be given: content_sha256 is not the "
                         "checksum of the gate's input (CHY-282), or, in GxP "
                         "mode, the gate fixes no signature_meaning (CHY-281). "
                         "Outside GxP mode: a signing_request was sent, where "
                         "nothing is signed (CHY-280)."},
    422: {**UNPROCESSABLE[422],
          "description": "The request is incomplete — in GxP mode a decision "
                         "without content_sha256 (CHY-282), at a gate with areas "
                         "one without the area where several apply (CHY-180) — "
                         "or a field failed validation."},
}


#: What asking to sign meets beyond the review rules (CHY-280): the 409s of a
#: decision at the gate, and one more — a scope that is not in GxP mode.
_SIGNING_REQUEST_CONFLICT = {
    409: {"description": "The scope is not in GxP mode, so there is nothing to sign "
                         "(CHY-280) — or the run is not waiting at a gate, "
                         "content_sha256 is not the checksum of the gate's input "
                         "(CHY-282), or the gate fixes no signature_meaning (CHY-281)."},
}


@router.get("", response_model=WorkflowListOut)
async def list_workflows(
    scope_id: UUID | None = None,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowListOut:
    return await service.list_workflows(pool, actor, scope_id)


@router.post("", response_model=WorkflowDefinition, status_code=201, responses=FORBIDDEN)
async def create_workflow(
    body: WorkflowCreate,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowDefinition:
    return await service.create_workflow(pool, actor, body)


def get_placeholders(pool=Depends(get_pool)) -> service.Placeholders:
    """What a run's content is stored with (CHY-234): the scope's redaction
    rules, read where the repository may be read, and the keys that seal each
    run's mapping. Part of the engine, and on its own for a reason written at
    the review queue (api/v1/samples.py)."""
    return service.Placeholders(
        policy_for=functools.partial(policy_or_shipped, pool), keys=mapping_keys())


# Declared before /{workflow_id}: FastAPI tries routes in order, and that one
# would take "runs" for a workflow id and answer 422 (CHY-286).
class RunListParams(BaseModel):
    """The filters of the run list, as query parameters (CHY-286)."""

    status: list[RunStatus] = Field(
        default=[], max_length=10,
        description="One or more states; any of them matches. 'failed', 'rejected', "
                    "'cancelled' and 'expired' are the runs that did not end as planned.")
    workflow_id: UUID | None = Field(default=None, description="Runs of this workflow version.")
    started_by: UUID | None = Field(
        default=None,
        description="Runs this person started. Admin only, except for one's own id.")
    since: AwareDatetime | None = Field(
        default=None, description="Runs created at or after this instant (with time zone).")
    until: AwareDatetime | None = Field(
        default=None, description="Runs created before this instant (with time zone).")
    after: UUID | None = Field(
        default=None, description="Continue after this run: the id of the last item of "
                                  "the previous page.")
    limit: int = Field(default=50, ge=1, le=service.RUN_PAGE_MAX)


@router.get("/runs", response_model=RunListOut, responses=FORBIDDEN)
async def list_runs(
    params: Annotated[RunListParams, Query()],
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> RunListOut:
    """Runs the caller may see, newest first — without their content.

    The same people see a run here as by its id (CHY-92). Open a run for its
    input and result; read its history at GET /v1/audit-log?target=workflow_run:{id}.
    """
    if params.since is not None and params.until is not None and params.since >= params.until:
        raise HTTPException(status_code=422, detail="since must lie before until.")
    filters = RunFilter(statuses=tuple(params.status), workflow_id=params.workflow_id,
                        started_by=params.started_by, since=params.since, until=params.until)
    return await service.list_runs(pool, actor, filters, after=params.after, limit=params.limit)


@router.get("/{workflow_id}", response_model=WorkflowDefinition, responses=NOT_FOUND)
async def get_workflow(
    workflow_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowDefinition:
    """The definition without its graph — see `/graph` for nodes and edges.

    Kept apart so a listing of ten workflows does not load ten graphs.
    """
    return await service.get_workflow(pool, actor, workflow_id)


@router.get("/{workflow_id}/versions", response_model=WorkflowVersionsOut, responses=NOT_FOUND)
async def list_versions(
    workflow_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowVersionsOut:
    """Every version of the workflow this version belongs to, oldest first.

    Without graphs — `/graph` on each. Any version's id leads to the whole line.
    """
    return await service.list_versions(pool, actor, workflow_id)


_VERSION_CONFLICT = {
    409: {"description": "The source is a draft (edit it instead), or the line already "
                         "has a draft — one change at a time per workflow (CHY-291)."}
}


@router.post(
    "/{workflow_id}/versions",
    response_model=WorkflowDefinition,
    status_code=201,
    responses={**FORBIDDEN, **NOT_FOUND, **_VERSION_CONFLICT},
)
async def create_version(
    workflow_id: UUID,
    body: WorkflowVersionCreate | None = None,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowDefinition:
    """A new version of a released workflow: its whole graph, copied into a draft.

    The answer is the draft with its nodes and edges — new ids, the same refs.
    Edit it as any draft; activating it retires the version that is active now,
    in the same transaction (E9). Runs that are under way stay on the version
    they started on.

    The optional `reason` goes into the audit entry `workflow.version_created`,
    which is where change control reads why a version exists. It is refused
    with 422 where the shipped redaction rules find an identifier in it.
    """
    return await service.create_version(pool, actor, workflow_id,
                                        body or WorkflowVersionCreate())


_COMPARED_NOT_FOUND = {
    404: {"description": "The workflow in the path, or the one to compare with, "
                         "does not exist — the body says which."}
}


@router.get(
    "/{workflow_id}/compare/{other_workflow_id}",
    response_model=WorkflowComparisonOut,
    responses=_COMPARED_NOT_FOUND,
)
async def compare_workflows(
    workflow_id: UUID,
    other_workflow_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowComparisonOut:
    """What differs between two versions, node by node and edge by edge.

    Matched by `node_ref`, not by id — a copy has new ids and the same refs.
    `identical` compares the two digests that `workflow.activated` carries, so
    "identical here" and "the same digest in the audit log" are one statement.
    """
    return await service.compare_versions(pool, actor, workflow_id, other_workflow_id)


@router.put(
    "/{workflow_id}",
    response_model=WorkflowDefinition,
    responses={**FORBIDDEN, **NOT_FOUND, **_GRAPH_CONFLICT},
)
async def set_workflow_status(
    workflow_id: UUID,
    body: WorkflowStatusPut,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowDefinition:
    """Release or retire a workflow.

    Only the status. Changing the name or the scope of a released workflow is a
    new version, not an edit — the same rule context blocks follow.

    Activating an invalid graph answers **409** with every violation, not just
    the first: fixing a graph one round trip at a time is how a validator
    becomes something people route around.

    Back to `draft` only from `draft`: a released or retired workflow answers
    **409**, because in draft its graph could change underneath its runs.

    Activating is a person's release: a technical account answers **403**
    everywhere. In a scope in GxP mode a second person releases (CHY-338):
    whoever created the version or changed its graph as a draft, and every
    `admin`, answers **403**. Outside GxP mode `workflow.activated` marks an
    author's own release `self_approved`.
    """
    return await service.set_workflow_status(pool, actor, workflow_id, body,
                                             limits=document_limits())


@router.get("/{workflow_id}/graph", response_model=WorkflowDefinition, responses=NOT_FOUND)
async def get_graph(
    workflow_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowDefinition:
    return await service.get_graph(pool, actor, workflow_id)


@router.post(
    "/{workflow_id}/validate",
    response_model=ValidationOut,
    responses=NOT_FOUND,
)
async def validate_workflow(
    workflow_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> ValidationOut:
    """A dry run: what activation would refuse, without activating anything.

    Answers 200 with `valid: false` rather than an error status. A validation
    that ran successfully and found problems *succeeded* — reporting it as 4xx
    would conflate "your request was wrong" with "your workflow is".
    """
    return await service.validate_workflow(pool, actor, workflow_id,
                                           limits=document_limits())


@router.post(
    "/{workflow_id}/nodes",
    response_model=WorkflowNode,
    status_code=201,
    responses={**FORBIDDEN, **NOT_FOUND, **_GRAPH_CONFLICT},
)
async def add_node(
    workflow_id: UUID,
    body: NodeCreate,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowNode:
    return await service.add_node(pool, actor, workflow_id, body)


@router.put(
    "/{workflow_id}/nodes/{node_id}",
    response_model=WorkflowNode,
    responses={**FORBIDDEN, **NOT_FOUND, **_GRAPH_CONFLICT},
)
async def update_node(
    workflow_id: UUID,
    node_id: UUID,
    body: NodeUpdate,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowNode:
    """Replace a node of a draft, its ref excepted (CHY-291).

    The body is the whole node as it should be from now on — a field left out
    goes back to its default. Draft only: a released graph changes by a new
    version. Audited as `workflow.node_changed` with the fields that differ.
    """
    return await service.update_node(pool, actor, workflow_id, node_id, body)


@router.delete(
    "/{workflow_id}/nodes/{node_id}",
    status_code=204,
    responses={**FORBIDDEN, **NOT_FOUND, **_GRAPH_CONFLICT},
)
async def delete_node(
    workflow_id: UUID,
    node_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> None:
    """Remove a node of a draft, with every edge into or out of it (CHY-291).

    Draft only: a released graph is frozen, and changes by a new version. A
    draft that loses its gate this way is refused at activation, not here —
    rebuilding is free while nothing runs. Audited as `workflow.node_removed`
    with the node's ref and type and the removed edges by their ends' refs.
    """
    await service.remove_node(pool, actor, workflow_id, node_id)


@router.post(
    "/{workflow_id}/connections",
    response_model=WorkflowConnection,
    status_code=201,
    responses={**FORBIDDEN, **NOT_FOUND, **_GRAPH_CONFLICT},
)
async def add_connection(
    workflow_id: UUID,
    body: ConnectionCreate,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowConnection:
    """Edges name their endpoints by `node_ref`, not by id.

    A client that has just posted two nodes knows the refs it chose; making it
    keep the returned ids to draw an edge between them is bookkeeping the
    server can do.
    """
    return await service.add_connection(pool, actor, workflow_id, body)


@router.delete(
    "/{workflow_id}/connections/{connection_id}",
    status_code=204,
    responses={**FORBIDDEN, **NOT_FOUND, **_GRAPH_CONFLICT},
)
async def delete_connection(
    workflow_id: UUID,
    connection_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> None:
    await service.remove_connection(pool, actor, workflow_id, connection_id)


# ── running a workflow (CHY-127, CHY-129) ─────────────────────────────────────
#
# The registry is built here and not in the context. Contexts do not import one
# another (ADR-030), so whoever wires them together has to sit above all of
# them — and that is the composition root, which is this file.


def _compose_for(pool, redis):
    """Build the `context_compose` executor for this request.

    A closure rather than a module-level function, because composing needs a
    pool and a Redis client and `NodeContext` deliberately carries neither. A
    node context that held connections would make every executor a place where
    someone can open a transaction, and the runner would stop being testable
    without a database.
    """

    async def _compose(ctx: NodeContext) -> NodeResult:
        """Execute a `context_compose` node.

        `compose_context` has lived below the transport since CHY-105, so this
        does not reimplement composition — it translates a node into a request.
        It sits here and not in `contexts/orchestration` because one context may
        not import another (ADR-030); the composition root may know both.

        **The scope comes from the workflow definition**, and a node cannot
        override it from its own config. A node that could choose its own scope
        could reach context it was never approved for, and it would do so
        without leaving anything a reviewer would notice.

        **Which block types are asked for comes from `context_requirements`**,
        a typed column since CHY-134 — not from `config`, where it was one key
        among five that nothing validated. Absent means "everything this scope
        makes available", which is the ordinary case; the empty list is
        unstorable, because the store would read it as exactly that and the
        author meant the opposite.
        """
        if ctx.scope_id is None:
            reason = (
                f"Node {ctx.node_ref} cannot compose: its workflow has no "
                f"scope. Composition is defined as 'what this scope makes "
                f"available', so there is nothing to assemble — and an empty "
                f"context would reach a model looking exactly like a real one."
            )
            raise NodeTypeNotExecutable(ctx.node_type, ctx.node_ref, reason=reason)

        composed = await repository.compose_context(
            pool, redis,
            ComposeRequest(
                scope_id=ctx.scope_id,
                # Part of the cache key, and not optional in practice:
                # `node_ref` is unique only per workflow, so without this two
                # workflows that both name a node `compose` would share an
                # entry and each would get the other's context (CHY-133).
                workflow_id=ctx.workflow_id,
                node_ref=ctx.node_ref,
                # No model: `config["model"]` is gone (CHY-145), and a compose
                # node does not know which model its output will reach — that
                # is resolved later, by the llm_call downstream. Harmless while
                # composition does not shape content by model; the day it
                # does, compose has to learn the chain first (ADR-010).
                model_id=None,
                block_types=(ctx.context_requirements.block_types
                             if ctx.context_requirements else None),
                # A prompt per step (CHY-178): only blocks with these tags.
                tags=(ctx.context_requirements.tags
                      if ctx.context_requirements else None),
            ),
        )
        return NodeResult(output={
            "prompt": composed.as_prompt(),
            # Not decoration: these two say *what* the composition contained,
            # which is what makes the run reproducible. A record naming only
            # the result is ADR-032 with the sign flipped — it looks complete
            # and cannot be checked.
            "block_versions": composed.block_versions,
            "scope_generations": composed.scope_generations,
            "cache_hit": composed.cache_hit,
        })

    return _compose


def _identifiers_for(ctx: NodeContext) -> dict[str, tuple[str, ...]]:
    """What the run asks to be searched for at this model call.

    Since CHY-234 every value of the run's mapping: listed by the caller at the
    start or found since, each is looked for as itself (kernel.redaction.
    identifiers_in). The list is no longer in the stored input.

    A run started before migration 036 has no mapping and still carries its
    list in its input (CHY-63), so it is read from there. From the run input,
    not from the node's mapping: a name the caller listed once has to be
    replaced at every model call of the run, not only at the nodes whose
    `input_mapping` someone remembered to extend.

    Checked again although `WorkflowRunStart` checks it: this is the last point
    before the data leaves, and a run will not always enter through the API --
    a sub-workflow's run gets its input from a node. A malformed list fails the
    node rather than letting the data out unredacted.
    """
    if ctx.run_mapping is not None:
        return identifiers_in(ctx.run_mapping)
    run_input = ctx.input_data.get(RUN_INPUT)
    named = run_input.get("identifiers_to_redact") if isinstance(run_input, Mapping) else None
    try:
        return identifiers_from(named)
    except InvalidIdentifiers as exc:
        raise NodeExecutionFailed(
            ctx.node_ref, f"identifiers_to_redact in the run input: {exc}"
        ) from exc


async def _with_scope_rules(
    pool, ctx: NodeContext, named: dict[str, tuple[str, ...]]
) -> tuple[tuple[Rule, ...], dict[str, tuple[str, ...]]]:
    """The scope's redaction rules, and the run's list merged with its texts.

    The same reading `/v1/complete` makes (CHY-63 part 2). A rule that cannot
    be read fails the node: the call is not made without it.
    """
    try:
        policy = await redaction_policy_for(pool, ctx.scope_id)
    except (MalformedRedactionRule, ScopeNotFound) as exc:
        raise NodeExecutionFailed(
            ctx.node_ref, f"redaction rules of scope {ctx.scope_id}: {exc}"
        ) from exc
    return policy.rules, merged(policy.identifiers, named)


def _as_prompt(value: Any) -> str:
    """A prompt as the model reads it (CHY-178).

    Text stays text. An object — several upstream values mapped into one prompt
    by dotted targets — becomes sections: a heading per key, text as it came,
    anything else as indented JSON. A document's text keeps its fence this way;
    inside a JSON string its markers and line breaks would be escaped. The
    instruction comes from the composed system message, the data from here.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return "\n\n".join(
            f"## {key}\n{item if isinstance(item, str) else _json_text(item)}"
            for key, item in value.items())
    return _json_text(value)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _call_model_for(pool, redis=None):
    """Build the `llm_call` executor for this request.

    A closure for the reason `_compose_for` is one: resolving a model reads the
    routing rules of the scope tree, which takes a pool, and `NodeContext`
    deliberately carries none. The stage's Redis comes along for the cooldown
    of models that keep answering 429 (CHY-159); without one, none is kept.
    """
    cooldown = ModelCooldown(redis) if redis is not None else None

    async def _call_model(ctx: NodeContext) -> NodeResult:
        """Execute an `llm_call` node.

        **The model is resolved, not named** (CHY-145). By the node's
        `task_type`, from the routing rules of the workflow's scope, exactly
        as `/v1/complete` does it — one decision, one path. Until CHY-145 the
        node read `config["model"]`, which skipped approval, scope
        inheritance, the privacy ratchet and the fallback chain: a run could
        reach a model never released for its scope.

        **The call goes through the chain.** When the first candidate refuses
        with 429 or 5xx the next one answers (ADR-035), and the fallback is
        written to the audit with the run and the node that fell back.

        **Failures end the run, they do not escape it.** No rule for the task
        type, a scope that is gone, a model that refused: each becomes
        `NodeExecutionFailed`, which the runner records. Before CHY-145 a
        `ModelRefused` passed through the runner and left the run at `running`.

        **The prompt comes from the node's config or its input** (CHY-131), and
        an empty one is refused before the request is built.

        **So does the system message** (CHY-189). Until then it came from the
        config only, so a node could hand the model the composed context or the
        run's input, never both: `{"system": "compose.prompt", "prompt":
        "run.message"}` now gives the context as instructions and the input as
        the request — the split `/v1/complete` makes (system = composition,
        user = prompt). The config wins where both are set, as for the prompt.

        **A node with an output schema asks for JSON** (CHY-175). Only the
        asking happens here; whether the answer matches is checked by the
        service after this returns, so no executor can skip it.
        """
        if ctx.scope_id is None:
            reason = (
                f"Node {ctx.node_ref} cannot be routed: its workflow has no "
                f"scope, and which model serves a task type is decided per "
                f"scope (ADR-038). There is no deployment-wide default."
            )
            raise NodeTypeNotExecutable(ctx.node_type, ctx.node_ref, reason=reason)
        if not ctx.task_type:
            # Unreachable through the API — migration 023 refuses an llm_call
            # without one. Checked anyway: routing by an empty task type would
            # ask the rules for a decision nobody made.
            reason = f"Node {ctx.node_ref} has no task_type to be routed by."
            raise NodeTypeNotExecutable(ctx.node_type, ctx.node_ref, reason=reason)

        prompt = _as_prompt(ctx.config.get("prompt") or ctx.input_data.get("prompt", ""))
        if not prompt:
            reason = (
                f"Node {ctx.node_ref} has no prompt. Neither its config nor its "
                f"input carries one — an upstream context_compose reaches it "
                f"through an input_mapping such as "
                f'{{"prompt": "<compose-node>.prompt"}}, and without that mapping '
                f"nothing connects the two."
            )
            raise NodeTypeNotExecutable(ctx.node_type, ctx.node_ref, reason=reason)
        identifiers = _identifiers_for(ctx)

        try:
            rule = await route_for(pool, router_config, ctx.scope_id, ctx.task_type)
        except (RoutingError, RoutingConfigError, ScopeNotFound) as exc:
            raise NodeExecutionFailed(
                ctx.node_ref,
                f"no model for task type {ctx.task_type!r} in scope "
                f"{ctx.scope_id}: {exc}",
            ) from exc
        candidates = rule.candidates
        redaction_rules, identifiers = await _with_scope_rules(pool, ctx, identifiers)

        try:
            result = await completion.complete_with_fallback(
                completion.CompletionRequest(
                    prompt=prompt,
                    model=candidates[0],
                    system=ctx.config.get("system") or ctx.input_data.get("system", ""),
                    task_type=ctx.task_type,
                    actor_id=ctx.actor_id,
                    scope_id=ctx.scope_id,
                    # A node has no field of its own for this: the rule's limit
                    # is the one a run gets (CHY-166).
                    max_tokens=rule.max_tokens,
                    # With an output schema the gateway is asked for JSON; the
                    # service checks the answer against the schema (CHY-175).
                    json_object=ctx.output_schema is not None,
                    identifiers_to_redact=identifiers,
                    redaction_rules=redaction_rules,
                    # Set for a run that keeps its placeholders (CHY-234): the
                    # answer comes back with them, checked, and the mapping
                    # with whatever the answer added.
                    run_mapping=ctx.run_mapping,
                ),
                candidates,
                base_url=settings.litellm_base_url,
                api_key=settings.litellm_api_key,
                cooldown=cooldown,
            )
        except completion.CompletionError as exc:
            # The run keeps the generic text and the request's id; what the
            # gateway said is in the application log under that id (CHY-97).
            raise NodeExecutionFailed(
                ctx.node_ref,
                current_call.with_reference(
                    f"no candidate for task type {ctx.task_type!r} answered "
                    f"({', '.join(candidates)}): {exc}"
                ),
            ) from exc

        if result.model_used != candidates[0]:
            # The same record /v1/complete writes, plus where it happened. A
            # fallback inside a run is otherwise visible only as a model name
            # in node_executions that differs from nothing — the chain that
            # explains it is not stored anywhere else.
            await write_audit(
                pool,
                action=ACTION_ROUTING_FELL_BACK,
                actor_id=ctx.actor_id,
                target=target_ref("workflow_run", ctx.run_id),
                payload={
                    "workflow_id": str(ctx.workflow_id),
                    "node_ref": ctx.node_ref,
                    "iteration": ctx.iteration,
                    "task_type": ctx.task_type,
                    "chosen": candidates[0],
                    "answered": result.model_used,
                    "attempts": [
                        {"model": a.model, "outcome": a.outcome, "detail": a.detail[:200]}
                        for a in result.attempts
                    ],
                },
            )

        # The counts go into node_executions with the answer: which step had
        # identifiers replaced, and whether the model gave every placeholder
        # back, is answerable per node and pass (CHY-63). Counts, never values.
        return NodeResult(
            output={
                "content": result.content,
                "trace_id": result.trace_id,
                "redactions": dict(result.redactions),
                "unresolved_placeholders": result.unresolved_placeholders,
            },
            model_used=result.model_used,
            run_mapping=result.run_mapping,
        )

    return _call_model


def get_executors(
    pool=Depends(get_pool), redis=Depends(get_redis)
) -> ExecutorRegistry:
    """What this deployment can actually execute.

    A dependency rather than a module constant so a test can substitute one —
    and since CHY-133 it needs one, because composing takes a pool and a Redis
    client that only the request scope has.

    Two of the three mandatory node types are here. `human_review` needs no
    executor at all: it is a wait state of the state machine, not work (ADR-028).

    `tool_call` stays absent, and that refusal is honest rather than pending —
    nothing anywhere defines what a tool call is. A stub would let a run reach
    `complete` without doing the work, which is indistinguishable from success.
    """
    return ExecutorRegistry({
        "llm_call": _call_model_for(pool, redis),
        "context_compose": _compose_for(pool, redis),
    })


def get_engine(
    executors: ExecutorRegistry = Depends(get_executors),
    system_pool=Depends(get_system_pool),
    placeholders: service.Placeholders = Depends(get_placeholders),
) -> service.Engine:
    """The executors and the system pool the engine advances runs in (CHY-92).

    Only the two routes that start or decide a run take it, and only after the
    service has checked, in the caller's own context, that they may.

    With them the placeholders (CHY-234): the scope's redaction rules, read
    where the repository may be read, and the keys that seal each run's mapping.
    """
    return service.Engine(registry=executors, pool=system_pool, placeholders=placeholders)


@router.post(
    "/{workflow_id}/runs",
    response_model=WorkflowRunOut,
    status_code=201,
    responses={**FORBIDDEN, **NOT_FOUND, **_GRAPH_CONFLICT},
)
async def start_run(
    workflow_id: UUID,
    body: WorkflowRunStart,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
    engine: service.Engine = Depends(get_engine),
) -> WorkflowRunOut:
    """Start a run and push it as far as it goes in one call.

    Not "queue a run and answer 202". The run is advanced synchronously until
    it finishes, fails, or reaches a gate, and the response says which. A
    caller that has to poll to learn that its workflow was invalid learns it
    later and from a different endpoint.

    Only an **active** workflow can be run. A draft has not passed the
    validator, and the validator is what guarantees the mandatory nodes and a
    limit on every back edge (ADR-004, CHY-82).

    A workflow with **`document` nodes** answers `awaiting_documents`: nothing
    has run yet. Its documents are uploaded one by one
    (`PUT /runs/{run_id}/documents/{name}`), and the last one starts the run
    (ADR-049).
    """
    advance = await service.start_workflow_run(pool, actor, workflow_id, body, engine=engine)
    return advance.run


@router.get("/runs/{run_id}", response_model=WorkflowRunOut, responses=NOT_FOUND)
async def get_run(
    run_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> WorkflowRunOut:
    return await service.get_run(pool, actor, run_id)


@router.get("/runs/{run_id}/nodes", response_model=RunNodesOut, responses=NOT_FOUND)
async def get_run_nodes(
    run_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> RunNodesOut:
    """What each node of the run produced, in the order it ran (CHY-229).

    Read this before deciding at a `human_review` gate: the decision is about
    the output of the nodes before it — for an `llm_call` the model's answer
    under `output.content`.
    """
    return await service.run_nodes(pool, actor, run_id)


#: The report page needs nothing from anywhere: no script, no image, no font,
#: no form. Its own inline style sheet is all it uses. A second line behind the
#: escaping in contexts/orchestration/report.py — a model's answer in the page
#: cannot run even if one were missed.
REPORT_PAGE_POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


@router.get(
    "/runs/{run_id}/report",
    response_model=RunReportOut,
    responses={
        200: {
            "content": {
                "text/html": {"schema": {"type": "string"}},
                "text/markdown": {"schema": {"type": "string"}},
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
            },
            "description": "The report. JSON by default — the record. format=html: one page to "
                           "read and print; md: Markdown text; pdf: an A4 document with its "
                           "fonts embedded. The readable forms carry lines to sign on paper "
                           "where the run is sealed and unchanged.",
        },
        **FORBIDDEN, **NOT_FOUND, **UNPROCESSABLE,
    },
)
async def get_run_report(
    run_id: UUID,
    report_format: ReportFormat = Query(
        "json", alias="format", description="json (default), html, md or pdf."),
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> RunReportOut | Response:
    """A run as one record to read, print and sign (CHY-287). `reviewer`; recorded.

    JSON by default; `format=html`, `md` or `pdf` for a readable copy.

    The run, every step with its model, block versions and output, the
    decisions at its gates as signatures, its audit trail with people by name,
    and what its seal says now: unchanged since the run ended, its content
    cleared at the end of its period, or changed — the same judgement as
    `cc verify`. The seal's two checksums name the record for a signature on
    paper. Values appear with the run's placeholders, as stored and as signed.

    Every retrieval is recorded as `workflow.run_report_exported`, the last
    entry of the report's own trail. A run the caller does not see answers 404.
    """
    built = await service.run_report(pool, actor, run_id, report_format=report_format)
    if report_format == "json":
        return built
    content, media_type = report_page.render(built, report_format)
    return Response(
        content=content, media_type=media_type,
        # Every form gets the policy: a browser shown the Markdown or the PDF
        # inline has nothing to load or run from them either.
        headers={"Content-Security-Policy": REPORT_PAGE_POLICY,
                 "Content-Disposition": f'inline; filename="run-{run_id}.{report_format}"'},
    )


_PURGED = {
    410: {"description": "The run's content was cleared at the end of its period "
                         "(CHY-17); there is nothing left to resolve."}
}


@router.post(
    "/runs/{run_id}/resolve",
    response_model=RunResolvedOut,
    responses={**FORBIDDEN, **NOT_FOUND, **_PURGED},
)
async def resolve_run(
    run_id: UUID,
    body: RunResolveRequest | None = None,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> RunResolvedOut:
    """The run's input and its steps' outputs with the values, not the placeholders.

    A run is stored with placeholders (CHY-234). Whoever started it, and from
    `reviewer` up whoever sees it, may have the values put back — to check at a
    gate that the right person is meant. Every call is audited as
    `workflow.run_content_resolved`: who, which run, which steps, never a value.
    A POST because it is a deliberate act with a record, not a view a link or a
    prefetch may trigger.
    """
    return await service.resolve_run(
        pool, actor, run_id, body or RunResolveRequest(), keys=mapping_keys())


_FINISHED = {
    409: {"description": "The run is already over — complete, failed, rejected "
                         "or cancelled. See CHY-200."}
}


@router.post(
    "/runs/{run_id}/cancel",
    response_model=WorkflowRunOut,
    responses={**FORBIDDEN, **NOT_FOUND, **_FINISHED},
)
async def cancel_run(
    run_id: UUID,
    body: RunCancelRequest | None = None,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
    engine: service.Engine = Depends(get_engine),
) -> WorkflowRunOut:
    """Stop a run that has not finished (EU AI Act Art. 14(4)(e)).

    For whoever started the run, and from `reviewer` up for whoever sees it.
    The run and the node it stopped at — the gate it waits at, or the node in
    flight — end as **`cancelled`**: neither a failure nor a rejection, and
    nothing is recorded as a decision at the gate. A node that is still working
    finishes, and its result is dropped.

    The reason is optional and stored with the run's placeholders. Who stopped
    the run, and when, is audited as `workflow.run_cancelled` either way.
    """
    return await service.cancel_run(
        pool, actor, run_id, body or RunCancelRequest(), engine=engine)


# ── documents of a run (CHY-174, ADR-049) ─────────────────────────────────────

def document_limits() -> service.DocumentLimits:
    """The installation's ceiling for one document, from the configuration.

    A dependency of the transport because the configuration is: the context
    may not import it (ADR-030), so it is handed in like the mapping keys.
    """
    return service.DocumentLimits(max_bytes=settings.document_max_bytes,
                                  max_pages=settings.document_max_pages)


#: The upload takes the file as the body, typed by Content-Type — no multipart,
#: no JSON around it (ADR-049). Declared here because the route reads the raw
#: body and FastAPI would otherwise publish no request body at all.
_DOCUMENT_BODY = {
    "requestBody": {
        "required": True,
        "content": {media_type: {"schema": {"type": "string", "format": "binary"}}
                    for media_type in ("application/pdf", "text/plain")},
    }
}

_DOCUMENT_REFUSED = {
    409: {"description": "The run no longer waits for documents, or this one "
                         "has arrived before (ADR-049)."},
    410: {"description": "The run's content was cleared at the end of its period."},
    413: {"description": "Larger than the node's limit or the installation's."},
    415: {"description": "Not application/pdf or text/plain."},
    422: {"description": "Too many pages, no text layer, encrypted, not parseable "
                         "or not UTF-8 text."},
}

#: Lower case, digits, underscores — as migration 041 holds `document_name`.
_DOCUMENT_NAME = Path(pattern=r"^[a-z][a-z0-9_]{0,62}$")


async def _body_up_to(request: Request, limit: int) -> bytes:
    """The request body, read no further than `limit` bytes.

    A declared Content-Length above the limit is refused before a byte is
    read; a body that keeps coming past it is cut off there. Either way the
    service never holds more than the installation allows.
    """
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise DocumentTooLarge(limit, installation_limit=limit, size=int(declared))
    received = bytearray()
    async for chunk in request.stream():
        received += chunk
        if len(received) > limit:
            raise DocumentTooLarge(limit, installation_limit=limit)
    return bytes(received)


@router.get(
    "/runs/{run_id}/documents",
    response_model=RunDocumentsOut,
    responses=NOT_FOUND,
)
async def get_run_documents(
    run_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> RunDocumentsOut:
    """Which documents the run expects, and what arrived for each (ADR-049).

    Without their text. A run whose workflow has `document` nodes waits as
    `awaiting_documents` until every one has arrived; this says which are
    still missing.
    """
    return await service.run_documents(pool, actor, run_id)


async def _document_upload(request: Request, run_id: UUID,
                           name: str = _DOCUMENT_NAME) -> service.DocumentUpload:
    """The upload as one thing: which run, which document, which bytes and type.

    A dependency, so the route below names the upload once instead of four
    path, body and header details.

    The body of a caller who is not signed in is never read. What ensures it is
    the router's surface gate (`require_surface`, api/v1/router.py): it checks
    the token before any dependency of the route runs. The route asks for the
    sign-in before the upload as well, but that order is the second line, not
    the first — swapping it changes nothing, as the counter-probe showed.
    """
    return service.DocumentUpload(
        run_id=run_id, name=name,
        data=await _body_up_to(request, settings.document_max_bytes),
        content_type=request.headers.get("content-type"),
    )


@router.put(
    "/runs/{run_id}/documents/{name}",
    response_model=RunDocumentsOut,
    responses={**FORBIDDEN, **NOT_FOUND, **_DOCUMENT_REFUSED},
    openapi_extra=_DOCUMENT_BODY,
)
async def upload_document(
    actor: CurrentUser = Depends(require_auth),
    upload: service.DocumentUpload = Depends(_document_upload),
    pool=Depends(get_pool),
    engine: service.Engine = Depends(get_engine),
) -> RunDocumentsOut:
    """Upload one document of a run; the last one starts the run (ADR-049).

    The file is the body, its type the `Content-Type`: `application/pdf` or
    `text/plain`, e.g. `curl -T statement.pdf -H 'Content-Type: application/pdf'`.

    **Only whoever started the run**, only while it is `awaiting_documents`,
    only a name its workflow has a `document` node for, and each name once.
    There is no upload token: the run is the binding.

    A PDF is read to text here — one without a text layer is refused, there is
    no text recognition —, the text is scanned for instruction-shaped content
    and stored with the run's placeholders. The file is not kept. The scan's
    findings, counted by kind and rule, are in the answer and in the audit
    entry `workflow.run_document_received`; they do not stop the run.

    With the last document the run starts in this call, and the status in the
    answer is where it got to: `awaiting_oversight`, `complete`, `failed`.
    """
    return await service.receive_document(pool, actor, upload, engine=engine,
                                          limits=document_limits())


#: What the `Cohereny-Notice` header says when the starter approved their own
#: run (CHY-275, E4). ASCII: a header value.
GATE_SELF_APPROVAL_NOTICE = (
    "self-approved gate decision: the person who started this run approved its "
    "result, nobody second reviewed it (see SECURITY.md)"
)


@dataclass(frozen=True)
class GateAccess:
    """The two views of a run a decision at its gate needs (CHY-92).

    The caller's pool, in which the person is checked in their own context,
    and the engine with the system pool, which continues the run afterwards.
    One dependency: the two travel together into `record_oversight` and
    nowhere else, and the route has the response to carry as well.
    """

    caller_pool: object
    engine: service.Engine


def get_gate_access(pool=Depends(get_pool),
                    engine: service.Engine = Depends(get_engine)) -> GateAccess:
    return GateAccess(caller_pool=pool, engine=engine)


@router.post(
    "/runs/{run_id}/signing-requests",
    response_model=SigningRequestOut,
    status_code=201,
    responses={**NOT_FOUND, **_SIGNING_REQUEST_CONFLICT, **REVIEW_DECISION},
)
async def request_signature(
    run_id: UUID,
    body: SigningRequestCreate,
    actor: CurrentUser = Depends(require_auth),
    pool=Depends(get_pool),
) -> SigningRequestOut:
    """Ask to sign one decision at the gate a run waits at — in GxP mode (CHY-280).

    In GxP mode every decision at a gate is an electronic signature, and every
    signature needs a sign-in of its own at the identity provider: one made
    for that decision, not the one the session began with (REQ-GATE-006). The
    order is how this service knows:

    1. Ask to sign here, naming the decision and the gate's `input_sha256`.
    2. Sign in again at the identity provider with `prompt=login` (and
       `max_age=0`), within `expires_at`.
    3. Send the decision to `POST /runs/{run_id}/oversight` with the new token
       and this request's `id` as `signing_request`. It counts only if the
       token's `auth_time` is at or after `requested_at`; each request and
       each sign-in signs once.

    Refused before the sign-in, so nobody signs in to be turned away: what the
    decision itself would refuse — role, technical account, starter and admin
    in GxP mode, the checksum, a gate without a meaning, a token without the
    full name. Outside GxP mode there is nothing to sign: 409.

    Audited as `workflow.signing_requested`.
    """
    return await service.request_signature(pool, actor, run_id, body)


@router.post(
    "/runs/{run_id}/oversight",
    response_model=WorkflowRunOut,
    responses={**NOT_FOUND, **_GATE_CONFLICT, **REVIEW_DECISION, **SIGN_IN_REQUIRED},
)
async def decide_oversight(
    run_id: UUID,
    body: OversightDecision,
    response: Response,
    actor: CurrentUser = Depends(require_auth),
    access: GateAccess = Depends(get_gate_access),
) -> WorkflowRunOut:
    """A human decides at the gate, and the run continues — or stops for good.

    Requires `reviewer`, and the decision is audited with the actor. An Art. 14
    record that cannot say who approved is not a record.

    A rejection ends the run as **`rejected`**, not `failed`. Nothing went
    wrong: a person looked and said no. Conflating the two would make a
    governance decision appear as an incident in every report that counts
    failures (CHY-83).

    There is no `approve` on timeout anywhere in this API, and that absence is
    a rule rather than an omission: a gate that approves on silence is not a
    gate (ADR-004). What happens when nobody decides is configured on the node
    as `reject` or `escalate`.

    Whoever started the run is too close to its result (CHY-275). Where the
    workflow's scope is in GxP mode they are refused, and so is an `admin`
    (CHY-284); elsewhere an approval by the starter is accepted, audited as
    `self_approved` and answered with the `Cohereny-Notice` header.

    Where the scope is in GxP mode the decision is an electronic signature
    (CHY-281, CHY-282): it names the input it signs with `content_sha256`, the
    gate fixes its meaning, and the token carries the signer's full name in
    the `name` claim. Every decision is bound to the checksum of the gate's
    input; `GET /runs/{run_id}/nodes` shows each one with its state, and one
    whose input has changed since as unsigned.

    And in GxP mode every signature has a sign-in of its own (CHY-280): the
    decision names a `signing_request` (`POST /runs/{run_id}/signing-requests`)
    and comes with a token from a sign-in after it. Otherwise 401
    `insufficient_user_authentication` (RFC 9470), with the reason in
    `shortfall`; a renewed token does not help, a new sign-in does.
    """
    advance = await service.record_oversight(access.caller_pool, actor, run_id, body,
                                             engine=access.engine)
    if advance.self_approved:
        response.headers[SELF_APPROVAL_HEADER] = GATE_SELF_APPROVAL_NOTICE
    return advance.run
