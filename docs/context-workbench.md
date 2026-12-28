# Raw Context, work inventory and session continuation

The local trial for REC-309 tests whether someone returning to several projects
can find unfinished work and continue it without restating a decision made
elsewhere. Long-term Memory is optional. The actual work list is a versioned
consumer of the same permission-checked evidence available to other applications.

## Run a private trial

From a development checkout with Python 3.12 or newer, run `uv sync --frozen --extra dev`.
A trial binds a random loopback port with a per-run credential in the URL fragment.
Keep the URL private. Close the browser and press Ctrl+C in the launching terminal
to stop. No collector, desktop installation or existing configuration is changed.

```sh
uv run python scripts/try_work_inventory.py --open
```

1. Select POND-87 and open 交回原会话. The latest request heads the card.
   The first request remains visible under 原任务 and still matches search.
   This presentation applies to clear, short revisions or waits from the owner.
   It leaves manually edited headings and unresolved changes alone. Verify
   the complete current instructions in the preview. Check the target and cross-session
   evidence. Session A wrote three titles. B asks to keep only the second and
   turn it into an English question. Close the preview. There should be no attempt.
2. Preview again, confirm, and inspect the **simulated** artifact. Approve or
   return it. Update the list, switch to 全部 and check that there is one task.
3. Check OAK-25. The old Friday plan remains in the source. The current requirement
   is to wait for the new proof. View the cancelled plan in 全部.
4. Use 查漏 to search for 打样 in the reply to a single question and promote
   the lead. It starts in 待核实. Check its evidence and correct its owner.
5. Try taking a task yourself while another window has an open preview. The old
   preview must fail. All demo changes disappear when the process exits.
6. Search for 另一套海报 in the list and select 查原文. This lookup also reads
   authorized originals missed by both extraction passes. Check 前后文 and
   add the overlooked statement to 待核实. Look it up again. 查看事项 should
   open the same card. A match never implies an assignment.
7. Open 先看. Compare the paper choice, missing illustration rights and reported
   proof checklist. Filter to 湿地展板 and repeat. Only the two paper-related
   items remain. 查看事项 checks both live citations before opening the card.
   Check the actual result before accepting any reported delivery.

### Personal replay

```sh
uv run python scripts/try_work_inventory.py --source-dir "$HOME/.local/share/context-hub-v2" --open
```

Select 整理近 30 天. Inspect 来源覆盖 before interpreting a blank result.
The initial lower bound is 30 days before the first scan. Future appointments
can occur beyond today. Current collector visibility limits the scope. The older
installation adapter opens SQLite with `mode=ro` and uses temporary compatibility
tables. A new pass after completion scans again. Edits in this trial live only
in the temporary board. The server rejects all delivery routes.

Agent 候选 describes a possible owner. It grants no permission to act. Open
the detail to see whether the original thread can be identified from currently
permitted records. This check uses the same index rules as routing and reveals
no alternative targets. Personal replay never opens the host session, checks
its files, or issues a delivery token. In the regular Workbench, preview still
has to verify the native thread and workspace. Missing deliverable and acceptance
fields are shown as gaps. Check the evidence and use 纠正 to supply them if known.

An optional `--review-pins FILE` can add independently selected local leads
for review. The file is a JSON array of `context_hub.todo_model.Lead` with
`reason="independent"`. It holds identifiers, versions, categories, event times
and optional reply pins. Keep it private. No external model runs on launch.
The current source must still authorize each pin. A hit in 查漏 is a lead,
never a verified task. Keyword search inspects up to the first 32,000 characters
of each eligible record and reply and reports clipping. The source viewer can
continue beyond this limit.

查原文 in either search area searches all projects from the first scan's
lower bound. It defaults to records attributed to you. Untick the box and
search again to include other roles. English words match on Latin letter and
digit boundaries. Hits distinguish source project labels, workspace names,
titles and text. No folder path is returned from workspace matching. The full
body is searched, including text beyond 32,000 characters. Only an eligible,
unambiguous excerpt in the supported range can become a new proposal. Open
原文 to check longer passages. Use 更新清单 before relying on the task links.

### Offline host check

