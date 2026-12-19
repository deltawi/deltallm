---
title: Gateway ingress admission
description: Bound HTTP work and request-body buffering before authentication and caching.
status: experimental
audience: operators
---

# Gateway ingress admission

Ingress admission limits how much HTTP work one API process accepts before
authentication, cache lookup, and route handling. It is disabled by default.
Enable it in a controlled environment and qualify the limits against your request
sizes, stream durations, database capacity, and required accounting workload.
The defaults are allocation settings, not a measured concurrency rating.

## Configure the process budget

Set these startup settings under `general_settings` in `config.yaml`, or under
`config.general_settings` in Helm values:

```yaml
general_settings:
  gateway_ingress_enabled: true
  gateway_ingress_max_active: 100
  gateway_ingress_max_waiters: 0
  gateway_ingress_queue_timeout_ms: 10
  gateway_ingress_max_body_bytes: 33554432
  gateway_ingress_max_buffered_bytes: 67108864
  gateway_ingress_body_timeout_seconds: 10
  gateway_ingress_health_max_active: 4
  gateway_ingress_control_max_active: 16
  gateway_ingress_control_max_buffered_bytes: 67108864
  gateway_ingress_upload_max_active: 4
  gateway_ingress_upload_max_bytes: 234881024
  gateway_ingress_upload_timeout_seconds: 300
```

Restart API processes after changing these fields. The dynamic configuration API
rejects changes to them, including adding an explicit default that would override
an environment setting. Explicit YAML/DB settings take precedence over the
corresponding `DELTALLM_GATEWAY_INGRESS_*` environment variables. Helm supplies
explicit values, so use Helm overrides for chart deployments.

`max_active` bounds admitted application lifetimes. A permit covers upload,
authentication, response generation, the full stream, and application cleanup.
It remains owned while cleanup runs after a disconnect or final response frame.
This keeps retained work bounded when a client leaves before accounting finishes.
No detached task is created to release permits.

Waiting requests consume no application body buffer and enter neither
authentication nor caching. `max_waiters: 0` rejects immediately when active
capacity is full. A positive value permits that many queued requests, each for
at most `queue_timeout_ms`, subject to event-loop scheduling. Cancelling a waiter
removes it from the queue.

POST inference routes use the inference allocation: chat/completions, completions,
responses, messages, messages/count_tokens, embeddings, images/generations, audio/speech,
audio/transcriptions, and rerank, with or without the `/v1` prefix and trailing
slash. `POST /v1/files` uses the upload allocation: `upload_max_active` with no
waiting and the `upload_max_bytes` budget. Other paths and methods, including
UI/API requests, diagnostics, and unknown routes, use `control_max_active` with no
waiting and a separate `control_max_buffered_bytes` budget. Control requests cannot
consume the reserved inference permits or raw body bytes, and slow file uploads
cannot consume the control permits. Downstream dependency pools still impose
shared limits.

Exact GET/HEAD health and metrics paths (`/health`, `/health/liveliness`,
`/health/readiness`, `/metrics`, including trailing slashes) use the finite health
allocation with no waiting or body buffering. Keep operational endpoints private
as described in [Health, diagnostics, and metrics](../api/health.md).

## Bound uploads and retained bytes

After admission, the gateway buffers an ordinary request body before calling
inner middleware. It checks both declared `Content-Length` and actual bytes,
including chunked uploads, and replays the complete body once. Later receive
calls preserve disconnect notifications. `body_timeout_seconds` limits this
upload stage; it does not impose a total stream deadline.

`max_body_bytes` limits one body; `max_buffered_bytes` limits the sum of raw body
bytes charged to inference application lifetimes. Control work has its own byte
budget. Charges remain until application
cleanup finishes, even after the body has been handed to the route. If concurrent
uploads exhaust their allocation’s byte budget, another upload is rejected before
authentication. Partial buffers are released on rejection, timeout, disconnect,
or cancellation.

The byte budget is not a process RSS limit. Buffer conversion temporarily copies
one body; Python allocation overhead, parsed objects, provider responses, and
HTTP-server buffers also need memory. Set the pod memory budget with that headroom
and measure it. Audio uploads on inference routes use `max_body_bytes`; choose an
appropriate maximum for the upload APIs you expose. Configure connection, header,
and transport limits at the HTTP server and edge as well.

### Stream batch file uploads

`POST /v1/files` uses a streaming upload path instead of the in-memory ingress
buffer:

