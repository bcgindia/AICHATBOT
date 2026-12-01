# AIChatBot Service Builder

## Backend structure

`main.py` loads the project `.env`, creates the FastAPI application, registers
CORS middleware and the API routers, and starts Uvicorn. Endpoint definitions
are grouped in `api/routers`; request models are in `api/models`; shared
configuration and UniVerse session/dictionary access are in `api/core`; and
endpoint business logic is in `api/services`. The existing `inventory.py`,
`search_index.py`, and `service_templates.py` modules remain in use.

## UniBasic static analysis

The standalone `unibasic` package provides a source-located lexer, partial
parser, AST, and evidence-backed semantic extraction through `parse_source()`
and `analyze()`. It recognizes program/subroutine headers and parameters,
assignments and dynamic-array references, IF/ELSE, LOOP, FOR/NEXT, BEGIN CASE,
file operations, CALL/GOSUB/GOTO, includes, EQUATEs, and common error and
output statements. Parse results expose `valid`, `partially_parsed`, or
`invalid` status. Semantic facts retain source text and locations and are
classified as `direct`, `inferred`, `unresolved`, or `invalid`; malformed
constructs are kept in a separate invalid-facts collection rather than
reported as confirmed file or output behavior. Parameter usage records
individual reads and writes, while parameter direction remains unresolved.
Inventory ingestion now invokes this analyzer for discovered program source
and persists semantic facts and parser diagnostics in the guarded SQLite
catalog, keyed by canonical source identity and content hash. Unchanged source
hashes reuse the cached parse result.

Unsupported or opaque syntax produces diagnostics and remains available as
source evidence. Parsing is static: it does not execute UniBasic, connect to
U2, or modify source files. Dynamic calls, include resolution, and
runtime-dependent behavior remain explicitly inferred, ambiguous, or
unresolved when source evidence is insufficient.

## Run locally (Windows)

Install the backend dependencies once from the project root and create a local
environment file from the safe template. Edit `.env` with the OpenAI and
UniVerse connection values before using features that require those services:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

In PowerShell, activate the virtual environment and start the backend from the
project root:

```powershell
.\venv\Scripts\Activate.ps1
python main.py
```

Successful startup includes output similar to:

```text
INFO:     Started server process [<process-id>]
INFO:     Waiting for application startup.
INFO:     Application startup complete.
INFO:     Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)
```

The process ID may differ. Keep this terminal open while using the app, visit
`http://127.0.0.1:8000/docs` to check the API, and press `Ctrl+C` to stop the
backend. This direct command does not auto-reload after code changes. To enable
auto-reload during development, use this command instead from the project root:

```powershell
.\venv\Scripts\python.exe -m uvicorn main:app --reload
```

In a second terminal at the project root, start the frontend:

```powershell
cd frontend
npm ci
npm run dev
```

Open the Vite URL printed in the terminal (normally `http://localhost:5173`).
See the [frontend README](frontend/README.md) for additional setup and
troubleshooting details. Do not upload `.env`; upload only the placeholder
`.env.example` template.

## OpenAI UniBasic generation

The service builder recursively inspects source in every account directory
named `BP` or ending in `.BP` (case-insensitive), including nested libraries,
in this order:

1. Existing UniBasic business logic with the same source-visible file,
   selection, inputs, and output fields that could be wrapped with MVIS.
2. Partial candidates with overlapping inputs, outputs, or selection terms.
3. A new implementation only when no relevant source candidate exists, or
   after the user reviews and explicitly rejects partial candidates.

The discovery report lists each top candidate, its source-derived match,
recommendation, dependencies, direct callers, and possible write/delete or
external-execution statements. Candidate source is inspected before scoring
and shown in the preview (up to 60,000 characters per candidate). A vector or
lexical similarity is not treated as proof of equivalence. Source parsing is
static and conservative; selection, input, and output equivalence still
require human review and runtime testing. Changes to a shared
subroutine may affect listed callers; called programs and runtime permission
behavior must also be reviewed.

