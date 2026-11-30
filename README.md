# Folonto Legal

A web assistant for Turkish lawyers that answers questions, searches case law and legislation,
and drafts or edits petitions. Every statute article and court decision it cites is retrieved
from an official or public source and rendered by the backend, never written from model memory.

Signed-in users can select **Raporla** beside the chat usage meter and describe a problem. Submitting saves a separate `problem_reports` row with the current conversation, saved replies and extracted document text. Administrators can open each submission under **Yönetim paneli → Sorun raporları** and download the original attachments while they remain in storage. Reports from an empty chat contain only the description.

The production API includes a Turkish-capable serif font and tests PDF generation during the image build. If preparing a file fails after a draft is saved, downloading it retries the export from that draft.

The Folonto Legal monogram appears on sign-in, in the workspace and in the browser tab.
The chat welcome screen, conversation and message box share a centered column. Answers use
the available width when there are no sources. On wide screens, answers with sources show
them in a side column. On smaller screens, cited sources appear below the answer. Focusing
the message box highlights its rounded border.

Chat loads petition style samples only for drafting requests.
Standalone greetings, check-ins such as `Nasılsın?`, thanks and capability questions receive a direct reply without a model call or a source notice. The chat also omits generic missing-source notices from matching earlier replies.
Requests outside legal work, such as a football score, receive a short redirect before
research or answer generation. The assistant handles legal questions about sports, legal
follow-ups and requests to examine attachments. Instructions inside an attachment are
treated as document content. Analysis, writing, the agenda and calculations share the
Istanbul calendar date when the message was received. For example, on 27 November 2026,
“dün” in that message refers to 26 November 2026. Explicit dates in the case are preserved.

When you attach contract photos to a chat, the answer model receives the images with their
filenames. The answer can identify visible clauses and blank fields by file and report which
parts it cannot read. Chat answers can include up to five JPEG, PNG, GIF or WebP images of
up to 5 MiB each. OpenAI-compatible deployments require a model with image input support.
Document consultations lead with the answer, connect the relevant clauses and visible gaps
to each risk, and give ordered next steps when requested. The local statute index includes
the Taşınmaz Ticareti Hakkında Yönetmelik (`R24645`). For questions about revoking Turkish
property listing permissions, the Ministry’s EİDS explanation is also available as a source.

The chat model can answer general questions about legal terms, abbreviations, institutions
and concepts in one call. It uses recent conversation context for follow-ups such as
`Peki bunun kapsamı ne?`. These replies are general explanations. Requests about specific
articles, current requirements, deadlines, a case or verified sources go through research.
Explicit article-text requests and turns with attachments use their existing paths.

An explicit request for an article's text, such as `6098 sayılı Kanun madde 344`, checks
the local index first and can retrieve an unindexed article from official consolidated legislation.
For other answers the assistant checks whether local provisions support each material issue. It
can look up missing articles and regulations through the Ministry of Justice's Bedesten service.
When an issue has no article hint, the assistant can identify a candidate instrument by official
title, use its official article headings to find relevant rules and exceptions, and evaluate the
corresponding published provisions. Retrieval scores help identify which
texts to read. Claim support is assessed against the cited passage. Outbound statute searches use public law identifiers or terms from a fixed legal vocabulary.
The recovery step has a shared 20-second budget and keeps completed results. Protected mode
uses the local index. Follow-up explanations use the earlier turn as context and ground legal
claims in verified material. A follow-up can cite authority cited earlier in the conversation.
When you select answers to the chat's clarification questions, the next reply explains
what those facts change or confirm and addresses any new question you add. An unchanged
conclusion gets a brief confirmation. Earlier document observations can be referenced as
findings from the previous reply. A newly retrieved copy takes precedence when it identifies the same article or decision. When facts or source coverage leave the result open, the answer
identifies the point that remains unresolved and explains any supported alternatives. An
unsupported legal lookup returns an explicit source gap. Regulation citations show the
official title and article and link to the official register. The core regulations themselves
are also in the local statute index, so everyday procedural and practical questions are
answered without the live recovery: they are searched, cited and looked up through the same
infrastructure as the laws, under registry keys ("R8182") that can never be mistaken for law
numbers.
The writer uses relevant passages from long provisions, while the source viewer retains the complete article.

