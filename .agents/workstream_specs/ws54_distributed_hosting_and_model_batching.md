# WS54: Distributed Multi-Node Hosting, Model-Affinity Batching & Artifact Federation

**Branch:** `feat/distributed-hosting-and-batching` (long-lived feature branch; not scheduled for immediate merge to `main`)  
**Status:** Phases 1–5 Implemented & Verified (awaiting multi-host LAN trials on `antec` / `rtx5000`)  
**Related Notes:**
- [20261026_dynamic_heterogeneous_hardware_allocation.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261026_dynamic_heterogeneous_hardware_allocation.md)
- [20261209_composable_domain_packs_and_debadging.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261209_composable_domain_packs_and_debadging.md)
- [20261201_local_12b_hardware_seams_and_asgi_sse_guardrails.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261201_local_12b_hardware_seams_and_asgi_sse_guardrails.md)

---

## 1. Overview & Architectural Principles

This workstream enables **multi-node distributed hosting** and **model-affinity asynchronous batching** across the entire Reason/Verbal stack while preserving the **single-install deployment as the degenerate `N = 1` case** (zero additional required services, zero Redis/Celery dependencies).

### Core Design Principles
1. **Single-Install First (`N = 1` Parity):** A single-machine install auto-registers itself as one `ComputeNode` (`is_principal=True`). All scheduling, batching, and artifact indexing run through the exact same code paths with `N = 1` and `N > 1`.
2. **PostgreSQL as the Sole Coordination Plane:** Remote nodes connect to the Principal's PostgreSQL instance over encrypted, credential-secured TLS connections (`hostssl` + least-privilege DB role), preserving `SELECT ... FOR UPDATE SKIP LOCKED`, `RuntimeFlag`, and `LISTEN/NOTIFY` without duplicating an HTTP task-queue protocol.
3. **Exact `LocalAIModel` Targeting (No Rigid Semantic Typology):** Tasks, benchmarks, and blueprint steps request a concrete `LocalAIModel` directly (or leave `target_model=None` to use whatever compatible model is currently hot). `LocalAIModel` carries only a lightweight `runner_kind` (`llm`, `image_gen`, `mesh_3d`) indicating how to load/invoke it.
4. **Co-Located `worker` + `inference` Per Compute Node:** Each node's `reason-worker` executes tasks against its own local `127.0.0.1:8001` `reason-inference` daemon and streams partial deltas via PostgreSQL `NOTIFY` (WS53). `web` processes do not need direct inference routing to remote GPU IPs.
5. **Offline-First & VRAM-Safe (Invariant 7 & WS46–WS52):** Nodes only claim tasks for `LocalAIModel` weights already cached on local disk. Model switching respects existing 16 GB VRAM/allocator guardrails.

---

## 2. Target Network Topologies

| Topology | Node Profile | Availability | Key Operational Requirement |
|---|---|---|---|
| **Single-Install (`N = 1`)** | 1 workstation/server running `web`, `worker`, `scheduler`, `inference`, Postgres | Always local | Zero new setup friction; 1-GPU batching switches cleanly between models |
| **Home LAN (`N = 2–5`)** | Heterogeneous nodes (e.g., 16 GB VRAM laptop, 6 GB 1660 Ti desktop, multi-core quad-channel CPU box) | Intermittent / roaming (sleep, power-off) | Lease-based task recovery, dynamic capability fallback, best-effort artifact mirroring + graceful "offline" status |
| **Deployed A40 Fleet (`N = 2–50+`)** | Small, efficient Linux VMs with NVIDIA A40 (48 GB VRAM) | Autoscaled / numerous | Sticky model specialization across nodes, `DRAINING` state for scale-in, PgBouncer connection pooling |

In all topologies, **every node may run the full process stack** (`web`, `worker`, `scheduler`, `inference`), allowing operators to visit `https://<node>.local/admin` to inspect that node's view of the cluster alongside peer links to other online nodes, while also supporting unified multi-node media/artifact views in a single session.

---

## 3. Data Model Specification

