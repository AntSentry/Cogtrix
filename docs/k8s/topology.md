# Cogtrix Kubernetes Deployment Topology

This document defines the 4-service Kubernetes deployment architecture for Cogtrix.

## Overview

Cogtrix deploys as four independent Kubernetes services:

| Service | Role | Scalability |
|---------|------|-------------|
| `cogtrix-api` | Stateless REST API server | Horizontal (with affinity or external state) |
| `cogtrix-worker` | Background task workers | Horizontal (stateless) |
| `cogtrix-telegram` | Telegram bot daemon | Optional, disabled by default |
| `cogtrix-whatsapp` | WhatsApp bot daemon | Optional, disabled by default |

**Required infrastructure (not topology services):**
- PostgreSQL — persistent session and data storage
- Redis — optional session presence tracking

## Service Definitions

### cogtrix-api

**Container command/args:** `/app/api` (FastAPI HTTP server)

**Port:** `8000/TCP`

**Purpose:**
- REST API endpoints (`/api/v1/*`)
- WebSocket upgrade (`/api/v1/ws`)
- Session management and state persistence
- Tool execution orchestration

**Autoscaling considerations:**
- Sessions are stateful (in-memory LLM state, memory manager, local SQLite/vector DB)
- HPA requires one of:
  - Ingress with `sessionAffinity: ClientIP` (same user → same pod)
  - External Postgres + Redis for shared session state
  - Independent agents per tenant (each client pins to one instance)

**Health probes:**
| Probe | Endpoint | Purpose |
|-------|----------|---------|
| Liveness | `/api/v1/health` | Process alive |
| Readiness | `/api/v1/health/ready` | DB reachable |
| Startup | `/api/v1/health` | Give migrations time to run |

**Persistence:**
- `/data` — SQLite DB, vector indices, message history, file uploads
- PVC default: `10Gi`, `ReadWriteOnce`
- Stateless mode: disable PVC, use external Postgres + Redis

---

### cogtrix-worker

**Container command/args:** `/app/worker` (background task runner)

**Purpose:**
- Agent spawn from queued tasks
- Scheduled jobs (cron)
- Long-running background operations
- No HTTP server; connects to Redis for job queue

**Autoscaling:**
- Stateless worker pool; safe to scale horizontally without session affinity
- Each worker consumes jobs from shared Redis queue

**Persistence:**
- Uses same `/data` PVC as API for shared state (sessions, memory, uploads)
- Requires shared filesystem when running alongside API pods

---

### cogtrix-telegram (optional)

**Container command/args:** `/app/telegram` (headless Telegram daemon)

**Purpose:**
- Telegram bot webhook listener
- Per-chat session isolation
- Shared knowledge base access
- Security guardrails (input/output filtering, rate limiting)

**Configuration (values.yaml):**
```yaml
telegram:
  enabled: false
  tokenSecretKey: telegram-bot-token
```

**Persistence:**
- Shares `/data` PVC with API
- Stores per-chat history and knowledge in `/data/assistant`

---

### cogtrix-whatsapp (optional)

**Container command/args:** `/app/whatsapp` (headless WhatsApp daemon)

**Purpose:**
- WhatsApp Web/WAHA gateway
- Per-chat session isolation
- Shared knowledge base access
- Security guardrails

**Configuration (values.yaml):**
```yaml
whatsapp:
  enabled: false
  # Uses WAHA sidecar container when enabled
```

**Persistence:**
- Shares `/data` PVC with API
- Stores per-chat history and knowledge in `/data/assistant`

---

## Pod Topology & High Availability

### Pod Anti-Affinity

**Recommended configuration:**
```yaml
affinity:
  podAntiAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 100
        podAffinityTerm:
          labelSelector:
            matchLabels:
              app.kubernetes.io/name: cogtrix
          topologyKey: kubernetes.io/hostname
```

**Purpose:**
- Distribute API pods across nodes
- Prevent single-node failure from taking all replicas
- Worker/daemon pods also benefit from spreading

### Node Affinity & Tolerations

**Node affinity (optional):**
```yaml
nodeSelector:
  kubernetes.io/os: linux

tolerations: []
```

Use node selectors to pin workloads to specific node pools (e.g., GPU nodes for LLM inference).

---

## Internal DNS & Service Discovery

Each service is exposed as a Kubernetes Service:

```
cogtrix-api.cogtrix.svc.cluster.local      → port 8000
cogtrix-worker.cogtrix.svc.cluster.local   → (no port; no service)
cogtrix-telegram.cogtrix.svc.cluster.local → (optional)
cogtrix-whatsapp.cogtrix.svc.cluster.local → (optional)
```