With the installed POSIX Codex CLI, run
`uv run --frozen python scripts/smoke_codex_continuation.py`.
It starts two native threads in a temporary home and an empty workspace.
An isolated loopback server returns scripted text for the two setup turns
and the single continuation. The test checks the local Workbench API,
explicit confirmation, duplicate clicks, the original thread ID, the
persisted receipt, approval and reopening the inventory without a duplicate.
It uses no existing login or user sessions. This checks CLI interoperability
without measuring model quality or the signed-in user experience.

### Real host, isolated fictional threads

This mode requires a signed-in local Codex CLI and two existing, idle, user-created
main threads. Create both in the same empty absolute directory
`TRIAL/workspace`. In A and then in B, use the two exact fictional prompts in
`POSTER` in `scripts/try_work_inventory.py`. The replies must match the fixture.
Set `TRIAL/sample.txt` to two newline-separated paths relative to the host
sessions directory, A first. Secure this directory for the owner only.

The isolated poster trial also accepts `codex exec --thread-source user`
for these two exact prompts and answers. It checks native thread identity,
workspace and order before importing. Only the disposable trial treats the
two scripted prompts as owner requests. Ordinary chat import keeps exec
turns attributed to automation.

An existing chat collector may pick up these fictional conversations as ordinary
history. Record the evaluation cutoff before creating sample threads. Identify
samples by their exact source threads in a rolling comparison and report them
separately. Keep the underlying archive intact.

```sh
uv run python scripts/try_work_inventory.py --poster-dir "$TRIAL" --open
```

The launch validates both source turns, replies and workspace. It creates no
host thread and sends no request. Confirming delivery can use the signed-in
account and cloud inference. Check the entire preview before confirming. For
this experiment use A, keep the fixture workspace empty, and retain
`TRIAL/local-board` between runs. A real returned answer should be an English
question about the second title only. The owner accepts or returns it. A
successful CLI exit, a thread ID or a claim of completion alone is insufficient.
Unknown delivery outcomes require reconciliation. Never retry a pending send.

The regular Workbench uses the persistent board in its hub data directory and
the real host adapter. The adapter supports text tasks in an isolated read-only
execution mode. It disables shell, image and multi-agent tools, plugins
and hooks. Unexpected tool use prevents acceptance. It does not authorize
editing repositories, publishing, paying or messaging anyone.

Pausing Agent access or capture blocks new previews, sends and native thread
checks. A detected pause invalidates outstanding previews. An interrupted
request may already have reached the host. Resume access and check the
receipt before deciding on another attempt. The Workbench keeps existing
results visible subject to their original permissions. The owner can still
inspect evidence, take over, cancel or review a returned result.

### Collecting the originating chat

When a host saves the reserved dispatch or headless curation prompt, a normal
chat import would otherwise treat the request as the user's words. The local
readers for Antigravity, Claude, Codex and Gemini skip that turn and its
responses. The restricted task receipt remains available to its owner while
the underlying evidence permits it. Text that merely mentions a dispatch
marker in a sentence remains ordinary conversation.

Incremental readers remember a pending private turn, including across a restart.
They re-read a changed transcript when the saved offset lacks the necessary
turn state. This does not erase any previously archived evidence. This rule
depends on the host preserving its prompt marker. Unsupported export formats
and sessions missing their original prompt cannot be inferred from a reply.

## Verify the evidence independently

Open 来源覆盖 and select 核对原始记录 to run an on-demand comparison.
It checks a rolling 30-day interval ending at the click. The regular coverage
counts describe the index alone. This separate check compares authorized reads
against the index, and index membership against archived record editions.
It groups records missing from the index by broad source category without
exporting content or identifiers. The same report is available in the CLI.

```sh
uv run python scripts/audit_raw_context.py --source-dir "$HOME/.local/share/context-hub-v2"
```

For repeatable comparisons supply both `--since-ms` (inclusive) and
`--until-ms` (exclusive). This owner-only audit emits aggregates and reads the
archive and live index without migration or repair. It freezes the prefix of
each append-only bucket next to the SQL snapshot. A concurrent replacement,
ledger change or expiry requires another run. The time window selects events
by occurrence using the **current** editions and permissions. It cannot recreate
what was known on a historical date from a later database.

