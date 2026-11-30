# Local changelog

## 0.19.6 · 2026-11-30

- The configured answer model now returns either a complete general explanation or a route in one bounded call. Old glossary replies and new explanations remain available as conversation context. Deploy with the regular release script.

## 0.19.5 · 2026-11-30

- The chat uses the Turkish law abbreviation list and the bundled law glossary before model routing. Deploy with the regular release script. Verify both TBK phrasings and a question about an individual article.

## 0.19.4 · 2026-11-30

- Clarification replies are matched against the choices in the saved preceding answer. Deploy with the regular release script. Existing chats require no schema or corpus changes.

## 0.19.3 · 2026-11-30

- The existing corpus supports this release. Deploy with the regular release script and verify the six local provisions and the new supplemental time budget using the EİDS benchmark.
- Bump the research cache key so older evidence selections are not reused. No schema or corpus change is required if the regulation was indexed for 0.19.2.

## 0.19.2 · 2026-11-30

- Rebuild using the normal release script, then index the added regulation with `python -m legal_api.corpus.statutes --regulations 24645` in the production API Compose environment. Verify `R24645` articles 14, 15, and 20. Existing research cache keys are refreshed and no schema migration is required.
- The golden answer rubric includes a synthetic exclusive-agency and EİDS dispute.
- Saved message timings and final stream events use the same generation clock. The answer trace separates candidate search, screening, issue coverage, and reference recovery.

## 0.19.1 · 2026-11-30

- Chat completion requests preserve image attachments as multipart user content. Text-only requests retain their existing format.
- Rebuild with the normal release script. Existing stored photos can be attached again. No schema or corpus changes are required.

## 0.19.0 · 2026-11-30

- Migration `d8cf49ba6a42` creates the public title directory and its sync checkpoints. The release script runs the initial sync while the current API keeps serving.
- Interrupted crawls resume at the last committed page or Gazette issue. The API refreshes both sources daily when public source access is enabled. Exact and near-title lookups have separate query plans.
- Bedesten records with invalid optional dates keep their title and identifier. A resumed crawl retains previously fetched pages.
- Gazette first-publication citations stay outside the consolidated article index. Questions citing a first publication are researched again on the next turn.

## 0.18.0 · 2026-11-29

- Rebuild the API and web with the normal release script. This release requires no database migration or corpus rebuild.
- The updated research cache key makes the first request for a previously cached question recompute its sources.
- See `docs/QUALITY-BASELINE.md` for the before-and-after evaluation. Case-law ranking and the fallback have offline coverage.

## 0.17.0 · 2026-11-29

- Run the retrieval regression against the dedicated local corpus with the cached e5 model. See `docs/QUALITY-BASELINE.md` for setup and passage review.
- The test writes its passage report under gitignored `services/api/var/regression/` and skips measurement when a populated, embedded corpus is unavailable.
- This release changes tests, fixtures, documentation and version metadata. The production release step is skipped.

## 0.16.0 · 2026-11-29

- A DATABASE MIGRATION IS REQUIRED: the release script runs `alembic upgrade head` itself and creates the new `answer_runs` table (revision `b9d4f2a6c8e1`). No other schema or corpus change is needed.
- THERE WILL BE A RESTART during the release. Answers in flight at that moment stop where they are: the run row is flushed and marked, and after the restart the chat shows the answer as cut short with a one-click "send the question again" — nothing is lost. A run that had produced no answer text yet is started again by the startup sweep on its own (the research cache makes that nearly free).
- Verify without spending model credits:
  the table exists — `sudo docker exec legal-folonto-db-1 psql -U legal -d legal -c "\d answer_runs"`;
  the startup sweep ran — `sudo docker logs legal-folonto-api-1 --tail 50` shows the `startup sweep: ...` line;
  no run is left `running` after a restart — with the site unused, `sudo docker compose -f deploy/compose.yml --env-file deploy/.env restart api`, then check `health`/`ready` and
  `sudo docker exec legal-folonto-db-1 psql -U legal -d legal -t -c "select status, count(*) from answer_runs group by status;"` (a `running` row may exist only while an answer is being written).
- Live behaviour to check by hand (costs model credits): ask a question and reload mid-answer — the answer continues from where it was; switch chats and come back — the same; stop the answer explicitly — it stops and the question disappears. Database growth is bounded: two run rows per chat, terminal rows dropped after a day.