Before generation, requested input and output fields are validated against
the UniVerse dictionary. Generated previews are not compiled, installed, or
executed, and do not expose an HTTP endpoint by themselves.

If you don't already have a `.env` file, copy `.env.example` to `.env` and set
the OpenAI and UniVerse values there. `main.py` loads this file when the
backend starts. The `.env` file is ignored by Git; never commit API keys or
database passwords.

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
# Edit .env with your credentials before starting the backend.
.\venv\Scripts\Activate.ps1
python main.py
```

`OPENAI_MODEL` is optional and defaults to `gpt-4o-mini`. OpenAI API access may
require an account with billing or available promotional credits. If the key
is missing, invalid, or out of quota, the backend reports the generation error
instead of silently substituting a different generator.

## Backend port already in use

The backend listens on `127.0.0.1:8000` by default. If startup reports
`WinError 10048`, another process is already using that port—often another
AIChatBot server window. Reuse that running server, or find the listener before
stopping it:

```powershell
Get-NetTCPConnection -LocalPort 8000 -State Listen |
  Select-Object LocalAddress, LocalPort, OwningProcess
Get-Process -Id <OwningProcess>
```

Only stop the process if you have confirmed it is the server you intend to
close. Alternatively, configure a free port in `.env`:

```dotenv
AI_CHATBOT_PORT=8001
```

When using a non-default port, set `VITE_API_BASE_URL` in `frontend/.env` to
the matching backend URL (for example, `http://localhost:8000/docs`) and restart
the Vite development server.

## Builder intelligence

After live catalog validation, the Builder Intelligence panel reports:

- **Code intelligence:** source-inspected business-logic candidates,
  the discovery comparison report, source-text search, and static file-open,
  caller, and `CALL` dependencies.
- **Data intelligence:** dictionary field names, types, attributes,
  conversion codes, I/V-type expressions, and descriptions where exposed by
  the live dictionary.
- **Performance engine:** static selection checks and an evidence-labeled
  execution-plan hypothesis. A single `@ID`/attribute-zero equality is
  reported as a direct-READ candidate, not a proven record key or guaranteed
  optimization. Other supported equality selections remain `SELECT`
  candidates pending index and runtime validation. It does not execute
  queries or claim index usage.
- **Code generator:** generated UniBasic preview, JSON response example,
  static test-case plan, and MVIS artifact metadata.

The current connector does not expose index catalogs or record-level profiling,
file sizes, or record counts, so access-path validation, data-distribution
analysis, live benchmarks, and automated test execution are not available.
Benchmarking must be performed on approved test cases with representative
volumes and environment-specific UniVerse diagnostics. No index, file sizing,
or production dictionary changes are made automatically. Generated MVIS
source is preview-only and is not saved to `BP`/`.BP`.

Editable generation guidance is in `service_templates.py`: single-record GET
and filter-based GET patterns are available to the current single-file,
read-only generator. Multi-file extraction and POST controlled-update patterns
are catalogued but gated because the current request contract does not specify
file relationships, update allowlists, record-lock policy, or write business
rules. POST previews therefore remain read-only; the gated update pattern is
not executable generation guidance.

Generated results can be downloaded as a JSON service package containing the
source preview, input/output mappings, draft request/response schemas, example
request/response, static test plan, performance hypotheses, template metadata,
source-check findings, dependencies, and deployment/rollback guidance. The
deterministic source checks block recognized writes/locks/deletes and flag
patterns that need review. They are lexical checks, not a UniVerse parser or
compiler; generated BASIC is not considered valid until reviewed and compiled
and tested in an isolated non-production UniVerse account.

## UniVerse source inventory

