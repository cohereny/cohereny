# Workflows

A workflow is a graph of steps stored in Cohereny — not code, not a deployment. It
belongs to a scope, composes that scope's context, has models do the work by task type
and stops wherever a person has to decide. Every step it takes is recorded.

The quickstart's workflow *Draft a reply to a customer* has the three steps every
workflow needs:

```
compose (context_compose) → draft (llm_call) → review (human_review)
```

## Node types

| `node_type` | Does |
|---|---|
| `context_compose` | assembles the context of the workflow's scope ([Scopes and blocks](scopes-and-blocks.md)) |
| `llm_call` | asks a model; which one is decided by the routing rule for its `task_type`. With an `output_schema` its answer is checked ([below](#a-models-answer-as-data)) |
| `human_review` | stops the run until a person decides |
| `fork_gateway`, `join_gateway` | run branches in parallel and wait for them |
| `compute` | runs a calculation registered in the code, by name and version ([below](#computed-steps)) |
| `document` | hands one document of the run to the steps it has an edge to ([below](#documents)) |
| `sub_workflow` | names another workflow; checked for cycles when stored, but not run yet — a run that reaches one ends as `failed` |

A workflow cannot be activated without a `context_compose`, an `llm_call` and a
`human_review`. A model's output never leaves a workflow without a person having seen
it.

## Data between nodes

A node sees the run's input under `run` and the output of each node directly before
it under that node's `node_ref` — a document only that way, never under `run`. Its
`input_mapping` picks what it needs:

```json
{"system": "compose.prompt", "prompt": "run.message"}
```

For an `llm_call`, `system` becomes the model's instructions and `prompt` the
request. Here the composed context instructs and the customer's message is what gets
answered — the same split `/v1/complete` makes.

### Several inputs

A step that reads from several steps should say that it waits for all of them —
`"join_policy": "wait_all"`. Without it, it starts as soon as the first one has finished
and reads the others as missing. It waits for every branch that leads into it, so
every one of them has to be taken: where a condition decides between branches and only
one arrives, use `wait_any` or `first_wins`. A run that is left with work waiting at a
`wait_all` step ends as `failed` and names the step and the branches it waited for. A
dotted target collects several values into one object:

```json
{"node_ref": "risk", "node_type": "llm_call", "task_type": "rate_risk",
 "join_policy": "wait_all",
 "input_mapping": {"system": "prompt_risk.prompt",
                   "prompt.figures": "ratios.data",
                   "prompt.findings": "anomalies.data.anomalies"}}
```

An object as the `prompt` reaches the model in sections, one heading per key: text as it
came — a document keeps its markers —, everything else as JSON.

## A prompt per step

A `context_compose` node can ask for blocks by tag. Only blocks that carry every tag it
names are composed:

```json
{"node_ref": "prompt_risk", "node_type": "context_compose",
 "context_requirements": {"block_types": ["system_prompt"], "tags": ["banking:risiko"]}}
```

So each model step gets its own instruction from the repository, reviewed like any
block, instead of one context for the whole workflow. The tag counts on the version that
would be composed, the newest active one: a version that dropped the tag is not composed
for it, even though an older one carried it. Without `tags` a node composes what it did
before; an empty list is refused.

[deploy/examples/banking](../../examples/banking/) is a whole workflow built this way: a
credit analysis with two documents, five model steps with a prompt each, two computed
steps and the vote of front and back office.

## A model's answer as data

An `llm_call` returns text under `content`. Give it an `output_schema` — a JSON Schema
of type `object` — and the answer is read as one JSON object, checked, and added to
the node's output as `data`:

```json
{"node_ref": "classify", "node_type": "llm_call", "task_type": "classify",
 "output_schema": {"type": "object", "required": ["risk_level"],
                   "properties": {"risk_level": {"enum": ["low", "high"]}}}}
```

A successor reads `classify.data.risk_level` through its `input_mapping`; an edge from
`classify` reads `data.risk_level` (see Branches). The gateway is asked for JSON, and
an answer wrapped in one ```` ```json ```` block is read; text around it is not.

An answer that is not one JSON object, or does not match, **fails the node and the
run**. There is no default to fall back to. The reason names where and which rule —
`at $.risk_level: enum ["low", "high"]` — never what the model wrote, since that can
identify someone.

Check structure, not identifiers: the answer is checked with placeholders in place
(`{{EMAIL_1}}`), so a pattern for an e-mail address or an IBAN would refuse it.

## Computed steps

Some steps need no model and must not have one: a ratio is computed, not estimated. A
`compute` node runs a pure function that is registered in the code, named by `function`
and a pinned `function_version`:

```json
{"node_ref": "ratios", "node_type": "compute",
 "function": "banking.ratios", "function_version": 1,
 "input_mapping": {"kpis": "extract_kpis.data"}}
```

The result is the node's output as `data`, like a checked answer, so an edge reads
`data.…` and a successor `ratios.data.…`. Registered today: `banking.ratios@1` (reads
`kpis`) and `banking.anomalies@1` (reads `ratios`).

A missing figure, a value that is not a number, or a denominator of 0 **fails the
step** — there is no 0 for a figure that was not there. So does a result that is not a
finite number (figures so large that a difference overflows): the run fails naming the
field, e.g. `data.verschuldungsgrad is not a finite number`, never the value. That holds
for every node's output, not only a computed one. A function the code does not
have refuses the activation (`unknown_function`). A changed calculation is a new
version, so a released workflow keeps computing what it was reviewed against.

## Documents

A run can take documents: a PDF or a text file. A `document` node names one, and may
accept less than the installation does:

```json
{"node_ref": "statement", "node_type": "document", "document_name": "kontoauszug",
 "document_max_pages": 20}
```

A workflow with document nodes starts as `awaiting_documents` — nothing runs yet. Whoever
started the run sends each document, the file as the body, its type as `Content-Type`:

```bash
curl -s -X PUT $API/v1/workflows/runs/$RUN/documents/kontoauszug \
  -H "Authorization: Bearer $AUTHOR" -H 'Content-Type: application/pdf' -T kontoauszug.pdf
```

The last one starts the run in that call, and the answer says where it got to.
`GET /v1/workflows/runs/{run_id}/documents` lists which have arrived.

- **Only the steps the node has an edge to see the document.** Its output is `text` —
  between markers that say it is foreign data —, `pages` and `findings`; a successor reads
  `statement.text`. Documents are not in the run input, so a step without such an edge
  does not get one. Give a bank statement a single edge, to the draft, and the score
  never sees it.
- **Read once, when it arrives.** A PDF becomes its text; the file is not kept. A PDF
  without a text layer — a scanned page — is refused: recognise the text first and send
  that. Encrypted PDFs are refused too.
- **Stored with the run's placeholders.** Names listed under `identifiers_to_redact` at
  the start are replaced in the documents as well.
- **Scanned for instructions.** What looks like an instruction to a model is counted by
  kind and rule, in the answer and in the audit entry `workflow.run_document_received`.
  It does not stop the run; the text reaches every step fenced.
- **Limits.** The installation takes at most `DOCUMENT_MAX_BYTES` (10 MB by default) and
  `DOCUMENT_MAX_PAGES` (200). A node may set lower limits with `document_max_bytes` and
  `document_max_pages`, never higher ones: activation refuses that
  (`document_limit_above_installation`).
- **Each document once, and only while the run waits.** To send another file, cancel the
  run and start a new one. A run whose documents never come can be cancelled; its content
  period clears it either way.

## Building one

```bash
WF=$(curl -s $API/v1/workflows -H "Authorization: Bearer $AUTHOR" -H 'Content-Type: application/json' \
  -d "{\"scope_id\": \"$PROJECT\", \"name\": \"Summarise a complaint\"}" |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')

node() { curl -s $API/v1/workflows/$WF/nodes -H "Authorization: Bearer $AUTHOR" \
  -H 'Content-Type: application/json' -d "$1"; }
node '{"node_ref": "compose", "node_type": "context_compose"}'
node '{"node_ref": "summary", "node_type": "llm_call", "task_type": "summarize",
       "input_mapping": {"system": "compose.prompt", "prompt": "run.message"}}'
node '{"node_ref": "review", "node_type": "human_review", "review_role": "approver"}'

edge() { curl -s $API/v1/workflows/$WF/connections -H "Authorization: Bearer $AUTHOR" \
  -H 'Content-Type: application/json' -d "{\"source_node_ref\": \"$1\", \"target_node_ref\": \"$2\"}"; }
edge compose summary
edge summary review
```

Check it, then have a reviewer activate it:

```bash
curl -s -X POST $API/v1/workflows/$WF/validate -H "Authorization: Bearer $AUTHOR"
curl -s -X PUT $API/v1/workflows/$WF -H "Authorization: Bearer $REVIEW" \
  -H 'Content-Type: application/json' -d '{"status": "active"}'
```

`validate` lists what is wrong — a missing mandatory node, a loop without a limit, a
path from a model call that bypasses the review — and activation refuses the same list. A draft cannot be
run. Under `warnings` it lists what it does not refuse but a run may fail on:
`join_may_never_fire`, a `wait_all` step with a branch that may not be taken. Activation
records the warnings in its audit entry.

## Running one

`POST /v1/workflows/{id}/runs` with `{"input_data": {...}}` runs the workflow as far
as it goes and answers with where it stopped: `awaiting_oversight` at a review,
`complete`, or `failed` with the reason — or `awaiting_documents`, before any step, when
it has document nodes ([above](#documents)). Then:

- Who sees a run: whoever started it, members of the workflow's scope and of the
  scopes above (`POST /v1/scopes/{id}/members`), and `admin`. Everyone else gets 404.
- `GET /v1/workflows/runs/{run_id}/nodes` — what each step produced, in order; for an
  `llm_call` the answer under `output.content`; at a gate its `input` — what is decided
  on —, `input_sha256` and the decisions cast there under `signatures`
  ([below](#the-decision-as-a-signature)). **Read this before deciding.**
- `POST /v1/workflows/runs/{run_id}/resolve` — the same with the names in place of the
  placeholders (below), for whoever started the run and, from `reviewer` up, whoever sees
  it. Every call is audited.
- `POST /v1/workflows/runs/{run_id}/oversight` with `{"decision": "approved"}` or
  `"rejected"`, and a `reason` — needs the `reviewer` role. A rejection ends the run as
  `rejected`; the gate itself shows as `complete` with `{"decision": "rejected", "reason": …}`
  in `…/nodes` — a decision, not a failed step. Send the gate's `input_sha256` as
  `"content_sha256"`: a decision on another input than the gate holds is refused (409); in a
  scope in GxP mode it is required. `area` only at a gate with areas ([below](#areas));
  anywhere else it is refused with 422.
- `POST /v1/workflows/runs/{run_id}/cancel`, optionally with `{"reason": "…"}` — stops a
  run that has not finished, for whoever started it and, from `reviewer` up, whoever sees
  it. The run ends as `cancelled`, not as a rejection.
- `GET /v1/audit-log?target=workflow_run:<run_id>` — the record of it, with names next to
  the ids. Narrow it with `action=…` (repeatable), `since=`/`until=` (with time zone) and
  `reason_contains=`; `order=oldest_first` reads it from the start, `after=<entry id>`
  continues a page. `GET /v1/audit-log/export?format=csv` (or `jsonl`) with the same filters
  gives all of it as one file — the export is itself recorded.
- `GET /v1/workflows/runs` — the runs you see, newest first, without their content.
  `status=failed&status=rejected&status=expired` finds those that did not end as planned;
  `workflow_id=`, `since=`/`until=` and `after=<run id>` narrow and page. `started_by=` is
  for your own id; somebody else's runs by starter only for `admin`.

Names that must not reach the model go into the input under `identifiers_to_redact`,
by category: `{"input_data": {"message": "…", "identifiers_to_redact": {"PERSON":
["Erika Mustermann"]}}}`. E-mail addresses, phone numbers, IBANs and similar patterns
are replaced without being listed. The run is stored with placeholders — its input,
every answer, the reason given at the gate — so reading it shows `{{PERSON_1}}`; the
list itself is not stored. `output.redactions` on each `llm_call` counts what was
replaced, and `resolve` puts the names back for whoever may see them.

## Reviews

`review_role` on a `human_review` node says how many people must agree:

- `sample` — nobody decides before the output goes on; a share of the passes is checked
  afterwards ([below](#checked-afterwards)). Only where the minimum allows it.
- `approver` — one reviewer.
- `four_eyes` — two different reviewers; the same person approving twice is refused.

### How strict a gate must be

A gate asks for at least what its workflow's data and risk ask for. The workflow carries a
`risk_class` (`POST /v1/workflows` with `"risk_class": "limited"`), its scope a data class,
and the stricter of the two is the minimum of every gate:

| Data class of the scope | Risk class of the workflow | Minimum |
|---|---|---|
| `public`, `internal` | `minimal` | `sample` — the gate as drawn |
| `confidential` | `limited` | `approver` |
| `critical`, or none | `high`, or none | `four_eyes` |

Nothing left out loosens anything: a scope without a data class counts as `critical`, a
workflow without a risk class as `high` — so an unclassified workflow asks for four eyes at
every gate. Two or more [areas](#areas) count as `four_eyes`.

- **Activation** refuses a gate below the minimum (`review_below_minimum`).
- **At run time** the level is fixed when the run reaches the gate: the stricter of the gate
  and the minimum *as it is then*. A scope classified stricter after the release makes its
  gates stricter at once; a run already waiting keeps the level it reached the gate with.
  Each time, `workflow.run_gate_reached` in the audit log says which level applied and why.
- **The higher authority after differing votes** decides as drawn — a credit committee with
  one vote under `critical`: the areas before it have looked. Not so after a timeout, where
  nobody did; a gate a timeout can reach has to meet the minimum itself.
- A gate with areas that falls below the minimum through a reclassification is not decided
  until the workflow is released again with a stricter gate: adding a vote nobody drew would
  decide who decides.

`risk_classification`, a free object, is read by nothing and deprecated; `risk_class`
replaces it.

### Who decides

`reviewer` and above, and only who may see the run. Three more rules look at how close the
person is to the result:

- **A technical account never decides** — not at a gate, not on a sample (an account in the
  identity-provider group `chy-service-accounts`, [SECURITY.md](../../../SECURITY.md)).
- **Whoever started the run.** Their approval goes through and is marked: the audit entry
  `workflow.run_oversight_decided` says `"self_approved": true`, the application log
  carries a warning, and the response the header `Cohereny-Notice`. A rejection by the
  starter is not marked. For a run a `sub_workflow` node started, whoever started a run
  above it counts as well.
- **In a scope in GxP mode** (`GET /v1/scopes/{scope_id}/gxp-mode`; how it is switched on
  is in [SECURITY.md](../../../SECURITY.md)) the starter is
  refused instead (403), whatever the decision — to stop your own run, cancel it — and so
  is every `admin`, also one who is a reviewer besides. The mode is read when the decision
  is taken: a run already waiting when the scope was switched on is decided under it. A
  GxP scope therefore needs reviewers who are neither its admins nor the people who start
  its runs; with nobody left to decide, the gate ends by its time limit
  ([below](#gates-nobody-decides)).

The same three rules hold for a sample ([next section](#checked-afterwards)), where
"started the run" also means "made the direct call" and the marked verdict is `confirmed`.

### The decision as a signature

Every decision at a gate is bound to what it was given on: the vote keeps the SHA-256 of the
gate's input as the run stored it when it reached the gate, with placeholders — the `input`
and `input_sha256` that `GET …/nodes` shows at the gate. Send that value as
`content_sha256` with the decision. A different one is refused with 409: the gate holds
another input than the one read — the run escalated to the next gate meanwhile, say.

In a scope in GxP mode a decision is an electronic signature (21 CFR Part 11):

- **The gate says what it means.** `"signature_meaning"` on the `human_review` node —
  `review`, `approval` or `responsibility` — is fixed for everyone who decides there and is
  part of the released version. In a GxP scope a gate without it is not activated
  (`gate_without_signature_meaning`), and at a version released before the scope was
  switched on a decision is refused (409) until a new version sets it.
- **The decision names what it signs.** Without `content_sha256` it is refused (422).
- **The token names the person.** The full name is the `name` claim of the access token;
  without it the decision is refused (403), never signed with the username instead. In the
  reference installation Authentik's access token carries it; another identity provider
  may need a claim mapping.
- **What is kept.** Full name, username and role as they are at that moment, the meaning,
  the time with its zone and the checksum — in the vote. The audit entry
  `workflow.run_oversight_decided` carries the meaning, the checksum and
  `"electronic_signature": true`, not the name: the log is kept for good and stays
  pseudonymous.

`GET …/nodes` lists the decisions at a gate under `signatures` and recomputes the checksum on
every reading. `content_state` is `valid`, `content_changed`, `content_purged` — the run's
content period has ended — or `not_bound`, a decision from before the checksum was kept;
`signed` is true only for a signature whose input is unchanged. **A signed input that
changed afterwards reads as unsigned.** Outside GxP mode a decision keeps the checksum and
the meaning, and no name.

#### A sign-in of its own for every signature

In a scope in GxP mode the token of the session does not sign. Every signature needs an
authentication at the identity provider made for it (21 CFR 11.200(a)(1); CHY-280), and the
API checks that itself, from the access token's `auth_time`. Three steps:

1. **Ask to sign.** `POST /v1/workflows/runs/{run_id}/signing-requests` with
   `{"decision": "approved", "content_sha256": "<the gate's input_sha256>"}` — answered with
   201, the request's `id`, `requested_at`, `expires_at` (five minutes later), the gate's
   `meaning`, and `"prompt": "login"`, `"max_age": 0`. Whatever the decision would refuse —
   the role, a technical account, the starter or `admin`, another checksum, no meaning, no
   name — is refused here already. Outside GxP mode there is nothing to sign (409).
2. **Sign in again** at the identity provider with `prompt=login` in the authorization
   request. Send `max_age=0` as well; Authentik ignores it (measured 17.11.2026) and asks
   again only on `prompt=login`. Renewing the token does not help: a renewed token keeps the
   time of the old sign-in.
3. **Decide** with the new token: `POST …/oversight` as above, plus
   `"signing_request": "<id>"`.

The decision counts only if the token's `auth_time` is at or after `requested_at`, before
`expires_at`, for this person, gate, decision and checksum, and if that sign-in has not
signed anything else. Otherwise the answer is 401 with
`WWW-Authenticate: Bearer error="insufficient_user_authentication", …, max_age="0"`, and
`shortfall` in the body says what was missing (`signed_in_before_request` for the session's
token). The remedy is always the same three steps. The vote keeps the sign-in's time, `amr`
and `acr`, and `GET …/nodes` shows them with the signature; the audit entries
`workflow.signing_requested` and `workflow.run_oversight_decided` name the same request.

Locally, `scripts/dev_issuer.py` puts `auth_time`, `amr` and `acr` into every token, and
every token is a sign-in of its own: ask for a new one after the signing request. The
identity provider's clock and the database's have to agree; a sign-in more than five
seconds in the future is refused.

### Checked afterwards

A gate with `"review_role": "sample"` and `"review_sample_rate": 0.1` lets the run go on and
draws one pass in ten into a review queue. Which passes is decided by a hash of the pass,
not by chance: the audit entry `workflow.run_gate_reached` says `"drawn": true` or `false`
with the share, and the same pass gives the same answer every time. A sample gate has no
areas and no time limit — it decides nothing and waits for nothing. Where the minimum asks
for more, it waits as an `approver` gate; a scope classified stricter makes it wait at once.

```bash
GET  /v1/samples                          # open ones; ?open_only=false for all
GET  /v1/samples/{sample_id}              # one, with what there is to judge
POST /v1/samples/{sample_id}/verdict      {"verdict": "objected", "reason": "…"}
```

The queue holds direct calls too (`"source": "direct_call"`): where a scope lets
`/v1/complete` answer, a share of its calls is drawn the same way
([Scopes and blocks](scopes-and-blocks.md)). For a workflow pass (`"source": "workflow"`)
the sample id is the gate's execution id.

Whoever may see the run sees its sample; from `reviewer` up a pass is judged, once:
`confirmed` or `objected`, with a reason stored with the run's placeholders and audited as
`workflow.sample_reviewed`. The output to judge is the run's, under
`GET /v1/workflows/runs/{run_id}/nodes`; for a direct call it is in the sample itself, and
the verdict is audited as `direct_call.sample_reviewed`. An objection recalls nothing — the
output went on — it is counted. A sample nobody judged goes with the content period.

### Areas

Where it matters *who* decides, not only how many — front office and back office for a
credit — a gate names its areas instead (`review_areas`). Each area casts one vote:

```json
{"node_ref": "votum", "node_type": "human_review", "review_areas": ["markt", "marktfolge"]}
```

An area is defined on a scope and applies there and below, with its members, by `admin`:

```bash
POST   /v1/scopes/{scope_id}/review-areas                            {"name": "marktfolge"}
POST   /v1/scopes/{scope_id}/review-areas/marktfolge/members         {"actor_id": "…"}
DELETE /v1/scopes/{scope_id}/review-areas/marktfolge/members/{actor_id}
GET    /v1/scopes/{scope_id}/review-areas
```

A member votes with the usual `POST /v1/workflows/runs/{run_id}/oversight`; whoever belongs
to more than one of the gate's areas adds `"area": "marktfolge"`. A member also needs to see
the run — a member of the workflow's scope or above. Then:

- every area approves → released; every area rejects → `rejected`;
- **the votes differ → escalated**: neither area overrules the other, and the run goes along
  the gate's escalation connection ([below](#escalation)) to a higher authority;
- until every area has voted, the gate waits — a rejection included.

One person casts one vote at a gate, so nobody votes for two areas. A vote for an area needs
a current membership there; the database refuses it otherwise, also past the API. Removing a
member revokes the membership with a date instead of deleting it: votes cast before stay
and count, new ones are refused. Activation refuses an area defined nowhere above the
workflow, one without members, `approver` with two areas and `four_eyes` with one (one vote
per area says how many people decide), and two areas without an escalation connection.

### Gates nobody decides

A gate nobody decides does not wait for good. `cc oversight expire`, started by the
operator's timer ([README](../../../README.md#retention)), ends or escalates it:

- **By its own time limit.** `review_timeout` (for example `"P2D"`) and `on_timeout` go
  together; activation refuses one without the other, and an `on_timeout` that approves.
  Past the limit, `reject` ends the run as `expired` — nobody decided, so it is neither
  `rejected` nor `cancelled` — and `escalate` hands it to the next gate.
- **By the content period of its scope.** A gate without a time limit waits until the
  content period has passed since the run reached it. Then the run ends as `expired` and its
  content is cleared at once. This holds for a gate that would escalate as well: an
  escalation would only keep the content waiting longer.

A run can also stop where no gate is: when the API process ends while a step is running —
a deploy during a model call — nothing continues the run, and it stays `running`.
`cc runs reap`, from the same timer, ends it as `failed` once no step of it has started or
ended for six hours (`--older-than-hours`, at least one), with the reason "the process
running this run did not return" on the run and the step (CHY-326). Its content is cleared
at once if the content period has passed since that last sign of life; otherwise the purge
clears it with the period, like every failed run. A run is not resumed: its step may have had
effects, and calling the model a second time is not the same step. Start the run again if
it is still wanted — or deploy when no run is under way.

Both are audited (`workflow.run_expired`, `workflow.run_escalated`) without a person — none
acted. A decision made in the meantime stands.

### Escalation

An escalation goes along a connection from the gate to another `human_review`, guarded by
exactly this condition:

```json
{"source_node_ref": "check", "target_node_ref": "head_of_unit",
 "condition": {"op": "eq", "field": "decision", "value": "escalated"}}
```

The run takes it only when the gate escalates — on a timeout, or when its areas disagree.
On an approval it takes the gate's other connections, and with none the run is complete.
The higher authority is a gate with an area of its own that the escalating gate does not
name — a credit committee may decide with one vote — or else one that asks for at least as
many people. Activation refuses `on_timeout: "escalate"` without such a connection, one that
leads anywhere but to a gate, and one to a gate that is no higher (`four_eyes` → `approver`,
or `markt` + `marktfolge` → `marktfolge`). A waiting run can still be stopped
(`POST /v1/workflows/runs/{run_id}/cancel`).

## Branches

A connection can carry a condition on the output of the node it starts from, so a run
takes one path or another. The field is a path into that output — `data.…` for an
answer checked against a schema, `content` for the text as it came:

```json
{"source_node_ref": "classify", "target_node_ref": "escalate",
 "condition": {"field": "data.risk_level", "op": "eq", "value": "high"}}
```

Operators: `eq`, `ne`, `lt`, `lte`, `gt`, `gte`, `in`, `contains`, `exists`; combined
with `all`, `any` and `not`. Values that cannot be compared — a number against text, or
`in` with a text where a list was meant (`"value": "low,medium"`) — make a condition that
does not hold; the run takes the `default` edge or fails for want of one. Write `in` with a
list: `"value": ["low", "medium"]`. An edge back to an earlier node is a loop and needs a
`loop_limit`. That limit is the only bound of a loop: a run may take as many rounds as its
nodes and limits allow.

### A loop that runs out

A check that sends a draft back while it is not good enough, at most twice, and on to the
review otherwise:

```json
{"source_node_ref": "check", "target_node_ref": "draft", "loop_limit": 2,
 "condition": {"field": "data.ok", "op": "eq", "value": false}}
{"source_node_ref": "check", "target_node_ref": "review", "label": "default"}
```

Once the loop has used up its limit, its edge counts as a condition that did not hold: the
run goes on along the `default` edge, here to the review. The criterion was not met, only
the budget spent — so the run says so:

- the audit log has an entry `workflow.loop_exhausted` with the node, the edge, the limit
  and where the run went on to
- `GET /v1/workflows/runs/{run_id}/nodes` lists the loop under `exhausted_loops`, next to
  the outputs whoever decides at the gate reads

A loop that runs out with no other way on — no `default`, nothing else running — ends the
run as `failed`, naming the edge and its limit. It used to end as `complete`.

## A new version of a released workflow

A released workflow does not change — not through the API and not in the database: its
nodes, edges, name and risk class are frozen the moment it leaves the draft. What changes is
the next version:

```bash
curl -s -X POST $API/v1/workflows/$WORKFLOW/versions -H "Authorization: Bearer $AUTHOR" \
  -H 'Content-Type: application/json' -d '{"reason": "shorter draft"}'
```

The answer is a draft with the whole graph copied — new ids, the same `node_ref`s — and the
next version number. Rebuild it like any draft: `POST …/nodes`, `PUT …/nodes/{node_id}` replaces a
node (the whole node, its ref excepted), `DELETE …/nodes/{node_id}` removes one with every edge into
or out of it, `POST` and `DELETE …/connections`. A draft that loses a step it needs — the gate, say —
is refused at activation, not while you rebuild it. Then release it as
usual with `PUT $API/v1/workflows/$V2 {"status": "active"}`: the version that was active is
retired in the same step, runs that are under way finish on the version they started on, and
the audit log holds two entries — `workflow.deprecated` on the old version, naming its
successor, and `workflow.activated` on the new one with the SHA-256 of the definition that was
validated. Activating releases a change, so a person does it: a technical account (group
`chy-service-accounts`) is refused with `403`. A retired version is not reactivated; make a new
version from it instead.

In a scope in GxP mode a second person releases (CHY-338). Whoever made the version — created
the workflow or the copy — or changed its graph while it was a draft gets `403` on
`{"status": "active"}`, and so does every `admin`; somebody of role `reviewer` or `architect`
who did neither activates it. The author of version 1 may release version 2 if they did not
touch it: each version has its own authors. Outside GxP mode an author may still release their
own version, and `workflow.activated` then says `"self_approved": true`. The `reason` is required there as well
([below](#in-a-scope-in-gxp-mode)).

One draft per workflow at a time: a second `POST …/versions` answers `409` until the draft is
released or retired. `GET …/versions` lists every version of the workflow, oldest first;
`GET …/compare/{other_workflow_id}` says what differs between two of them, node by node and
edge by edge, and whether their definitions are identical.

## In a scope in GxP mode

A scope that two people switched into GxP mode (`POST /v1/scopes/{scope_id}/gxp-mode/request`,
then `…/approval` by someone else) holds every scope below it to two things.

**A reason at every decision.** These answer `422` without a `reason` — an empty one or
blanks do not count:

| What | Where the reason goes |
|---|---|
| `POST …/runs/{run_id}/oversight`, approved or rejected | with the vote, as content of the run |
| `POST …/runs/{run_id}/cancel` | the run's `error_message`, as content of the run |
| `POST /v1/samples/{sample_id}/verdict`, confirmed or objected | with the sample, as content |
| `POST /v1/workflows/{id}/versions` | the audit log |
| `PATCH /v1/blocks/{block_id}` on a published block (`change_reason`) | the audit log |
| `PUT` and `DELETE /v1/admin/retention/{class}` (`reason`; on `DELETE` a query parameter) | the audit log |

Content of the run is stored with the run's placeholders and cleared with its content
period; the audit entry says `reason_given` and no more. A reason for the audit log is kept
for good: write no personal data into it — an e-mail address, a phone number or an IBAN in
it is refused with `422`, a name is not detected.

**Periods somebody set.** There is no minimum number of days; what is refused is the
default nobody chose:

```bash
# before the first workflow is activated there — or before the scope is switched on,
# if one is active already
ADMIN=$(token admin admin)
curl -s -X PUT $API/v1/admin/retention/run_trace -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d "{\"scope_id\": \"$SCOPE\", \"keep_days\": 3650, \"reason\": \"retention schedule\"}"
curl -s -X PUT $API/v1/admin/retention/run_content -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d "{\"scope_id\": \"$SCOPE\", \"keep_days\": 3650, \"reason\": \"retention schedule\"}"
```

The trace first: it is never kept for less time than the content, and setting the content
above it answers `409`. So does activating a workflow while `run_content` is still the
shipped 30 days, switching a scope on over such a workflow, and shortening either period
while a workflow is active — lengthening is always taken. `GET
/v1/admin/retention?scope_id=$SCOPE` shows what applies and, under
`effective_is_shipped_default`, whether anybody set it.