Per repository modeling rules, all first-class cluster, scheduling, and artifact entities use strongly-typed Django model fields rather than untyped JSON blobs.

### 3.1 `verbal_tasks.ComputeNode`
Represents a registered host participating in the cluster.

| Field | Type | Notes |
|---|---|---|
| `node_id` | `CharField(max_length=64, primary_key=True)` | Stable node identifier (e.g., slugified hostname or configured `REASON_NODE_ID`) |
| `hostname` | `CharField(max_length=255)` | Network hostname / `.local` address |
| `web_base_url` | `URLField(blank=True)` | Optional URL for Admin peer links (e.g., `https://laptop.local`) |
| `api_base_url` | `URLField(blank=True)` | Internal node API URL for authenticated artifact proxy fetches |
| `is_principal` | `BooleanField(default=False, db_index=True)` | Marks the host running the Coordinator / Batch Planner |
| `status` | `CharField` (`ONLINE`, `DRAINING`, `OFFLINE`) | `DRAINING` finishes in-flight tasks without claiming new ones |
| `last_heartbeat` | `DateTimeField(db_index=True)` | Updated every ~15s by the node's worker/agent |
| `cuda_available` | `BooleanField(default=False)` | Populated from `llm_api.hardware.HardwareProfile` |
| `gpu_name` | `CharField(max_length=128, blank=True)` | Primary GPU model name |
| `total_vram_mb` | `FloatField(default=0.0)` | Total primary GPU VRAM |
| `free_vram_mb` | `FloatField(default=0.0)` | Live free VRAM reported on heartbeat |
| `cpu_cores` | `PositiveIntegerField(default=1)` | Physical CPU cores |
| `available_ram_mb` | `FloatField(default=0.0)` | Live free host RAM |
| `active_model` | `ForeignKey('llm_api.LocalAIModel', null=True, blank=True, on_delete=SET_NULL)` | Model currently loaded in VRAM on this node |
| `desired_model` | `ForeignKey('llm_api.LocalAIModel', null=True, blank=True, on_delete=SET_NULL)` | Target model assigned by the Principal Coordinator |
| `model_loaded_at` | `DateTimeField(null=True, blank=True)` | Used to enforce minimum dwell time and prevent thrashing |
| `has_mini_model` | `BooleanField(default=False)` | Whether a CPU `MiniModel` (`llama.cpp`) is warm on this node |
| `sync_artifacts_to_principal` | `BooleanField(default=True)` | Best-effort binary push to Principal on task completion |
| `cached_models` | `ManyToManyField('llm_api.LocalAIModel', blank=True)` | Models verified present in local disk cache (offline-first) |
| `available_capabilities` | `JSONField(default=list, blank=True)` | Local service flags (e.g., `["grobid", "sandbox", "diffusers", "mesh_3d"]`) |

### 3.2 `llm_api.LocalAIModel` Extensions
- `runner_kind = CharField(choices=[('llm', 'Text/Multimodal LLM'), ('image_gen', 'Image Generator'), ('mesh_3d', '3D Mesh Generator')], default='llm')`
- `min_vram_mb = PositiveIntegerField(default=0)` (minimum GPU VRAM required; `0` if CPU-capable)
- `allow_cpu_fallback = BooleanField(default=False)` (whether CPU-only nodes with sufficient RAM may run this model when no GPU node is online)

### 3.3 `verbal_tasks.TaskRecord` Extensions
- `target_model = ForeignKey('llm_api.LocalAIModel', null=True, blank=True, on_delete=SET_NULL, db_index=True)`
- `urgency = CharField(choices=[('INTERACTIVE', 'Interactive'), ('BATCH', 'Batch')], default='BATCH', db_index=True)`
- `preempt_batch = BooleanField(default=False)` (set when a user explicitly chooses "Preempt after current item" via the MiniModel concierge)
- `assigned_node = ForeignKey(ComputeNode, null=True, blank=True, on_delete=SET_NULL, db_index=True)`
- `lease_expires_at = DateTimeField(null=True, blank=True, db_index=True)`
- `max_attempts = PositiveIntegerField(default=3)`
- `required_capabilities = JSONField(default=list, blank=True)` (e.g., `["sandbox"]`, `["grobid"]`)

