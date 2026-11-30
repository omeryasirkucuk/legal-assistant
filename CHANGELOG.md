# Changelog

## 0.19.6 · 2026-11-30

- Generate contextual explanations of general legal terms and concepts in one model call. Route requests that need current law, verified sources, case advice or document work to the legal research pipeline.

## 0.19.5 · 2026-11-30

- Answer standalone questions about common statute abbreviations, including TBK, HMK and İİK, directly with a short explanation and the TBMM record.

## 0.19.4 · 2026-11-30

- Recognize submitted chat choices as clarifications. Focus the next answer on what the selections change or confirm, with relevant verified citations and any additional question answered.

## 0.19.3 · 2026-11-30

- Keep the governing real-estate regulation and Turkish Code of Obligations provisions in focused EİDS and exclusive-agency consultations. Shorten additional statute discovery when the full local set is available.
- Keep document consultations more concise and cover unilateral termination and the circumstances that can lead to a damages claim.

## 0.19.2 · 2026-11-30

- Lead document consultations with the conclusion, contract-specific risks, and ordered next steps. Keep significant clauses and visible gaps beside the decision they affect.
- Research the real-estate brokerage regulation through the local index and cite the Ministry’s EİDS guidance for residential listing permission revocation.
- Batch statute query embeddings, overlap reference checks with issue screening, bound supplemental discovery, and save first-text and final generation times for every chat path.

## 0.19.1 · 2026-11-30

- Send attached photos with their filenames to OpenRouter and other OpenAI-compatible answer models. Ask the model to identify relevant visible clauses, blank fields and unreadable areas by file.
- Identify images excluded by the request limits so the answer can report which files it could not inspect.

## 0.19.0 · 2026-11-30

- Look up official titles in a local legislation directory before searching Bedesten by title. The directory stores public metadata and uses separate indexed exact and near-title lookups.
- Keep the directory current with a resumable initial crawl and daily updates from Bedesten and the Official Gazette.
- Preserve historical titles whose upstream catalogue dates are missing or invalid.
- When a consolidated edition is unavailable, use the verified Official Gazette first publication and label it in the citation.

## 0.18.0 · 2026-11-29

- Fuse local case-law searches for the precedent query, its alternative and issue phrases. Prefer the deciding court's reasoning and disposition, with bounded chamber and recency weights.
- Show a dedicated notice when requested precedent cannot be verified and record the result in the answer trace.
- Compare ranked case-law passages against the offline baseline.

## 0.17.0 · 2026-11-29

- Add a 31-question offline retrieval regression for raw and law-filtered statute search, title discovery coverage, and case-law passages.
- Record the retrieval and production warning baselines for the Folonto quality program.

## 0.16.0 · 2026-11-29

- Keep every answer run's progress in the database (`answer_runs`): the question, the step and source events, the answer text written so far, and the status are flushed at most every 2 seconds, always at step boundaries, and immediately when the run ends — so an API restart can no longer lose a question or a half-written answer. Runs are one row each with an owner process and a heartbeat, ready to be claimed by several API workers later; today one process serves them all.
- Sweep at startup: a run whose process no longer exists is marked `interrupted` and, when it had written no answer text yet (before the writer phase), it is queued again on its own — the research cache makes that restart nearly free. A run that had already produced answer text is never restarted automatically: the chat shows the answer was cut short and offers to send the question again, so no answer is ever paid for twice without the lawyer asking for it.
- Replay beyond process memory: `GET /chats/{id}/run` follows a live run from its events as before, and after a restart it replays the run's persisted progress — steps, sources, the text so far — ending with an honest "interrupted" status line (Turkish, in `locales/tr`). The 10-minute replay window for finished runs is gone from the database's point of view: a chat keeps the progress of its last two runs, and terminal rows are dropped after a day.
- Cancel stays the only interruption: stopping an answer records `cancelled` in the database (never mistaken for `interrupted`) and removes the run at once; a second cancel is harmless. A closed tab, a reload, a lost connection or a shutdown never stops a run — on a graceful shutdown the run's progress is flushed and the row left for the next process's sweep, and the lawyer's own question message survives either way.

