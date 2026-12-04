# Data protection

What an operator needs from Cohereny to assess the impact of processing personal data with
it (GDPR Art. 35): what Cohereny holds and where it goes, what it does to protect it, what it
leaves open, and a checklist for the assessment itself. Written for whoever runs Cohereny;
the companion to [CRYPTOGRAPHY.md](CRYPTOGRAPHY.md), which covers keys and encryption.

**Cohereny is software, not a controller.** Whoever runs it decides which data goes in and
for which purpose, and the data protection impact assessment (DPIA) is theirs to carry out
— before the first real personal data, and certainly before special categories such as
health data (Art. 9). This document is the part the software can contribute. For high-risk
AI systems the AI Act says so explicitly: deployers use the provider's information for their
DPIA (Art. 26(9)). The reference installation that develops Cohereny processes no special
categories of data.

**Every measure names the test that shows it failing.** A description of a safeguard is a
claim; a test that turns red when the safeguard is removed is evidence. Where a measure has
no such test, the table says so. `tests/test_data_protection_doc.py` checks that every test
named here exists, so a renamed test cannot leave this document pointing at nothing.

A filled-in example — a hospital structuring discharge letters for the electronic patient
record, with risks rated and an outcome — is in [DATA-PROTECTION-EXAMPLE.md](DATA-PROTECTION-EXAMPLE.md)
(deutsch: [DATA-PROTECTION-EXAMPLE.de.md](DATA-PROTECTION-EXAMPLE.de.md)). It tested this template
against a case; what it found is corrected here.

The structure follows Art. 35(7): the processing (a), necessity and proportionality (b), the
risks (c), and the measures (d). The measures are grouped by the seven protection goals of the
Standard Data Protection Model (SDM) of the German data protection authorities, the method
they use to assess technical and organisational measures.

## Who does what

| Concern | Cohereny | The operator |
|---|---|---|
| Purpose and legal basis (Art. 5, 6, 9(2)) | Records which scope and workflow a run belongs to | Decides them and documents them per scope and workflow |
| Record of processing (Art. 30) | Lists every table and its retention class (`GET /v1/admin/retention`) | Keeps the record |
| DPIA (Art. 35) | This document | Carries it out before personal data enters |
| Prior consultation (Art. 36) | — | Consults the supervisory authority if a high risk remains |
| Data subject rights (Art. 15–22) | Anonymization of an account; content expires with its period | Receives and answers requests |
| Security of processing (Art. 32) | The measures below | Network, encryption at rest, backups, secrets ([CRYPTOGRAPHY.md](CRYPTOGRAPHY.md)) |
| Processors and transfers (Art. 28, Chapter V) | Calls models only through the operator's gateway | Contracts with hosted model providers; where they process |
| Which model may see which data | Enforces the data class of the scope (ADR-041) | Classifies scopes, declares each model's ceiling |

## 1 · The processing — Art. 35(7)(a)

### Whose data

- **Users** — the people who sign in. Cohereny keeps their identity-provider subject, display
  name and role in one table (`actors`), with the time of their last request to the hour
  (CHY-288); everything else refers to them by a random UUID — except a signature at a gate
  in a scope in GxP mode, which keeps the signer's full name, username and role as they were
  (CHY-281).
- **People in the content** — patients, customers, applicants: whoever the documents and
  prompts a workflow processes are about. Cohereny cannot know who they are; their data is
  whatever the operator sends in.

### What is kept where