### 3.4 `WorkspaceArtifact` (Federated Conversation Products)
Lives in `llm_api` (or a dedicated `artifacts` module alongside `Conversation`) and indexes every file produced in `workspaces/conversations/<uuid>/`.

| Field | Type | Notes |
|---|---|---|
| `id` | `UUIDField(primary_key=True)` | Stable artifact identifier |
| `conversation` | `ForeignKey('llm_api.Conversation', on_delete=CASCADE, db_index=True)` | Owning conversation |
| `task_record` | `ForeignKey('verbal_tasks.TaskRecord', null=True, blank=True, on_delete=SET_NULL)` | Task that created this artifact |
| `prompt_log` | `ForeignKey('llm_api.PromptResponseLog', null=True, blank=True, on_delete=SET_NULL)` | Associated turn/trace log |
| `origin_node` | `ForeignKey('verbal_tasks.ComputeNode', null=True, blank=True, on_delete=SET_NULL)` | Node where the file was created |
| `relative_path` | `CharField(max_length=512)` | Path relative to `workspaces/conversations/<uuid>/` |
| `artifact_kind` | `CharField` (`TEXT`, `IMAGE`, `MESH_3D`, `DOCUMENT`, `CODE`, `DATA`) | Drives Admin/UI viewer rendering |
| `media_type` | `CharField(max_length=128)` | MIME type (e.g., `image/png`, `model/gltf-binary`, `text/markdown`) |
| `size_bytes` | `BigIntegerField(default=0)` | File size |
| `sha256` | `CharField(max_length=64, blank=True)` | Integrity checksum for deduplication/mirroring |
| `text_content` | `TextField(blank=True)` | **Mirrored directly in PostgreSQL** for text/markdown/code/JSON artifacts so text is always available even if `origin_node` is offline |
| `mirrored_on_principal` | `BooleanField(default=False, db_index=True)` | `True` once binary bytes are confirmed on the Principal's workspace copy |
| `pack_slug` | `CharField(max_length=64, blank=True, db_index=True)` | Optional Domain Pack identifier (e.g., `creative_work`, `study_design`) |
| `created_at` | `DateTimeField(auto_now_add=True, db_index=True)` | Creation timestamp |

---

## 4. Coordination, Model-Affinity Batching & Lease Recovery

### 4.1 Worker Heartbeat & Lease Lifecycle (`runtaskworker`)
1. On startup, the worker registers/updates its `ComputeNode` row with live `HardwareProfile` metrics and scans local model caches to populate `cached_models`.
2. A lightweight background thread inside `runtaskworker` renews:
   - `ComputeNode.last_heartbeat` (every 15s) + `free_vram_mb` / `available_ram_mb`.
   - `TaskRecord.lease_expires_at = now + 60s` for the currently executing task.
3. **Lease-Expiry Recovery (replaces startup-only 15m sweep):** The Principal's `runtaskscheduler` sweeps:
   - `ComputeNode` rows with `last_heartbeat < now - 45s` → mark `OFFLINE`.
   - `TaskRecord` rows with `status=RUNNING` and `lease_expires_at < now`:
     - If `attempts < max_attempts` → reset to `READY`, clear `assigned_node`/`lease_expires_at`.
     - Else → mark `FAILED` with explicit lease-expiry diagnostic.

### 4.2 Principal Batch Planner & Anti-Thrash Model Switching (`runtaskscheduler`)
Only the Principal's scheduler (protected by a PostgreSQL advisory lock so multiple `scheduler` instances across peers cannot conflict) runs the **Batch Planner** every ~5 seconds:

1. **Aggregate `READY` Demand:** Group `READY` tasks by `target_model_id`, tracking queue depth, oldest task age, and whether any task has `urgency=INTERACTIVE` or `preempt_batch=True`.
2. **Scarcity Mode (`N = 1` GPU, e.g., single 16 GB laptop):**
   - Keep `node.desired_model == node.active_model` while `READY` tasks exist for `active_model`, **unless**:
     - An `INTERACTIVE` task with `preempt_batch=True` is waiting for another cached model, **or**
     - `active_model` has exceeded `MODEL_BATCH_DWELL_SECONDS` (e.g., 180s) *and* another model's queue has reached `MODEL_BATCH_MIN_SIZE` or `MODEL_MAX_WAIT_SECONDS` (starvation prevention).
   - Once `active_model`'s queue drains (or a switch trigger fires), set `node.desired_model` to the highest-scoring pending `LocalAIModel` in `node.cached_models`.
3. **Abundance Mode (`N > 1` GPUs, e.g., A40 VM fleet):**
   - Preserve sticky assignments (`desired_model == active_model`) for nodes with active demand.
   - Assign idle nodes (whose current model queue has been empty past a cooldown window, e.g., 60s) to unserved `target_model_id`s with the deepest/oldest backlog.
4. **Dynamic Fallback (Home LAN):**
   - If no `ONLINE` node has a GPU meeting `target_model.min_vram_mb`, tasks with `target_model.allow_cpu_fallback=True` become eligible for CPU nodes with sufficient `available_ram_mb`; GPU-only tasks remain `READY` and surface a clear status in the UI/Admin.

### 4.3 Node-Local Model Reconciliation
Before claiming its next task, a worker checks `node.desired_model_id != node.active_model_id`:
- Calls its own local `127.0.0.1:8001/api/llm/internal/load-model/` (with `model_id` + `runner_kind`), which cleanly unloads the previous model, verifies VRAM headroom (WS46/WS47), loads the requested model, and updates `ComputeNode.active_model` + `model_loaded_at`.
- Claim query (`SELECT ... FOR UPDATE SKIP LOCKED`) strongly filters to:
  - `target_model_id IS NULL` (compatible with current active model) **OR** `target_model_id == node.active_model_id`
  - AND all `required_capabilities` are a subset of `node.available_capabilities`.

---

## 5. Interactive Preemption via CPU `MiniModel` Concierge

When a user sends an interactive message in `demo_ui` requiring a `LocalAIModel` `M_req`, and **every capable online GPU node is currently busy on a batch for a different model `M_busy`**:

1. `web` detects the contention from PostgreSQL (`ComputeNode` + `TaskRecord` counts) in milliseconds—no blocking wait on the GPU.
2. If a CPU `MiniModel` (`llama.cpp`) is available (`has_mini_model=True`), `web` invokes the `MiniModel` with a structured status context (active model `M_busy`, remaining batch items, estimated wait) so it responds immediately in the conversation stream, advising the user of the situation and presenting three interactive Datastar/HTMX action buttons:
   - **Quick Answer Now:** Let the CPU `MiniModel` answer immediately (zero GPU interruption).
   - **Interrupt Batch After Current Item:** Enqueue the user's request with `urgency=INTERACTIVE, preempt_batch=True` so the GPU finishes its current single item, swaps to `M_req`, answers, and later resumes the batch.
   - **Queue for Later & Keep Moving:** Enqueue the request with `urgency=BATCH` for `M_req`, unlock the conversation input so the user can continue working in the interim, and deliver the completed result asynchronously into the conversation log + workspace (notifying via `pg_notify`).
3. If no `MiniModel` is available, `web` renders the same three-option status banner deterministically without LLM phrasing.

---

## 6. Multi-Web, Node-Local Workspaces & Admin Product Explorer

### 6.1 Every Node as a Full Peer
- Every node can run `reason-web` (`https://<node>.local/admin` and `demo_ui`), pointed at the shared PostgreSQL database.
- Django Admin includes a **Cluster Status & Peer Links** panel listing all `ComputeNode` rows (status, active/desired model, VRAM, queue depth) with direct links to each online peer's `web_base_url/admin`.