- Each upload holds one of the `upload_max_active` permits (default 4, at most
  32) until the request ends. When all permits are in use, the request gets 503
  `gateway_ingress_full` at once. The multipart parser writes spooled parts in
  the shared worker thread pool, which audio inference also uses. The 32 limit
  keeps threads free in the default 40-thread pool.
- The route checks the API key and the batch availability before it reads the
  body. An unauthenticated request or a request to a disabled batch API gets its
  error before the gateway writes upload bytes to disk. After the body arrives,
  the route checks the key again before it writes the file, so a key that expires
  or is revoked during the upload cannot create a file. A key service key is
  validated again, and a master key is compared with the current master key. The
  built-in JWT validator checks a JWT that it accepted again, including its
  `exp` claim and its signing key. It uses its cached signing keys, as for other
  requests. A custom authentication hook runs only once, because a hook can
  consume a one-use credential. The route compares the `expires` value that the
  hook returned with the current time. Return `expires` as a string: an ISO 8601
  time, such as `"2026-12-31T23:00:00Z"`, or Unix seconds, such as
  `"1798758000"`. An ISO 8601 time without a time zone is read as UTC. An
  `expires` value that the route cannot read gets 401. A custom hook cannot revoke its credential during an upload,
  which can take up to `upload_timeout_seconds`. Make the hook return `expires`
  to limit how long its credential stays valid. A custom hook must not read the
  request body on this route. Body parse errors are not audited, as before.
- The multipart parser spools large files to local disk. The request can have one
  file and at most 16 form fields. Only `POST /v1/files` streams. A request to
  `/v1/files/` gets a redirect and uses the buffered control path, as before. Text fields stay in memory, so each text field
  can have at most 64 KiB. A larger field gets 400.
- The gateway enforces `embeddings_batch_max_file_bytes` plus 64 KiB of multipart
  overhead while it streams. `embeddings_batch_max_file_bytes` must not exceed
  2147483647, because the file size column is a 32-bit integer. The Helm
  schema checks this bound for an integer value. The application checks a
  string value, such as `os.environ/...` or `52_428_800`, at startup. It is a
  startup-only setting: restart API processes after you change it.
- Upload bytes use the separate `upload_max_bytes` budget, not
  `control_max_buffered_bytes`. The gateway charges a declared `Content-Length`
  when the route first reads the body, before body bytes arrive. Authentication
  runs before this read, so a slow authentication check does not hold upload
  bytes. A declared size larger than `upload_max_bytes` gets 503 before the
  route runs. A chunked body is charged as the bytes arrive. The
  charge stays until the request ends, because the spooled copies stay on disk
  until then. If the budget is full, the request gets 503.
- `body_timeout_seconds` is an idle deadline for each body read on this path. A
  slow link that continues to send data does not get 408 from this deadline.
  `upload_timeout_seconds` (default 300) is the deadline for the full body. The
  gateway checks it on each body read, so time that the parser uses to write a
  part to disk counts against it. The gateway does not stop a disk write that has
  started; it rejects the upload at the next read. For example, if you set
  `embeddings_batch_max_file_bytes: 209715200` (200 MiB), the default deadline
  lets such a file arrive at about 0.7 MiB/s or faster. With the default file
  limit (50 MiB), a larger file gets 413.
- When the gateway rejects an upload, or the route answers, before the full body
  is read, the response closes the connection. Unread body bytes then cannot keep
  the socket open. A client that is still sending can then get a connection reset
  instead of the response. A client can send `Expect: 100-continue` and wait for
  `100 Continue` or a final response before it sends the body. The server sends
  `100 Continue` only when the route reads the body, so a rejection before the
  first body read arrives before the client sends the body. Some HTTP clients
  send the body without this wait. If the connection resets after the client
  sent the full body, the result is unknown: the gateway can have stored the
  file. A retry can then create a second file with a different ID. This close
  rule and `upload_timeout_seconds` also apply when `gateway_ingress_enabled` is
  false, because the route checks the API key before it reads the body. Without
  admission, the upload has no permit, byte budget, or idle deadline.

If ingress is enabled and `embeddings_batch_max_file_bytes` plus multipart
overhead is larger than `upload_max_bytes`, startup logs a warning, because
uploads at the file limit fail with 503.

