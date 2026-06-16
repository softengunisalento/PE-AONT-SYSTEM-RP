# PE-AONT: Partial Encryption All-or-Nothing Transform

A distributed cryptographic system that protects data through **Partial Encryption
combined with the All-Or-Nothing Transform (PE-AONT)**. Data is split into
`l` fragments; the first `e·f - 1` fragments are encrypted with AES-128-CBC; all
fragments are then XOR-mixed by an AONT pass and distributed across `k` storage
nodes. Reconstruction requires **every** fragment — losing any one leaks no
information about the plaintext.

The system runs on a single machine via Docker Compose: 4 data nodes
(`nodo01..nodo04`), 1 registry node (`register`) that maps logical objects to
fragment IDs, and one MongoDB per service. PE-AONT parameters (`l`, `f`, `k`,
`e`) are runtime-configurable via environment variables — no recompilation
required to sweep configurations.

This implementation is based on the PE-AONT scheme described in:

Kapusta, K. & Memmi, G. (2022) "PE-AONT: Partial Encryption All or Nothing Transform" SECRYPT 2022, Lisbon, Portugal DOI: 10.5220/0011300600003283

## Repository Layout

```
PE_AONT_SYSTEM_LIGHT/
├── node/                       # Spring Boot service for data nodes
│   ├── build.gradle
│   ├── Dockerfile
│   └── src/main/java/com/iot/system/node/
│       ├── NodeApplication.java
│       ├── config/             # PeaontProperties, NodeProperties, BenchmarkProperties
│       ├── service/            # DataService (PE-AONT core), PeerService
│       ├── restcontrollers/    # Data, Block, FileData, Benchmark
│       ├── domain/             # MongoDB documents
│       ├── repository/         # Spring Data Mongo repositories
│       └── DTO/                # request/response payloads
├── register/                   # Spring Boot service for the object→fragments registry
│   ├── build.gradle
│   ├── Dockerfile
│   └── src/main/java/com/iot/system/register/
├── docker-compose.yml          # 4 nodes + register + 5 MongoDB instances
├── benchmark/
│   ├── bench.py                # parametric runner (run / stats / latex / export-csv)
│   ├── paperTables.py          # sweep-level paper-grade LaTeX tables + plots (T1–T13, SOTA, JSON-vs-multipart)
│   ├── paperTablesSingle.py    # per-(k,e) variant: same tables, ONE set per combo subdirectory
│   ├── README.md               # full benchmark documentation
│   └── results/                # JSONL / CSV / LaTeX outputs land here
├── scripts/
│   ├── build.sh                # local Gradle build of both services
│   ├── start.sh                # docker compose up wrapper
│   └── stop.sh                 # docker compose down wrapper
├── .env.smoke                  # alternate ports for side-by-side testing
└── README.md                   # this file
```

## PE-AONT Algorithm Parameters

```yaml
peaont:
  l: 7        # number of initial plaintext fragments (auto-set to (k-1)·f + 1)
  f: 2        # fragments per BlockDTO (must be 2 in the current layout)
  k: 4        # number of BlockDTOs (= number of data nodes) -- must be even, ≥ 4
  e: 2        # number of encrypted BlockDTO rows -- must be < k
  aes-key:    # 16-byte AES-128 key, shared across nodes for cross-node compatibility
  iv:         # 16-byte AES-CBC IV
```

Tightly coupled to the algorithm:
- The split produces up to `l` fragments of size `ceil(input / l)`.
- The first `(e·f) - 1` fragments are AES-CBC encrypted; the rest stay plain.
- All fragments are zero-padded to the maximum fragment length so the AONT
  XOR pass operates on a uniform `f × k` matrix.
- The padded IV occupies cell `[0,0]`; the encrypted and plain fragments fill
  the remaining cells in row-major order.
- AONT: each cell becomes `XOR_of_column ⊕ original_cell`. The transform is
  self-inverse when `k` is even (default `k = 4`).

Override at runtime without recompiling:

```bash
PEAONT_L=11 PEAONT_E=4 PEAONT_K=6 PEAONT_F=2 ./scripts/start.sh
```

