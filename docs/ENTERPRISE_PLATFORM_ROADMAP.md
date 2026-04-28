# Cogtrix Enterprise Platform Roadmap

**Version:** v0.2.0 (Phase 1 Complete)
**Date:** 2026-04-27
**Status:** Active — Phase 2 Planning
**Owner:** AI PM Agent (Hermes Conrad)

---

## Executive Summary

This document defines the enterprise platform strategy for Cogtrix — extending the open-source AI assistant into a **commercial, multi-tenant SaaS platform** suitable for organizational deployment.

**Phase 1 is complete** (2026-04-27): multi-tenancy, SAML/SCIM/LDAP identity federation, workspace separation, and Stripe billing foundation are all delivered — 17/17 tasks, 19 PRs merged to `next`.

**Phase 2 is now the active target:** RBAC, compliance exports, observability (OpenTelemetry + Grafana), high availability, and DLP.

---

## Strategic Pillars

| Pillar | Description | Phase | Status |
|--------|-------------|-------|--------|
| **Multi-Tenancy** | Isolated organizations, teams, and workspaces | Phase 1 | ✅ Complete |
| **Enterprise Identity** | SAML, SCIM, LDAP, custom IdP federation | Phase 1 | ✅ Complete |
| **Governance & Compliance** | RBAC, policy engine, compliance exports, DLP | Phase 2 | 🔜 Next |
| **Platform Operations** | Observability, billing, SLA enforcement, disaster recovery | Phase 2 | 🔜 Next |
| **Marketplace & Ecosystem** | Tool marketplace, workflow templates, integration store | Phase 3 | 📋 Planned |

---

## Phase 1 — Enterprise Foundation (Target: v0.8.0) ✅ COMPLETE — 2026-04-27

**Theme:** Build the organizational layer on top of the existing single-user model.

### 1.1 — Multi-Tenancy Architecture ✅

| Task | Description | PR |
|------|-------------|-----|
| 1.1.1 | `Organization` model — UUID, name, slug, plan FK, settings JSON | — |
| 1.1.2 | Organization-scoped DB queries — `org_id` FK on all models | — |
| 1.1.3 | Org context middleware — FastAPI dependency from JWT `org_id` | #70 |
| 1.1.4 | Cross-org isolation — row-level security, Redis key prefixes | #71 |
| 1.1.5 | Migration path — zero-downtime to `default` org | #72 |

### 1.2 — Enterprise Identity Federation ✅

| Task | Description | PR |
|------|-------------|-----|
| 1.2.1 | SAML 2.0 SP — python3-saml, Okta/AzureAD/OneLogin/PingFederate | #73 |
| 1.2.2 | SCIM v2 — `/api/v1/scim/Users` and `/Groups`, auto-provision/deprovision | #89 |
| 1.2.3 | LDAP/AD — optional directory sync for on-premise | #90 |
| 1.2.4 | Team management — `Team` model, team-scoped agents/tools/knowledge | — |
| 1.2.5 | Just-in-Time provisioning — auto-create on first SAML/OIDC assertion | #93 |

### 1.3 — Workspace Separation ✅

| Task | Description | PR |
|------|-------------|-----|
| 1.3.1 | Workspace model — sub-division within org | #94 |
| 1.3.2 | Workspace-scoped config — agents, tools, providers, memory policies | #95 |
| 1.3.3 | Cross-workspace agent communication — `allow_cross_workspace` policy | #96 |

### 1.4 — Billing & Plans Foundation ✅

| Task | Description | PR |
|------|-------------|-----|
| 1.4.1 | Plan model — free/pro/team/enterprise tiers, feature flags, quotas | #97 |
| 1.4.2 | Usage metering — tokens, tool calls, session-minutes, storage, MCP | #102 |
| 1.4.3 | Stripe integration — checkout, portal, subscription, webhook | #108 |
| 1.4.4 | Plan enforcement — 402 QUOTA_EXCEEDED, graceful degradation | #103 |

**Key supporting PRs:** #63 (roadmap), #92 (Dependabot batch), #105 (forge audit: security + perf), #106 (cron null-LLM guard)

---

## Phase 2 — Governance & Operations (Target: v0.9.0) 🔜 ACTIVE

**Theme:** Enterprise-grade compliance, observability, and operational controls.

### 2.1 — Advanced RBAC

| Task | Description | Effort |
|------|-------------|--------|
| 2.1.1 | Role hierarchy — `org_admin`, `workspace_admin`, `agent_operator`, `viewer` with inheritable permissions | M |
| 2.1.2 | Permission model — granular permissions: `sessions:create`, `tools:manage`, `agents:deploy`, `billing:read`, etc. | M |
| 2.1.3 | Custom roles — org admins define custom role + permission combinations via config | M |
| 2.1.4 | Policy engine — `src/policy/` — evaluate rules before tool execution, agent spawn, data access; OPA/Rego optional | L |

### 2.2 — Compliance & Data Governance