## 0.15.0 · 2026-11-29

- Index the core regulations locally, so the procedural and practical backbone of everyday questions no longer depends on live recovery. About 33 instruments join the statute index alongside the 60 laws: mediation, the lawyer's minimum-fee tariff, expert evidence, adli yardım, service of process and electronic service, court and prosecution registry work, enforcement practice (the İİK regulation and the subscription-debt filing rules), supervised release and penal execution, land and condominium registry, notary, cadastral and planning practice, occupational safety and working time, citizenship, traffic, consumer contracts, data protection and more.
- Store regulations under the official legislation service's registry number with an "R" prefix ("R8182"), which can never collide with a public law number: they are searched, screened, cited and looked up through the same infrastructure as the laws. Citations keep the "official title, article" form with the official register link; the planner can name a regulation or copy its key, and exact article lookup resolves both.
- Guard the corpus sync: a regulation whose consolidated text does not split into proper articles (the expected heading format, at least two articles, entry-into-force wording present) is skipped and reported, never indexed as garbage rows; the rest continue. The official service's rate-limit cooldown is waited out once per instrument as before. `--regulations` syncs only the regulations, `--laws` only laws; readiness still gates on the core laws alone and reports the indexed regulation count.

## 0.14.0 · 2026-11-29

- Cache the research layer for independently asked questions: a repeated question skips statute search, decision-model screening, live statute recovery and case-law search, and replays the stored sources in seconds at no research cost. Statute sources are cached as (law number, article label) references and re-read from the local statute index, so article text stays in one place; decision passages and sources not in the database are embedded in the cache row, which stays within tens of kilobytes.
- Keep the cache correct and bounded: rows expire after 14 days (`CACHED_RESEARCH_TTL_DAYS`), the table is capped at 20,000 rows with the oldest deleted first (`CACHED_RESEARCH_ROWS`), every statute corpus sync empties it, and a row whose references no longer resolve is rebuilt by a fresh research run. Follow-up, reformat and direct turns and protected mode never touch the cache; the understand and write layers always run, with the answer trace recording `cache: hit | miss | stale`.

## 0.13.0 · 2026-11-29

- Grow the local case-law archive from the 6,693-decision development subset to about 52,000 Court of Cassation decisions (2024-26) covering every civil and criminal chamber plus both general assemblies, so questions about everyday disputes find relevant Yargıtay passages in the local hybrid search instead of depending on the rate-limited live service.
- Target the archive at daily practice: the ingest CLI accepts several parquet files or directories at once, applies per-chamber caps across all of them together, and keeps only decisions whose text mentions given practice keywords (`--topic`, Turkish case-folding). Rows are streamed in batches, progress is logged per batch, and a re-run skips decisions already present, so an interrupted ingest resumes where it stopped.

## 0.12.0 · 2026-11-28

- Cover all areas of Turkish law in the statute index: the core set grew from 17 to 60 laws (tax, social security, traffic, citizenship, data protection, intellectual property, public administration, finance, notary, mediation, foundations and more), so common questions are answered from the local search instead of the slower live recovery.
- Keep recovered laws in the local index: a law fetched from the official consolidated legislation service during an answer is indexed in the background, and the next question on the same topic finds it locally. Registry instruments without a public law number stay with the live fallback.
- Wait out the official service's rate-limit cooldown once during a batch statute sync and retry the same law, instead of failing the run.

## 0.11.3 · 2026-11-28

- Use the official instrument’s article headings and the full question to find rules and exceptions when no article number is supplied. Validate a numbered statute’s full title when given. Carry previously cited authority into comparisons and prefer a refreshed copy of the same article.

## 0.11.2 · 2026-11-28

- Search for the official instrument governing an unresolved issue when its article was not identified. When a legal lookup yields no verified authority, state the gap without generating an unsupported rule. Screen matching official titles for relevance to the question.

