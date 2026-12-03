# Tokens and roles

Every request to Cohereny carries a token from an OpenID Connect provider. In the
quickstart that provider is a development stand-in, `scripts/dev_issuer.py`, running as
the `issuer` service. It behaves like the real thing in everything the API checks —
signatures, issuers, audiences, expiry — and differs in one way: **it does not check
passwords**. Anyone who can reach it gets any token. That is why it listens on
127.0.0.1 only and why the API accepts an issuer over plain http only with
`ENVIRONMENT=dev`.

## Users

The username decides the role. Each is its own person: the same name always gets the
same identity, two names are two people in the audit log.

| Username | Role | Can, in addition to the role below it |
|---|---|---|
| `consumer` | consumer | read blocks, compose, ask a model, read runs |
| `contributor` | contributor | write and submit blocks, build workflows, start runs |
| `reviewer` | reviewer | approve or reject blocks, activate workflows, decide at a review, read, filter and export the audit log of one item it may see |
| `architect` | architect | create scopes |
| `admin` | admin | search and export the whole audit log, also by person, anonymise people, take the account report |

Roles come from the token's `groups` claim (`chy-<role>s`) on every request, so a
real provider grants them by group membership. Roles apply to the whole installation.
Membership of a scope decides which runs you see: your own, those of the scopes you
belong to and the scopes below them, or all of them as `admin` (`GET /v1/me` shows
yours; `POST /v1/scopes/{id}/members` adds someone, `DELETE /v1/scopes/{id}/members/{actor_id}`
revokes them — the row stays with the date, the runs are gone for them at once; anyone may
revoke their own). Members are managed by `admin`, or by a **scope admin**: a membership with
role `scope_admin` manages the members of that scope and of everything below it, nothing
above, nothing beside and nothing else — a project lead, not an admin of the installation.
The other membership roles have no effect yet. Revoked memberships are listed to `admin`
only (`?include_revoked=true`).

For the periodic review of who has access, `admin` takes the **account report** on the
`admin` surface: `GET /v1/admin/accounts` (JSON, or `?format=csv`) lists every account with
its role, whether it is a technical account, every membership period in scopes and review
areas — revoked ones with date and revoker — and every change with who made it;
`changes_since=2026-11-01T00:00:00Z` narrows the changes to those since the last review. An
anonymised account appears without a name. A technical account is refused, and every
retrieval is in the audit log as `account_report.exported`. The role shown is the one the
token's groups gave on that account's last request — check the provider's own list beside it.

## Surfaces

The API is split into four *surfaces*, and a token opens exactly one. A dashboard
that reads the audit log cannot write blocks with its token, even if its user could.

| Surface | Client id | Paths |
|---|---|---|
| `author` | `cohereny.author.ci` | `/v1/me`, `/v1/scopes`, `/v1/blocks`, `/v1/workflows`, `/v1/samples`, `/v1/pilots`, `/v1/executions/{id}/feedback`, `/v1/learning-proposals` |
| `serve` | `cohereny.serve.ci` | `/v1/compose`, `/v1/complete`, `/v1/route` |
| `observe` | `cohereny.observe.ci` | `/v1/audit-log`, `/v1/audit-log/export`, `/v1/benchmarks`, `/v1/questions` |
| `admin` | `cohereny.admin.ci` | `/v1/admin/...` |

A token for the wrong surface gets `403` with a message naming both; no token or an
expired one gets `401`. The contract of each surface is in `contracts/` at the
repository root.

## Getting a token

```bash
curl -s http://127.0.0.1:9010/application/o/token/ \
  -d grant_type=client_credentials -d client_id=cohereny.author.ci \
  -d username=reviewer -d password=x
```

The answer holds `access_token`, valid for ten minutes (`expires_in`). The README's
`token` function wraps this.

In the interactive documentation at <http://127.0.0.1:8000/docs>, choose **Authorize**
and paste a token. Requests to another surface then fail with `403` — paste a token for
that surface instead.

## With a real provider

Cohereny is tested with Authentik. There each surface is an application with its own
issuer and audience, roles are groups, and a person signs in with a password or a
passkey. [DEPENDENCIES.md](../../../DEPENDENCIES.md) lists what the provider has to
offer.
