# Cogtrix Enterprise Platform Roadmap

**Version:** Phase 2 Planning (2026-04-28)
**Status:** Phase 1 ✓ COMPLETE | Phase 2 — Planning

---

## Overview

This roadmap covers the enterprise SaaS trajectory for Cogtrix: multi-tenancy, advanced
SSO (SAML/LDAP), billing & metering, Kubernetes deployment, observability, RBAC, and
compliance. It extends the core product roadmap (`ROADMAP.md`) with enterprise-specific
capabilities required for production SaaS deployments at scale.

---

## Phase 1 — Enterprise Foundations ✓ COMPLETE

Delivered as Milestone 5 + Milestone 7 of the core roadmap.

| # | Capability | Status |
|---|-----------|--------|
| 1.1 | PostgreSQL as default DB (asyncpg) | ✓ done — 16 tests |
| 1.2 | Redis session state (horizontal scaling) | ✓ done — 28 tests |
| 1.3 | OIDC / OpenID Connect SSO | ✓ done — 34 tests |
| 1.4 | Structured audit log (every action) | ✓ done — 25 tests |
| 1.5 | Per-user resource quotas (tokens, req/h, sessions) | ✓ done — 33 tests |
| 1.6 | SCIM v2 provisioning (users, groups) | ✓ done — hardened via forge audit (#120–#124) |
| 1.7 | Stripe billing (checkout, webhook, plans) | ✓ done — webhook signing fixed (#119) |
| 1.8 | Docker multi-arch (amd64 + arm64) | ✓ done — bake.hcl + GHA |
| 1.9 | API versioning & stability guarantee | ✓ done — VERSIONING.md |
| 1.10 | Load test: 200 concurrent sessions | ✓ done — p95=0.271s |
| 1.11 | Session history size guard | ✓ done — PR #131 (context_max_messages) |
| 1.12 | Security audit (bandit, forge) | ✓ done — all Critical/High findings resolved |

---

## Phase 2 — Enterprise Scale & Compliance (target: v0.8.0)

**Theme:** Production-grade SaaS — advanced SSO, RBAC, Kubernetes, observability,
compliance tooling.

### 2.1 — SAML / LDAP Enterprise SSO

**Priority:** HIGH

Extend OIDC support to full enterprise SSO:

- **SAML 2.0 SP** — Service Provider implementation (python3-saml or pysaml2)
  - Configurable per-org IdP metadata (entity ID, SSO URL, x509 cert)
  - Just-in-time user provisioning on first SAML assertion
  - Attribute mapping: `email`, `name`, `groups` → Cogtrix user model
  - Signed AuthnRequest, encrypted assertions
- **LDAP / Active Directory** — bind + search against corporate directories
  - Configurable per-org: server, base DN, bind DN, filter template
  - Group-to-role mapping
  - Connection pooling for LDAP
- **SSO provider configuration API** — `GET/PUT /api/v1/orgs/{id}/sso`
- **Multiple IdPs per org** — SAML + OIDC simultaneously (e.g. employee SSO + customer social login)

### 2.2 — Role-Based Access Control (RBAC)

**Priority:** HIGH

Move from org-level membership to fine-grained roles:

- **Role model:** `admin`, `member`, `billing_admin`, `auditor`, `agent_operator`
- **Permission model:** resource × action (e.g. `agents:spawn`, `billing:read`, `users:manage`)
- **Role assignment API** — `PUT /api/v1/orgs/{id}/members/{user_id}/role`
- **Default roles** — org creator is `admin`; SCIM/OIDC can map groups to roles
- **Enforcement** — middleware checks permissions on every API route, tool call, and agent spawn
- **Custom roles** (Phase 2.5) — org admins define custom role + permission sets

### 2.3 — Kubernetes Deployment

**Priority:** HIGH

Production Kubernetes support:

- **Helm chart** — lives in `deploy/helm/cogtrix/` within this repo (separate chart repo deferred to post-stable)
  - Values: replica count, resource limits, ingress, TLS, DB/Redis credentials
  - Sub-chart dependencies: PostgreSQL (bitnami), Redis (bitnami)
- **Deployment topology:**
  - `cogtrix-api` — stateless REST API (horizontal pod autoscaling)
  - `cogtrix-worker` — background task workers (agent spawn, cron)
  - `cogtrix-telegram` — Telegram daemon (optional)
  - `cogtrix-whatsapp` — WhatsApp daemon (optional)
- **Config via ConfigMap + Secrets** — `.cogtrix.yaml` from ConfigMap, secrets from K8s Secrets
- **Health checks:** `/healthz` (liveness), `/readyz` (readiness — DB + Redis reachable)
- **Graceful shutdown:** drain active sessions, finish in-flight tasks, close DB pool
- **ISTIO / Linkerd service mesh annotations** (optional)

### 2.4 — Advanced Observability

**Priority:** MEDIUM

Move beyond file-based audit logging:

- **OpenTelemetry** — traces and spans across:
  - HTTP requests (middleware auto-instrumentation)
  - LLM calls (provider, model, token count, latency)
  - Tool invocations (tool name, duration, success/failure)
  - DB queries (asyncpg instrumentation)
  - MCP connections (connect, reconnect, tool discovery)
- **Prometheus metrics endpoint** — `GET /metrics`
  - `cogtrix_sessions_active` — gauge
  - `cogtrix_llm_requests_total` — counter by provider/model/status
  - `cogtrix_llm_latency_seconds` — histogram
  - `cogtrix_tool_calls_total` — counter by tool/status
  - `cogtrix_tasks_total` — counter by state
  - `cogtrix_api_requests_total` — counter by route/method/status
  - `cogtrix_db_connections` — gauge (active/idle pool)
- **Grafana dashboard** — pre-built JSON dashboard in `deploy/grafana/`
- **Structured logging** — JSON log format with trace_id, span_id, session_id
- **Alert rules** — high error rate, high latency p99, DB pool exhaustion

### 2.5 — Usage-Based Billing & Metering

**Priority:** MEDIUM

Extend Stripe billing beyond fixed plans:

- **Usage meters:**
  - Tokens consumed (input + output, by model)
  - API requests
  - Active agent sessions
  - Tool calls (MCP vs built-in)
  - Storage (RAG documents, session history)
- **Metering pipeline** — aggregate usage events → Stripe metered billing
- **Per-seat licensing** — charge by active user count per org
- **Usage dashboards** — org admins see current billing period usage
- **Quota enforcement with billing integration** — hard cap when unpaid, grace period configurable
- **Invoice webhook** — `invoice.payment_succeeded` / `invoice.payment_failed` events

### 2.6 — Admin Dashboard API

**Priority:** MEDIUM

REST API foundation for an admin dashboard (UI built separately):

- `GET /api/v1/admin/orgs` — list all orgs (superadmin), with filters + pagination
- `GET /api/v1/admin/orgs/{id}/usage` — org-level usage metrics
- `GET /api/v1/admin/orgs/{id}/audit` — org-scoped audit log with search
- `GET /api/v1/admin/system` — global stats (total orgs, users, sessions, token usage)
- `POST /api/v1/admin/orgs/{id}/impersonate` — superadmin session as org member (audited)

### 2.7 — Compliance & Data Governance

**Priority:** LOW (defer to Phase 3 for full implementation)

Foundational compliance primitives:

- **GDPR data export** — `POST /api/v1/users/{id}/export` generates machine-readable export
  - Session history, tool call records, uploaded files, user profile
- **Data retention policies:**
  - Configurable TTL per data class (audit logs, session history, task output)
  - Automatic pruning via background cron
- **Data residency** — org-level `data_region` config (honoured by DB/Redis connection routing);
  this primitive is defined here and consumed by 2.8 (multi-region/DR)
- **Consent tracking** — record privacy policy acceptance with timestamp + version
- **Right to deletion** — `DELETE /api/v1/users/{id}` cascading soft-delete with audit trail

### 2.8 — Multi-Region & Disaster Recovery

**Priority:** LOW (defer to Phase 3)

Builds on the `data_region` primitive from 2.7 (compliance):

- **Read replicas** — PostgreSQL read replicas for analytics queries, health-check aware
- **Redis Sentinel / Cluster** — high-availability Redis topology
- **Backup automation** — scheduled pg_dump to S3/GCS with retention policy
- **Restore procedure** — documented + scripted disaster recovery runbook
- **Cross-region failover** — active-passive with DNS failover (deferred to Phase 3)

### 2.9 — Stripe Idempotency Guard (#125)

**Priority:** HIGH — last remaining forge audit item

- Add `processed_stripe_events(event_id PK, processed_at)` table
- Skip webhook processing if `event.id` already seen
- Migration script for the new table
- Test: duplicate webhook delivery does not re-apply mutation

### 2.10 — Memory Recall Test Harness (#133)

**Priority:** MEDIUM — validates session guard (#131) and hybrid memory at scale

Deterministic test harness that feeds a large text corpus chunk-by-chunk and measures
recall accuracy vs. context depth, per memory mode. Approach: Fixed QA Curve.

- **Corpus:** Project Gutenberg (narrative) + Wikipedia FA articles (modern factual)
- **QA generation:** LLM-generated Q&A pairs from each chunk before ingestion; pinned model for reproducibility
- **Test matrix:** 3 memory modes × 4 `context_max_messages` values (50, 100, 200, unlimited) × 4 corpora
- **Scoring:** Pinned LLM judge produces PASS/FAIL per question → recall-accuracy-vs-depth curve
- **CI gate:** hybrid mode accuracy >60% at depth=100 chunks
- **Deliverable:** `tests/memory/` — harness, fixtures, judge, parametrized pytest suite
- **Tasks:** See issue #133 for full breakdown (5 tasks across Leela, Bender, Hermes)

---

## Phase 3 — Enterprise Marketplace (target: v0.9.0+)

**Theme:** Platform ecosystem — plugin marketplace, enterprise integrations, white-label.

| # | Capability | Notes |
|---|-----------|-------|
| 3.1 | Tool marketplace / registry | Discover, install, rate community tools |
| 3.2 | Enterprise integrations | Jira, Confluence, ServiceNow, Salesforce, Zendesk |
| 3.3 | White-label / custom branding | Org-level CSS, logo, domain (CNAME) |
| 3.4 | On-premise deployment | Air-gapped install, license key validation |
| 3.5 | SOC 2 Type II readiness | Policy templates, evidence collection automation |
| 3.6 | Webhook v2 | Signed outbound webhooks with retry + delivery log |

---

## Execution Plan

### Immediate (this sprint)
- [ ] #125 — Stripe idempotency guard (last forge audit item)
- [ ] Enterprise SSO design doc (SAML + LDAP architecture decision)
- [ ] RBAC permission model design
- [ ] #133 — Memory recall test harness: QA fixtures + harness core (Tasks 1–2)

### Near-term (next 2 sprints)
- [ ] SAML/LDAP SSO implementation (2.1)
- [ ] RBAC core implementation (2.2)
- [ ] Helm chart initial version (2.3)
- [ ] #133 — Memory recall test harness: judge + pytest integration (Tasks 3–4)

### Medium-term
- [ ] OpenTelemetry + Prometheus metrics (2.4)
- [ ] Admin dashboard API (2.6)
- [ ] Usage-based billing (2.5)
- [ ] #133 — Results visualization (Task 5)

### Deferred (Phase 3)
- [ ] Multi-region / DR (2.8)
- [ ] Compliance tooling (2.7)
- [ ] Marketplace (3.1–3.6)

---

## Dependencies & Risks

| Dependency | Risk | Mitigation |
|-----------|------|-----------|
| SAML/LDAP libraries (python3-saml, ldap3) | Library maintenance, security vulns | Pin versions, audit dependencies |
| Stripe billing API changes | Breaking API changes | Version-pinned Stripe API, webhook tests |
| K8s complexity | Helm chart drift vs docker-compose | Single source of truth for config schema |
| OpenTelemetry overhead | Performance impact on hot path | Sampling for high-traffic routes |
| RBAC migration | Breaking existing org-model assumptions | Phased rollout with legacy fallback |
| Memory test flakiness | LLM judge non-determinism even with pinned model | Judge temperature=0, same seed, CI gate uses tolerance band |

---

*Last updated: 2026-04-28 by Hermes Conrad — Phase 2 planning initiated post-forge-audit merge cascade; 2.10 Memory Recall Test Harness added per Slack discussion*
*Revision 3: added 2.10 Memory Recall Test Harness (#133), updated execution plan and risk register*
