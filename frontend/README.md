# Service Builder

React/Vite frontend for capturing UniVerse service requirements. The interface combines a natural-language request conversation with an editable structured contract, clarification questions, a draft specification, and a response preview.

## Run locally

If the backend virtual environment has not been created, set it up once from
the project root:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

In the first PowerShell terminal, start the frontend from the project root.
Activating the Python environment is optional for Vite, but included here to
match the common local workflow. Run `npm ci` once, or whenever the lockfile
changes:

```powershell
.\venv\Scripts\Activate.ps1
cd frontend
npm ci
npm run dev
```

When Vite starts successfully, the terminal shows output similar to:

```text
> frontend@0.0.0 dev
> vite

  VITE v8.3.4  ready in 275 ms

  ➜  Local:   http://localhost:5173/
  ➜  Network: use --host to expose
  ➜  press h + enter to show help
```

The Vite version and startup time may vary. Open the **Local** URL in your
browser; the **Network** message is only needed when you want to expose the
development server to other devices.

The frontend expects the FastAPI backend at `http://localhost:8000/docs`. In a
second PowerShell terminal opened at the project root, activate the environment
and start the backend:

```powershell
.\venv\Scripts\Activate.ps1
python -m uvicorn main:app --reload
```

`main.py` is in the project root, so don't run Uvicorn from the `frontend`
directory. If the backend terminal is there already, first run `cd ..`.

## Existing UniBasic service lookup and generation

Selecting **Find or generate UniBasic program** searches the configured account's
`BP` and `.BP` directories under `C:\U2ACCOUNT`. Discovery compares source-visible
UniBasic SELECT logic, inputs, outputs, and partial overlaps. The comparison
report includes inspected candidate source, recommendations, dependencies,
possible side effects, and direct callers. Static analysis does not prove
runtime behavior, permissions, or functional equivalence. Review and test
candidates before reuse. Set `U2_ACCOUNT_ROOT` to use a different account-root
directory.

When no relevant source candidate exists, a read-only GET or POST UniBasic
source preview is generated after catalog validation. If partial candidates
exist, generation waits for the user to review and explicitly reject them.
Generation uses the captured requirements and live dictionary mappings. It
still produces a UniBasic subroutine preview, not
an HTTP endpoint.
Generation is limited to simple equality predicates joined with AND/OR and
physical dictionary fields or record IDs. It does not write a source file,
compile or execute the result, verify query indexes, or generate database
updates. Review and test the source before use.

For a reviewed partial candidate, **Generate new source based on output
fields** creates an in-memory copy using the requested input parameters and
dictionary-backed output fields, then displays that source in **Response
preview**. The copied subroutine signature contains exactly the requested
input parameters followed by `RESPONSE`; source inputs omitted from the new
signature are not retained as formal parameters. Reads into the same record
variable can be treated as one output source, with the existing record-ID
projection preserved when it is statically traceable. If reads cannot be
matched unambiguously to requested outputs or a record ID, generation stops
instead of guessing.

## Test a deployed MVIS service

After the draft passes dictionary validation, use **MVIS API Test** under
**Builder intelligence** to enter a deployed service URL and send a request
using the draft's GET or POST method. Input `sample_value`s in Draft
specification are sent as URL query parameters for GET and as a JSON body for
POST. The response status and body are shown in the panel.

The browser tester does not provide custom authentication headers. The
deployed service must allow requests from the frontend origin through CORS.
Only test URLs you are authorized to use.

The local Rocket-MVIS PDF describes the MVIS API/OpenAPI and deployment
approach, rather than providing a UniBasic program template. Generated code
therefore follows the account's existing MVIS GET and UniBasic SELECT examples.