### Mapping from the PE-AONT paper

The implementation follows the algorithm in *PE-AONT: Partial Encryption
combined with an All-or-Nothing Transform* (Kapusta & Memmi, 2018), with
the following name correspondence:

| Paper symbol | Configuration key | Meaning                                  |
| ------------ | ----------------- | ---------------------------------------- |
| `m`          | `PEAONT_L`        | number of plaintext blocks               |
| `#f`         | `PEAONT_F`        | blocks per fragment                      |
| `k`          | `PEAONT_K`        | number of fragments (= number of peers in the cluster) |
| `e`          | `PEAONT_E`        | number of encrypted fragments            |
| `l = m + 1`  | —                 | total blocks in the matrix (m plaintext + 1 IV) |

The paper's relation `#f = (m + 1) / k` becomes, in our naming,
`m = k · #f − 1` — i.e. `l_PEAONT_L = k · f − 1`, which equals
`(k - 1) · f + 1` for the canonical `f = 2`. The runtime enforces this
exactly: `l` is auto-set to `(k - 1) · f + 1` from `(k, f)` regardless of
the requested value.

### Parameter constraints

Hard (violation prevents correct operation; the pre-flight skips the
combo and the running node logs an explicit error):

- **`e < k`** — paper §3.1 (`Only e < k of the fragments are being encrypted`).
  Setting `e = k` is admissible only as the full-encryption AONT baseline
  measured by `--mode full-encryption`.
- **`k` even** — paper §4 (the AONT input block count must be even so the
  XOR pass is self-inverse). Odd `k` would break reconstruction.
- **`f = 2`** — the layout in this implementation places `[IV, result[0]]`
  in `BlockDTO[0]`, which keeps the matrix uniform only when `f = 2`. The
  paper's Fig. 2 fixes `#f = 2` for the same reason.

Soft (paper recommendations; runs but is flagged as a degraded-protection
configuration):

- **`k ≥ 4`** — paper §4 (`The minimum value of k is then 4`).
- **`e ≥ 3`** — paper §4 (`the minimum value of e is 3` for key-exposure
  protection). `e = 2` still runs and is the "lower protection" regime
  benchmarked in Fig. 5 of the paper.

Auto-derived:

- **`l`** is fully determined by `(k, f)` and is set to `(k - 1) · f + 1`.
  You don't choose it; specifying `--l` in a sweep is a convenience only,
  the runner overrides it.

The running node enforces all of the above at startup and prints what it
found:

```
[PeerService] ERROR: k = 5 is odd. The PE-AONT paper §4 requires k even ...
[PeerService] ERROR: f = 3. This implementation requires f = 2 ...
[PeerService] WARN: e = 4 >= k = 4. Paper §3.1 requires e < k ...
[PeerService] WARN: k = 2 < 4. Paper §4 sets k_min = 4 ...
[PeerService] INFO: e = 2 < 3. Paper §4: key-exposure protection requires e >= 3 ...
[PeerService] CYCLIC distribution: k = 6 > peers = 4 ...
[PeerService] WARN: PE-AONT paper dispersal violated. With e < k-1 (k=6, e=4) ...
```

`docker logs nodo01` after start-up makes the active configuration legible
at a glance — useful when triaging a sweep that produced unexpected
numbers.

### Cluster topology vs. `k`

The expected mapping is one BlockDTO per peer (`k` = number of peers in
`PEAONT_PEERS`). When you specify a `k` larger than the number of peers in
the running cluster, the distribution falls back to **round-robin**:
fragment `i` goes to `peers[i mod peers.size()]`. The same modulo is used
on read, so reconstruction stays correct. The node prints a
`CYCLIC distribution` notice at startup when `k > peers.size`.

### PE-AONT paper dispersal constraint

The PE-AONT paper imposes the following limit on how fragments may be
spread across storage sites:

- **`e == k - 1`**: at most `k - 2` fragments per storage site.
- **`e <  k - 1`**: each fragment must be on its own storage site (max 1 per site).