The backend builds a durable, rule-based catalog from configured account
`BP` and `.BP` directories, including nested directories ending in `.BP`.
Start the backend, then trigger a one-time or repeatable refresh with:

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/intelligence/inventory/ingest
```

The inventory is stored in the project's `.aichatbot\inventory.json` file.
The searchable SQLite catalog is stored alongside it at
`.aichatbot\catalog.sqlite3`. These paths are based on the AIChatBot project
directory, independently of the configured UniVerse account root. Retrieve the
inventory with `GET /intelligence/inventory`;
search using `POST /intelligence/inventory/search` with `query`, optional
`mode` (`exact`, `semantic`, or `hybrid`), and `limit`. Inventory retrieval is
paged (`offset` and `limit`, default 100); request `include_graph=true` to
include graph nodes and edges.

Before creating or changing the inventory, SQLite catalog, SQLite journal
sidecars, or inventory temporary files, the backend validates the resolved
destination against the current account and configured source roots. It rejects
overlapping paths, symbolic links and Windows reparse points, and multiply
linked files; if the physical destination cannot be established, the write is
refused. SQLite transient storage is kept in memory. Source discovery and source
file reads remain read-only. UOPY inventory enrichment opens and reads file and
dictionary metadata; it does not issue UniVerse record or index mutations.

The scanner reports program signatures and purpose comments, MVIS-like
subroutine parameters, literal file opens, `CALL`/`GOSUB` dependencies,
database operation sites, record attribute references, conversion routines,
business-rule/error-handling candidates, and static performance signals. The
JSON inventory does not save source text. Dictionary fields are populated from
the live UniVerse environment during ingestion; unresolvable files are
reported as warnings. Record keys and indexes remain unknown unless an
environment-specific catalog integration provides them. A dictionary entry
is not treated as proof of an index. Attribute references are linked to
dictionary names only when a single record-to-file binding and a unique
dictionary attribute match are found.

Deterministic parsers supply the searchable catalog and dependency graph. The
current inventory stores source-derived purpose comments and rule candidates;
it does not yet persist AI-interpreted business descriptions. Any future AI
interpretation must remain separately identifiable and must not replace or
silently alter source-derived facts. SQLite is the built-in metadata store.
Ingestion creates normalized tables for programs, files, dictionary fields,
dependencies, graph nodes/edges, and source lines. SQLite
FTS5 indexes identifiers, source lines, and enriched program documents.
The evidence-backed dependency graph is stored additively in the same SQLite
catalog. Its nodes and edges retain source identities, content hashes,
locations, source excerpts, confidence, and resolution status. It models
program calls and callers, local GOSUB/GOTO labels, include references,
Universe-file references, control-flow evidence, parameter argument flow,
returning variables, selections, validation, output, and error-handling
evidence. A source reference to a Universe file does not verify that the file
exists at runtime. Parse diagnostics and invalid constructs remain available
separately and do not become confirmed dependency facts.

Dependency APIs are backend-only:

- `GET /intelligence/dependencies/status` reports the latest analysis status,
  per-program parse status, diagnostics, and scan-root completeness.
- `GET /intelligence/dependencies?program=<name>&direction=dependencies`
  returns direct dependencies; `depth` (1-10) enables bounded transitive
  traversal. Use `direction=dependents` for reverse relationships.
- `GET /intelligence/dependencies/trace?source=<name>&target=<name>` returns
  bounded, evidence-bearing static call paths.
- `GET /intelligence/dependencies/cycles` reports strongly connected call
  groups and their call-site evidence.

Incomplete scans are marked `partial`; cancelled scans mark the prior graph
`stale` and do not replace its analysis evidence. Static and inferred calls
are distinguished, while dynamic or multiply matched targets remain
unresolved or ambiguous rather than being presented as established workflow.

Exact mode searches catalog entities and source fragments. Semantic mode uses
a local TF-IDF vector index across purpose comments, dictionary descriptions,
operations, and source metadata. This is a lexical vector representation, not
a neural embedding model; it works offline and does not require PostgreSQL,
Ollama, or an embedding service. Re-ingest after source or dictionary changes.
Semantic results are discovery leads, not proof of functional equivalence:
inspect actual source and dependencies before reuse.
The service-resolution path inspects source deterministically and does not
treat search scores as proof that a service already exists.

The record-request endpoint requires an explicit `record ID: <id>` or
`record key: <id>` marker and extracts it locally; it does not infer IDs or
contact an AI service. UniBasic code generation remains the existing,
separate OpenAI feature. Catalog ingestion and search remain local.