Every table belongs to a retention class, listed in `kernel/retention.py` and readable at
`GET /v1/admin/retention`; the table in [CRYPTOGRAPHY.md](CRYPTOGRAPHY.md#protection-need) says
which classes carry personal data. In short:

| Kind | Where | Personal data |
|---|---|---|
| Run content | Inputs and outputs of runs and their steps, a workflow run's documents as text, free-text reasons at the gate, comments — a workflow run's with placeholders, the mapping back to the values encrypted (CHY-234); a pilot run's with the values. Also the direct calls drawn for review: prompt, answer and the reason of the verdict, with placeholders and without any mapping (CHY-269) | Likely, including special categories — this is what the models read and write |
| Run trace | Who started a run, which model answered, who decided at the gate | Pseudonymous: actor UUIDs. In a scope in GxP mode a decision at a gate is a signature and also keeps the signer's full name and username (CHY-281), and when and how they signed in for it — `auth_time`, `amr` and `acr` of the token — with the request to sign they made before (CHY-280) |
| Audit log | Every governance action, and its hash chain: a position and two hashes per entry (CHY-290) | Pseudonymous: actor UUIDs, plus decision reasons; the chain holds none |
| Accounts | `actors`, scope memberships | Subject and display name, until anonymized; the time of the account's last request, to the hour — one value, overwritten, no history, cleared on anonymization (CHY-288); of a membership, its role in the scope and when it was granted and revoked and by whom — the revoked rows stay for the account review and are shown to `admin` only (CHY-256) |
| Context | Context blocks, curated by people | Whatever authors write into them |
| Outside the database | Langfuse traces (optional), the Redis cache of composed contexts, the cooldown of models that answered 429 (CHY-159), pilot input files, the login sessions of the UI | Traces and cache: placeholders and context, except the pilots' traces, which carry the values — the study pilot's in the same Langfuse project as the placeholder traces of `/v1/complete` and workflows, the banking pilot's in a project of its own; cooldown: a model name and a time, nothing personal; input files: as delivered; UI sessions: a signed-in user's tokens, name and groups, as files in the UI container, dropped after eight hours without a request and on every redeploy |
| Application log | The API's output on stderr, kept by whatever collects it — the container runtime, a log shipper; Cohereny itself keeps no file (CHY-97) | Pseudonymous: a request by route, status and actor UUID. No content; but the traceback of an unexpected error carries what a library put in its message, which can be a value from the database |

**When an account was last used (CHY-288).** `actors.last_seen_at` is the time of an
account's last request to Cohereny, reading included. Its purpose is the periodic review of
access: finding accounts nobody uses any more, and whether an account was still used after its
person left — the audit log alone shows only accounts that changed something. It is one value
per account, overwritten at most once an hour, with no history and no audit entry, so it says
when an account was last used and nothing about when or how often a person works. It is not
the last sign-in, which the identity provider keeps. Legal basis, for the operator to confirm
and record (Art. 30): the legitimate interest in knowing who can still reach the data
(Art. 6(1)(f), serving Art. 32(1)(b)); where the users are employees, the national rules under
Art. 88 apply as well. It goes with the account: anonymization clears it, and the database
refuses it on an erased account.

### Where it flows

1. A caller sends a request to the API, with a token from the operator's identity provider.
2. Cohereny composes the context from the approved blocks of the scope and the scopes above it.
3. **Before every model call** of `/v1/complete` and of a workflow, identifiers are replaced by placeholders: e-mail addresses,
   phone numbers, IBANs, German tax ids and health insurance numbers, labelled dates of birth,
   every value the caller names, and the scope's own redaction rules (ADR-018). The model, the
   gateway and the trace see the placeholders — the trace also in place of what the model
   writes on its own. A caller of `/v1/complete` gets the answer with the values back; a
   workflow run keeps it with placeholders (step 6). The deprecated LangGraph pilots call the
   model with the values (§5).
4. **The model is chosen within the data class of the scope** (ADR-041). A model whose
   ceiling is below the class is never called; a scope nobody classified counts as `critical`.
5. In a workflow, **a person reviews the output at a gate** before it leaves the workflow.
   The decision is recorded with the person who made it. Whoever started a run, and from
   `reviewer` up whoever sees it, can **stop it** at any point before it ends (AI Act
   Art. 14(4)(e), CHY-200); the run ends as `cancelled`, which is not a decision at the gate.
   A run nobody decides does not wait for good (CHY-254, ADR-050): past the gate's own time
   limit it escalates to a further gate or ends as `expired`; past the content period of its
   scope, counted from when it reached the gate, it ends as `expired` and its content is
   cleared. `cc oversight expire` applies this and has to run on a schedule (§6, item 5).
   A run whose process ended while a step was running — a deploy during a model call — is
   continued by nothing; `cc runs reap` ends it as `failed` once no step has started or ended
   for six hours, and clears its content at once if the content period has passed since then
   (CHY-326). It runs on the same schedule.
   Outside a workflow, `/v1/complete` returns the answer without a gate, so it answers
   only where the scope's minimum review is `sample`: data `public` or `internal`, and
   direct calls classified `minimal` by an architect (CHY-199, ADR-050). Everywhere else,
   unclassified scopes included, it refuses before a model is asked. Where it answers, a
   share set with the classification is **drawn for a check afterwards** (CHY-269): the
   call keeps what the model was asked and what it answered, with placeholders and no
   mapping, in the same review queue as a workflow's sample gates; the caller gets the
   answer as always, and its `sample_id`. Content cleared after the scope's content period,
   the verdict deleted with the trace period. A scope classified `minimal` without a share
   — possible only before migration 048 — refuses too.
6. **A workflow run is stored with placeholders** (CHY-234): its input as it arrives, every
   step's input and output, the reasons given at the gate — in place of every identifier step 3
   recognises. A name nobody lists is stored as written, as it reaches the model. The mapping back to the values is
   encrypted in the application, under a key the database never sees (`PII_MAPPING_KEYS`).
   Whoever started the run, and from `reviewer` up whoever sees it, can have the values put
   back; each time is recorded. The content is cleared when its period ends (default 30 days),
   the mapping with it — for a run whose process died, once `cc runs reap` has ended it (item 5); the run's trace is deleted later (default 183 days). Pilot runs, and
   workflow runs started before migration 036, keep their values until their period ends.
7. **Documents of a workflow run** (ADR-049) arrive on an endpoint of their own while the run
   waits for them, from whoever started it and nobody else. A PDF is read to text when it
   arrives; the file is not kept. The text is scanned for instruction-shaped content and stored
   with the run's placeholders, and it reaches only the steps an edge from its `document` node
   leads to — documents are not part of the run input. A run that waits for documents in vain
   is cleared with its period like a finished one.

### Who can read what

| Who | What |
|---|---|
| The model, the gateway, the trace | Placeholders instead of the identifiers Cohereny recognises (step 3) |
| A signed-in user | The runs they started, the runs of the scopes they are a member of and of the scopes below, every run as `admin` (CHY-92), with placeholders — and **every block of the installation**, which is still open (CHY-237; see residual risks) |
| Whoever started a run; from `reviewer` up whoever sees it | The run's values, through `POST /v1/workflows/runs/{id}/resolve` — each time audited, the record never holding a value (CHY-234) |
| From `reviewer` up; `admin` | The audit trail of an object, if they see the object; a search that names a person or reaches across objects — and its export — only `admin` (CHY-31, CHY-286). Every export is itself an entry |
| From `reviewer` up, whoever sees the run; the operator through `cc report run` | The report of a run — its steps with input and output, the decisions at its gates with the signer's name, its audit trail with names — as JSON, HTML, Markdown or PDF, with placeholders as stored; each retrieval an entry (CHY-287). A file made from it leaves the installation's control: a printout or a PDF is the operator's and the reader's to keep and destroy |
| The operator, through `cc export` on the host | Everything the application keeps — every table, run content with placeholders as stored, the audit trail, accounts — as files; the mapping keys are not in the copy (CHY-289). A copy leaves the installation's control: where it is kept, who gets it and when it is deleted is the operator's |
| `admin`, a person | The account report: every account with its user name, role, technical-account flag and last request, every membership period in scopes and review areas, revoked ones included, and every change to them with who made it (CHY-288). Technical accounts are refused; every retrieval is itself an entry |
| The API's database role | What each table grants it; no ownership, no DDL, cannot switch a trigger off (CHY-85) |
| Whoever holds the database's owner or superuser credentials | Everything, including the history — except a workflow run's values, which need the mapping key as well |
| Whoever reads the API's output (container logs, the log collector) | The application log: which actor UUID called which route when, what the model gateway answered when it failed, tracebacks of unexpected errors |

## 2 · Necessity and proportionality — Art. 35(7)(b)

Whether a processing is necessary for its purpose is the operator's judgement. Cohereny gives
it these levers, each set per scope:

- **Data class** — which models may see the data at all, down to local models only.
- **Redaction** — which identifiers never leave the installation: the shipped patterns, the
  values a caller names, and the scope's own rules as reviewed blocks.
- **Retention** — how long run content and run traces are kept.
- **Scope tree** — separate contexts for separate purposes; a deeper scope may tighten an
  inherited privacy rule, never loosen it.
- **Human oversight** — a gate with one reviewer or four eyes before an output leaves a workflow,
  or with one vote from each area that has to agree, such as front office and back office. How
  many at least follows the scope's data class and the workflow's risk class.

## 3 · Risks — Art. 35(7)(c)

How likely and how severe each risk is depends on the data and the purpose, so the operator
rates them. What the software contributes is the list, and what limits each risk:

| Risk to the people concerned | How it could happen | What limits it |
|---|---|---|
| Disclosure to a model provider | A hosted model receives health or financial data | Data class ceiling; placeholders before every call; a routing rule to a model below `critical` needs a second person |
| Disclosure to other users of the installation | A signed-in user reads runs or blocks that are not theirs | Runs: row-level security by starter, scope membership and `admin` (CHY-92). Blocks: open until CHY-237 |
| Disclosure through a copy of the database | A dump or backup is lost; it holds run content | Workflow runs hold placeholders, their values only encrypted under a key kept outside the database (CHY-234); encryption at rest by the operator; retention periods. Pilot runs keep their values |
| The values of runs are lost | The mapping key is lost or replaced without keeping the old one | The key in the secret store, backed up apart from the database; rotation keeps an old key until its runs have expired |
| A decision about a person without a person | A model's output becomes a decision unreviewed (Art. 22) | Mandatory gate in every workflow; rejection ends the run; four eyes where configured; a run can be stopped at any point |
| A record that is changed afterwards | Someone rewrites the audit log or a block's history, or a finished run | Append-only triggers that hold against the application's own role; a hash chain over the log and checksums of every finished run, recomputed by `cc verify` against a head kept outside the database (CHY-290) |
| Data kept longer than needed | Content and traces accumulate | Periods per scope and a purge that applies them |
| A request for erasure that cannot be met | The person's data sits in run content | Accounts are anonymized; content expires with its period — erasure per person in content is planned (CHY-239) |
| A name nobody listed reaches the model and is stored | Free text mentions someone the patterns do not catch | Caller-named values and scope rules; the content period; recognising names without a list is planned (CHY-235) |
| Credentials leak from a container | Someone gains code execution in the API | The API's role cannot bypass the triggers; no credentials are built into the image |

## 4 · Measures — Art. 35(7)(d)

Grouped by the SDM protection goals. "Shown failing by" names the test that fails if the
measure is removed; pytest node ids, run them to see.

### Data minimisation

| Measure | Where | Shown failing by |
|---|---|---|
| Identifiers replaced before every model call of `/v1/complete` and of a workflow, in every attempt of a fallback chain | ADR-018, `core/completion.py` | `tests/test_completion.py::TestRedactionAtTheBoundary::test_the_gateway_sees_placeholders_only`, `tests/test_completion.py::TestRedactionAtTheBoundary::test_every_attempt_of_a_fallback_chain_is_redacted` |
| The trace records placeholders and counts, never values | ADR-018 | `tests/test_completion.py::TestRedactionAtTheBoundary::test_the_trace_records_placeholders_and_counts_never_values` |
| What the model writes on its own reaches the trace only as placeholders | ADR-018, CHY-244 | `tests/test_completion.py::TestRedactionAtTheBoundary::test_what_the_model_wrote_on_its_own_reaches_the_trace_as_a_placeholder` |
| A workflow run is stored with placeholders — its input, every step's input and output, the reasons at the gate; a search of every table finds none of its values | CHY-234, migration 036 | `tests/integration/test_run_placeholders_db.py::test_no_value_of_the_run_is_stored_as_written`, `tests/integration/test_run_placeholders_db.py::TestResolving::test_a_reason_at_the_gate_is_stored_with_placeholders` |
| The caller's list of names is not stored; each listed name is searched for in every step, found in the input or not | CHY-234 | `tests/test_run_placeholders.py::TestTheStart::test_the_list_goes_into_the_mapping_not_into_the_input` |
| A document reaches only the steps an edge from its node leads to; documents are not in the run input, so a step that has no such edge does not see one | ADR-049, CHY-177 | `tests/integration/test_run_documents_db.py::test_the_bank_statement_reaches_the_draft_and_nothing_else`, `tests/test_run_documents.py::TestSection37a::test_the_score_does_not_see_the_bank_statement` |
| In the credit analysis shipped as an example, the bank statement has a single edge, to the draft of the vote: the risk rating neither receives it nor reads a step that did (§ 37a BDSG). Each model step composes only the instruction tagged for it | CHY-178, `deploy/examples/banking` | `tests/test_banking_example.py::TestTheGraph::test_the_bank_statement_reaches_the_draft_and_nothing_before_the_rating`, `tests/integration/test_banking_example_db.py::test_every_step_gets_its_own_prompt_and_the_run_stops_at_four_eyes` |
| A document is kept as text with the run's placeholders, never as the file; a name listed at the start is replaced in it too | ADR-049, migration 041 | `tests/test_run_documents.py::TestWhatIsKept::test_the_text_is_kept_with_the_runs_placeholders` |
| A step takes no larger a document than its node allows, and a node no more than the installation | ADR-049 | `tests/test_run_documents.py::TestLimits::test_the_node_narrows_the_ceiling`, `tests/test_run_documents.py::TestActivationRule::test_a_node_above_the_ceiling_is_refused_per_limit` |
| A run that waited for documents in vain is cleared with its period, its documents included | ADR-049, ADR-046 | `tests/integration/test_retention_purge_db.py::test_a_run_that_waited_for_documents_in_vain_expires` |
| A run nobody decides at its gate is cleared with the content period, counted from when it reached the gate — also where the gate would escalate | ADR-050, CHY-254, `cc oversight expire` | `tests/integration/test_gate_expiry_db.py::test_past_the_content_period_the_run_expires_and_its_content_goes`, `tests/integration/test_gate_expiry_db.py::test_the_content_period_wins_over_an_escalation` |
| A run whose process died mid-step is ended as `failed` after six hours without a sign of life and cleared at once where the content period, counted from that sign, has passed; a run at a gate or waiting for documents is left to its own rule | CHY-326, `cc runs reap` | `tests/integration/test_orphaned_runs_db.py::test_a_run_whose_process_died_mid_step_ends_failed_after_the_limit`, `tests/integration/test_orphaned_runs_db.py::test_past_the_content_period_its_content_goes_at_once`, `tests/integration/test_orphaned_runs_db.py::test_a_reaped_run_is_purged_with_its_period_like_a_failed_one` |
| A run that ended as `expired` is cleared and deleted with its periods like every other ended run | ADR-050, ADR-046 | `tests/integration/test_gate_expiry_db.py::test_an_expired_run_is_purged_like_a_finished_one` |
| A person's full name and username are copied into a decision at a gate only in a scope in GxP mode, where the decision is an electronic signature and has to show them; outside it the vote keeps the actor's UUID alone, and the database refuses a plain name on a vote that is no signature. The audit entry of the decision never carries the name — the log is kept for good | CHY-281, E6, migration 053 | `tests/integration/test_gate_signatures_db.py::test_outside_gxp_mode_the_vote_is_bound_and_carries_no_plain_name`, `tests/integration/test_gate_signatures_db.py::test_the_check_keeps_a_signature_complete_and_a_plain_name_out_of_other_votes`, `tests/integration/test_gate_signatures_db.py::test_the_audit_entry_carries_meaning_and_checksum_but_not_the_name`, `tests/test_gate_signature.py::TestEveryVoteIsBoundToTheInput::test_outside_gxp_mode_the_vote_carries_the_checksum_and_no_name` |
| Run content is cleared before the run's trace is deleted | ADR-046, `cc retention purge` | `tests/integration/test_retention_purge_db.py::test_content_expires_before_the_trace_and_unfinished_runs_are_left_alone` |
| Every table has a retention class — none escapes the periods | ADR-046, `kernel/retention.py` | `tests/integration/test_retention_db.py::test_every_table_in_the_database_is_in_the_inventory` |
| The application log writes a request as its route template, status and actor UUID — no value from the path, no query string, no client address; the server's own access line, which wrote the last two, is off | CHY-97, `api/request_log.py` | `tests/test_request_log.py::TestTheRequestLine::test_without_a_token_the_line_has_route_status_and_no_query`, `tests/test_request_log.py::TestTheRequestLine::test_a_signed_in_request_names_its_actor_by_uuid`, `tests/test_request_log.py::TestInstall::test_the_server_writes_through_the_app_log_and_its_access_line_is_off` |
| The list of runs shows what ran, how it ended and who started it — no input, result or error text; the content is read on the run, one at a time | CHY-286, `contexts/orchestration/store.py` (`runs`) | `tests/test_run_list.py::TestTheList::test_a_row_carries_no_content`, `tests/integration/test_audit_search_db.py::TestTheRunList::test_a_row_names_the_starter_and_carries_no_content` |
| The account report lists an account erased under Art. 17 without a name — its role, periods and history stay, as evidence of who had access — and carries no identity-provider subject for any account | CHY-288, `kernel/account_report.py` (`assemble`), `kernel/identity.py` (`accounts`) | `tests/test_account_report.py::TestAssemble::test_an_erased_account_is_listed_without_a_name`, `tests/integration/test_account_report_db.py::TestTheReportReadsWhatWasWritten::test_a_technical_account_is_marked_and_an_erased_one_has_no_name` |
| When an account was last used is one value per account, written at most once an hour by a single conditional UPDATE, with no history and no audit entry | CHY-288, migration 056, `kernel/identity.py` (`_note_seen`) | `tests/test_actor_provisioning.py::TestLastSeen::test_the_throttle_is_in_the_statement_not_in_a_read_before_it`, `tests/integration/test_actor_last_seen_db.py::TestTheThrottle::test_a_request_is_noted_and_the_next_within_the_hour_writes_nothing`, `tests/integration/test_actor_last_seen_db.py::TestTheThrottle::test_noting_writes_no_audit_entry_and_the_chain_stays` |
| Anonymizing an account clears when it was last used; a request in flight cannot put it back, and the database refuses it on an erased account | CHY-288, migration 056, `kernel/identity.py` (`anonymize_actor`) | `tests/test_actor_anonymize.py::TestAnonymize::test_the_last_request_goes_with_the_person`, `tests/integration/test_actor_last_seen_db.py::TestErasure::test_an_erasure_clears_it_and_a_late_request_cannot_restore_it`, `tests/integration/test_actor_last_seen_db.py::TestErasure::test_the_database_refuses_an_erased_account_with_a_last_request` |
| An audit entry carries only the fields the event catalog names for its event; a field nobody declared — a value, a text — is refused before it reaches the log, which is never deleted (CHY-298) | `kernel/audit_events.py`, `gxp/records-and-audit-trail.md` | `tests/test_audit_events.py::TestWriteAuditChecksBeforeItWrites::test_an_undeclared_field_is_never_inserted`, `tests/test_audit_events.py::TestTheCheckAtWriteTime::test_a_field_the_catalog_does_not_name_is_refused` |

### Confidentiality

| Measure | Where | Shown failing by |
|---|---|---|
| Every route of the API except `/v1/health` needs a token; no setting turns this off. The interactive documentation (`/docs`, `/redoc`, `/openapi.json`) is off by default; a deployment that switches it on with `API_DOCS=true` serves the contract without a token, never data | CHY-192 | `tests/test_no_auth_bypass.py::TestNoRouteAnswersWithoutAToken::test_without_a_token_the_answer_is_401` |
| A model below the data class of the scope is never called | ADR-041 | `tests/test_scope_data_class.py::TestCeiling::test_a_cloud_model_may_not_see_critical_data` |
| A scope nobody classified counts as `critical`; the strictest class on the chain wins | ADR-041 | `tests/test_scope_data_class.py::TestEffectiveClass::test_nobody_declared_means_critical`, `tests/test_scope_data_class.py::TestEffectiveClass::test_the_strictest_on_the_chain_wins_not_the_deepest` |
| Only whoever started a run uploads its documents; whoever does not see the run does not see them | ADR-049, migration 041 | `tests/test_run_documents.py::TestWhoMayUpload::test_only_the_starter`, `tests/integration/test_run_isolation_db.py::TestWhoSeesAWorkflowRun::test_the_documents_follow_the_run` |
| A run is visible only to whoever started it, to the members of its workflow's scope and of the scopes above, and to `admin`; a pilot run to its starter and `admin`, and the names of a pilot's input files, like the start of a pilot run, only from `contributor` up | CHY-92, migration 035, CHY-323 | `tests/test_pilots.py::TestWhoSeesAndStartsPilotRuns::test_a_consumer_sees_no_file_names`, `tests/test_pilots.py::TestWhoSeesAndStartsPilotRuns::test_a_consumer_starts_no_run`, `tests/integration/test_run_isolation_db.py::TestWhoSeesAWorkflowRun::test_a_member_of_another_scope_does_not`, `tests/integration/test_run_isolation_db.py::TestWhoSeesAWorkflowRun::test_a_stranger_does_not`, `tests/integration/test_run_isolation_db.py::TestWhoSeesAPilotRun::test_a_member_of_any_scope_does_not` |
| A membership ends by revocation with a date and a person, never by deletion: from that moment the person no longer sees the runs of the scope and the scopes below, what they saw under it stays provable, `/v1/me` names current memberships only, and a revocation is not undone — the way back is a new grant, a row of its own | CHY-256, migration 051 | `tests/integration/test_scope_membership_revocation_db.py::test_after_the_revocation_the_runs_of_the_scope_and_below_are_gone`, `tests/integration/test_scope_membership_revocation_db.py::test_the_row_stays_with_date_and_revoker`, `tests/integration/test_scope_membership_revocation_db.py::test_me_lists_current_only_and_the_scope_lists_the_history`, `tests/integration/test_scope_membership_revocation_db.py::test_a_revocation_is_not_undone_not_even_by_the_owner`, `tests/integration/test_scope_membership_revocation_db.py::test_the_application_cannot_delete_a_membership` |
| Who had access where and when, and who took it away, is read by `admin` of the installation only (`include_revoked`); the list every signed-in user reads shows the current members | CHY-256 | `tests/integration/test_scope_membership_revocation_db.py::test_the_history_is_for_admin_of_the_installation_only`, `tests/test_scopes_api.py::TestWhatCountsAsAMembership::test_the_history_is_403_below_admin_and_nothing_is_read` |
| Members are managed by `admin` of the installation or by a current scope admin — a membership with role `scope_admin` in the scope or one above it, which manages the scope and everything below, nothing above, nothing beside, nothing once revoked, and nothing else; the other membership roles, `admin` included, manage nothing | CHY-256, `kernel/scopes.py` (`may_manage_members`) | `tests/integration/test_scope_membership_revocation_db.py::test_a_scope_admin_manages_the_project_and_its_sub_project`, `tests/integration/test_scope_membership_revocation_db.py::test_but_nothing_above_and_nothing_beside`, `tests/integration/test_scope_membership_revocation_db.py::test_a_revoked_scope_admin_manages_nothing`, `tests/integration/test_scope_membership_revocation_db.py::test_a_grant_waits_for_a_revocation_of_the_right_it_rests_on`, `tests/integration/test_scope_membership_revocation_db.py::test_a_membership_with_role_admin_manages_nothing_scope_admin_does`, `tests/integration/test_scope_membership_revocation_db.py::test_scope_admin_gives_no_installation_right`, `tests/test_scopes_api.py::TestMayManageMembers::test_a_scope_admin_elsewhere_manages_nothing_here` |
| A run's audit trail goes to the people who see the run, and so does that of a pilot run and of a drawn direct call; anyone else gets 404, as from the run itself | CHY-303, `api/v1/audit.py` | `tests/test_audit_log.py::TestHistoryFollowsTheObject::test_a_hidden_object_answers_404_and_the_log_is_not_read`, `tests/integration/test_run_isolation_db.py::TestWhoSeesAWorkflowRun::test_its_history_follows_the_run`, `tests/integration/test_run_isolation_db.py::TestWhoSeesAPilotRun::test_its_history_follows_the_run`, `tests/integration/test_direct_call_samples_db.py::test_its_history_goes_to_the_same_people` |
| The report of a run carries its audit trail, so it keeps the bar of the run's history: from `reviewer` up and only for a run the caller sees; anyone else gets 403 or 404 and leaves no entry. Every retrieval is recorded before the report is returned, through `cc report run` without a person | CHY-287, `contexts/orchestration/service.py` (`run_report`) | `tests/integration/test_run_report_db.py::TestWhoGetsIt::test_below_reviewer_it_is_refused_and_leaves_nothing`, `tests/integration/test_run_report_db.py::TestWhoGetsIt::test_a_reviewer_who_does_not_see_the_run_gets_not_found_and_leaves_nothing`, `tests/integration/test_run_report_db.py::TestWhoGetsIt::test_every_retrieval_is_recorded_and_is_the_last_entry_of_its_trail` |
| A copy of everything is made only on the host, never through the API; its directory and files are for their owner only, and the mapping keys stay out of it — whoever is to read the values gets them separately | CHY-289, `cli/export.py`, `kernel/export.py` | `tests/test_export.py::TestTheDirectory::test_a_new_directory_is_for_its_owner_only`, `tests/integration/test_export_db.py::TestValuesStayAsStored::test_the_input_holds_the_placeholder_and_the_mapping_opens_only_with_the_key` |
| Searching the audit trail keeps the bar of CHY-31 for combined filters: one object's history from `reviewer` up; a person filter, or a search across objects by kind, action, period or reason, only `admin` — for a page and for an export alike. The list of runs shows only runs the reader could open, and somebody else's runs by starter only to `admin` | CHY-286, `kernel/audit_search.py` (`AuditQuery.minimum_role`), `contexts/orchestration/service.py` (`list_runs`) | `tests/test_audit_search.py::TestTheBarFollowsTheQuestion::test_one_object_is_review_material_a_person_or_the_whole_log_is_not`, `tests/test_audit_search.py::TestSearchRoute::test_a_reviewer_does_not_search_across_objects`, `tests/test_audit_search.py::TestExportRoute::test_the_bar_of_a_page_applies_and_a_refusal_records_nothing`, `tests/integration/test_audit_search_db.py::TestTheRunList::test_each_reader_gets_the_runs_they_could_open`, `tests/integration/test_audit_search_db.py::TestTheRunList::test_somebody_elses_runs_need_admin_ones_own_do_not` |
| The account report — who had which access, when, granted and revoked by whom, for every account at once — goes to `admin` only, and never to a technical account, whatever its role: the review is a person's task, and a copy taken by an automation goes wherever it writes | CHY-288, `kernel/account_report.py` (`report`) | `tests/test_account_report.py::TestReport::test_below_admin_it_is_refused_before_anything_is_read`, `tests/test_account_report.py::TestReport::test_a_technical_account_is_refused_even_as_admin`, `tests/integration/test_account_report_db.py::TestWhoTakesIt::test_a_reviewer_and_a_technical_admin_get_nothing_and_leave_no_record` |
| A query that does not say for whom it reads sees no run and writes none — a forgotten filter stays closed | CHY-92, `kernel/acting.py` | `tests/integration/test_run_isolation_db.py::TestWithoutSayingForWhom::test_a_query_sees_no_rows`, `tests/integration/test_run_isolation_db.py::TestWithoutSayingForWhom::test_nothing_is_written` |
| Every table that holds run content is under row-level security | CHY-92, `kernel/retention.py` | `tests/integration/test_run_isolation_db.py::test_every_table_with_content_has_row_security` |
| The API refuses to start as a superuser, an owner, or with `BYPASSRLS`, `CREATE` or `TEMP` | CHY-85, `kernel/least_privilege.py` | `tests/test_app_privileges.py::TestEveryEntryChecks::test_the_api_refuses_to_start_and_closes_its_pool`, `tests/integration/test_app_role_db.py::test_the_owner_is_refused_at_start` |
| The API's role may change an account only in the columns it writes — it notes the last request but cannot change an account's id or when it was created; UPDATE on `actors` is granted per column, not on the table | CHY-288, migration 056, `kernel/retention.py` (`update_columns`) | `tests/test_app_privileges.py::TestTheMigrationsAreTheInventory::test_the_actors_may_be_noted_but_not_redated`, `tests/integration/test_actor_last_seen_db.py::TestTheColumnGrant::test_the_application_cannot_redate_or_renumber_an_account` |
| No credentials in the image | CHY-85, `.dockerignore` | `tests/test_image_contents.py::test_environment_files_never_reach_the_build_context` |
| A run's mapping is encrypted in the application, bound to its run, under a key the database never sees | CHY-234, `kernel/mapping_cipher.py` | `tests/test_mapping_cipher.py::TestWhatDoesNotOpen::test_not_for_another_run`, `tests/integration/test_run_placeholders_db.py::test_the_values_are_kept_in_the_sealed_mapping` |
| The values are put back only for whoever started the run and, from `reviewer` up, whoever sees it | CHY-234 | `tests/integration/test_run_placeholders_db.py::TestResolving::test_a_colleague_without_the_role_reads_placeholders_only`, `tests/integration/test_run_placeholders_db.py::TestResolving::test_someone_who_does_not_see_the_run_learns_nothing` |
| The API does not start without the mapping key | CHY-234 | `tests/test_run_placeholders.py::TestTheKey::test_the_api_does_not_start_without_one` |
| An error that leaves the installation — an answer, a failed run, the audit log — names no internal address and no text of a gateway or library; it carries the request id, and the details stay in the application log | CHY-97, `core/errors.py` | `tests/test_complete.py::test_a_gateway_failure_leaves_without_its_host`, `tests/test_complete.py::test_a_fallback_is_written_to_the_audit_log`, `tests/test_workflow_advance.py::test_a_foreign_exception_ends_the_run_instead_of_leaving_it_running`, `tests/test_request_log.py::TestAnUnexpectedError::test_the_answer_is_a_500_with_its_id_and_nothing_else`, `tests/test_workflow_advance.py::TestEveryFailureAfterTheClaimIsRecorded::test_a_guard_that_raises_ends_the_run_and_stays_loud`, `tests/test_workflow_advance.py::TestEveryFailureAfterTheClaimIsRecorded::test_a_result_the_store_refuses_ends_the_run_and_stays_loud` (CHY-327: judging the edges and recording the result, too) |

### Integrity

| Measure | Where | Shown failing by |
|---|---|---|
| The audit log refuses UPDATE, DELETE and TRUNCATE, even from the owner of the table | ADR-009, migration 011 | `tests/integration/test_governance_triggers.py::TestAuditLogIsAppendOnly::test_rewriting_the_log_is_refused` |
| The application's role cannot bypass the triggers — no grant, no ownership, no replication role | CHY-85, migration 033 | `tests/integration/test_app_role_db.py::test_what_the_triggers_guard_is_out_of_reach` |
| A block gets a new version only through `cc_supersede_block` | ADR-009, migration 034 | `tests/integration/test_app_role_db.py::TestSupersession::test_setting_the_flag_yourself_is_refused` |
| A deeper scope cannot loosen an inherited privacy rule | ADR-017 | `tests/test_privacy_ratchet.py::TestTheRatchet::test_the_case_adr_017_demanded` |
| Every audit entry carries the role its actor held at that moment, copied by a trigger at the insert; a later role change does not rewrite it, a value the caller passes does not survive it, and an entry without a person has none | CHY-285, migration 050 | `tests/integration/test_audit_completeness_db.py::TestTheRoleAtTheTime::test_the_role_stays_what_it_was_when_the_actor_changes_role`, `tests/integration/test_audit_completeness_db.py::TestTheRoleAtTheTime::test_a_value_the_caller_passes_is_overwritten`, `tests/integration/test_audit_completeness_db.py::TestTheRoleAtTheTime::test_an_entry_without_a_person_has_no_role` |
| Every service function that changes state writes an audit entry in its transaction, or is named with the reason it does not; a new writer without one fails the suite | CHY-285 | `tests/test_audit_ratchet.py::test_every_writer_is_audited_or_exempt_with_a_reason`, `tests/test_audit_ratchet.py::test_no_exempt_entry_is_stale` |
| A released workflow version is frozen in the database, not only in the API: no node, edge, name or risk class of an active or retired version changes, not even for the owner of the tables; a retired version is not reinstated | CHY-291, migration 052 | `tests/integration/test_workflow_versions_db.py::TestFrozen::test_a_released_graph_is_frozen_in_the_database`, `tests/integration/test_workflow_versions_db.py::TestFrozen::test_a_released_definition_is_frozen_too` |
| A workflow changes by a new version: the whole graph is copied — every column of the table, held to the catalog —, activating the new version retires the active one in the same transaction, and the audit entry carries the SHA-256 of the definition that was validated; the reason given for a new version goes into that log for good, so it is read with the shipped redaction rules first and refused where they find an identifier — a name nobody lists they do not find (CHY-235) | CHY-291, CHY-279 (`kernel.redaction.identifier_categories_in`), `kernel/digest.py` | `tests/integration/test_workflow_versions_db.py::test_the_copy_names_every_column_of_the_table`, `tests/integration/test_workflow_versions_db.py::test_activating_the_new_version_retires_the_old_one_in_the_same_act`, `tests/test_workflow_versions.py::test_a_reason_that_looks_like_personal_data_is_refused_before_anything_is_read`, `tests/integration/test_workflow_versions_db.py::test_a_reason_that_looks_like_personal_data_is_refused_and_nothing_is_written` |
| An exported CSV cell that a spreadsheet would run as a formula — a user name from the identity provider, say — is prefixed with `'`, so opening the export runs nothing | CHY-286, `kernel/audit_search.py` (`neutralise_cell`) | `tests/test_audit_search.py::TestCsv::test_a_cell_that_would_run_as_a_formula_is_made_inert`, `tests/test_audit_search.py::TestCsv::test_a_name_from_the_identity_provider_cannot_run_in_a_spreadsheet` |
| The same for the account report as CSV: a user name such as `=HYPERLINK(…)` from the identity provider runs nothing when the file is opened | CHY-288, `kernel/account_report.py` (`csv_lines`) | `tests/test_account_report.py::TestCsvCells::test_a_name_from_the_identity_provider_cannot_run_as_a_formula` |
| What a model or a person wrote reaches no form of a run's report as markup: escaped in the HTML page, which is sent with a policy that lets it load and run nothing; escaped in Markdown and fenced longer than any backticks inside; escaped for reportlab, whose `<img>` would read a file from the server's disk into the PDF | CHY-287, `contexts/orchestration/report.py` | `tests/test_run_report.py::TestThePage::test_markup_from_a_model_or_a_person_arrives_as_text`, `tests/test_run_report.py::TestTheMarkdown::test_html_in_text_is_escaped_and_stored_data_cannot_leave_its_fence`, `tests/test_run_report.py::TestThePdf::test_markup_is_printed_and_no_file_is_read`, `tests/test_run_report.py::TestTheRoute::test_the_page_comes_with_a_policy_that_lets_it_load_and_run_nothing` |
| The report of a run says what `cc verify` says about it — unchanged, content cleared by the purge, or changed — and offers lines to sign on paper only for a sealed, unchanged record | CHY-287, `contexts/orchestration/report.py` (`seal_now`) | `tests/integration/test_run_report_db.py::TestWhatTheSealSays::test_a_changed_output_shows`, `tests/integration/test_run_report_db.py::TestWhatTheSealSays::test_content_cleared_by_hand_shows_and_by_the_purge_does_not`, `tests/test_run_report.py::TestThePage::test_any_other_record_gets_none` |
| An export is recorded before it reads, holds every row of every table from one snapshot, and can be checked: one changed byte, a missing or a slipped-in file fails `cc export --verify` | CHY-289, `kernel/export.py` | `tests/integration/test_export_db.py::TestEverythingIsInIt::test_the_export_is_recorded_before_it_reads_and_the_copy_holds_the_record`, `tests/test_export.py::TestCheckingACopy::test_one_changed_byte_is_found`, `tests/test_export.py::TestCheckingACopy::test_a_missing_and_a_slipped_in_file_are_found` |
| Every audit entry gets a link in a hash chain when its transaction commits — SHA-256 over the link before and every column of the entry, also for the entry SQL writes itself; parallel writers get one chain, no fork; the links refuse change even from the owner, and the application cannot write one | CHY-290, migration 055 | `tests/integration/test_audit_chain_db.py::TestEveryEntryIsChained::test_writers_in_parallel_get_one_chain_and_no_fork`, `tests/integration/test_audit_chain_db.py::TestEveryEntryIsChained::test_an_entry_sql_writes_itself_is_chained_too`, `tests/integration/test_audit_chain_db.py::TestOneForm::test_sql_computes_the_fixed_value_python_does`, `tests/integration/test_audit_chain_db.py::TestTheChainIsAppendOnly::test_the_application_cannot_write_a_link` |
| `cc verify` recomputes every link outside the database and names each changed, removed or slipped-in entry and each switched-off trigger at its place; it ends with a non-zero code and records every check it makes | CHY-290, `kernel/audit_chain.py`, `cli/verify.py` | `tests/integration/test_audit_chain_db.py::TestWhatTheOwnerDidIsFound::test_a_changed_entry_is_found_at_its_link`, `tests/integration/test_audit_chain_db.py::TestWhatTheOwnerDidIsFound::test_an_entry_removed_with_its_link_leaves_a_gap`, `tests/integration/test_audit_chain_db.py::TestWhatTheOwnerDidIsFound::test_an_entry_slipped_in_with_the_chain_switched_off`, `tests/test_cli_verify.py::TestTheCommand::test_nothing_wrong_exits_0_and_something_wrong_exits_1` |
| A chain recomputed completely after a change — or cut short at its end — fails against a head taken before and kept outside the database (E2) | CHY-290, `cc verify --expect` | `tests/integration/test_audit_chain_db.py::TestWhatTheOwnerDidIsFound::test_a_recomputed_chain_passes_alone_and_fails_against_an_anchor_taken_before`, `tests/integration/test_audit_chain_db.py::TestWhatTheOwnerDidIsFound::test_a_chain_cut_at_its_end_is_found_by_an_older_anchor` |
| Every end of a workflow run seals its record — the SHA-256 of its trace and of its content in the log, never content and never a name; the trace includes the signatures at its gates and the signing requests made there (merge with CHY-280 to CHY-282), and a table of runs that is neither sealed nor named with its reason fails the tests; `cc verify` names a run whose rows no longer give them, and one cleared or deleted without a purge or expiry that names it | CHY-290, `contexts/orchestration/seal.py` | `tests/integration/test_run_seal_db.py::TestEveryEndIsSealed::test_a_signature_and_the_requests_at_its_gate_are_sealed`, `tests/test_run_seal.py::TestEveryColumnIsDecided::test_every_table_of_a_run_is_sealed_or_named`, `tests/test_run_seal.py::TestTheChecksums::test_the_entry_carries_checksums_and_counts_never_content`, `tests/integration/test_run_seal_db.py::TestTheCheck::test_a_changed_output_is_found`, `tests/integration/test_run_seal_db.py::TestTheCheck::test_content_cleared_by_hand_is_found_and_by_the_purge_is_not`, `tests/integration/test_run_seal_db.py::TestTheCheck::test_a_run_deleted_by_hand_is_found_and_by_the_purge_is_not`, `tests/test_run_seal.py::TestEveryEndIsSealed::test_no_end_is_set_past_end_run` |

### Intervenability

| Measure | Where | Shown failing by |
|---|---|---|
| No path from a model call leaves a workflow without a human gate | ADR-028, workflow validation | `tests/test_workflow_graph.py::TestReviewCoverage::test_a_branch_that_bypasses_the_review_is_refused` |
| A run that cannot go on while tokens wait at a join ends as `failed`, never as `complete`; validation warns about a `wait_all` join with a branch that may not be taken, and the release records the warning | CHY-325, `runner.plan`, workflow validation | `tests/test_workflow_runner.py::TestJoinPolicies::test_a_wait_all_join_left_waiting_fails_the_run_instead_of_completing_it`, `tests/test_workflow_advance.py::TestAJoinThatCanNeverFire::test_the_run_fails_at_the_join_rather_than_completing`, `tests/integration/test_join_never_ready_db.py::test_a_run_left_waiting_at_a_join_ends_failed_and_says_where`, `tests/test_workflow_graph.py::TestJoinWarnings::test_a_branch_behind_a_guard_is_warned_about` |
| A rejection at the gate ends the run | Art. 14(4)(d) AI Act | `tests/test_workflow_advance.py::TestOversight::test_rejecting_ends_the_run_as_rejected_not_failed` |
| A run can be stopped — by whoever started it, and from `reviewer` up by whoever sees it; run and open nodes end as `cancelled`, recorded as no decision at the gate; a node still working when the stop arrives does not move the run on | Art. 14(4)(e) AI Act, CHY-200, migration 038 | `tests/integration/test_run_cancel_db.py::test_at_the_gate_run_and_gate_end_cancelled_and_nobody_decided`, `tests/integration/test_run_cancel_db.py::test_without_the_role_refused_without_seeing_the_run_not_found`, `tests/integration/test_run_cancel_db.py::test_a_node_still_working_when_the_stop_arrives_does_not_move_the_run` |
| A gate's time limit acts: past it the run ends as `expired` or escalates to a further gate — never recorded as a decision, audited without a person; a decision made in the meantime stands | ADR-050, CHY-254, migration 042 | `tests/integration/test_gate_expiry_db.py::test_past_its_time_limit_a_rejecting_gate_ends_the_run_expired`, `tests/integration/test_gate_expiry_db.py::test_an_escalating_gate_hands_the_run_to_the_higher_gate`, `tests/integration/test_gate_expiry_db.py::test_a_decision_that_came_first_wins` |
| A gate asks for at least what the scope's data class and the workflow's risk class ask; left unclassified, both count as the strictest; a stricter classification applies to the next gate a run reaches, and the audit log says which level applied and why | CHY-223, ADR-050, migration 044 | `tests/integration/test_review_levels_db.py::test_activation_refuses_one_approver_in_an_unclassified_scope`, `tests/integration/test_review_levels_db.py::test_a_workflow_nobody_classified_is_refused_in_a_low_scope_too`, `tests/integration/test_review_levels_db.py::test_a_scope_classified_stricter_after_the_release_asks_for_more` |
| At `sample`, which only the lowest data class and risk class allow, a share of the passes is judged afterwards: the queue is visible to whoever may see the run and to nobody else, a verdict is given once from `reviewer` up, its reason is stored with placeholders and cleared with the content, and a stricter classification makes the gate wait for a person | CHY-223, ADR-050, migration 045 | `tests/integration/test_review_samples_db.py::test_the_table_itself_hides_the_sample`, `tests/integration/test_review_samples_db.py::test_a_verdict_once_from_reviewer_up_audited`, `tests/integration/test_review_samples_db.py::test_the_reason_is_stored_with_placeholders`, `tests/integration/test_review_samples_db.py::test_the_reason_goes_with_the_content_and_the_row_with_the_run`, `tests/integration/test_review_samples_db.py::test_a_stricter_scope_makes_the_sample_gate_wait` |
| At a gate with areas each area casts one vote, and only a current member of it: the database refuses a vote without membership, a second vote for an area, and one person for two areas; a revoked membership keeps its votes and takes no new one | CHY-180, ADR-050, migration 043 | `tests/integration/test_review_areas_db.py::test_the_database_refuses_a_vote_without_membership`, `tests/integration/test_review_areas_db.py::test_the_database_refuses_a_second_vote_for_an_area`, `tests/integration/test_review_areas_db.py::test_the_database_refuses_one_person_for_two_areas`, `tests/integration/test_review_areas_db.py::test_a_revoked_member_votes_no_more` |
| Differing votes of the areas are neither approval nor rejection: the decision goes to a higher authority, and the gate waits until every area has voted | CHY-180, MaRisk BTO 1.1 Tz. 6 | `tests/integration/test_review_areas_db.py::test_differing_votes_go_up_to_the_credit_committee`, `tests/integration/test_review_areas_db.py::test_a_rejection_alone_does_not_close_the_gate` |
| An escalation leads only to a gate that asks for at least as many people; a gate that escalates on timeout without such a connection is refused | ADR-050 | `tests/test_gate_expiry.py::TestGateActivationRules::test_the_higher_authority_may_not_ask_for_fewer_people`, `tests/integration/test_gate_expiry_db.py::test_activation_refuses_an_escalation_without_an_edge` |
| The reason for stopping a run is stored with placeholders | CHY-200 | `tests/integration/test_run_cancel_db.py::test_the_reason_is_stored_with_placeholders` |
| Cancelling a pilot run at its gate is not recorded as a rejection | CHY-153 | `tests/integration/test_pilot_lifecycle.py::test_a_run_cancelled_at_the_gate_ends_as_cancelled_not_as_a_rejection` |
| Only someone who may see a run decides at its gate; the role alone is not enough | CHY-92 | `tests/integration/test_run_isolation_db.py::TestDecidingNeedsToSeeTheRun::test_a_reviewer_outside_the_scope_cannot_decide` |
| A technical account (group `chy-service-accounts`) never decides at a gate — of a workflow or of a pilot —, never judges a sample and never activates a workflow version, whatever its role and membership; the decision stays open for a person | CHY-275, CHY-291, CHY-321, `contexts/orchestration/service.py`, `contexts/pilots/service.py` | `tests/test_pilots.py::test_a_technical_account_does_not_decide_at_the_pilot_gate`, `tests/integration/test_run_isolation_db.py::TestTechnicalAccountsDoNotDecide::test_not_even_as_a_member_of_the_scope`, `tests/integration/test_direct_call_samples_db.py::test_a_technical_account_does_not_judge`, `tests/test_workflow_advance.py::TestTechnicalAccountsDoNotDecide::test_it_is_refused_and_the_gate_stays_as_it_was`, `tests/test_workflow_versions.py::test_a_technical_account_does_not_activate_a_version` |
| A scope's GxP mode is switched on in two steps by two different people of role `architect` or `admin`, technical accounts excluded; it is inherited by every scope below and never switched off — the database refuses the requester as approver and a second switch for a scope, and the application holds no right to change or remove a switch. Before the switch, the open request can be withdrawn once, with a reason, by whoever asked or by `architect` and above, never by a technical account; a withdrawn request is never approved, and the withdrawal is recorded with its reason. The reason is kept for good, so it is read with the shipped redaction rules before it is stored and refused where they find an e-mail address, an IBAN, a phone number, a tax id, an insurance number or a labelled date of birth — a name without a list they do not find (CHY-235). What the mode changes at a gate and in the records comes with its own measures: who may decide is in place (CHY-275, CHY-284, CHY-338, the three rows at the end of this table), the others follow (CHY-283, CHY-280 to CHY-282, CHY-302) | CHY-279, migration 049, `kernel/gxp_mode.py` | `tests/integration/test_gxp_mode_db.py::test_the_person_who_asked_cannot_approve_and_the_request_stays_open`, `tests/integration/test_gxp_mode_db.py::test_the_database_itself_refuses_the_same_person`, `tests/integration/test_gxp_mode_db.py::test_a_technical_account_neither_asks_nor_approves`, `tests/integration/test_gxp_mode_db.py::test_a_scope_below_is_in_gxp_mode_without_a_row_of_its_own`, `tests/integration/test_gxp_mode_db.py::test_the_switch_is_on_for_good`, `tests/test_gxp_mode.py::TestReadingTheChain::test_below_it_cannot_be_loosened_because_no_row_can_say_off`, `tests/integration/test_gxp_mode_db.py::test_withdrawn_once_is_closed_for_withdrawal_and_approval_but_open_for_a_new_request`, `tests/integration/test_gxp_mode_db.py::test_an_approval_and_a_withdrawal_of_one_request_never_both_land`, `tests/integration/test_gxp_mode_db.py::test_every_writer_waits_for_the_scopes_lock`, `tests/integration/test_gxp_mode_db.py::test_a_technical_account_and_a_bystander_below_architect_are_refused`, `tests/integration/test_gxp_mode_db.py::test_the_database_itself_refuses_a_second_withdrawal_and_a_blank_or_overlong_reason`, `tests/integration/test_gxp_mode_db.py::test_a_reason_that_looks_like_personal_data_is_refused_and_nothing_is_written`, `tests/test_redaction.py::TestIdentifierCategoriesIn::test_a_near_miss_passes_as_the_redaction_lets_it_pass` |
| Four eyes: two different people; whoever edited a draft does not approve it; technical accounts never approve a rule that sends data to a hosted model | ADR-045, CHY-176 | `tests/test_workflow_advance.py::TestFourEyes::test_the_same_person_cannot_approve_twice`, `tests/integration/test_four_eyes_db.py::test_whoever_edited_the_draft_cannot_approve_it_and_a_third_person_can`, `tests/integration/test_four_eyes_db.py::test_a_technical_account_is_marked_by_its_group_and_approves_no_cloud_rule` |
| Switching off a shipped redaction rule needs a second person | ADR-018 | `tests/integration/test_redaction_rules_db.py::test_switching_off_at_the_top_needs_a_second_person` |
| A direct call (`/v1/complete`) answers only where an answer may be used unchecked — data `public` or `internal`, direct calls classified `minimal` — and refuses elsewhere before any model is asked; unclassified counts as `high` | CHY-199, ADR-050, migration 047 | `tests/test_direct_calls.py::TestTheRule::test_direct_calls_answer_only_for_low_data_and_minimal_risk`, `tests/test_direct_calls.py::TestTheEndpointThatAnswers::test_an_unclassified_scope_is_refused_before_any_model_is_asked` |
| Where a direct call answers, a share is judged afterwards: set with `minimal` and only there, the highest along the chain; a drawn call is kept with placeholders only, visible to its caller, its scope's members and admin, judged once from `reviewer` up with its reason replaced too, and cleared and deleted by the periods; without a share no answer | CHY-269, ADR-050, migration 048 | `tests/test_complete.py::test_a_drawn_call_is_kept_with_placeholders_and_named_in_the_answer`, `tests/test_complete.py::test_minimal_without_a_share_is_refused_before_any_model_is_asked`, `tests/integration/test_direct_call_samples_db.py::test_the_caller_the_scope_and_admin_see_it_and_nobody_else`, `tests/integration/test_direct_call_samples_db.py::test_the_reason_is_kept_with_placeholders`, `tests/integration/test_direct_call_samples_db.py::test_the_periods_clear_the_content_then_delete_the_row` |
| Where a workflow counts as high-risk — `risk_class = high`, or none, which counts as `high` — its scope keeps the run trace and the run content at least six months (AI Act Art. 26(6)): activating it below is refused, and so is a change of a period that shortens it below six months there, set in the scope, further up, or removed so a shorter one is inherited; lengthening is always taken | CHY-266, ADR-046 | `tests/integration/test_high_risk_retention_db.py::test_a_high_risk_workflow_is_not_activated_where_logs_go_sooner`, `tests/integration/test_high_risk_retention_db.py::test_shortening_below_six_months_is_refused_and_kept_nowhere`, `tests/integration/test_high_risk_retention_db.py::test_a_parent_shortened_below_six_months_is_refused_for_the_child`, `tests/integration/test_high_risk_retention_db.py::test_a_limited_workflow_is_not_held_to_it` |
| In a scope in GxP mode nothing is decided or changed without a reason: a decision at a gate — approval and rejection alike —, the stopping of a run, a verdict on a sample, a change to a published block, a change of a retention period and a new version of a workflow are refused without one, and whitespace is not one. The mode is read when the decision is made, so a run that waited at its gate while the scope was switched on is held to it. Where the reason is kept follows what it is: at a gate, on a stop and on a sample it is content of the run — stored with the run's placeholders, cleared with the run's content, and the audit entry says that one was given and names the row that holds it, never the text; for a block, a period and a version it is the audit entry itself and kept for good, so it is read with the shipped redaction rules first and refused where they find an identifier, in GxP mode and outside it — a name nobody lists they do not find (CHY-235) | CHY-283, `kernel/gxp_mode.py` (`require_reason`), `kernel/redaction.py` (`refuse_identifiers_in`) | `tests/integration/test_gxp_reasons_db.py::test_a_decision_at_a_gate_in_gxp_mode_is_refused_without_a_reason`, `tests/integration/test_gxp_reasons_db.py::test_with_a_reason_the_decision_is_taken_and_the_entry_points_at_the_vote`, `tests/integration/test_gxp_reasons_db.py::test_stopping_a_run_in_gxp_mode_is_refused_without_a_reason_and_taken_with_one`, `tests/integration/test_gxp_reasons_db.py::test_a_verdict_on_a_workflow_pass_in_gxp_mode_needs_a_reason`, `tests/integration/test_gxp_reasons_db.py::test_a_verdict_on_a_direct_call_in_gxp_mode_needs_a_reason`, `tests/integration/test_gxp_reasons_db.py::test_superseding_a_published_block_in_gxp_mode_needs_a_reason`, `tests/integration/test_gxp_reasons_db.py::test_a_period_that_reaches_a_gxp_scope_is_not_changed_without_a_reason`, `tests/integration/test_gxp_reasons_db.py::test_removing_a_period_is_a_change_like_any_other`, `tests/integration/test_gxp_reasons_db.py::test_a_new_version_of_a_workflow_in_gxp_mode_needs_a_reason`, `tests/integration/test_gxp_reasons_db.py::test_outside_gxp_mode_a_decision_needs_no_reason`, `tests/integration/test_gxp_reasons_db.py::test_a_blocks_reason_that_carries_an_identifier_is_refused_in_any_scope`, `tests/integration/test_gxp_reasons_db.py::test_a_periods_reason_that_carries_an_identifier_is_refused_in_any_scope` |
| In a scope in GxP mode the retention periods are decisions that stand — no fixed number of days, the regulated user sets them: no workflow is activated while the content period that applies is the one Cohereny shipped (30 days, set by nobody), and the same 30 days are taken once an admin set them; the run trace is never kept for less time than the run content; while a workflow is active there neither period is shortened — set in the scope, further up, or removed so a shorter one or the shipped one is inherited — and lengthening is always taken. A scope is not switched into GxP mode over an active workflow on the shipped period or a scope below whose trace ends before its content: the approval is refused, the request stays open. An activation and a switch that meet take turns under one lock, so the second sees the first | CHY-302, ADR-046, `kernel/retention.py` | `tests/integration/test_gxp_periods_db.py::test_no_workflow_goes_live_in_gxp_mode_on_the_shipped_content_period`, `tests/integration/test_gxp_periods_db.py::test_a_trace_below_the_content_is_refused_in_gxp_mode_and_kept_nowhere`, `tests/integration/test_gxp_periods_db.py::test_shortening_under_an_active_workflow_is_refused_and_kept_nowhere`, `tests/integration/test_gxp_periods_db.py::test_removing_an_override_that_hands_back_the_shipped_default_is_refused`, `tests/integration/test_gxp_periods_db.py::test_lengthening_is_always_taken`, `tests/integration/test_gxp_periods_db.py::test_gxp_mode_is_not_switched_on_over_an_active_workflow_on_the_shipped_period`, `tests/integration/test_gxp_periods_db.py::test_gxp_mode_is_not_switched_on_where_the_trace_ends_before_the_content`, `tests/integration/test_gxp_periods_db.py::test_a_switch_and_an_activation_that_meet_never_both_land`, `tests/integration/test_gxp_periods_db.py::test_outside_gxp_mode_the_shipped_period_is_enough`, `tests/test_gxp_periods.py::TestShippedOrSet::test_an_installation_wide_period_an_admin_set_is_a_decision` |
| A decision at a gate is bound to the SHA-256 of the gate's input as the run stored it, with placeholders; a decision naming another input is refused, in GxP mode one naming none. Every reading recomputes it, and a signature whose input changed reads as unsigned. The application's role may clear a vote's reason and change nothing else of it | CHY-282, E7, migration 053, `kernel/signatures.py` | `tests/integration/test_gate_signatures_db.py::test_the_owner_changing_the_input_makes_the_signature_unsigned`, `tests/integration/test_gate_signatures_db.py::test_the_application_cannot_rewrite_a_vote`, `tests/integration/test_app_role_db.py::test_the_column_updates_are_the_inventory`, `tests/test_gate_signature.py::TestEveryVoteIsBoundToTheInput::test_a_checksum_of_another_input_is_refused_and_nothing_written`, `tests/test_gate_signature.py::TestReadingASignature::test_a_signature_of_a_changed_input_reads_as_unsigned` |
| In a scope in GxP mode a decision at a gate is an electronic signature: it keeps the signer's full name, username and role, the meaning fixed on the gate and the time with its zone; a gate without a meaning is neither activated nor signed at, and a token without the full name is refused | CHY-281, E6, migration 053 | `tests/integration/test_gate_signatures_db.py::test_in_gxp_mode_the_vote_is_a_signature_with_name_role_meaning_and_checksum`, `tests/integration/test_gate_signatures_db.py::test_in_gxp_mode_a_gate_released_without_a_meaning_is_refused_and_nothing_written`, `tests/test_release_four_eyes.py::TestTheActivation::test_in_gxp_mode_a_gate_without_a_meaning_is_not_released`, `tests/test_gate_signature.py::TestInGxpModeADecisionIsASignature::test_without_a_full_name_it_is_refused` |
| In a scope in GxP mode every signature at a gate needs a sign-in of its own: the person first asks to sign one decision on one input, and only a sign-in at the identity provider after that request — the token's `auth_time` — signs it, and only once. The session's sign-in, a renewed token and a sign-in that signed before are refused with 401 `insufficient_user_authentication`, and nothing is written. The request's time is the database's, whatever the insert says; the database refuses a signature without a sign-in, with one from before its request or after its expiry, or under a request for another decision | CHY-280, migration 054, `kernel/signatures.py` | `tests/integration/test_gate_sign_in_db.py::test_through_http_the_sessions_token_is_refused_and_a_new_sign_in_signs`, `tests/integration/test_gate_sign_in_db.py::test_one_sign_in_signs_once_also_for_two_requests_made_before_it`, `tests/integration/test_gate_sign_in_db.py::test_the_requests_time_is_the_databases_whatever_the_insert_says`, `tests/integration/test_gate_sign_in_db.py::test_the_database_refuses_a_sign_in_from_before_the_request`, `tests/integration/test_gate_sign_in_db.py::test_the_database_binds_the_signature_to_the_request_it_names`, `tests/test_gate_sign_in.py::TestASignatureNeedsASignInOfItsOwn::test_the_sessions_sign_in_does_not_sign` |
| Anonymization removes the person and keeps the record (Art. 17) | ADR-016, `POST /v1/admin/actors/{actor_ref}/anonymize` | `tests/integration/test_governance_triggers.py::test_anonymization_removes_the_person_and_keeps_the_record` |
| Whoever started a run — or made a direct call — is too close to its result: in a scope in GxP mode they are refused at the run's gate and for a sample drawn from it, whatever the decision, also for a run that was already waiting when the mode was switched on and for a run of a sub-workflow whose parent run they started; where a run above is out of sight of the person deciding, nobody decides on an assumption. Outside GxP mode their approval is accepted and marked `self_approved` in the audit entry, with a warning in the log and a `Cohereny-Notice` header; a refusal writes no vote, no verdict and no audit entry | CHY-275, E4, `contexts/orchestration/decider.py` | `tests/integration/test_who_decides_db.py::test_in_gxp_mode_the_starter_is_refused_also_for_a_run_already_waiting`, `tests/integration/test_who_decides_db.py::test_a_scope_below_a_gxp_scope_refuses_the_starter_too`, `tests/integration/test_who_decides_db.py::test_in_gxp_mode_the_starter_of_the_parent_run_is_refused`, `tests/integration/test_who_decides_db.py::test_in_gxp_mode_a_parent_run_out_of_sight_refuses_until_someone_sees_it`, `tests/integration/test_who_decides_db.py::test_in_gxp_mode_neither_the_starter_nor_an_admin_judges_a_drawn_pass`, `tests/integration/test_who_decides_db.py::test_in_gxp_mode_neither_the_caller_nor_an_admin_judges_a_direct_call`, `tests/integration/test_who_decides_db.py::test_outside_gxp_mode_the_starters_approval_goes_through_and_is_marked`, `tests/integration/test_who_decides_db.py::test_outside_gxp_mode_a_parent_run_out_of_sight_is_recorded_as_not_known`, `tests/test_decider.py::TestTheNoticeInTheResponse::test_a_self_approved_gate_decision_carries_it` |
| In a scope in GxP mode `admin` never decides at a gate and never judges a sample, also not with a reviewer group and a membership besides: administering the installation and reviewing its results are kept apart. The roles below decide, and outside GxP mode so does `admin` | CHY-284, `contexts/orchestration/decider.py` | `tests/integration/test_who_decides_db.py::test_in_gxp_mode_an_admin_is_refused_whatever_else_they_are`, `tests/integration/test_who_decides_db.py::test_in_gxp_mode_neither_the_starter_nor_an_admin_judges_a_drawn_pass`, `tests/integration/test_who_decides_db.py::test_in_gxp_mode_neither_the_caller_nor_an_admin_judges_a_direct_call`, `tests/test_decider.py::TestAnAdminInGxpMode::test_the_roles_below_decide`, `tests/integration/test_who_decides_db.py::test_outside_gxp_mode_an_admin_decides` |
| In a scope in GxP mode a workflow version is activated by a second person: whoever created it or changed its graph as a draft is refused, so is `admin`, and so is anyone while nothing names who created it; a refusal leaves the version a draft and writes no entry. Outside GxP mode an author's activation is accepted and `workflow.activated` marks it `self_approved` | CHY-338, `contexts/orchestration/decider.py` | `tests/integration/test_release_four_eyes_db.py::test_in_gxp_mode_the_author_is_refused_and_a_second_person_releases`, `tests/integration/test_release_four_eyes_db.py::test_in_gxp_mode_whoever_changed_the_graph_is_refused`, `tests/integration/test_release_four_eyes_db.py::test_in_gxp_mode_an_admin_is_refused`, `tests/integration/test_release_four_eyes_db.py::test_in_gxp_mode_a_version_is_judged_by_its_own_authors`, `tests/integration/test_release_four_eyes_db.py::test_in_gxp_mode_a_version_nobody_created_is_refused`, `tests/integration/test_release_four_eyes_db.py::test_outside_gxp_mode_the_author_releases_and_is_marked`, `tests/test_release_four_eyes.py::TestTheReleaseInGxpMode::test_a_second_person_releases` |

### Transparency

| Measure | Where | Shown failing by |
|---|---|---|
| The periods in force can be read per scope, with where each comes from (Art. 5(2)) | ADR-046, `GET /v1/admin/retention` | `tests/test_retention.py::TestReading::test_for_a_scope_it_says_which_period_applies_and_where_it_comes_from` |
| Changing a period is audited | ADR-046 | `tests/test_retention.py::TestChanging::test_an_admin_sets_a_scope_period_and_the_change_is_audited` |
| Every grant and every revocation of a scope membership is audited with who did it to whom; anyone may end their own membership, and that is marked as such — nobody else's without the right to manage the scope's members | CHY-256 | `tests/integration/test_scope_membership_revocation_db.py::test_the_revocation_is_audited`, `tests/integration/test_scope_membership_revocation_db.py::test_strangers_do_not_revoke_and_an_admin_may_revoke_themselves`, `tests/integration/test_scope_membership_revocation_db.py::test_a_member_without_scope_admin_revokes_only_themselves`, `tests/test_scopes_api.py::TestRevokingAMembership::test_below_admin_without_scope_admin_it_is_403_and_nothing_is_written` |
| A run's transparency record cannot be deleted with the run | migration 015 | `tests/integration/test_governance_triggers.py::test_a_run_with_a_transparency_record_cannot_be_deleted` |
| Every document a run receives is audited with what the scan found, counted and never quoted — also when it found nothing | ADR-049 | `tests/test_run_documents.py::TestWhatIsKept::test_the_audit_counts_and_never_quotes` |
| Every time a run's values are put back, it is audited: who, which run, which steps — never a value | CHY-234 | `tests/integration/test_run_placeholders_db.py::TestResolving::test_every_resolution_is_audited_without_a_value` |
| Every change to the graph of a draft workflow is audited — node added, edge added, edge removed, with the edge named even after it is gone — with the structure in the entry and free text (prompt templates, mappings, schemas) by field name only; creating a workflow records its risk class | CHY-285, ADR-050 | `tests/integration/test_audit_completeness_db.py::test_every_change_to_a_drafts_graph_is_audited_without_its_text`, `tests/integration/test_audit_completeness_db.py::test_a_removed_edge_that_does_not_exist_leaves_no_entry` |
| A run the engine ends is audited as completed or failed, with the node and the kind of failure, never the error text; no person is named, because none acted | CHY-285 | `tests/integration/test_audit_completeness_db.py::test_a_run_the_engine_completes_says_so`, `tests/integration/test_audit_completeness_db.py::test_a_run_the_engine_fails_names_the_node_and_not_the_message` |
| Every answered direct call (`/v1/complete`) is audited: who, which scope, which model was chosen and which answered, which block versions were its context, whether it was drawn for review — never prompt or answer | CHY-285 (CHY-201) | `tests/test_complete.py::test_every_answered_call_is_audited_with_model_and_context_but_without_content`, `tests/test_complete.py::test_no_fallback_entry_when_the_first_candidate_answers` |
| A role set from the command line is audited with its old value, also when the subject is new | CHY-285 | `tests/integration/test_audit_completeness_db.py::test_set_role_records_the_old_value_and_none_for_a_new_subject` |
| The purge entry names the runs and drawn calls it cleared and deleted — their ids, or above a thousand their hash and count — so a run missing from an export can be told from a run taken. The hash is SHA-256 over the sorted ids in lower case, one per line, without a final line break | CHY-285, ADR-046 | `tests/integration/test_audit_completeness_db.py::test_the_purge_names_the_runs_it_cleared_and_deleted`, `tests/test_retention_purge.py::TestWhichRunsAPurgeNames::test_above_the_bound_the_hash_and_the_count_stand_in` |
| Every export of the audit trail is audited — who, which filters, which format — before its first line leaves, in the history of the object it was taken from; whether a reason search was set is recorded, its text never, because the log is kept for good | CHY-286, `kernel/audit_search.py` (`record_export`) | `tests/test_audit_search.py::TestRecordExport::test_who_what_and_which_format_go_into_one_entry`, `tests/test_audit_search.py::TestExportRoute::test_csv_with_header_recorded_before_it_streams`, `tests/integration/test_audit_search_db.py::TestExportIsRecorded::test_the_entry_stands_in_the_objects_history_with_the_role` |
| Every retrieval of the account report is audited — who, which format, from when the changes were asked for, how many accounts — before any of it is returned; without the entry, nothing goes out | CHY-288, `kernel/account_report.py` (`_record`) | `tests/test_account_report.py::TestReport::test_an_admin_takes_it_and_it_is_recorded_before_it_is_returned`, `tests/test_account_report.py::TestReport::test_without_the_record_nothing_goes_out`, `tests/integration/test_account_report_db.py::TestWhoTakesIt::test_every_retrieval_is_recorded_with_format_and_count` |
| Every network connection the product accepts or opens is named in the system description, with the setting that holds its address; a module that opens one more, or a setting that names one more address, fails the suite — and none goes to the supplier | CHY-297, `gxp/system-description.md` §5 | `tests/test_gxp_system_description.py::TestNetwork::test_every_module_that_opens_a_connection_is_listed`, `tests/test_gxp_system_description.py::TestNetwork::test_every_address_setting_has_a_row` |
| What reaches the model provider, and what does not happen to it in the product, is stated in the intended use: the product trains no model — no dependency is a library to train or fine-tune one, and the gateway is called for chat completions only — and a model call carries no sampling parameter and no tool; whether the provider stores a request or trains on it is the operator's contract with the provider (CHY-300) | CHY-300, `gxp/intended-use.md` §5.2, §6 | `tests/test_gxp_intended_use.py::TestNoTraining::test_no_dependency_trains_a_model`, `tests/test_gxp_intended_use.py::TestNoTraining::test_the_product_calls_the_gateway_for_chat_completions_only`, `tests/test_gxp_intended_use.py::TestWhatTheModelReceives::test_the_body_carries_nothing_but_the_call` |

### Unlinkability

| Measure | Where | Shown failing by |
|---|---|---|
| Traces carry the internal actor id, not the identity provider's subject | ADR-016 | `tests/test_tracing.py::test_span_carries_the_internal_actor_id_not_the_oidc_subject` |
| Separate purposes in separate scopes, each with its own data class, rules and periods | ADR-041, ADR-046 | By configuration; purpose binding per workflow step is planned (CHY-238) |

### Availability

| Measure | Where | Shown failing by |
|---|---|---|
| Backups, restore and their tests | The operator ([CRYPTOGRAPHY.md](CRYPTOGRAPHY.md)) | — |
| Migrations only forward; the way back is the backup taken before an update | CHY-113 | — |
| The mapping key, kept and backed up apart from the database — a lost key takes the values of its runs with it | The operator ([CRYPTOGRAPHY.md](CRYPTOGRAPHY.md#secrets-and-keys)) | — |

## 5 · Residual risks

What Cohereny does not yet do, with the ticket that changes it. Until then, each is a risk
for the operator to rate and, where needed, to cover by organisation.

| Residual risk | Until then | Planned |
|---|---|---|
| Every signed-in user reads every block of the installation | Do not write personal data into blocks; keep the users of an installation to those with a need to know | CHY-237 — blocks, compose and route per scope membership (M6) |
| The deprecated LangGraph pilots send the values to the model and keep them, in their Langfuse traces as well — the study pilot in the same project as the placeholder traces; workflow runs started before migration 036 keep theirs | Do not run the pilots with personal data — use workflows or `/v1/complete`; encrypt the database volume and the backups; keep the content period short. The older workflow runs expire with their period | CHY-172 with CHY-179 — the banking pilot is rebuilt on the runner (`deploy/examples/banking`, CHY-178) and goes with CHY-179; the study pilot later (ADR-028 point 5) |
| A workflow run whose process ended while a step was running — a deploy during a model call — keeps its content until `cc runs reap` ends it: six hours after its last sign of life at the earliest, and only where the timer starts the command. Where the content period had not passed by then, the purge clears it with the period counted from the end, up to six hours later than from the last sign of life | Run `cc runs reap` from the same timer as the purge (§6, item 5); deploy when no run is under way | — |
| A pilot run left unfinished by a restart — `pending`, `running`, at a gate — keeps its content: the purge reaches only finished pilot runs, and nothing ends one on its own. One DELETE by its owner ends it now (CHY-326) | After a restart, delete the pilot runs still unfinished (`DELETE /v1/pilots/runs/{run_id}`); do not run the pilots with personal data (row above) | CHY-172 with CHY-179 — the pilots go |
| `/v1/route` only names a model; a client that then calls the gateway itself sends identifiers as written | Personal data only through `/v1/complete` or a workflow; give `/v1/route` to clients that send none | — |
| Whoever holds both the mapping key and the database credentials reads every value | Keep the key in the secret store, apart from the database, its hosts and its backups | — |
| A name nobody lists reaches the model and is stored with the run as written | Name the people you know (caller identifiers, scope rules); send data you cannot list completely only to a `critical` scope with local models; keep the content period short | CHY-235 — names recognised without a list (M7) |
| A technical account that starts runs may resolve them — whoever can use it reads the values of every run it started | Give such an account to an integration only where it needs the values back; keep its credentials like the data | — |
| Erasure per person in run content | The content expires with its period (default 30 days): choose the period with Art. 12(3) in mind — one month to answer a request. Not so in a scope with a high-risk workflow: there the content is kept at least six months (CHY-266), and a request meets a legal duty to keep (GDPR Art. 17(3)(b) with AI Act Art. 26(6)) — clear for the trace; whether it covers the content as well is the controller's judgement | CHY-239 (M7) |
| In GxP mode the reason given at a gate, on a stop or on a sample is run content: it is cleared with the content period, and so is the output the reviewer judged — the audit entry keeps who decided, when, and that a reason was given, not the reason | Set the content period of a GxP scope to what your records need (GMP Chapter 4, 21 CFR 11.10(c)); Cohereny refuses the shipped 30 days there and nothing shorter or longer. A period that long also keeps personal data that long: an erasure request then meets the duty to keep, as for a high-risk workflow | CHY-302; the readable run report is CHY-287 |
| Anonymizing a person leaves their full name and username in the signatures they gave at gates in GxP mode, until the run's trace period deletes the votes | Treat a request to erase as one that meets a duty to keep the signed record (GDPR Art. 17(3)(b) with 21 CFR 11.50 and EU GMP Annex 11): set the trace period of a GxP scope to what the regulation asks and no longer, and answer the request with that period | Open decision (CHY-281): block the anonymization while such signatures exist, or keep it as it is. Since the merge with CHY-290 the run's seal covers the name: blanking it after the run ended would show in `cc verify` as a changed trace, unless the check learns to account for it as it does for the purge |
| Text in context blocks has no period | Do not write personal data into blocks; blocks are curated material | CHY-242 (M7) |
| The owner and the superuser can still change the history, and recompute the hash chain after it; `cc verify` alone is then green again | Run `cc verify` on a timer and keep every head it prints where those two credentials do not reach (another host, `--notify` to ntfy); check against it with `--expect`; keep the two credentials away from the API and its hosts' everyday access | — |
| Row-level security holds against faults of the application, not against its own credentials: whoever holds them can claim to act for anyone | Protect the application's database credentials like the data itself ([CRYPTOGRAPHY.md](CRYPTOGRAPHY.md)) | — |
| The traceback of an unexpected error goes to the application log as it is, including what a library wrote into its message — a key value the database refused, an address | Keep the application log short (§6, item 5) and readable only by whoever runs the installation, not by its users | — |

## 6 · Checklist for the operator

Before personal data enters an installation, and again when the processing changes
(Art. 35(11)) — a new model, a new scope, a new workflow:

1. **Purpose and legal basis** per scope and workflow, documented (Art. 5(1)(b), 6, for health
   data 9(2)).
2. **Is a DPIA required?** Art. 35(1) and (3), and the list your supervisory authority
   publishes under Art. 35(4). Health data, and AI used to assess people, are typical triggers.
3. **Classify every scope** with a data class and declare each model's ceiling. Know which
   models are hosted, by whom and where; the contract with that provider (Art. 28) and any
   transfer outside the EU (Chapter V).
4. **Name what you know**: the identifiers callers send along, and scope redaction rules for
   names and numbers of your domain (staff, case numbers). Send personal data only through
   workflows or `/v1/complete` — not through the deprecated pilots, nor through a client that
   calls the gateway itself after `/v1/route`.
5. **Retention**: set the content and trace periods per scope; run `cc oversight expire`,
   `cc runs reap` and `cc retention purge` on a schedule — the purge leaves runs waiting at a
   gate alone, the first command ends those nobody decides; it leaves running runs alone, the
   second ends those whose process died (CHY-326) — and alert on the age of the last purge; set the
   retention of Langfuse traces there. Keep the **application log** for 30 days, recommended:
   long enough to find the request behind a report, short enough that the actor UUIDs in it do
   not pile up. Cohereny writes it to stderr and does not rotate it; the container runtime or
   the log collector does.
   **Where a workflow is a high-risk AI system** (AI Act Annex III, `risk_class = high`), you
   as its deployer keep the logs it generates automatically for at least six months, unless
   other law, data protection law in particular, says otherwise (Art. 26(6)). In Cohereny
   those are the run trace (default 183 days) and the audit log (no period); the run content
   is held to the same six months (decided 10.11.2026). Cohereny refuses to activate such a
   workflow — or one nobody classified, which counts as `high` — where either period is
   shorter, and refuses to shorten either below six months there (CHY-266). With the shipped
   content period of 30 days that means: set it to at least 183 days in the scope first. The
   application log is the service's operating record, not these logs; its 30 days do not
   stand in for them.
   **Where a scope is in GxP mode**, the periods are yours to decide and Cohereny asks only
   that you did: set `run_content` for the scope, a scope above it or the installation before
   you activate a workflow there — or before you switch the scope on, if a workflow is active
   already — and keep `run_trace` at least as long. The reasons given at a gate and the outputs
   a reviewer judged are run content and go when that period ends. Every change of a period
   that reaches such a scope carries a `reason`; while a workflow is active there a period is
   lengthened, not shortened (CHY-283, CHY-302). `GET /v1/admin/retention?scope_id=…` says
   under `effective_is_shipped_default` whether the period that applies is still the shipped one.
6. **Erasure requests**: anonymize the account (`POST /v1/admin/actors/{actor_ref}/anonymize`);
   decide which content period applies in scopes with personal data and how a request is met
   within it. Anonymizing does not lock anyone out: the next request with a valid token for
   the same identity gets a new account, with the role its groups carry, and nothing links it
   to the old one. That is right for a person who keeps working and asked for what was
   recorded to be erased. For a person who **leaves**, access ends at the identity provider:
   **first** lock or remove the account there, **then** wait until the access tokens it issued
   before have expired (their lifetime is set there), **then** anonymize in Cohereny. In the
   other order, a request in between creates the new account. Every new account is in the
   audit log (`actor.provisioned`).
7. **Who reads what**: add the people who review runs to the scopes they work in (each
   reads their id from `GET /v1/me`; `POST /v1/scopes/{id}/members`), and revoke the
   membership when somebody leaves the scope (`DELETE /v1/scopes/{id}/members/{actor_id}`) —
   a lock at the identity provider ends the sign-in, not the membership, and a person who
   keeps working elsewhere keeps reading the runs until it is revoked. Name a scope admin
   where the lead should do this (membership role `scope_admin`: manages the members of that
   scope and everything below, nothing else); anyone may leave a scope themselves. The row
   stays with when and by whom; review the memberships of each scope periodically as `admin`
   (EU GMP Annex 11 §12, `GET /v1/scopes/{id}/members?include_revoked=true`). For the
   **periodic review of all accounts** take the account report as `admin`
   (`GET /v1/admin/accounts`, JSON or `?format=csv`; `changes_since` for what changed since the
   last review) and reconcile it with the identity provider's list: the provider decides who
   can sign in, and an account removed there keeps its last role here until it is anonymized
   (CHY-288). `last_seen_at` names each account's last request to Cohereny, to the hour —
   an account unused for long, or used after its person left, is the one to look at; the
   last sign-in is the provider's. Record the purpose of this datum and its legal basis
   (section 1); where the users are employees, check the rules of your country on monitoring
   at work — in Germany the works council's say on technical devices (§ 87(1) no. 6 BetrVG). Blocks are readable by everyone signed in until CHY-237 — limit the users
   accordingly.
8. **Security**: TLS, encryption at rest, the secret store ([CRYPTOGRAPHY.md](CRYPTOGRAPHY.md));
   the migration and superuser credentials stay away from the API; the mapping key
   (`PII_MAPPING_KEYS`) generated for this installation, kept and backed up apart from the
   database. **Integrity of the record**: run `cc verify` from the timer as well, alarm on its
   exit code, and keep every head it prints (`seq:hash`) outside the database — `--notify`
   to an ntfy you run, the report on another host; check later runs against it with
   `--expect`. Who keeps the heads, and where, belongs in your procedures. Keep the database
   host's clock synchronised: every timestamp in the log is its (CHY-290).
9. **Human oversight**: who reviews at which gate; four eyes where a wrong output would harm,
   areas where two parts of the organisation must agree. Give every workflow a `risk_class`
   and every scope a data class — left out, each counts as the strictest, and every gate asks
   for four eyes. Where callers use `/v1/complete`, classify direct calls in that scope
   (`/v1/scopes/{id}/direct-call-risk-class`) — left out, it counts as `high`, and
   `/v1/complete` does not answer there (CHY-199). With `minimal` goes the share judged
   afterwards (`sample_rate`); someone has to work the queue (`GET /v1/samples`), or the
   check exists only on paper (CHY-269). Keep the areas' members current
   (`/v1/scopes/{id}/review-areas`): a person who moves on is revoked there, not only at the
   identity provider.
10. **The views of the people concerned** or their representatives, where appropriate (Art. 35(9)).
11. **A high risk that remains** after the measures: consult the supervisory authority before
    starting (Art. 36).
12. **The record of processing** (Art. 30): the tables and periods from
    `GET /v1/admin/retention` are a starting point, not the record.
13. **A copy of everything** (`cc export`, CHY-289) holds the run content of every scope: keep it
    like the database, hand the mapping keys over separately and only to whom the values are meant
    for, keep the SHA-256 of `manifest.json` with the record of the handover, and delete the copy
    when its purpose is met — the retention periods of the installation do not reach it.

## Changes

**2026-12-04** — The export of the installation (CHY-289): the operator's copy under who can
read what and as item 13 of the checklist; that it is made on the host only, for its owner only
and without the mapping keys under confidentiality; that it is recorded before it reads and can
be checked under integrity.

**2026-12-04** — The report of a run (CHY-287): who reads it and that each retrieval is
recorded under confidentiality, that nothing a model or a person wrote reaches it as markup and
that it says what `cc verify` says under integrity. A file made from it — a printout, a PDF —
is named under who can read what: it leaves the installation's control.

**2026-12-01** — Chains A, B, C and D merged. The seal of a finished run covers the signatures
at its gates — name, username, role, meaning, checksum and sign-in — and the signing requests
made there; the seal entry still carries no name. The audit entries of the trail export and of
the account report are in the event catalog, the first pointing at the object filtered for or
at nothing, the second at nothing. One measure under integrity extended; the residual risk on
anonymized signatures notes the seal.

**2026-12-01** — When an account was last used (CHY-288, decided 01.12.2026). `actors.last_seen_at`
holds the time of an account's last request to Cohereny, to the hour: one value, overwritten,
no history, no audit entry; the account report shows it next to the last audited action and
names it as what it is, not the last sign-in. Purpose, legal basis and erasure in section 1;
anonymization clears it and the database refuses it on an erased account. The API's role now
holds UPDATE on `actors` per column, so it cannot change an account's id or creation time.
Three measures with their tests; checklist item 7.

**2026-12-01** — A hash chain over the audit log and seals of finished runs (CHY-290). Every
entry gets a link at commit, every end of a run the checksums of its trace and content;
`cc verify` recomputes both and prints the head to keep outside the database. What the owner
of the tables or a superuser changes shows against such a head, and only then. The chain holds
hashes and positions, no personal data; erasing an account leaves it intact, because the log
is never changed. Four measures under integrity with their tests; the residual risk on the
owner and the superuser narrowed; checklist item 8.

**2026-11-18** — A sign-in of its own for every signature at a gate (CHY-280): in a scope in
GxP mode the person asks to sign first (`signing_requests`, migration 054) and signs in again
at the identity provider; only a sign-in after the request counts, once. New data: when and
how a person signed in — the token's `auth_time`, `amr` and `acr` — in the vote, with the run's
trace; the request itself, with the actor's UUID, a decision and a checksum, also with the
run's trace. The audit log keeps the request's id and the time of the sign-in for good, never
a name or how they signed in. One measure under intervenability, with its tests.

**2026-11-18** — The account report (CHY-288). `GET /v1/admin/accounts`, JSON or CSV: every
account with user name, role and technical-account flag, every membership period in scopes and
review areas with who granted and revoked it, and every change with who made it, read in one
snapshot. `admin` only and never a technical account; every retrieval is audited before
anything is returned; an erased account is listed without a name; CSV cells are made inert.
Checklist item 7 names the periodic review and the reconciliation with the identity provider.
Five measures with their tests.

**2026-11-17** — Searching the audit trail and listing runs (CHY-286). Filters that combine —
object, kind, person, action, period, a word in the reason —, both orders, paging after an
entry, names next to ids, and the whole result as CSV or JSONL. The bar of CHY-31 holds for the
combinations: a person filter or a search across objects is `admin`'s, for a page and an
export. An export is audited before it starts, without the reason search text; CSV cells are
made inert against formulas. The new list of runs carries no content and shows only what row
security lets the reader open. Five measures with their tests.

**2026-11-17** — What GxP mode changes, first two measures (CHY-283, CHY-302). A reason at
every decision and change in a GxP scope — gate, stop, sample, published block, retention
period, new workflow version — refused without one; and periods that somebody set: no
activation on the shipped content period, the trace never shorter than the content, no
shortening under an active workflow, no switching on over a workflow that would break it. Two
measures under intervenability with their tests; a residual risk for reasons that are run
content; the checklist (item 5). The reason of a superseded or rejected block and of a period
change is now read with the redaction rules before it reaches the audit log, in every scope.

**2026-11-17** — The intended use and its limits (CHY-300), `gxp/intended-use.md`: what the
product is for — non-critical GMP applications with a person in the loop —, what it is not
for, and what reaches the model provider. One measure under transparency: the product trains
no model and sends a model nothing but the call, held by tests on its dependencies, on the
paths it calls at the gateway and on the body of a call. Whether the provider keeps or trains
on what it receives stays the operator's contract with the provider (§6 of the document).

**2026-11-17** — The system description (CHY-297): every network connection the product
accepts or opens, with the setting that holds its address, generated from the code into
`gxp/system-description.md` and held to it — a module of the product that opens a connection
not listed there fails the suite. One measure under transparency; it is the check behind
"no data to outside services": nothing in the product's own code connects anywhere the
operator did not configure.

**2026-11-17** — The audit log has an event catalog (CHY-298): every action with what it
records, who acts, its target and its fields, in `kernel/audit_events.py`, checked at every
write. A field the catalog does not name is refused, so nothing new reaches the log, which is
kept for good, without being declared and described. One measure under data minimisation; the
catalog is published as `gxp/records-and-audit-trail.md`.

**2026-11-17** — A run with work left at a join (CHY-325): a run that can go no further while
tokens still wait at a join ends as `failed`, with the join and its edges in the reason,
instead of `complete`. Validation warns about a `wait_all` join with a branch that may not be
taken, without refusing it; the release records the warning. A row under Intervenability.

**2026-11-17** — Runs whose process died (CHY-326): a workflow run left at `running` by a
process that ended mid-step stayed so for good and kept its content past every period.
`cc runs reap` ends it as `failed` after six hours without a sign of life, audited without a
person, and clears its content at once where the content period has passed since then; an
answer the process sends after all is dropped. A pilot run left unfinished by a restart ends
with one DELETE. The residual risk of §5 narrows to the time until the command runs; a row
for unfinished pilot runs is added.

**2026-11-17** — The decision at a gate as an electronic signature (CHY-281, CHY-282): in a
scope in GxP mode the vote keeps the signer's full name, username and role, the meaning fixed
on the gate and the time; every vote keeps the checksum of the gate's input, and a signature
whose input changed reads as unsigned. New personal data: the full name, from the token's
`name` claim, and the username at the time — in the vote, in GxP scopes only, kept with the
run's trace, never in the audit log. One measure under data minimisation, two under
integrity, one residual risk: anonymization leaves the name in such signatures.

**2026-11-17** — Who may release a workflow version in GxP mode (CHY-338): not whoever created
it or changed its graph as a draft, and not `admin`. Outside GxP mode an author's activation is
accepted and marked `self_approved` in `workflow.activated`. One measure under intervenability,
with its tests. No new table and no new data: the activation entry carries one more field, a
truth value; who wrote the version is read from entries the log already holds.

**2026-11-17** — Who may decide in GxP mode (CHY-275, CHY-284): whoever started a run or made a
direct call does not decide on its result there, and neither does `admin` — at a gate and for a
drawn sample, also for a run already waiting when the mode was switched on. Outside GxP mode an
approval by the starter is accepted and marked `self_approved` in the audit entry. Two measures
under intervenability, with their tests. No new table and no new data: the audit entries of a
gate decision and of a verdict carry one more field, a truth value.

**2026-11-11** — The GxP mode of a scope (CHY-279): a switch set by two different people,
inherited down the tree and never switched off; the open request can be withdrawn once, with a
reason that goes into the audit log and is refused where the redaction rules find an identifier
in it. With its tests. The switch alone; the measures it turns on at a gate and in the records
follow one by one, each with its own row here.

**2026-11-11** — Memberships end by revocation (CHY-256, migration 051): a scope membership is
revoked with a date and a person, never deleted; from the revocation on the person no longer
reads the runs of the scope and the scopes below, and the row stays for the account review.
Until now nothing ended a membership. Members are managed by `admin` or by a scope admin
(membership role `scope_admin`, new, for the scope and everything below); anyone may leave
a scope; the revoked rows are read by `admin` only. Three measures under confidentiality
and one under transparency, each with its tests; the account table (§1) names the dates;
the checklist (item 7) asks for the revocation, the scope admins and the periodic review.

**2026-11-10** — Six months for high-risk logs (CHY-266, AI Act Art. 26(6)): where a workflow
counts as high-risk, the run trace and the run content are kept at least six months — activating
below and shortening below are refused. A measure with its tests; the residual risk of a free
trace period closed; the erasure risk restated for such scopes (GDPR Art. 17(3)(b)); the
checklist (item 5). The example (EXAMPLE) names its assumption: the workflow is `limited`.

**2026-11-10** — A spot check of direct calls (CHY-269, ADR-050): `sample` means a share is
judged afterwards for `/v1/complete` too. A new store of content — drawn calls with
placeholders, no mapping, under the content and trace periods — in the flow and the table
above, one measure with its tests, the residual risk of unchecked direct calls closed, and
the checklist (item 9): someone works the queue.

**2026-11-10** — Erasure and leaving (CHY-270): the checklist (item 6) says what anonymizing
does not do — it locks nobody out; the next login gets a new account — and, for a person who
leaves, the order: lock at the identity provider, let the tokens expire, then anonymize.

**2026-11-10** — Direct calls by review level (CHY-199, ADR-050): `/v1/complete` answers
only where an answer may be used unchecked; an architect classifies direct calls per
scope. A step of the flow, a measure with its tests, and the residual risk restated: a
direct call allowed at `sample` is not spot-checked (CHY-269).

**2026-11-10** — Model cooldown (CHY-159): Redis keeps, per stage, which model answered 429
and until when it is skipped. Listed under "Outside the database"; it holds no personal data.

**2026-11-09** — Application log (CHY-97): a new kind of record and who reads it, two measures
with their tests — the request line holds no value and no client address, and an error that
leaves names no internal address —, two residual risks, and the checklist (item 5) with the
log's period and the six months of the AI Act for high-risk workflows (Art. 26(6), CHY-6).

**2026-11-09** — Checked afterwards (CHY-223, ADR-050, step 3b): where data and risk are
lowest, a gate may be `sample` — the output goes on, a share is judged later. One measure with
its tests: the queue's visibility, the verdict and its reason follow the run.

**2026-11-09** — Review depth by risk (CHY-223, ADR-050, step 3a): a gate asks for at least
what the data class of its scope and the risk class of its workflow ask, and a forgotten
classification counts as the strictest. One measure with its tests; the checklist (item 9)
asks for both classifications.

**2026-11-09** — Areas at the gate (CHY-180, ADR-050): a gate may ask one vote from each of
several areas — front office and back office — and differing votes go to a higher authority.
Two measures with their tests; the checklist (item 9) asks for the areas' members to be kept
current, because a membership ends only where it is revoked.

**2026-11-09** — The credit analysis as a workflow (CHY-178): the measure for the bank statement,
shown until now on a reduced shape, now holds on the definition that is shipped, and a run of
it on a real database shows the rating's request without the statement and the draft's with
it. The banking pilot's residual risk ends when CHY-179 removes it.

**2026-11-09** — Gates nobody decides (CHY-254, ADR-050): the residual risk of 08.11. is
closed. A gate's time limit now acts — the run escalates to a further gate or ends as
`expired` —, and a run nobody decides is cleared with the content period, counted from when
it reached the gate. Four measures with their tests; `cc oversight expire` joins the
checklist (item 5), because it acts only when it runs.

**2026-11-08** — Documents of a workflow run (CHY-174, ADR-049): a new way in (step 7) and
five measures with their tests — a document reaches only the steps its node leads to, is kept
as text with placeholders, within its node's limit, uploaded by the starter alone, audited
with what its scan found; a run waiting for documents in vain is cleared with its period.
Writing that down showed the gap at the gate: a run nobody decides keeps its content past the
period — a residual risk until CHY-254.

**2026-11-08** — Exact about which model calls are covered: those of `/v1/complete` and of
workflows. The LangGraph pilots are deprecated; that they send the values to the model and
keep them is a residual risk of its own, and `/v1/route`, which leaves the call to the
client, joins the residual risks and the checklist.

**2026-11-07** — A run can be stopped (CHY-200): three measures under intervenability. Cancelling a
pilot run at its gate is no longer booked as a rejection (CHY-153).

**2026-11-07** — A filled-in example for a hospital (CHY-18) tested this template; it showed
that a name nobody lists is stored as well as sent, and that a technical account may resolve the
runs it starts — both corrected above. Workflow runs stored with placeholders (CHY-234): the
residual risk of run content with real values became six measures with their tests. Pilot runs and runs started
before migration 036 remain; the mapping key joins the risks, the availability measures and the
checklist.

**2026-11-06** — Runs are read per scope membership (CHY-92): the risk of every user reading
every run became four measures with their tests; blocks stay a residual risk (CHY-237), and
the limit of row-level security against the application's own credentials is named.

**2026-11-06** — First version (CHY-18): the processing, risks, measures by SDM goal with the
test that shows each failing, residual risks with their tickets, the operator's checklist.