During an upload, the multipart spool and the storage spool can each hold a full
copy of the file in `/tmp`. The Helm chart mounts a 512 MiB `/tmp` volume on API
and batch worker pods. For each of these roles where batch and ingress are
enabled, the chart fails if `2 x processes per pod x upload_max_bytes` is more
than 448 MiB. The chart checks the API, batch worker, accounting worker, and
accounting request roles. If a role has no `gateway_ingress_enabled` value, the
chart counts its upload settings, because an environment variable can enable
ingress at startup. It does not check accounting roles in `local_journal`
mode, because they run a separate application without `/v1/files`. It cannot check settings that the database changes at
startup, and it does not read pod `ephemeral-storage` limits. If you set a pod
`ephemeral-storage` limit, make it larger than the `/tmp` use above plus logs and
other files. This keeps
64 MiB for other temporary files. The default budget, 224 MiB, is at this limit.
For other deployments, keep two times the upload budget of all processes that
share a scratch volume below the volume size. Batch creation with the S3 backend
also spools the input file to `/tmp`. The 64 MiB reserve does not cover large
input files or audio request spools, so lower the upload budget when files are
large or when you raise the inference body budget. The chart does not
bound concurrent batch creation spools.

When `dependencyCapacity.extended.enabled` is true, the chart also checks that the
ingress permits, including `upload_max_active`, fit in
`inboundConnectionsPerProcess`, and it adds two file descriptors for each upload
permit to the Python file descriptor budget. Native accounting roles
(`local_journal`) do not serve `/v1/files`, so the chart does not count upload
permits for them. At startup, the gateway does the same inbound connection
check with the effective settings, including settings that the database
changes. The file descriptor budget uses the chart values. If the database
raises `upload_max_active`, also raise
`dependencyCapacity.extended.fileDescriptors.otherPerProcess` by two
for each extra permit.

## Handle local rejection

| Status | Error code | Cause |
| --- | --- | --- |
| 503 | `gateway_ingress_full` | Active/waiter allocation full or queue deadline reached |
| 503 | `gateway_ingress_buffer_full` | Aggregate body byte allocation exhausted |
| 413 | `gateway_request_body_too_large` | Declared or observed body exceeds the request limit |
| 408 | `gateway_request_body_timeout` | Upload stage exceeded its idle or total deadline |
| 400 | `invalid_content_length` | Malformed, repeated, or inconsistent length |

