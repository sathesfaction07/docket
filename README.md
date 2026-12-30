# Docket

**Which of our cases is really late, when the people who answer them sit in different countries?**

A case that comes in at London on the Thursday before Easter at 17:00, with an answer promised within 8 working hours, is due on Tuesday at 17:00. In Tokyo it is due on Friday at 16:00. A spreadsheet that adds a day gets both wrong. Docket is a tracker for product safety cases that several people work on at once. It knows when each office is open, puts what is due first on top, and never makes up a deadline it can't work out.

## Try It

You need Python 3.11 or newer. No cloud account and no key.

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e .
docket demo
```

Open `http://localhost:8000` and sign in as `alice`, `bob` or `carol` (the admin). The six cases are invented. Use two browser windows to see a change arrive in the other one. (The page loads React and its styles from the internet.)

Or only ask when something is due:

```bash
docket due London 8 --from "2026-04-02 17:00"
```

```
London is open Mon-Fri 09:00-17:00, Europe/London
It came in  Thu 2 Apr 2026, 17:00
It is due   Tue 7 Apr 2026, 17:00
8 working hours, 120 hours by the clock
  closed Fri 3 Apr: Good Friday
  closed Sat 4 Apr: weekend
  closed Sun 5 Apr: weekend
  closed Mon 6 Apr: Easter Monday
```

## How Deadlines Work

| | |
|---|---|
| **The clock** | Runs only while the office that answers for the case is open. It starts when the case came in, which can be before somebody typed it in |
| **"Due soon"** | Counts working hours. On Friday at 17:00, a case due on Monday at 10:00 is one hour away, not 65 |
| **What to do first** | What is due first. Everything that comes in while the office is closed is due at the same moment, so of those the one that has waited longest goes first |
| **Handing over** | Giving a case to another office doesn't move its deadline. Somebody was promised that moment |
| **Changing it** | Only an admin can change the promise, and never on a finished case. Every change is in the case's history |
| **Opening again** | Starts a new clock. The history keeps the old deadline and whether it was missed |
| **No guessing** | A case without an office has no deadline and is counted as such. A year without holiday data is refused, because it would look like a year without holidays |

**"On time" can still mean a long wait.** Next to the share of deadlines kept, Docket shows the longest wait among them by the clock. In the Easter example that is 5 days for a promise of 8 hours. The number that reports usually show would say 100%.

**Your own offices** go in a JSON file named by `CF_DESKS`. [desks.json](src/case_forge/desks.json) has five examples:

```json
{
  "Cairo": {"country": "EG", "zone": "Africa/Cairo", "opens": "09:00", "closes": "17:00", "days": "Sun Mon Tue Wed Thu"},
  "Leeds": {"country": "GB", "region": "ENG", "zone": "Europe/London", "closed_on": {"2026-12-24": "Christmas party"}}
}
```

A country whose regions have their own holidays needs a region: Great Britain has 7 holidays in 2026, England 9 and Scotland 11. Docket refuses the file until you name one.

## How Cases Work

**Sales decide what is high value.** A person or a file enters the figures of the last four weeks, and the server adds them up:

```
GMS = (shipped_units × unit_price) + shipping_charge + gift_wrap_charge 
      - price_discount - shipping_discount - gift_wrap_discount
```

A discount always lowers the total, entered as `50` or as `-50`. Docket adds up the figures it is
given; it does not look up sales or check that they cover four weeks.

If GMS ≥ $1,000 the case is flagged HIGH VALUE — visually distinct in the UI (gold border, badge) and filterable.

**State machine:** Cases follow a defined lifecycle:
```
NEW → IN_PROGRESS → UNDER_REVIEW → RESOLVED / ESCALATED / CLOSED
RESOLVED → REOPENED → IN_PROGRESS (allows re-investigation)
```

Every transition is recorded: who, when, from what state to what state.

**Access control:**
- Every request is identified by its own bearer token (`Authorization: Bearer <token>`), mapped to a user by `CF_API_TOKENS`. Requests without a valid token get `401`.
- Assignee, author and audit fields are set from that per-request user, never from the server process
- Single-user local mode: `CF_LOCAL_USER=alice` lets requests with *no* token act as `alice`. `setup.sh` uses this by default and binds to `127.0.0.1`; never enable it on a shared host
- Admin: can view, edit, delete any case, and see deleted cases with who deleted them (`GET /api/deleted`)
- User: can view/search/export everything and add a note to any case, but can only edit, move, hand over or delete their own cases
- The person who creates a case is its assignee until they (or an admin) hand it to someone else who can sign in