- **API** has a Service with ClusterIP and port 8000
- **Worker** runs as Deployment only (no Service needed; internal background jobs)
- **Daemons** run as Deployments; daemons communicate via Redis, not direct service calls

---

## Port Mappings

| Service | Container Port | Service Port | Protocol |
|---------|----------------|--------------|----------|
| cogtrix-api | 8000 | 8000 | TCP (HTTP/1.1 + WS) |
| cogtrix-worker | — | — | — |
| cogtrix-telegram | — | — | — |
| cogtrix-whatsapp | — | — | — |

---

## Ingress Configuration

**API ingress (recommended):**
```yaml
ingress:
  enabled: true
  className: nginx
  annotations:
    kubernetes.io/ingress.class: nginx
    nginx.ingress.kubernetes.io/proxy-body-size: "50m"
  hosts:
    - host: cogtrix.example.com
      paths:
        - path: /
          pathType: Prefix
  tls:
    - secretName: cogtrix-tls
      hosts:
        - cogtrix.example.com
```

**WebSockets:** Ensure ingress supports WebSocket upgrades (NGINX default; no extra config needed).

---

## Resource Recommendations

### cogtrix-api (default)
```yaml
resources:
  limits:
    cpu: 2000m
    memory: 4Gi
  requests:
    cpu: 500m
    memory: 1Gi
```

### cogtrix-worker (lighter)
```yaml
resources:
  limits:
    cpu: 1000m
    memory: 2Gi
  requests:
    cpu: 250m
    memory: 512Mi
```

### cogtrix-telegram / cogtrix-whatsapp (light)
```yaml
resources:
  limits:
    cpu: 500m
    memory: 512Mi
  requests:
    cpu: 100m
    memory: 128Mi
```

---

## Summary Diagram

```
                          ┌───────────────────────────────────────┐
                          │          Ingress Controller           │
                          │         (nginx/ALB/Cloud)             │
                          └─────────────────────┬─────────────────┘
                                                │
                                                │ HTTPS:443
                                                ▼
                          ┌───────────────────────────────────────┐
                          │         Service: cogtrix-api          │
                          │      ClusterIP: 8000 (port map)       │
                          └─────────────────────┬─────────────────┘
                                                │
                     ┌──────────────────────────┼──────────────────┐
                     │                          │                  │
                     ▼                          ▼                  ▼
          ┌─────────────────┐        ┌─────────────────┐  ┌─────────────────┐
          │  Pod: api-1     │        │  Pod: api-2     │  │  Pod: api-3     │
          │  :8000          │        │  :8000          │  │  :8000          │
          │  /data (PVC)    │        │  /data (PVC)    │  │  /data (PVC)    │
          │  SQLite/Vector  │        │  SQLite/Vector  │  │  SQLite/Vector  │
          └─────────────────┘        └─────────────────┘  └─────────────────┘
                     │                          │                  │
                     └──────────────────────────┼──────────────────┘
                                                │
                     ┌──────────────────────────┴──────────────────┐
                     │                  Redis                      │
                     │           (job queue / presence)            │
                     └─────────────────────┬───────────────────────┘
                                           │
                     ┌─────────────────────┼───────────────────────┐
                     │                     │                       │
                     ▼                     ▼                       ▼
          ┌─────────────────┐   ┌─────────────────┐     ┌─────────────────┐
          │  Pod: worker-1  │   │  Pod: worker-2  │     │  Pod: worker-N  │
          │  Background     │   │  Background     │     │  Background     │
          │  /data (PVC)    │   │  /data (PVC)    │     │  /data (PVC)    │
          └─────────────────┘   └─────────────────┘     └─────────────────┘
                     │
                     ▼
               ┌───────────────┐
               │ PostgreSQL    │
               │ (shared DB)   │
               └───────────────┘


┌──────────────────────────────────────────────────────────────────┐
│  Optional Daemons (disabled by default, enabled via values)      │
└──────────────────────────────────────────────────────────────────┘

          ┌─────────────────┐          ┌─────────────────┐
          │  Pod: telegram  │          │  Pod: whatsapp  │
          │  /data (PVC)    │          │  /data (PVC)    │
          └─────────────────┘          └─────────────────┘
```

---

## References

- Helm chart: `./helm/cogtrix/`
- Values: `./helm/cogtrix/values.yaml`
- Templates: `./helm/cogtrix/templates/`
- API docs: `docs/api/overview.md`
- Configuration: `docs/CONFIGURATION.md`