| Result | Interpretation |
| --- | --- |
| `consistent` · exit 0 | The checked editions, current authorized index membership and stream agree within the tested scope. Capture completeness remains unknown. |
| `review` · exit 1 | Inspect the issue counters. Keep the original archive intact. Do not promote an unavailable or mismatched reference. |
| `retry` · exit 1 | Snapshot or permissions changed during the comparison. |
| `unavailable` · exit 2 | Invalid input, unsafe path, malformed ledger or unreadable data. No empty-success fallback. |

Historical IDs with the same connector identity are counted separately from
records having no index row. Neither an equivalent body nor a similar title
repairs an old citation. An envelope cleanup counts as explained only when
the exact normalized digest and the stored cleanup marker agree. The broader
archive count can include restricted sources. Never subtract stream count from
archive count to estimate missing work. The audit cannot detect conversations a
connector never captured. Use collector checkpoints and expected real records
for that comparison. Test a recovery on an isolated copy before considering a
live source operation.

If `unlogged_deletions` is positive, keep the original database. Those records
are withdrawn locally but still present in the archive without a durable marker.
An archive-only restore can make them visible. Check the original and its
ledgers together on an isolated copy. A writable upgrade queues missing deletion
markers, including those from older connectors that did not bump revisions. Wait
for committed withdrawal jobs to drain and recheck against the source before
relying on a backup. An already-separated archive cannot prove that these
markers were ever written. Neither the trial nor the audit upgrades the source.

### Inspect archive gaps before an owner-approved repair

Use the local CLI to classify all retained history. The optional `--since-ms`
and `--until-ms` limits apply to the reported range. Duplicate detection and
withdrawal checks still consider the full archive.

```sh
uv run python scripts/diagnose_archive_gaps.py --source-dir "$HUB_DATA_DIR"
```

This dry run prints aggregate counts only, plus a local confirmation token
when a specific set of rows can be restored. Keep the token local. An
`alternate_id` has a canonical owner and stays excluded even when the text
matches. `missing` describes the remaining gaps. Check `excluded_by_reason`
before reviewing `eligible_by_source`. These counts cannot distinguish a
crashed writer from an interrupted import or an older backup.

Only single-edition, currently shareable focus events and ordinary browser
history visits with verified inline content qualify. Owner overrides, deleted
or expired evidence, private data, unknown sources, older editions, conflicting
time or identity, and residual search entries stay excluded. A pending
withdrawal, pause or required migration blocks the write. Follow the normal
Hub upgrade procedure separately if the schema is old, then rerun the check.

Test on an isolated copy first. For a live repair get explicit owner approval
for that plan. Use the same source and range as the reviewed dry run, with
both `--apply` and `--confirm-plan` followed by its token. A changed plan
requires fresh review. The operation rechecks access and archive stability
inside one SQLite transaction. It restores missing evidence and search
indexes, preserves original identifiers and project metadata, and leaves
the archive, existing citations, episodes and Markdown files untouched.
An error rolls back all rows. Run the dry check again to verify the result.

## Distinguish an answer from tool activity

Use `raw-memory context exchange ID --stamp STAMP` to check one request.
Copy the ID and stamp from the same current record. A paired exchange
contains conversational text from the same authorized thread. A quoted
claim still needs an artifact and owner verification.

| `reply_status` | What the reader can establish |
| --- | --- |
| `paired` | The last visible conversational reply is included. |
| `tool_activity` | The latest visible step in the exchange is operational. Inspect its original timeline. |
| `over_limit` | More than 64 ordinary assistant messages preceded the next boundary. Check the source. |
| `unordered` | The order within a timestamp could not be resolved. |
| `unknown` | No pair could be verified. The request may already have been handled. |

The raw timeline and direct expansion keep operational and mixed turns
with `tool_activity=true`. A tool summary is never the quoted completion of
a task. A mixed user and tool record is not enough to identify a personal
commitment. Refresh old chat cursors and activity citations before relying
on them. Ordinary message citations and unrelated timeline scopes survive
the tool classification change.

## Build another consumer

Use the full MCP `raw_context` tool or the authenticated Hub context endpoints.
The [subsystem contracts](subsystems/README.md) specify filters, budgets, and
the change cursor. To maintain a derived view, use one transaction per page.