The table lists OpenAI-style error codes. `/messages`, `/v1/messages`, and
`/v1/messages/count_tokens` use the canonical Anthropic error envelope and
status-based error type (for example, `overloaded_error` for 503). Capacity errors include `Retry-After: 1`.
For a valid retryable HTTP/1.1 request on a buffered route, the server parser
discards the remaining upload without application body reads or a new task. The existing server idle
deadline closes an unfinished upload. An immediate close could erase the error
response when more upload bytes arrive, as described in
[HTTP/1.1 teardown](https://www.rfc-editor.org/rfc/rfc9112.html#section-9.6).
Both supported server parsers keep the request boundary; upload bytes cannot
become a second request. Invalid-body errors and HTTP/1.0 responses still close
the connection. `POST /v1/files` closes the connection for each rejection before
the full body arrives; see [Stream batch file uploads](#stream-batch-file-uploads). A `gateway_draining` rejection also closes the connection. Before
it closes, it reads and discards a body of 64 KiB or less that `Content-Length`
alone declares. This read stops after one second. Then the 503 reaches the client
if the complete body arrives in that second. A larger, chunked or slower upload
keeps the previous close behavior, and a connection reset can erase that 503.
At most 16 discards run at the same time in one process. When all are in use,
the rejection does not read the body. The managed shutdown deadline also remains
unchanged. Transport
buffers remain outside the application byte budget and need the headroom above.
The [server behavior guide](https://www.uvicorn.org/server-behavior/)
describes body discard and idle connection ownership. Client retries
should respect the delay and add jitter. A local rejection does not call a provider
or record a provider failure. Rejections before authentication do not invoke
request-failure persistence. Required audit and accounting still apply to admitted
requests through their existing lifecycle.

These allocations are local to one process. For three one-process pods with a
limit of 100, the configured inference ceiling is 300 application lifetimes;
uneven traffic, cleanup, byte pressure, and downstream limits can reduce admitted
work. This arithmetic does not establish sustainable throughput. Authenticated
organization preflight and model/tier/budget admission retain their separate
policies. Validate overload, streaming, cancellation, and dependency failure under
the same pod and database settings before choosing a production limit.

The lifecycle follows the [ASGI HTTP protocol](https://asgi.readthedocs.io/en/stable/specs/www.html):
body frames and disconnect notifications are distinct from the application task's
completion. The gateway keeps admission ownership until that task exits.

## Bound authentication fallback

Authentication fallback is always bounded, independently of the optional ingress
switch. These startup settings use the same explicit configuration precedence,
with `DELTALLM_AUTH_FALLBACK_*` environment equivalents:

```yaml
general_settings:
  auth_fallback_max_active: 8
  auth_fallback_max_waiters: 32
  auth_fallback_queue_timeout_ms: 10
  auth_fallback_timeout_seconds: 0.5
  auth_fallback_cache_timeout_seconds: 0.1
  auth_fallback_cache_max_bytes: 131072
```

One application-owned `KeyService` owns the lookup tasks and queue. Concurrent
misses for the same hashed key share one lookup; different keys share the bounded
execution allocation. Both the task registry and waiting callers are capped at
`max_active + max_waiters`. Each caller receives a separate auth object. There is
no process-local result cache that could extend revocation staleness.

A warm key keeps the existing budget of one Redis read and zero key SQL queries.
A cold key adds one bounded-row key query and at most one best-effort Redis write;
concurrent misses share the latter operations. Organization lifecycle checks retain
their existing authoritative policy and operation budget. Cache entries must have
the full serialized auth schema, match the hashed identity, fit the byte limit,
and pass absolute expiry checks. Missing, malformed, or unavailable cache entries
use the bounded database path. Cache write failures do not reject otherwise valid
database authentication. Redis TTL never exceeds the key’s remaining lifetime.

When fallback is full, overdue, or unavailable, the gateway returns a local 503
with `Retry-After: 1`. It does not try another identity mechanism or call a provider.
Invalid or expired credentials still return 401. Bearer credentials are limited
to 8,192 characters before key, JWT, or custom authentication. The lookup deadline begins after
the separately bounded cache read, so allow up to both budgets plus scheduling
and existing policy work when interpreting client latency.

A caller deadline does not establish a native PostgreSQL deadline. An overdue
lookup keeps its execution slot until the underlying work finishes; its result
cannot authorize or fill the cache. This prevents repeated client timeouts from
creating unlimited SQL. Shutdown closes lookup admission, invalidates pending
results, and cancels/observes owned tasks before centrally owned clients close.
The foreground database allocation separately owns native queries and enforces
pool, statement, and lock deadlines. During shutdown its slot can outlive the
cancelled auth task, and stays occupied until native work finishes. Database
exhaustion becomes the same local auth 503; additional misses cannot bypass the
foreground allocation. Cache invalidation continues to use the separate control
database allocation. Configure both budgets before increasing pod counts.

Existing Redis `key:v4` TTL and cross-replica invalidation delivery remain in use.
Local invalidation also fences pending lookup results. This does not establish a
new distributed cache-fill/revocation ordering protocol: in-flight cache writes
retain the existing cross-replica race and TTL/invalidation contract.

## Observe and qualify the allocations

The [RPS report](../project/issue-320-rps-report.md) records current results.
The [reproduction guide](../project/issue-320-rps-reproduction.md#restore-historical-records)
explains how to restore earlier overload comparisons without treating them as
production qualification.

Use `deltallm_ingress_active`, `deltallm_ingress_waiters`, and
`deltallm_ingress_buffered_bytes` by the fixed `allocation` label (`inference`,
`control`, `health`, `upload`). `deltallm_ingress_queue_seconds` and
`deltallm_ingress_rejections_total` expose waiting and rejection outcomes.
`deltallm_auth_fallback_tasks` includes overdue owned work;
`deltallm_auth_fallback_callers` counts live callers. The `events_total` and
`seconds` metrics under the same auth prefix expose cache/admission outcomes and
caller/execution duration without credential, tenant, or exception-text labels.

For each API process, the example permits at most 100 inference lifetimes, 16
control lifetimes, 4 health lifetimes, and 4 file upload lifetimes, with up to
128 MiB of charged raw bodies across the inference and control allocations and up
to 224 MiB of streamed file uploads across `/v1/files`. Auth fallback can run at most 8
owned lookups and retain at most 40 tasks/callers. Multiply by processes per pod
and peak pods, including rolling-update surge, when checking shared dependencies.
These are configured ceilings; they are not throughput promises. Measure warm and
cold keys, Redis failure/recovery, database stalls, mixed control traffic, long
streams, disconnects, and accounting under the actual pod resources.

Ingress owns admission before dependencies because route-local semaphores cannot
bound uploads or authentication work. Separate control/health allocations preserve
inference capacity during unrelated traffic. Auth coalescing is limited to pending
work to preserve the existing cache invalidation contract. These choices add no
per-key locks or unbounded overflow queues. Roll out ingress explicitly, observe
rejections and latency, and qualify native dependency limits before increasing the
process or pod ceilings.