### 6.2 Artifact Storage, Text Mirroring & Best-Effort Binary Mirroring
1. **Local Workspace Write:** Tasks always write outputs to the conversation's local workspace directory `workspaces/conversations/<conversation_uuid>/<relative_path>` and register a `WorkspaceArtifact` row in PostgreSQL.
2. **Text Mirroring (Always):** For `TEXT`, `CODE`, and `DATA` artifacts (up to a configurable ceiling, e.g., 2 MB), `text_content` is stored directly in `WorkspaceArtifact.text_content` in PostgreSQL—making all text products 100% readable from any node even when the origin node is powered off.
3. **Best-Effort Binary Mirroring:** For binary files (`IMAGE`, `MESH_3D`, `DOCUMENT`), if `node.sync_artifacts_to_principal=True` and `not node.is_principal`, the worker attempts a non-blocking authenticated `PUT` to the Principal's `/api/node/artifacts/<id>/mirror/` endpoint after task completion. If the upload succeeds, `mirrored_on_principal=True`. If it fails or is disabled, the task still succeeds cleanly.
4. **Unified Session & Admin Serving:**
   - Any `web` process serves `/api/artifacts/<artifact_id>/content/` using a 3-step resolution order:
     1. **Local disk** (`workspaces/conversations/<uuid>/<relative_path>`) if present.
     2. **Principal mirror** (if `mirrored_on_principal=True` and Principal is reachable).
     3. **Live proxy from `origin_node.api_base_url`** (authenticated via shared HMAC/bearer cluster token) if `origin_node.status == ONLINE`.
     4. Otherwise return `503` / render a clear **`Stored on <node_id> (offline)`** badge in Admin and the session media gallery—never a broken 500 error.
   - Single-session media views (`demo_ui` & Admin) query `WorkspaceArtifact.objects.filter(conversation=...)` to pull all text and binary products across nodes into one unified view.

---

## 7. Alignment with Composable Domain Packs

Connects directly to [20261209_composable_domain_packs_and_debadging.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261209_composable_domain_packs_and_debadging.md):
- Each Domain Pack manifest can declare:
  - Canonical `CognitiveBlueprint` seeds, `ToolDefinition`s, and `ResponseSchema`s.
  - Preferred/required `LocalAIModel` records (e.g., a `creative_work` pack declaring a story LLM, an `image_gen` model, and a `mesh_3d` model).
  - Admin artifact filter views scoped by `WorkspaceArtifact.pack_slug`.
- Nodes do not need every pack's weights installed; `ComputeNode.cached_models` and `available_capabilities` naturally route each pack's tasks to whichever online nodes can fulfill them.

---

## 8. Security & PostgreSQL Transport Hardening

1. **Encrypted DB Connections:** `pg_hba.conf` requires `hostssl` with `scram-sha-256` for remote CIDRs; remote nodes configure `OPTIONS: {'sslmode': 'verify-full', 'sslrootcert': ...}` (or `sslmode=require` over WireGuard/Tailscale).
2. **Least-Privilege Worker Role:** Remote nodes authenticate as `reason_worker` (DML only on application tables; no `CREATE`/`ALTER`/`DROP`/superuser privileges). Migrations run exclusively on the Principal.
3. **Inter-Node Artifact Auth:** Node-to-node `/api/node/artifacts/...` endpoints require a shared `REASON_CLUSTER_SECRET` HMAC signature (timestamped to prevent replay) and strictly validate that resolved paths remain inside `workspaces/conversations/<uuid>/` (path-traversal guard).
4. **A40 Fleet Connection Pooling:** Optional PgBouncer in front of PostgreSQL on the Principal for >10 concurrent VMs (keeping a direct/session-pooled DSN for `LISTEN/NOTIFY`).

---

## 9. Phased Implementation Plan

Each phase begins with API & unit/integration test definitions before implementation, preserving 100% pass rate on single-install (`N = 1`) tests.