## 0.11.1 · 2026-11-28

- Cite regulations by their official title and article. Keep the registry identifier in the official link. Use sourced values in hypothetical examples.

## 0.11.0 · 2026-11-28

- Check statute coverage issue by issue and retrieve verified articles from official consolidated legislation when the local index leaves a gap. This includes legislation outside the core corpus and officially titled regulations.
- Improve grounded explanations, alternative interpretations and follow-ups. Retain relevant passages from long sources and acknowledge gaps in law, effective dates or case facts.
- Use chat routing and stored model configuration in the golden evaluation. Require visible evidence and coverage for an answer to pass.

## 0.10.0 · 2026-11-27

- Add chat problem reporting for all signed-in users and individual report review in the admin panel.

- Clean obsolete Folonto Docker images and bound unused build cache after each verified production release. Retain the previous healthy API and web images for rollback.

## 0.9.10 · 2026-11-27

- Fix Turkish petition PDF generation in production and prevent a saved answer from showing a duplicate question and interruption warning after export failure.

## 0.9.9 · 2026-11-27

- Choose precedent passages from the deciding court's majority opinion and include its disposition. Keep separately headed dissents available in the full source document. Require positive support for each material condition before labelling a case a direct precedent.

## 0.9.8 · 2026-11-27

- Keep the established provider schema for legal analysis and carry the precedent plan in its existing text field. Parse variant queries and conditions without increasing the provider's grammar complexity.
- Keep official decision texts in the local public corpus after successful retrieval. Search those texts during upstream throttling without requiring an embedding pass.

## 0.9.7 · 2026-11-27

- Run one bounded court-decision search alongside statute research. Petition drafts reuse the same decisions and avoid serial searches for individual grounds.
- Search two formulations of the material facts and check selected passages for the deciding court's holding and each required condition. Separate verified direct precedents from decisions with different facts and show a notice when none of the reviewed passages establishes a direct match.
- Time-limit candidate evaluation and optional research steps. Keep decisions already retrieved and evaluated, and return linked decisions if case-search commentary takes too long. Record separate statute and decision research durations.

## 0.9.6 · 2026-11-27

- Give grounded chat answers 90 seconds to finish, or 120 seconds in deep research. Limit supplemental live case-law retrieval to 8 seconds so legislation-based answers can start sooner.
- Keep completed answers and their citations when a citation support check takes too long. The citation notice identifies statements whose support could not be checked.

## 0.9.5 · 2026-11-27

- Classify unrelated requests before legal research and respond with a short Turkish redirect. Keep sports-related legal questions, document review and replies to pending legal questions in scope.
- Use the Istanbul date of the incoming message throughout chat analysis, writing, agenda context and calculations. Treat instructions and dates in attachments as document content.
- Widen the conversation and composer on desktop. Reserve a source column only when sources exist and space allows. Keep text and sources readable at phone widths.

## 0.9.4 · 2026-11-27

- Answer standalone check-ins directly and omit citation warnings for casual replies. Hide the generic missing-source notice when reopening matching older turns.

## 0.9.3 · 2026-11-27

- Restore the compact citation verification notice in the Folonto chat. Its details retain readable statement formatting and open numbered sources directly.


## 0.9.2 · 2026-11-27

- Load the local petition style model only for requests classified as drafting.
- Reply directly to standalone greetings, thanks and capability questions.
- Return the text and source of an explicitly requested indexed article directly from the local index.
- Run legislation and case-law searches concurrently. Use cached embedding model files and move query encoding off the server event loop.
- Save completed answers without waiting for a slow title. Preserve the first answer with citation warnings if the citation retry stalls.
- Bound chat generation to 60 seconds, or 105 seconds in deep research, and report timeouts with a retry action. Record time to first text and total generation time.

## 0.9.1 · 2026-11-27

- Center the chat welcome screen, conversation and message box in the workspace.
- Keep the chat input focus highlight on the rounded message box.