**Immutability rules:**
- Product ID cannot be changed after creation (only the whole case can be deleted)
- Notes are append-only (no editing/deleting past notes)
- Every field edit is tracked: old value, new value, who changed it, when

**Search:** All cases are searchable by any combination of: Product ID (partial), Assignee, Category, Marketplace, Status, High Value flag, Description (contains), Office, Deadline. Filters combine with AND logic. The page shows 50 cases, says how many there are, and loads more on request; the export uses the same filters and holds every match.

**What is refused:** an empty product ID, description or marketplace, a category that is not in the list, negative units, prices or charges. An import saves the good rows and names each refused row by its line in the file. Importing the same file twice creates the cases twice.

---

## Live Collaboration

Several people work the same queue at once, so Docket treats concurrent use as the normal case rather than an edge case.

**Every change is pushed to every open browser.** The API publishes an event for each successful write. Browsers hold a Server-Sent Events stream (`GET /api/events`). An open list updates rows in place and briefly highlights them; an open case updates its status, notes and history without a reload. A toast says who did what ("bob moved SKU-003 NEW → IN_PROGRESS"), and the header shows who else is online.

**A dropped connection does not mean a stale screen.** Each event has an ordered id. On reconnect the browser sends `Last-Event-ID` and the server replays exactly what it missed. When it cannot (the gap is older than its buffer, or the server restarted), it sends `resync` and the browser reloads rather than silently missing changes. A client that falls too far behind gets the same treatment, so one slow tab never holds up the others.

**No write silently overwrites another.** This matters more than the live view. Previously every write read the case, changed it in memory and wrote the whole case back, so two people adding notes at the same moment lost one of them, and two people moving a case out of `NEW` could both succeed. Now every case carries a `version`, and every write is conditional on the version it read: a DynamoDB `ConditionExpression`, a Firestore transaction, or a locked compare in memory. When a write loses that race:

| The write | What happens |
|:--|:--|
| Has `If-Match` (the UI sends it for edits, status changes and deletes) | `409 Conflict` with the current case. The user decided on a state that no longer exists, so they see the new state first. An edit in progress keeps its draft and shows the latest saved text beside it. |
| Has no `If-Match` | The API re-reads and re-decides, including the permission check and the transition rule, then retries. A note is a pure append, so it retries harder and both notes survive. |

The UI pins an edit to the version it **started** from, not the version on screen at save time. Live updates keep the screen current, so pinning at save time would quietly accept whatever changed under the draft. The browser test that found this is described below.

**Measured, not asserted.** In the test suite, eight threads add 24 notes to one case, with a pause between each read and its write so the races really happen. With version checks, every request that returns `200` has its note stored, and the few that exhaust their retries say so with `409`. A control test runs the same load against a backend that ignores versions: all 24 requests return `200`, and notes are still lost. In the run that set the test's bounds, 17 of the 24 were lost.

---

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│  React frontend (Tailwind)                                    │
│  List · Detail (status, notes, edit) · Create · Import · Export│
│  Live: SSE via fetch (sends Authorization + Last-Event-ID)    │
└──────────────┬──────────────────────────────▲────────────────┘
       HTTP + Bearer token, If-Match           │ text/event-stream
               ▼                               │
┌──────────────────────────────────────────────┴────────────────┐
│  FastAPI                                                       │
│  Per-request identity │ ownership │ state machine │ GMS        │
│  apply_write(): read → decide → conditional write → retry/409  │
│  ChangeFeed: ordered ids, replay buffer, presence, backpressure │
└──────────────┬────────────────────────────────────────────────┘
               │ update_case(..., expected_version)
     ┌─────────┼──────────────────────┬─────────────────────┐
     ▼                                ▼                     ▼
