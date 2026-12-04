# Security Policy

## Supported versions

Cohereny is pre-release (see the notice in the [README](README.md)). Security fixes go
into the current development line only; there are no maintained release branches yet.

## Reporting a vulnerability

**Please do not report security vulnerabilities in public GitHub issues.**

Report them privately, by email to **security@cohereny.com** or through GitHub's
[private vulnerability reporting](https://github.com/cohereny/cohereny/security/advisories/new).

Please include:

- a description of the vulnerability
- steps to reproduce, if you have them
- the impact you expect
- a suggested fix (optional)

You will receive an acknowledgement within **72 hours** and a status update within
**7 days**.

## Responsible disclosure

- Vulnerabilities are fixed before they are disclosed publicly
- A fix for a reported vulnerability appears on `next` only with the release that ships it,
  not before: the tested state between releases is held while such a fix is on its way
- Reporters are credited in the commit message of the fix, unless they ask not to be
- No legal action is taken against good-faith security research

## Scope notes

Cohereny processes prompts and routes them to model backends; it decides which data may
reach which model (`router/routing-config.yaml`, ADR-041 in the architecture document).
Findings that let data of a scope reach a model above that scope's data class, or let a
block become active without the review its scope requires, are treated as security issues.
In a `direct` scope (project, sub-project, personal) a block goes live on write by design;
that is not a finding — except for a block that decides where data goes (a routing rule
naming a model below `critical`, a loosened privacy rule), which waits for a second person
in every scope (ADR-045). One of those going live without that is a finding.

Before every model call of `/v1/complete` and of a workflow Cohereny replaces identifiers
with placeholders: what the shipped patterns find, what a scope's `redaction_rule` blocks add, and every value the caller
names in `identifiers_to_redact` (ADR-018). An identifier of any of these kinds that
reaches a model, the gateway or a trace unreplaced is a security issue. So is a shipped
pattern switched off other than by a block in a scope without a parent, declared as a
loosening of `pii_redaction` and approved by a second person.

A workflow run is stored with placeholders, and the mapping back to its values is sealed per
run (CHY-234, [CRYPTOGRAPHY.md](CRYPTOGRAPHY.md)). A value of such a run stored as written, a
mapping that opens for another run, values put back for anyone but whoever started the run
and, from `reviewer` up, whoever sees it, or a resolution that leaves no audit entry: each is
a security issue.

A released workflow version does not change: its graph, name and risk class are frozen by
trigger in the database once it leaves the draft, a retired version is not reinstated, and a
change is a new version whose activation retires the one before it and records the SHA-256
of the definition that was validated (CHY-291). A node, edge or classification of a
released version that changes in place, or an activation without that record, is a
security issue.

What Cohereny encrypts and verifies itself, what it expects the installation to provide,
and every secret involved: [CRYPTOGRAPHY.md](CRYPTOGRAPHY.md).

## Software bill of materials

Every pipeline of the development repository writes a CycloneDX SBOM of the Python
dependencies (CRA Annex I Part II (1)). It covers everything the Dockerfile installs (the
service and both pilots), transitive dependencies included, each with version, package URL,
license and supplier. The pipeline fails if a declared top-level dependency or a supplier
is missing from it, or if the file does not validate against the CycloneDX 1.6 schema
(`scripts/check_sbom.py`).

It describes the resolution at pipeline time. Runtime dependencies are declared with lower
bounds only and there is no lock file yet, so an image built later may contain newer
releases. If you build Cohereny yourself, generate the SBOM from your own environment the
same way:

```bash
python -m venv /tmp/product && /tmp/product/bin/pip install . ./pilots/study ./pilots/banking
python -m venv /tmp/generator && /tmp/generator/bin/pip install -r scripts/requirements-sbom.txt
/tmp/generator/bin/cyclonedx-py environment --pyproject pyproject.toml -o sbom.cdx.json /tmp/product/bin/python
/tmp/product/bin/python scripts/sbom_supplier.py sbom.cdx.json
/tmp/generator/bin/python scripts/check_sbom.py --schema sbom.cdx.json . ./pilots/study ./pilots/banking
```

The generator gets a virtual environment of its own; installed next to the product, its
dependencies would be listed as Cohereny's. The generator leaves the supplier empty;
`sbom_supplier.py` takes it from the package metadata of the product environment, so it runs
with that environment's interpreter. The SBOM for a given commit is available on
request at security@cohereny.com.

## Known limitations

Cohereny is pre-release. The following gaps are known, tracked, and not treated as
vulnerabilities; reports that show a consequence beyond what is described here are still
welcome.

- **Authorization per scope covers reading runs, not yet blocks or writing.** A run is
  visible only to whoever started it, to the members of its workflow's scope and of the
  scopes above, and to admin; row-level security enforces it in the database, so a query
  that does not say for whom sees nothing. Its audit trail goes to the same people, and so
  does that of a pilot run or a drawn direct call: anyone else asking the audit log for it
  gets 404. The list of runs (`GET /v1/workflows/runs`) shows the same runs and none of
  their content. A search of the audit log that names a person or reaches across objects,
  and every export of it, is `admin`'s; an export leaves as a CSV or JSONL file, and from
  there its protection is the operator's — Cohereny records who took which part, not where
  it went. The report of a run follows the rule of its history — from `reviewer` up, for a
  run the caller sees, every retrieval audited — and a PDF or a printout made from it leaves
  the installation the same way; so does a copy of everything made with `cc export`, which
  only the host can make and which leaves the mapping keys out. A membership is revoked with a date and a person, never deleted: from the
  revocation on the person no longer sees the scope's runs, and the row stays for the
  account review, readable by `admin` only — a lock at the identity provider alone does
  not end a membership. The isolation holds against application faults, not
  against someone holding the application's database credentials, who can claim to act
  for anyone. Blocks are still readable by every signed-in user, and roles still apply to
  the whole installation, so a contributor can write blocks in any scope. The one
  exception is managing members: a membership with role `scope_admin` manages the members
  of that scope and of everything below it — adds and revokes them, scope admins included
  — and nothing above, nothing beside and nothing else; gate decisions, roles and periods
  stay with the installation roles. The other membership roles, `admin` included, have no
  effect yet.
- **Who has access is decided at the identity provider; Cohereny reports what it would
  grant.** The account report (`GET /v1/admin/accounts`, `admin` only, never a technical
  account, every retrieval audited) lists every account with its role, technical-account
  flag, membership periods and their history. The role there is the one the identity
  provider's groups gave on the account's last request: an account deleted or locked at the
  provider still stands in the report with that role until it is anonymized, and Cohereny
  cannot tell whether it can still sign in. Reconciling the report with the provider's own
  list is the operator's part of the periodic review. Two dates help with it, and neither is
  the last sign-in at the provider: `last_seen_at`, the account's last request to Cohereny,
  reading included, kept to the hour (CHY-288), and `last_action_at`, the newest audit entry
  it wrote — an account that only reads leaves none. After the provider locks an account, a
  token it issued before still works until it expires; `last_seen_at` shows such a request,
  to the hour. The time is one overwritten value per account, written without an audit
  entry, and gone with the anonymization. The API's role holds UPDATE on `actors` per column
  since then: it notes the time, and cannot change an account's id or when it was created.
  Like an audit export, the CSV leaves the installation, and from there its protection is
  the operator's.
- **Four eyes cover the blocks that decide where data goes, not every block.** A routing
  rule that names a model below `critical`, and a block that loosens a privacy rule
  (`privacy_impact: permissive`), are approved by someone who wrote nothing in that version
  — in every scope; in a project or personal scope they wait in review instead of going
  live. Other blocks, prompt material and tightening rules, can still be approved by their
  author; author and approver are both recorded. Workflow approval gates with the
  `four_eyes` review role require two different people.
- **A single operator approves their own data-flow blocks.** If only one person may
  approve in the installation — role `reviewer` or above, technical accounts not counted —
  that person may approve a routing rule or privacy loosening they wrote. Then nobody
  second checks whether data may leave the installation. The approval is marked in the
  audit log (`four_eyes: self_approved`), logged as a warning and answered with a
  `Cohereny-Notice` header. It is not four eyes: for regulated use — banking, health data,
  human oversight under Art. 14 of the EU AI Act — do not run with a single approver. A
  second person with the role `reviewer` ends it; there is no setting for it.
- **Whoever starts a run can approve its result — outside GxP mode.** A person with the
  role `reviewer` or above who started a run may decide at its gate, and may judge a
  sample drawn from their own run or their own direct call. Then nobody second reviewed
  the result. An approval of this kind — `approved` at the gate, `confirmed` for a
  sample — is marked in the audit entry (`self_approved: true`), logged as a warning and
  answered with a `Cohereny-Notice` header; a rejection by the starter is not marked. For
  a run a sub-workflow node started, whoever started a run above it counts as its starter
  too. Where that cannot be read — a run above is outside the scopes of the person
  deciding — the entry says `self_approved: null`, not `false`. In a scope in GxP mode
  none of this is accepted, see below.
- **Technical accounts must be marked.** Put CI and automation accounts in the
  identity-provider group `chy-service-accounts`. A marked account never approves a block
  that decides where data goes, never decides at a gate — of a workflow or of a pilot —,
  never judges a drawn sample, never activates a workflow version, never requests, approves
  or withdraws the GxP mode of a scope, and does not count as a person. An unmarked one with
  an approving role counts as a second person, and whoever can use its credentials can
  approve and decide as it.
- **The GxP mode of a scope is a switch, and the measures behind it are still being
  built.** `architect` or `admin` requests it, a different person of that role approves it
  (`POST /v1/scopes/{scope_id}/gxp-mode/request`, `…/approval`). Until then whoever asked, or
  anyone of role `architect` or above, can withdraw the request with a reason (`…/withdrawal`). The reason is kept
  in the audit log for good, so it is an administrative note and no place for personal data:
  before it is stored, the shipped redaction rules read it, and what looks like an e-mail
  address, an IBAN, a phone number, a tax id, a health insurance number or a labelled date of
  birth is refused with what was found named. A name nobody lists is not found — the same
  limit as below.
  Once approved it holds for every scope below and is never switched off — a scope that
  should be outside it is a new scope. In such a scope these are in force: the two in this
  paragraph (CHY-283, CHY-302) and the five below. **A reason at every decision and
  change:** a decision at a gate, the stopping of a run, a verdict on a sample, a change to a
  published block, a change of a retention period
  and a new version of a workflow are refused without one (`422`). What that does not make
  permanent: the reason at a gate, on a stop and on a sample is content of the run, stored
  with its placeholders and cleared when the content period ends — the audit log keeps who
  decided and that a reason was given, not the reason. **Periods somebody set:** no workflow
  is activated while the content period is the shipped default, the run trace is never kept
  for less time than the content, and neither is shortened while a workflow is active
  (`409`); how long is yours to decide — Cohereny holds no minimum there, and a period of one
  day that an admin set passes.
- **In GxP mode the starter and `admin` do not decide.** At a gate of a workflow in a GxP
  scope, and for a sample drawn there, two people are refused with 403 whatever their
  decision would be. Whoever started the run or made the direct call — for a sub-workflow
  also whoever started a run above it; and where a run above is outside the scopes of the
  person deciding, so that its starter cannot be read, the decision is refused as well
  until somebody who sees the whole line decides. And every account with the role
  `admin`, also one that is in a reviewer group or a review area besides: the groups
  collapse to the highest role, and whoever administers the installation does not review
  its results. The mode is read when the decision is taken, so a run that was already
  waiting when the scope was switched on is decided under it. Two consequences for the
  operator. A GxP scope needs people with the role `reviewer` or `architect` who are not
  admins — with only an admin to decide, a gate waits until its time limit or its content
  period ends it. And the separation is as good as the groups at the identity provider:
  an admin who can put a second account of their own into `chy-reviewers` there is two
  people to this installation. Pilot gates are outside this rule — a pilot run has no
  scope and so no GxP mode.
- **In GxP mode a second person releases a workflow version** (CHY-338). Activating a
  version in a GxP scope is refused with 403 for whoever created it — the first version or
  a copy — or changed its graph while it was a draft, for every account with the role
  `admin`, and for anyone while nothing names who created it (a row written past the API).
  Who wrote a version is read from its row and from the audit log, the only record of who
  changed a draft; edits of a draft made before those entries existed (CHY-285, M5b) are
  not in it, so for a draft that old only its creator counts. Outside GxP mode the
  activation is what it was, and `workflow.activated` says `self_approved: true` when an
  author released their own version. The consequence for the operator is the one at the
  gate: a GxP scope needs a person of role `reviewer` or `architect`, not an admin, who did
  not build the version. Retiring a version is not a release and stays open to everyone of
  role `reviewer`, technical accounts included.
- **In GxP mode a decision at a gate is an electronic signature, bound to what it signs**
  (CHY-281, CHY-282). The vote keeps the signer's full name — the `name` claim of the
  access token —, username and role as they were, the meaning the gate fixes
  (`signature_meaning`), the time with its zone and the SHA-256 of the gate's input as the
  run stored it, with placeholders. A gate without a meaning is refused at activation and
  at the decision (409), a token without `name` (403), a decision that does not send the
  gate's checksum (422) — and in every scope one that sends another (409).
  `GET /v1/workflows/runs/{run_id}/nodes` recomputes the checksum on every reading and
  shows a signature whose input changed as unsigned. The application's role can rewrite
  no vote, only clear its reason with the content period. Two limits. The owner of the
  tables can change an input and the stored checksum together. Once the run has ended, its
  seal covers both — the gate's input and the vote with its signature and sign-in — and
  `cc verify` shows the change, against a head kept outside the database if the chain was
  recomputed as well (CHY-290, below); while the run still waits at the gate, nothing does. And the report and the export that show signatures outside the
  API are still to come (CHY-287, CHY-289). Each signature needs a sign-in of its own: the
  next point.
- **In GxP mode every signature needs a sign-in of its own** (CHY-280). The person asks to
  sign one decision on one input (`POST /v1/workflows/runs/{run_id}/signing-requests`),
  signs in again at the identity provider with `prompt=login`, and sends the decision with
  the new token and the request's id within five minutes. The API compares the token's
  `auth_time` with the time of the request, which the database sets: the session's
  sign-in, a renewed token — renewing keeps the old `auth_time` — and a sign-in that
  signed another decision are refused with 401 `insufficient_user_authentication`
  (RFC 9470, `max_age="0"`). The vote keeps the sign-in's time, `amr` and `acr`. Four
  limits. How strong the sign-in is — a password, a second factor, a passkey — is the
  identity provider's set-up: `amr` is kept as the identity provider states it and not
  judged. The identity provider has to put `auth_time` into the access token and ask
  again on `prompt=login`; Authentik does both and ignores `max_age=0` (measured
  17.11.2026). Its clock and the database's have to agree: one that runs ahead makes an
  earlier sign-in look later, and only a sign-in more than five seconds in the future is
  refused as such. And no screen does the three steps yet — the agent UI decides at no
  workflow gate (CHYUI-10); a client of the API does them itself.
- **Identifiers are found by pattern or by name, nothing else.** E-mail addresses, phone
  numbers, IBANs, German tax ids and health insurance numbers and labelled dates of birth
  are found on their own. A name, a postal address or any other identifier that nobody
  lists — in `identifiers_to_redact` or in a `redaction_rule` block of the scope —
  reaches the model unchanged — and the gateway and the trace with it, and is stored with
  the run as written. What the model writes on its own is checked against the same patterns and
  names before the trace records it. Name what you know; send data you cannot list completely only to a scope
  with data class `critical`, whose models stay inside the installation. Recognising names
  without a list is planned.
- **The pilots send and keep the real values.** They are deprecated. A workflow run
  replaces identifiers before the model and is stored with placeholders. The LangGraph
  pilots do neither: they call the model with the values (and trace them to Langfuse as
  well, the study pilot into the same project as the placeholder traces), and what they took in and gave back is stored with the values,
  protected by roles, by the retention periods and by the encryption the installation
  provides ([CRYPTOGRAPHY.md](CRYPTOGRAPHY.md)). So are workflow runs started before
  migration 036, until their content period ends. The banking pilot moves onto the workflow
  runner; the study pilot follows later.
- **`/v1/route` only names a model.** A client that takes the name and calls the gateway
  itself passes no replacement; Cohereny never sees what it sends. Personal data goes
  through `/v1/complete` or a workflow.
- **The mapping key decides.** Whoever holds `PII_MAPPING_KEYS` and the database credentials
  reads every value of every run; whoever loses the key loses the values of the runs it
  sealed. Keep it in the secret store, apart from the database and its backups.
- **The audit log holds against the application; a change by the owner of its table shows
  only against a head kept outside the database.** Triggers refuse `UPDATE`, `DELETE` and
  `TRUNCATE` on the audit table and on its hash chain, and the API's database role
  (`<database>_runtime`) holds none of these rights, owns no table, may create nothing and
  cannot write a link of the chain; the API refuses to start as anything more. Whoever holds
  the migration role (`<database>_migrator`, the owner) or the superuser can still switch a
  trigger off and change, remove or slip in an entry — nothing in Cohereny prevents that.
  What it does: every entry gets a link in a hash chain when its transaction commits
  (SHA-256 over the link before and every column of the entry, CHY-290), and every workflow
  run that ends gets the checksums of its trace and its content in that log — the trace with
  the signatures at its gates and the signing requests made there. `cc verify`
  recomputes both outside the database and names each changed, removed or slipped-in entry,
  each gap, each switched-off trigger, and each run whose rows no longer give their
  checksums or that was cleared or deleted without a purge naming it.
  **On its own the chain protects against damage and careless changes, not against a
  careful one:** whoever can change an entry can recompute every link after it, and
  `cc verify` is green again. Only the head tells: `cc verify` prints it as `seq:hash`, and
  `--notify https://…` sends it to an ntfy topic; the export (`cc export`, CHY-289) is to
  carry it as well. Keep every head where those two credentials do not reach — another host,
  a mail archive, paper — and check against it with `cc verify --expect seq:hash`: a chain
  recomputed after the head was taken fails, and so does one cut short at its end. Where the
  heads are kept and who keeps them is yours to decide; without them, "every change is
  noticed" does not hold. Not seen: a change to a run before it ended, or to a run that ended
  before migration 055 (it has no seal); a trigger function rewritten in place (the check
  sees a trigger switched off or dropped, and the chain what either did to the entries); and
  the clock — every timestamp is the database host's, so keep it synchronised. Keep the two
  credentials away from the API — `python -m migrations.roles` and the migration run are the
  only places that need them.
- **`scripts/dev_issuer.py` issues a token to anyone who asks.** It is the local stand-in
  for the identity provider in development, CI and the quickstart, listens on loopback by
  default — the quickstart runs it inside its Compose network and publishes it on
  127.0.0.1 only — and does not check passwords. The service accepts an issuer over plain
  http only with `ENVIRONMENT=dev`, which keeps it out of other stages; do not run it where
  a deployment holding real data could reach it. There is no switch that turns
  authentication off.

Regulatory positioning — EU Cyber Resilience Act (Regulation 2024/2847) and the EU AI Act —
is described in the [whitepaper](https://github.com/cohereny/cohereny/blob/main/docs/cohereny-whitepaper.md).