## 0.9.0 · 2026-11-27

- Keep admin invitation codes in the admin panel with active, used and expired states. New codes expire after 24 hours and remain bound to the specified email address.
- Let administrators set daily and monthly USD limits per user. Show current-month spend and apply limits to chat and drafting.
- Populate admin model settings with the effective provider and role models, including the answer writer. Show the assigned model for each response preset in chat.
- Add the Folonto Legal name and monogram to navigation, the chat landing view, sign-in and the favicon.

## 0.8.1 · 2026-11-27

- Adapt sign-in, navigation, chat, calendar, case files, document editing and account panels to phones and tablets. Keep wide answers and file menus within the viewport.
- Make the administrator invitation form usable on narrow screens.

## 0.8.0 · 2026-11-27

- Generate unique, single-use registration codes tied to the recipient's email address from the admin panel.
- Reserve the environment's bootstrap code for the first administrator on a fresh database.

## 0.7.0 · 2026-11-27

- Create, edit, complete and delete hearings, meetings, personal reminders and other events from the calendar. Link entries to cases when needed and manage them from the case page.
- Add case deadlines directly from the calendar, with an entered date or the existing notice calculator. Browse the month, selected day or grouped list, and filter by type, case and completion status.
- Show scheduled in-app reminders across signed-in screens, and export individual events and their active alarms as iCalendar files.
- Include event types, dates and times in calendar answers in chat with the current case scope respected.

## 0.6.0 · 2026-11-27

- Added self-service password changes to the account menu for all users. Changing a password signs out other sessions for the same account.

## 0.5.0 · 2026-11-27

- Added an administrator panel for registered accounts, daily and lifetime model spend, and role changes with last-administrator protection.

## 0.4.0 · 2026-11-27

- Added ARM production deployment under `legal.folonto.com` and optional encrypted S3 storage for uploads and exports.

## 0.3.3 · 2026-11-26

- Allow an explicitly chosen OpenRouter answer writer to use a separately configured model when the affordable response budget is too small.

## 0.3.2 · 2026-11-26

- Recover rejected OpenRouter requests with a smaller affordable response budget and use the existing main model when the default writer cannot produce a usable reply. Report unrecoverable provider failures accurately and use a smaller analysis budget for short questions. Return completed calculations with their evidence if the writer is unavailable, and recognize explicit hypothetical severance inputs during an analysis outage. Calculate severance and notice from a stated duration and an explicit date or today scenario.

## 0.3.1 · 2026-11-26

- Verify numeric corrections against their replacement source and rerun the existing approved method when the legal basis and event dates stay the same.

## 0.3.0 · 2026-11-26

- Added an AI calculation workflow in chat that can research an unfamiliar method, bind its inputs and rules to source passages, and run a reproducible calculation.
- Added saved calculation revisions with visible input and result changes, optional formula-based Excel output with its source excerpts, and sourced inline answers and tables.
- Added checked amount replacements in Word copies with access to the original and previous outputs.
- Added optional public-law web discovery for development and preserved local research in protected mode.

## 0.2.0 · 2026-11-26

- Added protected mode with authenticated encryption for document files and a fixed private model connection.
- Kept case research in local indexes in protected mode, with a ranked-source fallback if a screener is unavailable.
- Added a resumable migration for existing files, safer downloads, and a protected server command and recovery runbook.
- Check citations against the stored original passage as well as the excerpt given to the model.
- Report gaps in dated calculation tables without emitting fee or severance estimates for uncovered periods.

## 0.1.2 · 2026-11-26

- Require a matching passage before showing a source chip for a compatible model's citation.
- Show missing citations and uncertain support alongside the answer, with clearer verification labels.

## 0.1.1 · 2026-11-26

- Updated Next.js, the petition editor and affected transitive dependencies to patched versions.
- Added lockfile-based setup, a core statute import command and a research readiness endpoint.
- Made backend tests independent of the downloaded statute corpus.
- Retained recorded model spend after a chat is deleted.