## 0.15.0 · 2026-11-29

- No database migration is required: regulations are ordinary `statute_articles` rows, stored under registry keys with an "R" prefix (`R8182`). No new tables or columns.
- The corpus must be extended with the regulations: the release readiness check gates on the 60 core laws only, so the release itself is quick — after it, run the regulation sync once in the background (measured about 35 minutes on the VM's ARM cores, most of it the local embedding; it waits out the official service's rate-limit cooldown once per instrument):
  `sudo docker compose --env-file deploy/.env -f deploy/compose.yml run -d --name regulation-sync api python -m legal_api.corpus.statutes --regulations` then follow `sudo docker logs -f regulation-sync`; expect about 33 `indexed` lines (`FAILED` lines are instruments the official text of which did not split into proper articles — they stay with the live fallback).
  A regulation whose consolidated text does not split into proper articles is printed as `FAILED` and skipped; the others continue.
- Every statute corpus sync empties the research cache (`research_cache`), so the first question on each previously cached topic is researched again (`"cache": "miss"` in the trace) — expected after this sync.
- Verify without spending model credits:
  `sudo docker exec legal-folonto-db-1 psql -U legal -d legal -t -c "select count(distinct law_number), count(*) from statute_articles where law_number like 'R%';"`
  and check `GET /api/ready` (200; `indexed_regulations` reports the count). Ask for example "avukatlık asgari ücret tarifesiyle vekalet ücreti hesabı" or "arabuluculukta ilk oturuma katılmama sonucu" — the relevant regulation articles should appear among the sources without the live recovery.

## 0.14.0 · 2026-11-29

- A DATABASE MIGRATION IS REQUIRED: the release script runs `alembic upgrade head` itself and creates the new `research_cache` table (revision `c4e7a2b9d1f5`). No other schema or corpus change is needed.
- Verify after the release: `curl -fsS https://legal.folonto.com/api/health` answers `{"status":"ok"}` and `/api/ready` is 200. Check the table without spending model credits:
  `sudo docker exec legal-folonto-db-1 psql -U legal -d legal -t -c "select pg_size_pretty(pg_total_relation_size('research_cache')), count(*), coalesce(sum(hits),0) from research_cache;"`
- Verify behaviour by asking an independent question twice in separate chats: the second answer's trace (`messages.meta.answer.trace`) shows `"cache": "miss"` for the first and `"cache": "hit"` for the second, and its sources are the same authorities. The first answer after a statute corpus sync also shows `"cache": "miss"` (the sync empties the table). No OpenRouter credit is needed for the table check itself; the first live two-question check costs one understand + one research + two writes.

## 0.13.0 · 2026-11-29

- Rebuild the API and web client. No database migration is required; the corpus tables and their indexes (HNSW on embeddings, GIN on full text) are unchanged.
- The decision archive is loaded on the VM as a separate background job, not by the release: copy the two yargitay parquet shards of the public dataset to `/opt/legal-folonto/var/corpus/raw/yargitay/`, then run the ingest and the embedding as one-off compose tasks (see docs/DEPLOYMENT.md, "Decision archive"). Measured on the VM: the ingest of 52,123 decisions took about 50 minutes; the VM's ARM cores embed at only ~3 chunks/s (about a day for 272k chunks), so the embeddings were computed on the development machine (~75 chunks/s) and loaded into Postgres with `COPY` through a staging table. Both jobs log progress, are safe to stop, and resume by re-running the same command (already-present decisions and chunks are skipped).
- Monitoring: `sudo docker logs -f caselaw-ingest` and `sudo docker logs -f caselaw-embed` print per-batch progress ("N selected, M new decisions" / "N/M chunks, rate/s, ~min left"). The API stays live throughout.
- Verify with questions that used to miss the local archive, for example "Yargıtay konut kirasında tahliye davasını hangi şartta kabul ediyor?" or a traffic-damage compensation question; relevant Yargıtay passages should now appear among the sources without the live service.

## 0.12.0 · 2026-11-28