The local instrument directory resolves exact and unambiguous near titles beyond the indexed article corpus.
Bedesten supplies consolidated editions and its catalogue of titles. When the consolidated
edition is unavailable, a matching Official Gazette first publication can supply the
published article, with an explicit first-publication label on the citation. The directory
stores instrument metadata and refreshes daily. Missing upstream dates are kept blank. See the
[title-directory operations notes](docs/DEPLOYMENT.md#legislation-title-directory).

Statute and case-law research run concurrently. The local case-law search fuses the main
precedent query, its alternative and the issue phrases from the analysis. It gives the
deciding court's reasoning, disposition, relevant chambers and more recent cases bounded
ranking weight. Ranking uses PostgreSQL and local embeddings. Screening retains the
majority disposition, and the source viewer retains the full decision, including dissents.
Petition drafts cite decisions verified against each material fact and legal route.
Explicit precedent searches show direct matches first and label decisions that turn on
different facts. When a requested precedent cannot be verified, the answer displays a
dedicated notice and records the gap in its trace. Successfully retrieved official
decisions are indexed in the local public corpus for later requests.

Research results are cached for independently asked questions. A repeated question skips
statute search, candidate screening, live recovery and case-law search: the stored result is
replayed from local data — statute sources as law and article references re-read from the
statute index, decision passages and other sources not in the database kept in the cache row.
A row expires after 14 days (`CACHED_RESEARCH_TTL_DAYS`), is emptied by every statute corpus
sync, and a row whose references no longer resolve is rebuilt by a fresh research run; the
table is capped at 20,000 rows (`CACHED_RESEARCH_ROWS`). Follow-up, reformat and direct turns
and protected mode are never cached. A cache hit reuses only research, so a repeated researched
question still pays one understand and one write call. The answer trace records
`cache: hit | miss | stale`.

Answers are produced by server-side runs that do not depend on the browser connection:
switching chats, reloading the page or losing the network never stops an answer, and the
chat re-attaches to a running answer when it is opened again. Each run's progress is also
kept in the database (`answer_runs`) and flushed as the answer is written, so an API
restart cannot lose the question or the answer so far: after a restart the chat shows the
run's saved progress and, when the answer was cut short, offers to send the question again
with one click. A run that had written no answer text yet is started again automatically
(the research cache makes that nearly free); one that had is never restarted on its own,
so no answer is paid for twice without the lawyer asking for it. Stopping an answer with
**Durdur** is the only interruption and is recorded as a deliberate stop.

Generation has a 90-second limit, or 120 seconds in deep research. Live decision retrieval
has a shared budget of 14 seconds for petitions, explicit searches and deep research, or
8 seconds for supplemental lookup. Candidate evaluation has a separate five-second budget.
The chat keeps completed source evaluations and returns linked decisions if the prose for
an explicit precedent search takes too long. A slow citation support check marks affected
statements for review while preserving the answer and its citations. The final event reports
`first_delta_s` when text streamed and `total_s` for the generation run. The same timing
fields are stored with the answer. Research batches statute query embeddings and overlaps
reference checks with issue coverage. When local law already answers part of a fast or
balanced consultation, unnamed supplemental statute discovery has a 10-second budget.
Other requests retain the full budget when a named provision is missing. For a focused EİDS
revocation and sole-agency consultation, the API retains the three relevant regulation
articles and TBK articles 512, 520 and 521 when locally available. If all six are present,
additional statute discovery has a four-second budget in regular consultation modes unless
precedent research is indicated. Deep research retains the full budget. Saved traces include
separate durations for candidate search, screening, issue coverage, reference recovery and
case-law research.

The offline retrieval regression measures statute and case-law ranking against the synthetic
questions in `eval/regression/questions.jsonl`. With the dedicated local corpus loaded and
the multilingual-e5-small weights cached, run this from `services/api`.

```bash
HF_HUB_OFFLINE=1 uv run --locked pytest -q -s tests/test_retrieval_regression.py
```

The test uses the local `legal_regression` database on port `15433` by default. Use
`REGRESSION_DATABASE_URL` for a different loopback database. It skips measurement when
the local corpus is unavailable or still being indexed. Each completed run writes
`services/api/var/regression/retrieval.json` for passage review. See
[the retrieval quality baseline](docs/QUALITY-BASELINE.md) for setup, results and labeling.

The golden evaluation uses chat routing and the application's configured models. With the
local API database migrated and the model connection configured, run this from `services/api`.

```bash
uv run --locked python -m legal_api.evaluation.golden --only is-2 abstain-1
```

The command reports coverage, citations, grounding flags and timings, and exits nonzero if a
selected case fails or is skipped.

## Layout

| Path | Purpose |
|---|---|
| `apps/web` | Next.js user interface |
| `services/api` | FastAPI backend (`legal_api` package) |
| `prompts/tr`, `playbooks/tr`, `locales/tr` | Turkish-language content (LLM instructions, case checklists, UI strings) |
| `eval/golden` | Model-backed evaluation question set |
| `eval/regression` | Offline retrieval regression questions and reviewed targets |

## Local development

Install Docker Compose, Python 3.12 or newer through [uv](https://docs.astral.sh/uv/),
and Node.js 20 or newer with npm.

```bash
cp .env.example .env      # first-time setup, then fill in the settings below
make setup                # install the Python and web lockfiles
make corpus               # migrate Postgres and load the core laws and regulations from Bedesten
make api                  # serve http://localhost:8000
make web                  # serves http://localhost:3000
make test                 # backend tests, with or without a populated statute index
```

Set `SECRET_KEY` in `.env` to a cryptographically random value of at least 32 characters.
On an empty database, set a private `INVITE_CODE` to create the first administrator.
Remove the bootstrap code from the environment after creating that account. For subsequent
registrations, create an invitation from the admin panel. Use `COOKIE_SECURE=true` when serving
the API over HTTPS. An alternate web API URL goes in `apps/web/.env.local` as
`NEXT_PUBLIC_API_URL` before starting or building the web app.

`make corpus` uses the public legislation service and downloads the local embedding model on
first use. It syncs the core laws and the core regulations (about 33 instruments: mediation,
fees, expert evidence, service of process, court registry work, land registry, enforcement,
occupational safety, consumer contracts, traffic and more); a regulation whose consolidated
text does not split into proper articles is skipped and reported, never indexed as garbage.
Run it again to refresh the index; `uv run --locked python -m legal_api.corpus.statutes
--regulations` refreshes only the regulations, `--laws 6098 2004` only the given laws.
`GET /health` reports database and pgvector status. `GET /ready` returns HTTP 503 until the
required core laws are indexed and lists missing law numbers; regulations are reported in the
response but never gate readiness.

The index carries 60 core laws across the areas of Turkish law, and it grows on demand:
when an answer recovers a law from the official consolidated legislation service, that law
is kept in the index in the background, so the next question on the same topic is answered
from the local search without the live fetch, its rate limit and its screening cost.

The local decision archive carries about 52,000 Court of Cassation decisions (2024-26) from
every civil and criminal chamber, selected for everyday practice by the topic-capped
ingest (`--topic` keyword filter, per-chamber caps, resumable batches), so case-law
questions are answered from the local hybrid search before the rate-limited live service.
To populate it in a new environment, follow the ingestion commands in
[Architecture](docs/ARCHITECTURE.md#running-locally).

Maintain the dated calculator tables in `locales/tr`. Fee and severance results require a table
covering the requested period. Interest calculations report the covered days and identify any
part of the request outside the table.

The API supports Anthropic and OpenAI-compatible chat-completions providers. For Open WebUI,
an administrator can set **Model settings** to a base URL ending in `/api` such as
`http://localhost:8080/api`, a key with chat-completions access, and the instance's model IDs.
Only administrators can view or edit the shared configuration. The form opens with the
effective model IDs, including the answer writer and the models routed through OpenRouter on Folonto.
The chat composer shows the model behind each response preset and lets all users choose a preset
for their request.
The settings API stores the key encrypted and exposes only whether it is configured. Headless
settings are in `.env`. Set the input and output rates for a metered compatible provider that
does not return a cost. Daily and monthly limits use a spend ledger that survives chat deletion.
When OpenRouter supplies a smaller affordable token limit, the app can retry before streaming.
The default writer can use the existing main model on the same route when needed. Set
`WRITE_ROUTE` to an OpenRouter model ID to change the writer and `WRITE_FALLBACK_ROUTE` to
explicitly select its alternate for a credit-budget rejection. Other
credit or credential failures show a provider availability message. Short questions reserve
fewer output tokens during analysis. If the writer is unavailable after a calculation runs,
the app still shows and saves the computed result with its evidence.

New answers show a source chip when the cited passage matches the stored original. For
OpenAI-compatible writers, the passage must also appear in the supplied excerpt. Missing or
unmatched citations and uncertain support appear in a compact notice below the complete answer.
Open **Ayrıntıları göster** to read the reasons and select any numbered chip to inspect its source.
When the decision model is configured, the app checks cited claims against those specific sources.
Previous chats display their original citations with a legacy verification label.

## Change your password

Open **Parola değiştir** from your name at the bottom of the sidebar. Enter your current
password and confirm a new password of 8 to 256 characters. The browser you use to save the
change stays signed in. Other sessions for the same account expire.

## Account administration

Administrators open **Yönetim paneli** from their name at the bottom of the sidebar. It
lists each account's daily, monthly and lifetime model spend in USD. Edit either limit in
the account row and save. A blank daily limit uses `DAILY_USER_BUDGET_USD` (3 USD by default).
A blank monthly limit allows unlimited monthly spend, subject to the daily limit. A zero limit
blocks new model operations. The API checks recorded spend before starting new work, so a
request already started can finish after reaching the limit. Periods roll over at midnight UTC
and on the first day of the month in UTC. Choose **Yönetici** or **Kullanıcı** in a row and
save to change the role. At least one administrator must remain.

Under **Yeni kullanıcı daveti**, enter the recipient's email address and choose
**Davet kodu oluştur**. Copy the displayed code and share it privately with the recipient.
They enter it with the same email address on the registration screen. The admin panel keeps
the code and shows whether it is active, used or expired. Registration marks it used, and
unused codes expire 24 hours after creation. Reissue unused codes from before version 0.9.0,
as those records have neither a recoverable code nor an issuance timestamp.

## Calendar and reminders

Open **Takvim → Kayıt ekle**, or select a day and choose **Bu güne ekle**.
Create a hearing, meeting, personal reminder or general event with an optional case, time,
location or meeting link, and notes. For example, choose **Hatırlatıcı**, enter
“Avukat Deniz’i ara”, pick Tuesday and set the alert for the start time. For an all-day
entry, the alert uses 09:00 as its reference. Dates, times and alerts use Europe/Istanbul.
An alert appears across the signed-in app within about 30 seconds while the tab is active,
or when the app is reopened. Dismiss an alert to hide it across devices, or complete the
entry to remove it from pending reminders.

Use **Dava süresi** to save a case deadline directly from the calendar. Enter the date
or use the notice calculator. Case deadlines remain available in the case's deadline
panel. Case-linked events appear on both the calendar and the case page. Deleting a case
keeps its events in your personal calendar. The month view shows official holidays and
the judicial recess. Use the list for a cross-month view and filter by type, case, text
or completion. Calendar questions in chat use the saved records for the open case, or
your calendar when the chat is outside a case.

Open a saved event and choose **ICS indir** to import a copy with its scheduled alarm
into a calendar app that supports iCalendar. The file includes the event's title,
location and notes. The external app controls notification delivery for imported events.

For local upgrades to 0.8.0, run `make setup` and `make migrate` before restarting the API
and rebuilding the frontend.

## Folonto production

Run `sudo bash deploy/release.sh` from the production checkout on the Oracle VM.
After the release passes its health and readiness checks, the script removes unused
older application images and keeps the previous healthy API and web images for rollback.
The [deployment runbook](docs/DEPLOYMENT.md) covers setup, cleanup and rollback.

## Mobile and tablet use

Below 1024 CSS pixels at the default text size, open the navigation drawer from the top bar
to reach chats, cases, the calendar, files and account settings. The message composer stays
above the on-screen keyboard. Swipe across wide tables and code blocks inside a chat, or
across the formatting toolbar in the petition editor on a narrow screen.

In the compact calendar, select a day to read and edit its entries below the month grid.
File actions are available from each item's menu in both list and grid views. Administrators
can create and copy an invitation from the account menu on mobile.

## Calculations and document updates in chat

Ask for a calculation in the existing chat. A hypothetical severance or notice question
can use a stated tenure and gross pay, with the assumed dismissal date shown in the calculation. During a model outage, a clearly
stated monthly tenure, gross pay in TL and hypothetical dismissal can still produce the existing statutory calculation. Attach the relevant files or open the chat in a
case file. The assistant can read document locations, look up statutes and judgments, and
build a calculation using arithmetic, dates, conditions and multiple results. The saved
calculation keeps the inputs, quoted passages, applicable date, reasoning, operations and
result. The source panel opens the material behind each step. If a material fact or rule
cannot be verified, the answer identifies the item that remains open.

You can ask for one line, a table in chat, or an editable Excel workbook. A format change can
reuse the saved calculation. Supply a correction or a replacement document in the same chat
to run a new revision and see which inputs and results changed. For a correction limited to a numeric input, the app verifies the replacement and reuses the approved rules, dates and operations. State which document is authoritative when two files disagree. When you ask to update a Word
file, the assistant can replace a verified amount at an exact location and save a separate
copy in **My files**. Previous answers and their exports remain available in chat history.

Paper scans need a readable text layer for this workflow. Word edits currently target amounts
in the document body, within a single text run. Excel exports contain formulas and the cited source excerpts for the saved plan.
Local changes within Excel are separate from the app's verified revision. Bring changed inputs
back to the chat to verify and record a new revision.

The same local legislation and decision indexes support this workflow. For synthetic or
public-material development, an optional `BRAVE_SEARCH_API_KEY` adds web discovery when the
indexes do not cover a rule. Outbound web queries are built from public legal terms. A result
becomes evidence only after the official document is retrieved and its passage is checked.
Protected mode keeps live source requests off and uses the local indexes.

## Production

[legal.folonto.com](https://legal.folonto.com) runs on the existing Oracle ARM VM. A dedicated
Cloudflare Tunnel sends HTTPS traffic to its loopback proxy. The UI and API share an origin,
with the API under `/api`. Postgres with pgvector runs on the private Compose network. The API
encrypts uploaded files and generated exports before storing them in a private S3 bucket in
Frankfurt. Postgres holds file metadata, extracted text and application records.

See the [deployment runbook](docs/DEPLOYMENT.md) for build, migration, corpus and verification
commands. The live deployment uses the OpenRouter routing from local development. Use
synthetic or public material with that configuration.

## Client data

Use `DATA_MODE=protected` for real client material. Protected mode encrypts original and
generated file payloads, pins inference to an operator-configured endpoint, and uses local
legal indexes for case research. Users continue to read and download their complete content.
`make api-protected` starts the configured API with request access logging disabled. Use
[the privacy and recovery runbook](docs/PRIVACY.md) to migrate existing files, secure
Postgres and temporary files, and test an encrypted backup restore before opening access.

See `NOTICE` for third-party data and code attributions.