With the round-robin fallback above, the **effective** maximum per peer is
`ceil(k / peers.size)`. If that exceeds the paper limit, the system still
works functionally (reconstruction round-trips) but the security guarantee
no longer holds. At startup the node prints a `WARN: PE-AONT paper
dispersal violated` line whenever this is the case, so the trade-off is
visible in the logs. The benchmark runner does not block such combos —
it runs them with round-robin and records the WARN; treat the resulting
data point as a "degraded-security mode" measurement in any paper that
uses it.

Quick lookup:

| `(l, f, k, e)` | Case      | Paper allows | On 4-peer cluster | On 6-peer (`--profile k6`) |
| -------------- | --------- | ------------ | ----------------- | -------------------------- |
| `(7, 2, 4, 2)` | `e < k-1` | 1 / site     | 1 / site ✓        | (k > peers, n/a)          |
| `(7, 2, 4, 3)` | `e = k-1` | 2 / site     | 1 / site ✓        | (k > peers, n/a)          |
| `(11, 2, 6, 4)`| `e < k-1` | 1 / site     | 2 / site ✗        | 1 / site ✓                |
| `(11, 2, 6, 5)`| `e = k-1` | 4 / site     | 2 / site ✓        | 1 / site ✓                |
| `(15, 2, 8, 7)`| `e = k-1` | 6 / site     | 2 / site ✓        | (need `--profile k8`)     |

## Architecture

### Data flow

```mermaid
graph TD
    Client -->|POST /data/aggiungi| N1[nodo01]
    N1 -->|store| M1[(nodo01-db)]
    N1 -->|TimerTask 20s| Pipeline
    Pipeline[fragmentation → AES → AONT] --> Dist[fragment distribution]
    Dist --> N1B[nodo01 /block/adding]
    Dist --> N2B[nodo02 /block/adding]
    Dist --> N3B[nodo03 /block/adding]
    Dist --> N4B[nodo04 /block/adding]
    Dist --> RG[register /registro/adding]

    Client2[Client] -->|GET /data/object?object=X| N1R[nodo01]
    N1R --> Lookup[register lookup]
    Lookup --> Collect[collect k blocks from peers]
    Collect --> AONTrev[reverse AONT]
    AONTrev --> Decrypt[partial decryption]
    Decrypt -->|reconstructed payload| Client2
```

### Ingestion → distribution → reconstruction

```mermaid
sequenceDiagram
    participant C as Client
    participant N1 as nodo01
    participant N2 as nodo02
    participant N3 as nodo03
    participant N4 as nodo04
    participant R as register
    participant DB as MongoDB

    C->>N1: POST /nodo01/data/aggiungi
    N1->>DB: save raw data
    Note over N1: TimerTask (every 20s) or POST /benchmark/process
    N1->>N1: fragmentation()
    N1->>N1: AONTapplication()
    N1->>N2: POST /nodo02/block/adding (BlockDTO[1])
    N1->>N3: POST /nodo03/block/adding (BlockDTO[2])
    N1->>N4: POST /nodo04/block/adding (BlockDTO[3])
    N1->>N1: store BlockDTO[0] locally
    N1->>R: POST /register/registro/adding (object → fragment IDs)
    N1->>DB: remove processed raw data

    Note over C: Reconstruction
    C->>N1: GET /nodo01/data/object?object=X
    N1->>R: GET /register/registro/object?object=X
    R-->>N1: fragment ID list (k entries)
    N1->>N1: GET /nodo01/block/id?id=...
    N1->>N2: GET /nodo02/block/id?id=...
    N1->>N3: GET /nodo03/block/id?id=...
    N1->>N4: GET /nodo04/block/id?id=...
    N1->>N1: reverse AONT
    N1->>N1: decrypt first e·f - 1 fragments
    N1-->>C: original payload
```

### Network topology

By default each data node runs on a separate port and is registered with the
register service over the internal Docker network:

| Service   | Container | Host port | Internal URL                            |
| --------- | --------- | --------- | --------------------------------------- |
| nodo01    | nodo01    | 8081      | `http://nodo01:8080/nodo01`             |
| nodo02    | nodo02    | 8082      | `http://nodo02:8080/nodo02`             |
| nodo03    | nodo03    | 8083      | `http://nodo03:8080/nodo03`             |
| nodo04    | nodo04    | 8084      | `http://nodo04:8080/nodo04`             |
| register  | register  | 8085      | `http://register:8080/register/registro`|
| MongoDB   | nodoXX-db | 27018-21  | (per-node, internal only)               |
| MongoDB   | reg-db    | 27022     | (register, internal only)               |

The register service accepts requests only from clients on the Docker subnet
(`172.30.0.0/16` by default; override with `ALLOWED_SUBNET`).

## Quick Start

```bash
# 1. Bring the system up
./scripts/start.sh

# 2. Ingest a payload synchronously through the benchmark endpoint
curl -s -X POST http://localhost:8081/nodo01/data/benchmark/process \
  -H 'Content-Type: application/json' \
  -d '{"id":"01","object":"hello","body":"Hello PE-AONT"}' | jq

# 3. Reconstruct from any node (the register knows where the fragments live)
curl -s 'http://localhost:8081/nodo01/data/object?object=hello'
curl -s 'http://localhost:8082/nodo02/data/object?object=hello'  # cross-node

# 4. Shut down
./scripts/stop.sh
```

To run side-by-side with another instance occupying the default ports, use
the alternate-port profile in `.env.smoke`:

```bash
docker compose --env-file .env.smoke up -d
# nodes on 8091-8095, MongoDB on 27028-27032
```

### Six- and eight-node deployments

The `docker-compose.yml` declares optional services `nodo05..nodo08` under
the `k6` and `k8` profiles. They stay dormant until you opt in:

```bash
# k = 6 (one fragment per peer, no round-robin). l=11 is the minimum.
docker compose --env-file .env.k6 --profile k6 up -d

# k = 8. l=15 is the minimum.
docker compose --env-file .env.k8 --profile k8 up -d
```

Each profile env file sets `PEAONT_K`, `PEAONT_L`, and an extended
`PEAONT_PEERS` so every running node sees the full peer list.

If you instead want to test `k > number-of-physical-nodes` on the 4-node
cluster (e.g. evaluating the round-robin fallback for a paper), keep the
default 4-peer compose and override only `PEAONT_K` / `PEAONT_L`:

```bash
PEAONT_K=6 PEAONT_L=11 ./scripts/start.sh
# Nodes log "CYCLIC distribution: k=6 > peers=4" at startup; fragments
# are distributed peers[i mod 4].
```

## Building

### Local Gradle build

```bash
./scripts/build.sh
# produces node/build/libs/node.jar and register/build/libs/register.jar
```

The two Spring Boot modules each have a self-contained Gradle wrapper and
build independently. The CI-equivalent command is:

```bash
(cd node && ./gradlew --no-daemon bootJar -x test)
(cd register && ./gradlew --no-daemon bootJar -x test)
```

### Docker build

`docker compose up --build` builds two images:
- `peaont-light/node:latest` — JDK 17 multi-stage build, runtime is Temurin JRE 17
- `peaont-light/register:latest` — same layout

The node service is started 4 times with different `NODE_ID` /
`PEAONT_NODE_NAME` / `MONGO_*` environment variables to play the roles of
`nodo01..nodo04`.

## Tests

The PE-AONT algorithm is guarded by a JUnit round-trip suite that exercises
the full forward+reverse pipeline against varying parameters:

```bash
(cd node && ./gradlew --no-daemon test)
```

What's covered (9 cases):