### Phase 1: Node Registry, Leases & Exact Model Targeting (`verbal_tasks` + `llm_api`)
- Add `ComputeNode` model, `TaskRecord` fields (`target_model`, `urgency`, `preempt_batch`, `assigned_node`, `lease_expires_at`, `max_attempts`, `required_capabilities`), and `LocalAIModel.runner_kind` / `min_vram_mb` / `allow_cpu_fallback`.
- Create migrations via `makemigrations verbal_tasks llm_api`.
- Implement worker auto-registration (`N = 1` default), heartbeat/lease renewal thread, and scheduler lease-expiry recovery.
- Update `verbal_tasks/admin.py` with `ComputeNodeAdmin` (live status, hardware summary, peer links) and updated `TaskRecordAdmin` filters.

### Phase 2: Principal Batch Planner & Local Model Reconciliation
- Implement PostgreSQL advisory-locked Batch Planner in `runtaskscheduler` (1-GPU dwell/drain/starvation logic + N-GPU specialization + CPU fallback).
- Add node-local `/api/llm/internal/load-model/` reconciliation path so `reason-worker` transitions `active_model` -> `desired_model` without relying on singleton `SystemConfiguration.post_save`.
- Preserve `SystemConfiguration` as the single-install default when no explicit `target_model` is requested.

### Phase 3: `WorkspaceArtifact` Index, Mirroring & Multi-Web Explorer
- Add `WorkspaceArtifact` model + automatic text mirroring into PostgreSQL.
- Implement authenticated `/api/node/artifacts/<id>/` (serve) and `/api/node/artifacts/<id>/mirror/` (best-effort binary push to Principal).
- Add Admin product explorer sections + unified conversation media gallery with graceful `offline` badges.

### Phase 4: CPU `MiniModel` Concierge & Interactive Preemption UX
- Add contention detection in `demo_ui` chat dispatch.
- Wire `MiniModel` concierge response + Datastar/HTMX action buttons (`Quick Answer`, `Preempt After Current Item`, `Queue & Continue`).

### Phase 5: Multi-Node `fabric_deploy.py` & TLS Postgres Provisioning
- Add multi-node inventory support (`.env.node.*` / principal vs. peer roles), `hostssl` + `reason_worker` DB role setup, and `REASON_CLUSTER_SECRET` distribution while keeping single-host `fabric_deploy.py` invocation unchanged.

---

## 10. Two-Tier Testing & Restricted LAN Trial Harness

### 10.1 Tier 1: Local Multi-Node Simulation (`manage.py test`)
Before touching physical LAN nodes, unit and integration tests simulate 2–3 heterogeneous `ComputeNode` instances (e.g., `rtx5000-sim`, `antec-cpu-sim`, `j3455-sim`) directly in Django's test database:
- Tests exercise `ComputeNode` registration/heartbeats, lease expiry recovery (`RUNNING` -> `READY` -> `FAILED`), `target_model` affinity claiming, `required_capabilities` filtering, `DRAINING` state, and single-install (`N = 1`) parity.

### 10.2 Tier 2: Real Home-LAN Testbed (`j3455.local`, `antec.local`, `rtx5000`)
- **`rtx5000` (Quadro RTX 5000, 16 GB VRAM, `sm_75`):** Real 16 GB VRAM model switching, batching, and roaming/sleep failover.
- **`antec.local` (Xeon E5-2697A, 32 GB RAM, display-only GPU):** CPU fallback (`llama.cpp`, embeddings, Grobid/Docling).
- **`j3455.local` (Intel J3455 + model caches):** Weak low-power node / Principal / artifact mirror testing.
- **Out of Scope:** Bespoke external cloud job runners (Cloud Run / GCP Batch / Vertex). Standard GCP Linux VMs connected via WireGuard/Tailscale work automatically as ordinary `ComputeNode`s.