```python
from context_hub.context_stream import RawContext, Scope

def update_view(store, view, lower_bound):
    context = RawContext(store)
    scope = Scope(since_ms=lower_bound)
    while True:
        page = context.page(scope, cursor=view.checkpoint(), excerpt=400)
        with view.transaction() as tx:
            for ref in page["withdrawn_refs"]:
                tx.remove_dependents(ref)
            for item in page["items"]:
                tx.replace(item["ref"], item)  # retain gaps and the evidence version
            tx.checkpoint(page["cursor"])
        if not page["has_more"]:
            return
```

Here `view` is application-owned storage. Call again after the first pass to
drain edits made during it. On a generation mismatch re-scan from an empty
derived view. Pin every supporting and contradicting record with `id`, `ref`
and `stamp`. Call `current` again before showing or acting on a derived claim.
Withhold a claim when a premise disappears. Advance on empty filtered pages
as well. Viewer access, model access and permission to execute are distinct.

## Repeat the evaluation

```sh
uv run python scripts/evaluate_work_inventory.py
uv run pytest tests/test_context_stream.py tests/test_context_audit.py tests/test_raw_rebuild.py
uv run pytest tests/test_todo_board.py tests/test_todo_dispatch.py tests/test_codex_resume.py tests/test_work_inventory_trial.py tests/test_poster_handoff.py
make check-all
```

The synthetic matrix covers 63 cases with 35 expected outcomes in four
categories. Its 89 readable rows and one withheld row exercise negative
examples as well as merges, changes and cancellation. The local scan uses
rules. Full MCP proposals are a separate, opt-in review mechanism. A rule
upgrade invalidates only the inventory cursor. An untouched proposal with
unchanged evidence disqualified by its new action boundary remains in audit
history without becoming an empty review card. The test also reverses
ingestion and uses single-row pages. Automated tests use temporary fixtures
and mock hosts. A separate live trial on CLI 0.177.4 returned three titles
without the revision and a single question with B's constraint. A Workbench
run initially stopped before acceptance on a disabled-capability diagnostic.
After recognizing that exact diagnostic, a fresh isolated run reached owner
review in the original thread. Keep that failure in the denominator.

### Owner review sheet

Freeze one cutoff and the projects in scope before comparing. Keep the sheet
outside the repository on this device. Start from a time sample independent of
the proposed tasks. Include quiet days and at least one negative per group.

| Local sample | Signal | Expected owner and next step | Exact date or condition | Evidence and later changes | Predicted item | Error |
| --- | --- | --- | --- | --- | --- | --- |
| A | Commitment | None, swimming ability only | — | A1 | — | — |
| B | Project | Agent, prepare handout | Wait for revised copy | B1, B2 | | |
| C | Repeated unresolved question | Unknown, check first | — | C1, C2 | | |
| D | Change | Cancelled by owner | Remove previous Friday | D1, D2 | | |

Fill the first five columns before viewing the list. Compare the same frozen
sample after each change. Count a wrong owner, phantom deadline, cross-project
merge or invalid closure separately from a miss or an extra. Report inaccessible
or ambiguous evidence separately. Keep real examples out of prompts and CI.

For an experience test, record important items and their state independently
before showing the list. Compare the existing workflow and Raw Context with
task state on equivalent tasks. Keep the same model and cutoff. Record misses,
wrong closures, false merges, expired plans, retries, misroutes, artifact
acceptance, manual lookups, restatements and elapsed time including corrections.
Separate withheld and unverifiable cases. Historical Agent lists, matching IDs
and fixture pass rates cannot establish personal recall or time saved. Do not
commit private records, search terms, identifiers, URLs or screenshots.

### Offline desktop candidate check

Run `uv run --extra dev --with playwright python scripts/verify_desktop_candidate.py --browser "/path/to/Chromium"`
from the checkout after preparing the browser extension's Node dependencies and the Codex CLI.
The command uses a temporary home, a synthetic Hub and a scripted loopback provider.
The first output line names a private results directory. Inspect `result.json` for the
commit, working tree state and four checks. Logs and desktop/narrow screenshots
are saved beside it. Any failed check produces a nonzero exit. Run full tests and
verify signed installation, source permissions and real task handoff separately.