| Test                                          | What it asserts                                                       |
| --------------------------------------------- | --------------------------------------------------------------------- |
| `roundTrip_defaultParams_smallJsonBody`       | `e=2, k=4, f=2`, JSON body round-trips byte-for-byte                  |
| `roundTrip_e3_smallBody`                      | `e=3` (the paper's recommended minimum) round-trips                   |
| `roundTrip_largeRandomAlphanumericBody_e2/e3` | 100 KB uniform-random body, both encryption levels                    |
| `aontIsSelfInverse_whenKIsEven`               | AONT XOR pass is its own inverse when `k` is even                     |
| `fragmentationProducesKBlocksWithFFragmentsEach` | matrix is exactly `k × f` cells                                     |
| `breakdown_returnsAllFourPhases_andTotal`     | per-phase timing helpers populate all four fields                     |
| `roundTrip_largerL_than_minimum_throws`       | documents that `l > (k-1)·f + 1` triggers `IndexOutOfBoundsException` |
| `roundTrip_f3_breaks_matrix_uniformity`       | documents that `f ≠ 2` produces a non-uniform matrix and fails        |

The round-trip test asserts that the recovered byte sequence matches the
original prefix exactly; any trailing bytes are validated to be the
algorithm's expected zero-padding. The last two tests are documentation
guards: they pin down the limitations of the current implementation so a
future refactor can't silently regress them.

## REST API Reference

All paths are prefixed with the per-node base (`/nodo01`, `/nodo02`, ...),
which is set by the `PEAONT_NODE_NAME` env var.

### Data ingestion (JSON)

#### `POST /nodoXX/data/aggiungi`

Stores raw JSON data for later asynchronous processing by the TimerTask.

```http
POST /nodo01/data/aggiungi
Content-Type: application/json

{ "id": "01", "object": "hello", "body": "..." }
```

`200 OK` on success. The TimerTask (period `TIMER_PERIOD_MS`, default 20 s)
picks up the row, runs the PE-AONT pipeline, removes the raw row, and
distributes fragments.

#### `POST /nodoXX/data/benchmark/process`

Synchronous version of the same pipeline (no TimerTask delay). Returns the
server-side timing of the operation. The workflow performed is **byte-identical
to the TimerTask**: MongoDB save → fragmentation+AES → AONT → MongoDB remove
→ network distribution to peers + register.

Response:
```json
{
  "success": true,
  "object": "hello",
  "inputSizeBytes": 101,
  "processingTimeMs": 412.46,
  "throughputMB_s": 0.0002,
  "e_param": 2, "k_param": 4, "f_param": 2,
  "note": "Complete PE-AONT processing identical to TimerTask workflow"
}
```

#### `GET /nodoXX/data/object?object=<name>`

Reconstructs the payload. Internally: register lookup → fetch `k` BlockDTOs
from peers → reverse AONT → decrypt the encrypted prefix → concatenate.
Returns the original JSON string. PE-AONT may append zero-padding bytes
past the original payload; strip them at the client if you parse the
response as JSON.

#### `GET /nodoXX/data/lista`

Lists all raw `Data` documents currently stored on this node (before the
TimerTask has processed them).

#### `DELETE /nodoXX/data/remove?object=<name>`

Removes the raw `Data` document matching `object`. Returns `true` if the
document is no longer present.

### Data ingestion (file)

#### `POST /nodoXX/filedata/aggiungi`

`multipart/form-data` upload (`id`, `object`, `datas`). Max file size is
controlled by `spring.servlet.multipart.max-file-size` (default 100 MB).

#### `POST /nodoXX/data/benchmark/multipart?id=<id>&object=<name>`

Synchronous file upload + full PE-AONT pipeline + distribution. Form field
name is `file`. Mirrors `benchmark/process` for binary payloads.

#### `GET /nodoXX/filedata/object?object=<name>`

Reconstructs the file. Returns raw bytes (the response is the decoded
original payload, possibly with trailing zero padding).

#### `DELETE /nodoXX/filedata/remove?object=<name>` / `GET /nodoXX/filedata/lista`

Same shape as the `data/*` counterparts.

### Core-algorithm benchmark endpoints

These run only fragmentation + AONT, without MongoDB persistence or peer
distribution. Useful for isolating raw cryptographic throughput.

| Endpoint                                                  | What it measures                                          |
| --------------------------------------------------------- | --------------------------------------------------------- |
| `POST /nodoXX/data/benchmark/fragmentation`               | fragmentation + AES + AONT (JSON payload)                 |
| `POST /nodoXX/filedata/benchmark/fragmentation`           | fragmentation + AES + AONT (multipart payload)            |
| `POST /nodoXX/data/benchmark/fragmentation-full`          | full-encryption baseline (`e = k`, every fragment encrypted) |
| `POST /nodoXX/filedata/benchmark/fragmentation-full`      | full-encryption baseline, multipart                       |
| `POST /nodoXX/data/benchmark/fragmentation-breakdown`     | per-phase timings (split / AES / assembly / AONT)         |
| `POST /nodoXX/filedata/benchmark/fragmentation-breakdown` | per-phase timings, multipart                              |

Each endpoint returns the same `e_param`, `k_param`, `f_param` so consumers
can verify the active configuration. The breakdown variants additionally
return `phase1_split_ms`, `phase2_aes_ms`, `phase3_assembly_ms`,
`phase4_aont_ms`, and their relative percentages.

### Block storage

#### `POST /nodoXX/block/adding`

Receives a single BlockDTO (a row of the AONT'd matrix) and stores it in
the node's MongoDB. Called by peers during the distribution step.

#### `GET /nodoXX/block/id?id=<fragment-id>`

Returns the stored BlockDTO. If the ID is unknown the response is
`{ "id": "0", "f": 0, "block": null }` rather than 404 (this is what the
reconstruction path expects).

### Registry

#### `POST /register/registro/adding`

Stores an `(object, [fragment-ids])` mapping.

#### `GET /register/registro/object?object=<name>`

Returns the mapping for `object`: `id`, `object`, `ids` (a `k`-length
list, where index `i` is the fragment ID stored on `nodoXX[i+1]` /
`peers[i]`).

## Data Model

```java
// Stored on data nodes (one document per BlockDTO row)
@Document("Block")
class Block { String id; ArrayList<byte[]> block; int f; }

// Raw JSON ingestion (removed after TimerTask processes it)
@Document("Data")
class Data { String id; String object; String body; }

// Raw file ingestion
@Document("File")
class FileData { String id; String object; byte[] datas; }

// Register document (one per logical object)
@Document("Register")
class Register { String id; String object; List<String> ids; }
```

## Configuration

All configuration knobs are environment variables. The Spring `application.yml`
binds them via `@ConfigurationProperties` and exposes typed getters; nothing
is hardcoded in Java source.

### PE-AONT parameters

| Variable          | Default              | Effect                                              |
| ----------------- | -------------------- | --------------------------------------------------- |
| `PEAONT_L`        | `7`                  | number of initial fragments                         |
| `PEAONT_F`        | `2`                  | fragments per BlockDTO                              |
| `PEAONT_K`        | `4`                  | number of BlockDTOs (== number of data nodes)       |
| `PEAONT_E`        | `2`                  | number of encrypted BlockDTO rows                   |
| `PEAONT_AES_KEY`  | `"1234567890123456"` | AES-128 key (16 bytes UTF-8)                        |
| `PEAONT_IV`       | `"1234567890123456"` | AES-CBC IV (16 bytes UTF-8)                         |

### Node identity & topology

| Variable             | Default                              | Effect                                |
| -------------------- | ------------------------------------ | ------------------------------------- |
| `NODE_ID`            | `1`                                  | logical node identifier               |
| `PEAONT_NODE_NAME`   | `nodo01`                             | REST base path segment                |
| `MONGO_HOST`         | `localhost`                          | MongoDB host                          |
| `MONGO_PORT`        | `27017`                              | MongoDB port                          |
| `MONGO_DB`           | `nodedb`                             | MongoDB database name                 |
| `PEAONT_PEERS`       | `http://nodo01:8080/nodo01,...,nodo04` | comma-separated peer URL list       |
| `REGISTER_URL`       | `http://register:8080/register/registro` | register service URL              |

The peer list is ordered: index `i` is the destination of the `i`-th
BlockDTO row, both for distribution and for reconstruction reads.

### Runtime behavior

| Variable          | Default                            | Effect                                                |
| ----------------- | ---------------------------------- | ----------------------------------------------------- |
| `TIMER_ENABLED`   | `true`                             | enable the background TimerTask                       |
| `TIMER_PERIOD_MS` | `20000`                            | TimerTask polling interval                            |
| `BOOL_DATA`       | `false`                            | `true` → TimerTask polls `/data/lista`; `false` → `/filedata/lista` |
| `BENCHMARK_MODE`  | `false`                            | TimerTask writes per-iteration CSV to `BENCHMARK_FILE` |
| `BENCHMARK_FILE`  | `/benchmark/node_benchmark.csv`    | CSV path inside the container                         |
| `DEBUG_PEAONT`    | `false`                            | verbose println logging inside the PE-AONT pipeline   |

### Register service

| Variable          | Default                | Effect                                  |
| ----------------- | ---------------------- | --------------------------------------- |
| `ALLOWED_SUBNET`  | `172.30.0.0/16`        | IP filter for the register endpoints    |
| `MONGO_HOST`      | `reg-db`               | MongoDB host for the register DB        |
| `MONGO_DB`        | `regdb`                | register MongoDB database name          |

For deployments outside Docker (e.g., Raspberry Pi cluster on a LAN), set
`ALLOWED_SUBNET=192.168.1.0/24` (or whatever your subnet is) so the
register only accepts requests from authorized hosts.

### Port mapping

Default host ports are 8081-8085 / 27018-27022. Override individually:

```bash
PORT_NODO01=8091 PORT_NODO02=8092 ... docker compose up -d
```

The included `.env.smoke` file already sets a non-default set (8091-8095 /
27028-27032) for side-by-side deployments.

## Operational Scripts

| Script               | Purpose                                                          |
| -------------------- | ---------------------------------------------------------------- |
| `scripts/start.sh`   | Wrapper around `docker compose up -d --build`. Prints active config. |
| `scripts/stop.sh`    | Wrapper around `docker compose down`. Forwards extra args.       |
| `scripts/build.sh`   | Builds both Gradle modules locally (no Docker).                  |

For benchmark workflows see [benchmark/README.md](benchmark/README.md).

## Security Considerations

- **AES key & IV**. The defaults (`"1234567890123456"`) are demo values for
  local development. In any non-local deployment, override
  `PEAONT_AES_KEY` and `PEAONT_IV` with cryptographically random values
  and keep them out of version control.
- **Register access control**. The register service applies an
  `hasIpAddress(allowed-subnet)` Spring Security filter on every request.
  Set `ALLOWED_SUBNET` to match your actual deployment subnet.
- **CSRF**. Currently disabled on all services (POST/PUT/DELETE without
  CSRF tokens) to keep the API benchmarkable. Re-enable in any
  internet-facing deployment.
- **Cross-node fragment fan-out**. The `peers` list is trusted: nodes
  expose `/block/adding` and `/block/id` without authentication. Run only
  on a network where every host in the peer list is trusted, or front
  the cluster with a TLS-terminating reverse proxy.

## Performance Characteristics

Reference numbers from a recent run on macOS / Docker Desktop (single
machine), default parameters (`l=7, f=2, k=4, e=2`):

| Mode                                   | Payload  | Median latency | Throughput     |
| -------------------------------------- | -------- | -------------- | -------------- |
| Core (fragmentation + AONT only)       | 1 KB     | ~0.4 ms        | ~2 MB/s        |
| Core                                   | 100 KB   | ~0.9 ms        | ~100+ MB/s     |
| Full pipeline (MongoDB + distribute)   | 1 KB     | ~40 ms         | ~0.02 MB/s     |
| Full pipeline                          | 100 KB   | ~50 ms         | ~2 MB/s        |
| Full pipeline                          | 10 MB    | ~1.2 s         | ~8 MB/s        |

Full-pipeline times are dominated by MongoDB persistence and HTTP fan-out
to peers, not by the cryptographic core. See `benchmark/README.md` for how
to reproduce and how to extract paper-ready statistics.

## Development Workflow

```bash
# 1. Edit a Java source file under node/src/main/java/...
# 2. Rebuild and restart only the changed image
docker compose --env-file .env.smoke up -d --build nodo01 nodo02 nodo03 nodo04

# 3. Tail logs of all services
docker compose logs -f --tail 50

# 4. Inspect MongoDB state on a node
docker exec -it nodo01-db mongosh nodo01db --eval 'db.getCollectionNames()'

# 5. Run the round-trip test suite locally
(cd node && ./gradlew test)
```