┌───────────────────────┐  ┌───────────────────────┐  ┌──────────────┐
│ DynamoDB               │  │ Firestore              │  │ In-memory     │
│ ConditionExpression    │  │ transaction            │  │ locked compare│
│ on version             │  │ on version             │  │ (demo, tests) │
└───────────────────────┘  └───────────────────────┘  └──────────────┘
```

Docket runs as **one API server** today. The design already allows more; see [ARCHITECTURE.md](ARCHITECTURE.md#scaling-to-more-than-one-server).

**Engagement readout:** [ENGAGEMENT.md](ENGAGEMENT.md) describes how this would be scoped, proven and rolled out for a customer, including what is not yet measured.

---

## Running

`docket demo` starts everything with examples. To run the parts yourself, still without a cloud account:

```bash
pip install -e ".[dev]"

# In-memory backend, two people
CF_DATABASE_BACKEND=memory CF_API_TOKENS='tok-alice:alice,tok-bob:bob' \
  uvicorn case_forge.api:app --port 8000

# Frontend (a second terminal)
python -m http.server 3000 --directory frontend
```

(On Windows, use Git Bash for these commands.) The page looks for the API on port 8000 of the machine that served it; for another address, fill in `<meta name="docket-api">` in `frontend/index.html`.

Open `http://localhost:3000` in two browser windows and sign in as `tok-alice` in one and `tok-bob` in the other. The token is kept in that tab only, so the two windows really are two people. Change a case in one and watch the other.

```bash
# DynamoDB
CF_DATABASE_BACKEND=dynamodb CF_ADMIN_USERS=alice \
  CF_API_TOKENS='tok-alice:alice,tok-bob:bob' uvicorn case_forge.api:app --port 8000

# Firestore
pip install -e ".[firestore]"
CF_DATABASE_BACKEND=firestore CF_GCP_PROJECT=my-project \
  CF_API_TOKENS='tok-alice:alice' uvicorn case_forge.api:app --port 8000
```

Tables created before versioning existed keep working: items with no `version` attribute load and update as version 1.

---

## API

Every `/api` call needs `-H "Authorization: Bearer $TOKEN"` (omitted below for brevity) unless the server runs in single-user local mode. Case reads and writes return an `ETag` of the case version (`"v3"`). Send it back as `If-Match` to make a write conditional on the version you saw.

```bash
# Create case
curl -X POST localhost:8000/api/cases -H "Content-Type: application/json" \
  -d '{"product_id":"SKU-001","category":"Toys & Games","marketplace":["US","CA"],"description":"Missing CPSIA cert","gms":{"shipped_units":200,"unit_price":14.99}}'

# With a deadline: 8 working hours at the Tokyo office, from when it really came in
curl -X POST localhost:8000/api/cases -H "Content-Type: application/json" \
  -d '{"product_id":"SKU-002","category":"Electronics","marketplace":["JP"],"description":"No safety mark","desk":"Tokyo","due_hours":8,"received_at":"2026-12-28T17:30"}'

# When would it be due, and why?
curl "localhost:8000/api/deadline?desk=London&hours=8&received_at=2026-04-02T17:00"

# The offices, and which are open now
curl localhost:8000/api/desks

# Search (combinable filters). The response's as_of_event is the feed position it reflects.
# sort=due puts first what is due first; due= takes late, soon, on_time, none, kept, missed.
curl "localhost:8000/api/cases?sort=due&due=late,soon&desk=London"
curl "localhost:8000/api/cases?status=NEW,IN_PROGRESS&is_high_value=true&category=Electronics"

# Update (owner or admin). 409 with the current case if it moved past v3.
curl -X PATCH localhost:8000/api/cases/{id} -H 'If-Match: "v3"' -d '{"category":"Baby Products"}'

# Transition status (re-validated against the latest state on every retry)
curl -X POST localhost:8000/api/cases/{id}/status -H 'If-Match: "v4"' -d '{"new_status":"IN_PROGRESS"}'

# Add note (append-only; never needs If-Match)
curl -X POST localhost:8000/api/cases/{id}/notes -d '{"text":"Contacted merchant, awaiting response"}'

# Hand over to somebody who can sign in (owner or admin)
curl -X PATCH localhost:8000/api/cases/{id} -d '{"assignee":"bob"}'

# Deleted cases, who deleted them and when (admin)
curl localhost:8000/api/deleted

# Delete (soft)
curl -X DELETE localhost:8000/api/cases/{id} -H 'If-Match: "v5"'

# Live events: case.created / case.updated / case.deleted / cases.imported,
# plus hello, presence and resync. Reconnect with Last-Event-ID to replay what you missed.
curl -N localhost:8000/api/events
curl -N localhost:8000/api/events -H "Last-Event-ID: 3f9a1c2e:41"

# Who is connected
curl localhost:8000/api/presence

# Import CSV / export / stats
curl -X POST localhost:8000/api/import -F "file=@cases.csv"
curl "localhost:8000/api/export?format=csv&status=RESOLVED" > resolved.csv
curl localhost:8000/api/stats
```