| Task | Description | Effort |
|------|-------------|--------|
| 2.2.1 | Audit log enhancements — structured JSON audit events with org/trace IDs; immutable append-only storage | M |
| 2.2.2 | Compliance exports — SOC 2, ISO 27001 evidence packs: one-click export of audit logs, access reviews, config history | L |
| 2.2.3 | Data residency — configurable storage regions; prevent cross-region data replication | L |
| 2.2.4 | Retention policies — auto-purge sessions, messages, and task outputs after configurable TTL | M |
| 2.2.5 | DLP (Data Loss Prevention) — pattern-based detection of secrets, PII, PHI in prompts and tool outputs; block or redact | L |
| 2.2.6 | Consent & disclosure — configurable agent disclosure banner for chat surfaces (required by EU AI Act) | S |

### 2.3 — Observability Stack

| Task | Description | Effort |
|------|-------------|--------|
| 2.3.1 | OpenTelemetry integration — distributed tracing across LLM calls, tool execution, MCP hops, API gateway | L |
| 2.3.2 | Metrics dashboard — Prometheus + Grafana: request latency (p50/p95/p99), token usage, error rates, session concurrency | M |
| 2.3.3 | Alerting rules — configurable alerts: latency spike, error rate >5%, quota near-exhaustion, MCP server down | M |
| 2.3.4 | LLM observability — token-level cost tracking, model latency breakdown, prompt → completion trace | M |

### 2.4 — High Availability

| Task | Description | Effort |
|------|-------------|--------|
| 2.4.1 | Active-active deployment — stateless API + Redis session store → multi-node behind load balancer | M |
| 2.4.2 | Database HA — PostgreSQL streaming replication + automated failover; documented runbook | L |
| 2.4.3 | Graceful degradation — if LLM provider down, queue requests and retry; if Redis down, fall back to SQLite | M |
| 2.4.4 | Disaster recovery — automated backups (RPO: 1h, RTO: 4h); cross-region restore procedure | L |

---

## Phase 3 — Marketplace & Ecosystem (Target: v1.0.0 Enterprise)

**Theme:** Platform becomes a marketplace for tools, workflows, and integrations.

### 3.1 — Tool Marketplace

| Task | Description | Effort |
|------|-------------|--------|
| 3.1.1 | Tool registry — public catalog of community + verified tools with versioning and verified badge | L |
| 3.1.2 | One-click install — install tools from marketplace into org without code changes; dependency auto-resolution | L |
| 3.1.3 | Tool sandbox — isolated execution environment for marketplace tools (Firecracker microVM or gVisor) | XL |
| 3.1.4 | Tool review pipeline — automated security scan + human review before "verified" badge | M |

### 3.2 — Workflow Templates

| Task | Description | Effort |
|------|-------------|--------|
| 3.2.1 | Workflow template gallery — pre-built workflows: "Code Review Pipeline", "Customer Support Triage", "Release Notes Generator" | M |
| 3.2.2 | Workflow sharing — export/import workflow JSON; org-to-org sharing with access controls | M |
| 3.2.3 | Workflow analytics — success rate, avg completion time, user satisfaction per workflow | M |

### 3.3 — Enterprise Integrations

| Task | Description | Effort |
|------|-------------|--------|
| 3.3.1 | Jira integration — read/write issues, link agent tasks to Jira tickets | M |
| 3.3.2 | Confluence/Notion sync — knowledge base auto-ingestion from Confluence spaces / Notion databases | M |
| 3.3.3 | ServiceNow integration — incident creation, change request automation | M |
| 3.3.4 | Splunk/Datadog log shipping — structured audit events to SIEM via webhook or syslog | S |

---

## Milestone Summary

| Phase | Version | Status | Completed |
|-------|---------|--------|-----------|
| **Phase 1** | v0.8.0 | ✅ Complete | 2026-04-27 (19 PRs, 17/17 tasks) |
| **Phase 2** | v0.9.0 | 🔜 Active | — |
| **Phase 3** | v1.0.0 Enterprise | 📋 Planned | — |

---

## Risk Register

| Risk | Probability | Impact | Mitigation |
|------|-----------|--------|------------|
| SAML library maintenance burden | Medium | Medium | Prefer OIDC where possible; SAML as paid enterprise tier only |
| Multi-tenancy data isolation bug | Low | Critical | Row-level security + integration test suite per org boundary |
| Tool marketplace security | Medium | High | Sandbox execution mandatory before marketplace launch |
| Licensing conflict with marketplace tools | Medium | Medium | Tool manifest requires SPDX license identifier; automated check |
| Enterprise feature scope creep | High | Medium | Phase-gate review after each milestone; PM veto on scope expansion |
| RBAC complexity explosion | Medium | Medium | Start with 4-tier hierarchy; custom roles as Phase 2.1.3 extension |

---

## Next Steps

1. **Close out Epic #65** — mark complete, archive Phase 1 branches
2. **Create Epic for Phase 2** — scope 2.1 (RBAC) as the first deliverable
3. **PR #109** — resolve merge conflicts for `cron_remove` by name/schedule
4. **Dockerfile follow-up** — add `libxmlsec1-dev` for SAML production use
5. **Pricing model** — align with business on plan tiers before Phase 2 DLP/compliance work

---

*Created by AI PM Agent — 2026-04-26*
*Updated by Hermes Conrad — 2026-04-27: Phase 1 complete, Phase 2 active*
*To be reviewed and updated at each sprint boundary.*