- Rebuild the API and web client after updating. No database migration is required, but the statute index must be extended: the release readiness check fails until the new core laws are indexed and runs the sync itself (about ten minutes on the VM; the sync waits out the official service's rate-limit cooldown once). To run it manually: `uv run --locked python -m legal_api.corpus.statutes` from `services/api`.
- Verify a question from a newly indexed area (for example a traffic-law or data-protection question) is answered with local sources, and that repeating it is faster than the first time.

## 0.11.3 · 2026-11-28

- Rebuild the API and web client to load the article selection prompt. The release uses the existing database schema. Verify open-ended questions against two different regulations and a comparative follow-up that cites the previous and current provisions.

## 0.11.2 · 2026-11-28

- Rebuild the API and web client to load the new source discovery prompt. No database migration is required. Verify a descriptive legal question and a named regulation with no article number. Verify that an irrelevant provision of a correctly identified regulation is rejected. Also verify that a file can still be reviewed when no legislation is retrieved.
- The release script identifies the active service images for rollback even when Compose has a one-off task running.

## 0.11.1 · 2026-11-28

- Rebuild the API and web client. Verify a newly retrieved regulation opens at the official address and displays its title and article in the citation.

## 0.11.0 · 2026-11-28

- Rebuild the API and web client and restart both to load the updated Turkish prompts. The release uses the existing database schema and local statute index.
- Verify an unindexed provision and a missing issue against the official source, a follow-up that asks for the rationale, and the response when the live service is unavailable. Protected mode keeps statute discovery local.
- Run `uv run --locked python -m legal_api.evaluation.golden --only ID` from `services/api` with the migrated database and configured models. An evaluation that misses the selected criteria exits nonzero.

## 0.10.0 · 2026-11-27

- Apply Alembic revision a3282fd12b90 and rebuild the API and web client to enable problem reporting.

- Use `sudo bash deploy/release.sh` on the Oracle VM for production builds. Run it with `--cleanup-only` to verify the serving release and clean up older images without building. Local application setup is unchanged.

## 0.9.10 · 2026-11-27

- Rebuild the API and web images. The API image installs DejaVu and renders a Turkish PDF at build time. Existing saved drafts can be downloaded without resubmitting a question.

## 0.9.9 · 2026-11-27

- Restart the API and rebuild the web client. No database migration is required. Test with a split decision and verify that the precedent label follows the majority while the source viewer still shows the complete text. Repeat with a different payment fact and check that it stays outside the direct results.

## 0.9.8 · 2026-11-27

- Restart the API and rebuild the web client. No database migration is required. Verify the configured production model can process a legal prompt and produce a precedent plan before testing the saved chat output. Confirm a previously indexed public decision is available when the live decision source is throttled.

## 0.9.7 · 2026-11-27

- Run `make setup`, restart the API and rebuild the web client. No database migration is required.
- Ask for a petition and a precedent search using a synthetic case. Verify that a different procedural outcome or payment fact is marked as a related decision and that a search with no verified direct match says so explicitly.
- Compare the `research_stages_s` saved in the answer trace with `timings.total_s` and `timings.first_delta_s`. The statute and case-law durations can overlap.

## 0.9.6 · 2026-11-27

- Run `make setup`, restart the API and rebuild the web client. No database migration is required.
- Ask a general legal question such as `Ev sahibim beni evden hangi şartlarda çıkarabilir`. Check streamed text, the saved answer and its citations. A slow citation support check should open a review notice while preserving the answer.

## 0.9.5 · 2026-11-27

- Run `make setup`, restart the API and rebuild the web client. No database migration is required.
- Check a new out-of-scope request, a legal follow-up and a request near midnight Istanbul time. View responses with and without sources at desktop and mobile widths.

## 0.9.4 · 2026-11-27

- Update and restart the API. Test a new and a previously saved `Nasılsın?` turn. This release needs no database migration or web rebuild.

## 0.9.3 · 2026-11-27

- Rebuild and reload the web client. Open citation details at desktop and phone widths and check that a numbered source opens. This release needs only a web rebuild.


## 0.9.2 · 2026-11-27

- Run `make setup`, restart the API and reload the rebuilt web client. No database migration is required.
- Check `timings.first_delta_s` and `timings.total_s` on chat final events to compare response latency. A cold local search uses cached embedding weights when available. Direct replies and indexed article lookups do not load the embedding model.

## 0.9.1 · 2026-11-27

- Rebuild the web client and check chat alignment on desktop and mobile. Click or tab into
  the message box to check its focus border. This update requires no database migration.

## 0.9.0 · 2026-11-27

- Run `make setup` and `make migrate` before restarting the API and rebuilding the web app. The migration adds invite history, account budget overrides and the saved writer model.
- Reissue any unused invitation made before this release. Its original code and creation time were unavailable in storage.
- Keep the same `SECRET_KEY` across restarts to retain access to encrypted invite codes and saved model credentials.

## 0.8.1 · 2026-11-27

- Rebuild the web client for the mobile layout update. Upgrading from 0.8.0 uses the existing database schema.

## 0.8.0 · 2026-11-27

- Run `make setup` and `make migrate` before restarting the API and rebuilding the web client. The migration adds the invitation table.
- For an existing installation, issue new codes under **Yönetim paneli → Yeni kullanıcı daveti**. Clear any leftover `INVITE_CODE` from the environment.

## 0.7.0 · 2026-11-27

- Run `make setup` and `make migrate`, then restart the API and rebuild the web app. The migration adds `calendar_events` and preserves existing case deadlines.
- For Folonto production, migrate with the updated API image before recreating the API and web containers. Follow the [deployment runbook](docs/DEPLOYMENT.md).
- Smoke-test a personal reminder and a case-linked hearing in both calendar views. Verify that an alert becomes visible while signed in, dismissal persists, and rescheduling arms the reminder again.
- Reminders use Europe/Istanbul time. In-app alerts appear when the app is open or reopened. An exported ICS file is a snapshot and the destination calendar handles its alarms.

## 0.6.0 · 2026-11-27

- Run the database migration before starting the updated API. Existing sessions remain valid until the user changes their password or the session expires.

## 0.5.0 · 2026-11-27

- Rebuild the web app and API for the administrator panel. The panel reads the existing model spend ledger and roles. No database migration is required.

## 0.4.0 · 2026-11-27

- Use the Oracle VM Compose runbook to deploy, migrate Postgres and index the core statutes. Configure a private S3 bucket and a separate document key for new production uploads and exports.

## 0.3.3 · 2026-11-26

- Set the writer and optional credit-budget fallback in `.env` with `WRITE_ROUTE` and `WRITE_FALLBACK_ROUTE`. Restart the API after changing either setting.

## 0.3.2 · 2026-11-26

- No database migration is required. Restart the API to pick up the response-budget recovery and compact-question handling. Test a hypothetical dismissal with a stated tenure and gross pay, including when model analysis or writing is unavailable.

## 0.3.1 · 2026-11-26

- Check input-only revisions by replacing a verified amount in chat and confirming that the original rule and the previous result remain viewable. No database migration is needed.

## 0.3.0 · 2026-11-26

- Refresh both installations with `make setup`. Calculation revisions use existing chat and file tables.
- Continue refreshing the local corpus for case work. Development deployments can set `BRAVE_SEARCH_API_KEY` to discover official public sources.
- For a smoke test, calculate from a readable document, open its evidence, request a different output format, and add a replacement document to verify the new revision. The workbook can be recalculated in a compatible spreadsheet application.

## 0.2.0 · 2026-11-26

- Run `make migrate` before deploying. Stop API writes and run `uv run --locked python -m legal_api.files.encrypt` from `services/api` with the document key configured to seal existing files.
- Configure a reviewed private model endpoint, HTTPS, encrypted Postgres storage and an encrypted backup with tested recovery before using protected mode with client records.
- Use `make api-protected` after migration to start without logging request URLs.
- Keep the document key, the server secret and the backup recovery key in separate operator-controlled storage.
- Internal retrieval notes cannot generate a verified source chip.
- Interest stops at the last verified table date. Advance the coverage when publishing verified rate updates.

## 0.1.2 · 2026-11-26

- Compatible writers now emit a contiguous passage for each citation. The API strips provider tags from the live stream.
- Citation checks use the exact source excerpt sent to the writer and assess cited claims against the selected sources.
- Existing message content and evidence stay readable with a legacy verification label.

## 0.1.1 · 2026-11-26

- Run `make setup` to install the web and API lockfiles and `make migrate` to backfill recorded chat spend.
- Run `make corpus` to load or refresh the required core laws. Check `GET /ready` for missing laws.
- The Tiptap 3 upgrade preserves existing document JSON, formatting controls and citation nodes.
- ESLint now skips the generated `.next-prod` directory.