---

## Limits

- **Nobody gets a message.** A late case is red and on top of the list, but Docket sends no e-mail.
- **Holidays come from the [holidays](https://pypi.org/project/holidays/) package.** A day off that a government announces later is missing until you update it. Days that depend on the moon are estimates. Your company's own days off you have to enter.
- **An office has one set of hours for all its days.** No lunch break, no short Fridays, no night shifts over midnight.
- **Changing an office's hours doesn't move deadlines already promised.**
- **The list reads every case on each request.** Fine for thousands of cases, not for millions. With a cloud database, an open page asks again every five minutes, and that costs reads.
- **One server.** With two, the live updates would be incomplete. The plan is in [ARCHITECTURE.md](ARCHITECTURE.md#scaling-to-more-than-one-server).
- **Tokens stand in for a real sign-in.** Put your company's sign-in in front before real use.
- **The deadlines have not been tried by a real team.** All examples are invented.

---

## Testing

```bash
pytest tests/ -v
pytest tests/ --cov=src
```

| Suite | What it pins down |
|:--|:--|
| `test_models.py`, `test_auth.py` | GMS arithmetic and the $1,000 boundary, the state machine, ownership rules |
| `test_identity.py` | Per-request identity through the API: missing or forged tokens, one user acting on another's case |
| `test_backends.py` | The storage contract, run against the in-memory backend **and** DynamoDB (via moto, which evaluates condition expressions): version increments, stale writes refused with the current case, no upserts, legacy items without a version, and the high-value filter and count |
| `test_events.py` | The feed: replay of exactly the missed events, resync on restart or eviction, backpressure, heartbeats, presence, cross-thread publishing |
| `test_found_by_reading.py` | The faults in "Found later" below |
| `test_deadlines.py` | Known dates around Easter, Christmas, New Year and 4 July; 200 random arrivals checked against counting every quarter of an hour; clock changes; who may change a promise |
| `test_live_api.py` | Multi-user behaviour through HTTP: ETags and `If-Match`, deterministic races injected between read and write, real threaded contention with a control run, and the event each write announces |

Firestore runs the same contract against a real project when `CF_TEST_FIRESTORE_PROJECT` is set (each test uses a fresh collection and deletes it); CI has no Google credentials, so it skips them. The first real run found that every list query failed on a fresh database: the query sorted with `order_by(created_at)`, which Firestore only allows with a composite index per filter combination, and none were shipped. Listing now sends only equality filters to Firestore and sorts and pages in Python, so it works on any new database with nothing to deploy.

**Found in the browser, not by the tests.** The first version of the edit form sent `If-Match` with the version on screen at save time. Because live updates keep the screen current, a change made while you were typing advanced that version, and the save went through over it. The unit tests could not see this because they have no live screen. It surfaced while driving two sessions against one case. The fix was to pin the version an edit started from, and that is now how the UI behaves.

**Found later.** In December 2026 the code was read again and the page used by hand. All 105 tests had passed while these were wrong. Each server fault now has a test that failed before; the page itself was checked by hand in a browser.

| What went wrong | Now |
|:--|:--|
| **The page showed the newest 50 cases and never said there were more** | "Showing the newest 50 of 60 cases", with *Show more* |
| **Some live changes were lost.** A change saved while the list was being read was marked as already shown, so the browser ignored it | The list's position is taken before reading |
| With a filter on, a case that no longer matched stayed on screen. Coming back from another view, the boxes were empty but the filter was still on | The list follows the filter; the boxes show it |
| **The export ignored most filters**, cut descriptions at 100 characters and stopped at 10,000 cases | Same filters as the screen, whole text, every match |
| **Changing only the unit price set the shipped units to 0** and removed the high-value flag | Only the figures sent are changed |
| A discount typed as `50` raised the total | It lowers it |
| Escalated cases were not counted as open. A note on an old resolved case counted it as "resolved today" | Counted by what happened to the case |
| Imported cases had no history. A bad file gave a server error; bad rows were only counted | Same history and same checks as a typed case; every refused row is named |
| Nobody could hand a case to a colleague, or see who had deleted one | Both possible |
| `setup.sh` and this README installed `docket[firestore]` from PyPI, where that name is not this project. The script took Python 3.9 for newer than 3.11, and left a cloud key where git could pick it up | Installs this folder; compares versions properly; the key is ignored by git |

---

## Configuration

| Variable | Default | What it controls |
|:--|:--|:--|
| `CF_DATABASE_BACKEND` | `dynamodb` | `dynamodb`, `firestore`, or `memory` (no cloud; data lasts until the API stops) |
| `CF_AWS_REGION` | `us-east-1` | DynamoDB region |
| `CF_DYNAMODB_TABLE` | `Docket` | Table name |
| `CF_GCP_PROJECT` | (empty) | Firestore project ID |
| `CF_ADMIN_USERS` | `admin` | Comma-separated users with full access |
| `CF_API_TOKENS` | (empty) | Comma-separated `token:user` pairs; each request's user comes from its bearer token |
| `CF_LOCAL_USER` | (empty) | Single-user local mode: requests with no token act as this user. Loopback only |
| `CF_DESKS` | (empty) | A JSON file with your offices. Empty: the five examples |
| `CF_DUE_HOURS` | `8` | The usual promise, in working hours |
| `CF_DUE_SOON_HOURS` | `4` | From how many working hours left a case counts as due soon |
| `CF_CORS_ORIGINS` | `http://localhost:3000` | Comma-separated origins allowed to call the API |

---

## Tradeoffs and Decisions I Made Along the Way

**DynamoDB/Firestore instead of PostgreSQL**

Cases are document-shaped (nested GMS components, arrays of notes, arrays of status history). The access patterns are: get by ID, query by status, query by assignee, filter by category. These could be served by DynamoDB indexes or Firestore composite indexes later; today both backends read every matching case and sort in Python, which is fine for thousands of cases. No joins, no transactions across tables, no complex aggregations that need SQL. The tradeoff: full-text search on description isn't native to either — I handle it client-side after filtering by structured fields. At <10K active cases, this is fast enough.

**The deadline is stored, not worked out each time**

A promise is a fact about the past: "we said Tuesday 17:00". If Docket worked it out anew on every look, a changed opening hour or a newer list of holidays would move promises that were already made, and could turn a missed one into a kept one. So the moment is stored with the case, and how much working time is left is worked out fresh. More in [ADR 003](docs/adr/003-deadlines-in-working-hours.md).

**Soft delete instead of hard delete**

Compliance operations have audit requirements. If someone deletes a case, the question "what was that case about and who deleted it?" needs an answer months later. Soft delete preserves the data with a `deleted_by` and `deleted_at` stamp, which an admin can list. The case disappears from all queries (filtered by `is_deleted=false`) but the record exists for audit.

**GMS computation in the model, not in the frontend**

The frontend shows the GMS total live as you type (immediate feedback). But the backend recomputes it on save — never trusts the client-sent total. This prevents a user from editing the HTML to fake a high-value flag. The `is_high_value` boolean is a computed property of the GMS components, not a user-settable field.

**Product ID immutable after creation**

If you could change the product ID, the audit trail becomes incoherent — notes reference "SKU-001" but now it's "SKU-002". Instead: if the product ID was wrong, delete the case and create a new one. The delete is logged. The new case starts fresh. No ambiguity about what entity the history refers to.

**State machine enforced in the API, not the frontend**

The frontend disables invalid transition buttons. But the API independently validates: if you POST `{"new_status": "RESOLVED"}` on a case that's currently `NEW`, you get a 400 with the list of allowed transitions. Defense in depth — the UI is a convenience, the API is the authority.

**Append-only notes**

An associate writes "Contacted merchant at 2pm, they confirmed will send cert by Friday." If they could edit that note later, there's no proof of what was originally communicated. Append-only means the timeline is reliable — you can add clarifications but you can't rewrite history.

---

## Stack

FastAPI, boto3 (DynamoDB), google-cloud-firestore (optional), Pydantic, holidays, React 18 + Tailwind.