### 10.3 Quick Restricted SSH Key Setup (No Full Shell / No General `sudo`)
When the trial machines are switched on, you can grant least-privilege autonomous trial access in ~2 minutes using [deploy/reason-trial-ctl](file:///home/crank/coding/antigrav/verbal/deploy/reason-trial-ctl):

1. **Generate one dedicated trial keypair on this dev machine:**
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_reason_trial -N "" -C "reason-trial"
   ```
2. **Add host aliases to `~/.ssh/config`:**
   ```sshconfig
   Host reason-trial-j3455 reason-trial-antec reason-trial-rtx5000
       User reason
       IdentityFile ~/.ssh/id_ed25519_reason_trial
       IdentitiesOnly yes
   Host reason-trial-j3455
       HostName j3455.local
   Host reason-trial-antec
       HostName antec.local
   Host reason-trial-rtx5000
       HostName rtx5000.local
   ```
3. **On each trial node (one-time copy + lock-down):**
   ```bash
   sudo install -m 0755 deploy/reason-trial-ctl /usr/local/bin/reason-trial-ctl
   # Narrow sudoers rule ONLY for restarting explicit Reason systemd units (no wildcards):
   echo 'reason-trial ALL=(root) NOPASSWD: /usr/bin/systemctl start reason-web.service, /usr/bin/systemctl stop reason-web.service, /usr/bin/systemctl restart reason-web.service, /usr/bin/systemctl start reason-worker.service, /usr/bin/systemctl stop reason-worker.service, /usr/bin/systemctl restart reason-worker.service, /usr/bin/systemctl start reason-scheduler.service, /usr/bin/systemctl stop reason-scheduler.service, /usr/bin/systemctl restart reason-scheduler.service, /usr/bin/systemctl start reason-inference.service, /usr/bin/systemctl stop reason-inference.service, /usr/bin/systemctl restart reason-inference.service' | sudo tee /etc/sudoers.d/reason-trial
   sudo chmod 0440 /etc/sudoers.d/reason-trial
   # Add forced-command key to ~reason/.ssh/authorized_keys (replace SUBNET and PUBKEY):
   # restrict,from="192.168.1.0/24",command="/usr/local/bin/reason-trial-ctl" ssh-ed25519 AAAA... reason-trial
   ```
   Revocation is instant: delete that single line from `~reason/.ssh/authorized_keys`.

---

## 11. Implementation Log & Restart Resume Checklist (2026-12-17)

### 11.1 Completed Commits on `feat/distributed-hosting-and-batching` (branched from `main` @ `50f728a`)
- `046e6e6` — **Phase 1 + Isolated Branch DB:** `ComputeNode`, `TaskRecord` lease/model-targeting fields, `LocalAIModel` runner/VRAM/CPU-fallback fields, zero-VRAM `cluster.py`, worker heartbeat/lease renewal, scheduler lease sweep, `ComputeNodeAdmin`, `deploy/reason-trial-ctl`, and `docker-compose.yml` `profiles: ["ws54"]` (`db-ws54` on port `5434`, DB `verbal_db_ws54_50f728a`).
- `cd99493` — **Phase 2:** Principal Batch Planner (`verbal_tasks/planner.py`, `pg_try_advisory_xact_lock`), `POST /api/llm/internal/load-model/`, `AIService.load_models(target_local_model=...)`, and `reconcile_node_desired_model` in `runtaskworker`.
- `c9a2350` — **Phase 3:** `WorkspaceArtifact` model + `llm_api/migrations/0029_workspaceartifact.py`, `llm_api/artifacts.py` (path-traversal guard, HMAC-SHA256 inter-node auth, PostgreSQL text mirroring, best-effort binary mirroring, 4-tier offline-aware resolution), 4 HTTP endpoints in `llm_api/api.py`, and `WorkspaceArtifactAdmin`.
- `5a36b1a` — **Phase 4:** `verbal_tasks/concierge.py` (fast GPU contention check + CPU `MiniModel` concierge), `templates/demo_ui/concierge_banner.html`, and `POST /demo/concierge/<log_id>/choose/` (`quick_answer` / `preempt` / `queue_later`).
- `ca43f0c` — **Phase 5:** Optional `DB_SSLMODE`/`DB_SSLROOTCERT` + `REASON_CLUSTER_SECRET` in `settings.py`, `deploy/cluster_deploy.py` (`hostssl` `pg_hba`, DML-only `reason_worker` SQL, private CA/SAN cert commands, `.env.node.*` and peer-only `reason-docker.service`), and Fabric tasks `provision-cluster-db-tls` & `render-peer-node-profile`.

### 11.2 Verification Snapshot
- **Local `db-ws54` (`127.0.0.1:5434`):** **157/157** passed (`deploy` + `verbal_tasks` + `WS54WorkspaceArtifactTests` + `WS54ConciergePreemptionTests`, `OK` in 9.61s); plus **21/21** targeted `llm_api` inference/VRAM/role tests (`OK` in 7.73s).
- **Live LAN against `j3455` (`192.168.1.115:5434`, `SCRAM-SHA-256`):** **42/42** passed (`WS54WorkspaceArtifactTests` + `verbal_tasks`, `OK` in 12.44s).

### 11.3 Machine & Network State (After Restart)
- **Dev machine (WSL2, `main` untouched):**
  - Local branch DB container: `verbal_db_ws54` on `127.0.0.1:5434` (volume `reason_postgres_data_ws54_50f728a`, cloned from `verbal_db`: 27 blueprints, 2 models, 179 conversations).
  - Pending migration on local dev DB (not yet applied): `llm_api.0029_workspaceartifact` (`../../py312/bin/python manage.py migrate`).
  - Restricted SSH key: `~/.ssh/id_ed25519_reason_trial` with `~/.ssh/config` alias `reason-trial-j3455` (`User reason-trial`, `HostName 192.168.1.115`).
- **`j3455` (`192.168.1.115`, CPU-only, 5.2 GB RAM free, 207 GB disk free):**
  - Runs throwaway Docker container `verbal_db_ws54_trial` (`pgvector/pgvector:pg16`, `--restart unless-stopped`, port `0.0.0.0:5434`, volume `ws54_trial_pgdata`, `scram-sha-256`).
  - Restricted SSH control active at `/usr/local/bin/reason-trial-ctl` (tested via `ssh reason-trial-j3455 status`).
- **`antec` (`192.168.1.121`, Xeon E5-2697A / 32 GB RAM):** Ready to join as CPU-fallback peer node next.
- **`rtx5000` laptop (Quadro RTX 5000 16 GB VRAM):** IP TBD; ready to join as 16 GB GPU batching & roaming-failover peer.

### 11.4 Quick Start Commands Tomorrow (After Reboot)
```bash
# 1. Confirm branch and bring up local isolated WS54 DB if needed
git status -sb
docker compose --profile ws54 up -d --no-build --pull never db-ws54

# 2. Apply pending Phase 3 migration to local verbal_db_ws54_50f728a (dev DB)
../../py312/bin/python manage.py migrate

# 3. Verify j3455 trial host & LAN Postgres (192.168.1.115:5434)
ssh reason-trial-j3455 status
nc -zv -w 3 192.168.1.115 5434

# 4. Run full WS54 + deploy regression suite
../../py312/bin/python manage.py test deploy verbal_tasks llm_api.tests.WS54WorkspaceArtifactTests demo_ui.tests.WS54ConciergePreemptionTests --noinput
```

### 11.5 Recommended Next Steps Tomorrow
1. **Multi-Host Live Trial (`antec` @ `192.168.1.121` + dev box + `rtx5000`):** Connect `antec` to `192.168.1.115:5434`, test real cross-PC `ComputeNode` heartbeats, CPU fallback when GPU node disconnects, and live `WorkspaceArtifact` mirroring + offline badge in Admin.
2. **TLS `hostssl` + `reason_worker` Live Trial:** Enable `provision-cluster-db-tls` on the Principal Postgres and verify `DB_SSLMODE=verify-full` + DML-only `reason_worker` enforcement from `antec`.
3. **Wire `register_workspace_artifact` into Production Generators & Domain Packs:** Hook artifact registration into workspace file-writing tools and future `image_gen` / `mesh_3d` runners.


