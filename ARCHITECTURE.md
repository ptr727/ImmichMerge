# ImmichMerge Architecture

ImmichMerge is a purpose-built, full-screen workbench for merging the people that Immich's face recognition over-splits.
This document is the reference for implementers.
Sections 1 to 3 record what was found and decided.
Sections 4 to 10 are the specification.
Section 11 is the phased work order.
Section 12 lists the facts an implementer must verify before relying on them.
Section 13 says what the README must cover.
Section 14 specifies the Orientation tab, which fixes mis-rotated photos before their faces are worked on.
Section 15 specifies the duplicate photo pairs the tool proposes and records answers on.

## 1. Context and Problem

A strict face recognition distance (a maximum distance of 0.3) splits one real person into many Immich "people".
  It avoids mixing two real people into one.
That choice only works if merging the splits is fast and safe.
Today it is neither.

- **Immich's merge view** lets a user select at most 5 people per merge.
  It hides most candidates and ranks by a single face per person.
  It gives no way to open or zoom the source photo.
- **immich-power-tools' merge dialog** shows at most 12 candidates and flickers between populated and empty as the threshold changes.
  It is a small modal on a large screen.
  It links to the person page but not to the photo.

The intended outcome is a dedicated web app for one job.
The user picks a person and sees every similar person at a chosen distance.
The user verifies each by looking at the actual face in its actual photo.
The user then merges hundreds of people in one action.

### A Large Test Library

The design is sized against a large test library with these measured facts.

| Fact | Value |
| --- | --- |
| Immich version | 4.0.0, tagged on 2026-12-18 |
| Live faces / embeddings | 349,421 / 349,406 |
| People | 147,691, one library owner |
| Named people | 284 |
| Unnamed people with exactly 1 face | 125,138 |
| Unnamed people with 2 to 9 faces | 21,160 |
| Named people with 1,000+ faces | 15, holding 101,631 faces |
| Largest person | 35,967 faces |
| Faces on no person (loose faces) | 1,615 |
| Recognition settings | maximum distance 0.3, minimum faces 2 (an earlier run at 1 created most single-face people) |
| Embedding | `vector(512)`, cosine distance, VectorChord `vchordrq` index |
| One-vector exact scan in Postgres | 1.2 s |

The tool must therefore handle an anchor person with tens of thousands of faces and a candidate pool of about 147,000 people.

### What Immich's Minimum Faces Settings Do to the Data

Two different settings share the name, and neither may change how this tool works.

- **Minimum recognized faces** (recognition setting `minFaces`) decides whether a face with too few neighbors becomes a person.
  At 1, every face becomes a person, so splits arrive as single-face people.
  At 2 or more, such a face stays on no person, so splits arrive as loose faces.
  A library that has run at different values holds both.
- **Minimum faces** (per-user preference `people.minimumFaces`) only decides which unnamed people Immich's own pages show.

The same real-world split shows up as a small person or as a loose face, depending on a setting.
The user may change that setting at any time.
The tool treats both as candidates (section 5).
Large counts of small clusters are its normal case, not an edge case.

## 2. Research Findings

### Immich (read at tag v3.4.2)

- **The 5 limit is a client constant, not a server rule.**
  `MergeFaceSelector.svelte` refuses a sixth selection.
  The server's `POST /people/merge` takes `{ids: uuid[]}` with the first id as the target.
  It enforces only "at least two" and "no duplicates", and returns a per-id result list.
  The older `POST /people/{id}/merge` is deprecated since v3.2.1.
- **Most candidates are invisible in Immich's picker.**
  `GET /people` returns an unnamed person only if they have at least the user's `people.minimumFaces` preference.
  With a preference of 2, single-face people never appear.
- **Immich ranks by one face per person.**
  The `closestPersonId` ordering compares the two people's feature-face embeddings only, and returns no distance value.
- **No REST endpoint exposes embeddings or distances.**
  A tool that ranks by similarity must read `face_search` from the database, as power tools and the deduper already do.
- **No face-crop endpoint exists.**
  A client crops from the asset image using the bounding box from `GET /faces?id=<assetId>`.
  Asset image sizes are `thumbnail`, `preview`, `fullsize`, and `original`.
- **A merge is irreversible.**
  The server moves the faces, deletes the merged person, and offers no undo endpoint.
- **A detected face's box lives in the pixels of the preview detection read.**
  The `asset_face` row stores that preview's size as `imageWidth` and `imageHeight`.
  A preview has the EXIF orientation baked into its pixels and carries no Orientation tag, so a box needs no EXIF transpose.
- **A rotate edit leaves faces alone.**
  `PUT /assets/{id}/edits` neither moves nor deletes boxes and does not rerun detection.
  A face detected before the edit keeps its box in the unedited preview.
  At 3.4.2 a detection that runs after the edit reads the edited preview (`asset_file."isEdited"`) and stores its box there, unturned.
  Immich itself treats every box as pre-edit and turns it through the edit, so it shows such a box off the face.
  A library upgraded from 3.x can still hold such a face, which section 5 Images places by its stored size.
  A 90 degree edit turns the photo clockwise (`server/src/utils/transform.ts` at tag v3.4.2), and an asset holds at most one rotate edit.
  These findings come from a measurement maintained outside this repository and from reading the server code.
- **The `person` table has no id column.**
  It is keyed by `"personGroupId"` and `"ownerId"`.
- **Upstream contribution is closed to this work.**
  `CONTRIBUTING.md` asks contributors not to open LLM-generated pull requests.
  Related requests (discussions #3894, #18849, #17056, #10534) are open or closed without a plan to build this.

### Immich Configuration and Job Semantics

- **The config API.**
  `GET /admin/config` and `PUT /admin/config` (permissions `adminConfig.read` and `adminConfig.update`) exist in `v4.0.0-rc.0`.
  `GET /admin/config/defaults` exists too.
  `GET /config` returns the user-visible subset.
  `/system-config` is deprecated.
- **`GET /admin/config/fields`.**
  It gives each property's effective value and its source (default, database, or file).
- **`AdminConfigFacialRecognitionDto` fields:**
  `enabled`, `modelName`, `minScore` (0.1 to 1), `maxDistance` (0.1 to 2), and `minFaces` (1 or more).
- **Two separate minimum faces settings.**
  The per-user People-page threshold is the preference `people.minimumFaces`, read in `person.repository.ts`.
  It is separate from the recognition `minFaces`.
- **Job semantics, from `person.service.ts` at v3.4.2:**
  - Detection with `force=true` deletes every ML face and cleans up empty people.
  - Recognition with `force=true` ("Reset") unassigns every ML face and deletes people left empty, named ones included.
  - Recognition with `force=false` ("Missing") handles only faces on no person.
  - The nightly recognition run skips when no face was added since its last run.
  - Recognition filters matches with `minBirthDate`.
  - Recognition requires `visibility = Timeline` for core faces.
- **Job control.**
  `PUT /jobs/{name}` is the only endpoint that queues these runs, and it is deprecated.
  `GET /queues` (permission `queue.read`, on an admin's key) is the non-deprecated status read.

### Immich 4.0 (read at tag `v4.0.0-rc.0` and the draft release and migration posts, then checked against `v4.0.0`)

4.0.1 is the current release, and 4.0.0 and 4.0.1 are the supported ones.
4.0.0 final changes no API route or table the tool uses since the release candidate, and Tier 2 runs it (section 12).
4.0.1 changes neither, and changes how the machine-learning service reads color (section 12).

- **What this design touches is unchanged in the release candidate.**
  `asset-face.table.ts`, `face-search.table.ts`, `person.table.ts`, and `person-group.table.ts` are byte-identical to 3.4.2.
  The `/people` and `/faces` routes are the same, and `POST /people/merge` is present.
  The person, face, asset, user, and API-key permission names are identical.
- **The database moves to PostgreSQL 19 and VectorChord 1.5.0** (from 14 and 0.4.3).
  The changelog lists "memory-efficient vector indexing", so the index layout and its tuning settings may change.
- **Deprecated items are being removed** (#33591), without a list.
  The deprecated `POST /people/{id}/merge` still exists in rc.0 but is treated as gone.
- **`PersonResponseDto.name` and `thumbnailPath` become nullable**, returning `null` from v5.
- **Form-body parsing is off by default**, so every write must send `Content-Type: application/json`.
- **`AssetMediaSize` drops `original`** in favor of `GET /assets/{id}/original`.
- **List endpoints move to keyset cursor pagination** (#32458), and which endpoints is not stated.
- **Face detection now runs on edited previews** (#33778), and person thumbnails follow editor rotation (#33270).
  A detection on 4.0 stores its box in the pre-edit space.
  A face a 3.x detection stored in an edited space survives an upgrade, and section 5 Images places it by its stored size.
- **Nothing in 4.0 improves merging.**
  There is no limit change, no bulk merge, no face review, and no supported integration path for third-party tools.
  The team says it will slow development after 4.0.

These findings lead to the compatibility rules in section 5.

### immich-power-tools (v0.26.0, AGPL-3.0)

- **The flicker is in the code.**
  `PersonMergeDropdown.tsx` refetches on every threshold keystroke with no debounce and no request cancellation.
  It replaces the grid with a loader on each change, and a second effect refetches whenever the result is empty.
- **The 12 are not the best 12.**
  `similar-faces.ts` ends in `.limit(12)` with no `ORDER BY`, compares only one face of the source person, and applies the named/nameless filter after the limit.
- **Merges go out in batches of 5** through a proxy to the Immich merge endpoint.
- **Large feature PRs stall.**
  A four-part face-review stack (#309 to #312) has had no review since mid-2026.
  Small fix PRs merge in days to weeks.

### Existing Tools Surveyed

| Tool | Closest strength | Why it does not meet the need |
| --- | --- | --- |
| `alarazr/immich-face-workbench` (MIT, 2 stars) | Similar groups from averaged embeddings, bulk merge, audit log | Needs Docker socket access, no login, no container image, no full-photo zoom, one day of commits |
| `SerkanBe/immich-people-workbench` (AGPL-3.0, 2 stars) | Photo context, queued changes with explicit sync | Naming-focused, with no distance-based candidate search found |
| `pabera/immich-face-fix` (11 stars) | Full photo with boxes, undo | Fixes faces between one chosen pair, with no candidate discovery |
| power tools PRs #309 to #312 and issue #360 branch | Face crops, lightbox, range select | Unmerged, unreviewed |

Nobody has shipped the workflow this plan describes.
Ideas worth borrowing are the audit log and backup discipline of Face Workbench, and the photo-context view of People Workbench.

## 3. Decisions

- **Name and license.**
  The project is ImmichMerge, MIT licensed.
  The Python package is `immich_merge`, and the environment prefix is `IMMICHMERGE_`.
  It was named ImmichPeopleMerge through version 0.2, and was renamed because it is to merge duplicate photos as well as people.
  The `peoplemerge_ro` database role in the setup steps keeps its name, since existing deployments have already created it.
- **Custom purpose-built app**, not a power tools rework and not an Immich pull request.
- **Generic and shareable.**
  The repository serves any Immich user.
  Deployment specifics belong to each deployer.
- **Python 3.15.**
- **Base image `python:3.15-slim` (Debian).**
  The numpy, psycopg-binary, and Pillow manylinux wheels exist for both architectures, so arm64 compiles nothing under emulation.
  glibc's allocator suits a single process holding a 700 MB numpy matrix.
  Alpine was rejected because it is musl-based and its wheel coverage is riskier.
- **Every published image is for amd64 and arm64.**
  That includes develop images and their `X.Y.Z-g<sha>` prerelease tags. A smoke-test image is amd64 only.
  The shared build workflow chooses the platforms.
  The build stages are a Node frontend stage on the build platform, a Python builder stage, and a `rotation-model` stage for the model files.
  A slim final stage takes from all three.
  A `uv` stage only names the uv image, and the builder stage copies the program from it.
- **The Dockerfile sets the toolchain versions.**
  Dependabot's Docker updates rewrite only the Dockerfile, so its uv version, Python image, and Node major are the ones that count.
  They read only the images its `FROM` lines name, so uv has a stage of its own.
  uv also stays out of the update group of the other images.
  So an upgrade of Python or Node that has to wait does not hold it back.
  `frontend/e2e/run.sh` reads the uv version from the Dockerfile.
  It repeats the Python image, and the frontend test workflow repeats the Node major.
  `.python-version`, the `requires-python` floor, and the workflows' `python-versions` repeat the Python minor, the line the tests run on.
  `tests/test_image_build.py` fails when a copy disagrees with the Dockerfile.
- **Settings and state live in `/config`.**
  `settings.json` holds the tool's settings and is applied live.
  `state.db` (SQLite) holds the journal and audit tables.
  The image cache is a separate disposable volume.
- **Secrets stay file-based.**
- **Version 1 is the merge core.**
  Unnamed duplicate groups and removing wrong faces are future features (section 10).
  Undo of a merge came later (Undo Flow).
  Persistent "not this person" came later too (section 7, Behavior Rules).
- **Loose-face assignment is in version 1**, so the tool works the same at any minimum faces setting.
- **Sign-in is optional, admin only, and off by default** (#299).
  It decides who may use the tool and nothing else, so everyone signed in shares the one configured key, face store, and settings.
  Per-user data, OAuth, and a stored session were left out to keep it small (section 10).
- **Live visual inspection is a hard requirement.**
  A CLI plus a static review page was rejected for lacking it.
- **Immich's minimum faces settings affect only Immich's own workflow.**
  The tool's workflow is the same at any value, and it is optimized for large cluster counts.
- **A Face Settings explorer is part of version 1.**
  It is read-write but gated.
  A write needs an admin key with `adminConfig.update`, an in-app toggle that is on, and a config that is not file-managed.
  It also needs an Immich version in the tested range, as every write does.
  Each write is diffed, re-read before the write, verified after (the re-read shows exactly the changes asked for), and journaled.
- **A job or a setting Immich lets an API call start or set is offered where it makes sense, and deep-linked otherwise.**
  This replaced the earlier rule that the tool explains and deep-links jobs but never starts one (decided 2026-12-11, #123).
  Each such call is a write and is gated like every other write.
  Its gates are the version gate, dry run where it applies, the key permission it needs, and a journal entry.
  Where the key lacks the permission a call needs, the tool shows the deep link instead.
  The version gate and dry run act on such a call as they do on every other write.
  The one job the tool starts is face detection again on assets it fixed, through `POST /assets/jobs` (section 14).
  Library-wide jobs stay deep-linked from the Face Settings explorer, since their "Reset" runs delete people and the deprecated `PUT /jobs/{name}` is their only start endpoint.
- **Development and first trials run against a disposable copy of a real Immich**, never a live library.
  Real merges are enabled only after a dry-run trial.
- **The README describes how to configure Immich** for this workflow, including a strict recognition distance (section 13).
- **Testing covers both** a corpus that can live in git and a tester's real, unmerged library (section 8).

## 4. Version 1 Scope

### Goals

1. **Every candidate is reachable.**
   There is no fixed cap.
   Single-face people and faces on no person are both included, so the result does not depend on Immich's minimum faces settings.
2. **The view is stable.**
   Changing the distance never empties, reloads, or reorders the grid unexpectedly.
3. **The layout uses the screen.**
   It is designed for 2560x1440 and usable down to 1280x720.
4. **Verify before merging.**
   The user sees a face crop, a side-by-side with the anchor's nearest face, and the source photo.
   The photo viewer gives zoom and pan up to the original resolution, or the largest picture Immich can give a browser.
5. **Bulk merge.**
   Hundreds of people merge in one confirmed action, with progress, per-chunk verification, and a failure report.
6. **Safe by construction.**
   Database access is read-only, writes go only through the Immich API, a dry-run mode exists, and every merge is recorded.
7. **A Face Settings explorer.**
   It shows every ML face option, explains what each does to existing data, and says what to run after a change (section 6).
8. **An Orientation tab.**
   It finds photos stored the wrong way up and fixes them with a gated rotate edit that can be undone exactly.
   It then detects their faces again (section 14).

### Non-Goals

- Starting library-wide detection or recognition jobs (section 3).
- Merging without a human decision.
- Mobile or touch layouts.
- Multi-user and shared-people semantics beyond the key owner's own people.
- The future features in section 10.

### Order of Work

The tool is a pipeline of separate steps, and the pipeline page shows them in order (section 16).
Orientation comes first, then duplicate photos, then people.
A turned photo has its faces detected again, and a duplicate is easier to judge upright.
Trashing a duplicate drops its faces, which shrinks the people work.
The order is guidance, so no step is locked until an earlier one is ready.

## 5. Architecture

One container, one process.

- **Backend:** Python 3.15, FastAPI with uvicorn, psycopg 3, numpy, httpx, Pillow, and pydantic.
  The vector math is exact and trivial in numpy.
- **Frontend:** Vite, React, TypeScript, and Tailwind.
  TanStack Virtual draws the grid, and a superseded request is cancelled with an `AbortController`.
  The frontend is built to static files that the backend serves.
  A file under `/assets` with a hash in its name is cached for a year, as `immutable`.
  The page and every other static file carry `Cache-Control: no-cache`.
  A missing asset answers 404, never the page.
  The page keeps the first `tool.version` that its `GET /api/status` poll answers.
  While a later answer names another version, the header offers a reload, and the page never reloads itself.
  A page not signed in since it was loaded was told no version, so an upgrade before its sign-in shows no notice.
- **State:** a SQLite database and a settings file in `/config`, plus a bounded image cache in `/cache`.

### Modules

| Module | Status | Responsibility |
| --- | --- | --- |
| `config` | exists | Environment and secret files, `Settings` model, and `SettingsStore` with live reload |
| `state` | exists | SQLite `state.db`: its schema-versioned migrations and every read and write of its rows. A user's rows are reached through a `UserState`, which names their owner |
| `export` | exists | The export of one user's answers as one JSON document (Export) |
| `replay` | exists | The plan of requests that brings this library towards another library's export (Replay) |
| `key_owner` | exists | `KeyOwner`, the Immich user of the configured API key, looked up once per process and remembered in `state.db`. The face store, the Orientation tab's reads, the CLIP scan's reads, and the app's `UserState` share one |
| `fingerprint` | exists | The stable hash a write's confirmation compares: the settings write's over the config read, and the Orientation tab's over an asset's edit list (section 14) |
| `immich_schema` | exists | The only module containing SQL. Names every table and column read, checks on request that each exists, and reports counts. It also holds the face, count, assignment, people, and person-faces queries that `postgres_source` runs, all scoped to one owner. The Orientation tab's image, edit, and face count reads live there too, scoped the same way. The CLIP detector's `smart_search` count, training sample, model-check sample, and stage-1 reads live there as well (section 14). The schema check and `postgres_source` both read through the read-only session it opens. |
| `immich_client` | exists | REST client: server version, current user, signing a user in and out, key permissions, admin config, user preferences, and queues. It also makes the writes of a merge and an undo, `merge_people`, `reassign_face`, `create_person`, `update_person`, and `delete_person`, and reads `asset_image` with a streaming variant. It also holds the Orientation tab's calls: an asset's edits read, replaced, and cleared, the face detection request, and smart search. A second client there calls Immich's machine-learning service for the CLIP detector, with no key (section 14, CLIP Detector). Each id it puts in a path is checked where it enters. `merge` checks a merge's ids as UUIDs. An asset route serves only an asset of the face store, the orientation queue, or a duplicate pair. |
| `api` | exists | FastAPI routes: `/healthz`, `/api/status`, `/api/pipeline`, `/api/settings`, the `/api/face-settings` routes, the workbench routes, the merge routes, and the `/img` routes (HTTP API below). It installs the sign-in gate where sign-in is on. It serves the built frontend after them. It builds what belongs to the server and the one `UserContext`. The server's part is the environment, the tool settings, the `RunManager`, the face crop cache, and the admin key's reads |
| `user_context` | exists | `UserContext`, everything the app holds for one user. That is the `UserState`, the workbench, the proposals reader, and the merge, undo, and move managers. It is also the Orientation queue, the CLIP scan, the duplicate search, the photo analysis, and the scan schedule. It also holds what these do with the user's key or reads, and starts and stops their threads as the app's lifespan. A route reaches it through the `CurrentUser` dependency. The status, the tool settings, the face settings, the active run, the key grant, and the session routes do not. `tests/test_api_contract.py` lists each such route under `/api` and `/img`. The status and the face settings read the configured key themselves, the latter for its user's own People preferences |
| `sign_in` | exists | The optional sign-in (Security below): the sessions and accepted API keys held in memory, the `/api/session` routes, and the middleware. That refuses every other `/api` and `/img` request without a credential |
| `key_grant` | exists | Adds missing permissions to the configured API key through a sign-in of the account that owns it (Security below) |
| `immich_api` | exists | `ImmichApi`, the client surface the app uses, and one read with a client that is closed after it |
| `api_models` | exists | The answers of the supported routes, their version, and how a route declares them (Scripts below) |
| `pipeline` | exists | Pure functions that turn already-read inputs into the pipeline document: the setup checks, the job queues, and the six steps (section 16) |
| `face_settings` | exists | The Face Settings explorer (section 6): the covered settings and their text, the document the page shows, and the gated batch write |
| `face_store` | exists | Embeddings in memory as one L2-normalized float32 matrix (N x D, with D taken from the data and 512 in Immich today). The matrix is indexed by face id, with per-face asset id, person id, and box alongside. A `FaceSource` protocol has a `FixtureSource` for tests and the Postgres source below, so most tests need no database. The store adopts a float32 C-contiguous matrix as it is, with spare rows after the used ones. New faces are appended into the spare rows, and vanished faces are swap-removed. The last used row moves into the gap across every per-row array. |
| `postgres_source` | exists | `PostgresSource(url, owner)`, where the owner is a UUID or a resolver that runs inside the load, the production `FaceSource`. It holds the binary `COPY` reader and the preallocated matrix the faces land in, and it runs the queries in `immich_schema` over a read-only session. It also holds the protocol of the stored embedding reads, whose production class is in `orientation`. |
| `candidates` | exists | The candidate engine (below) |
| `outliers` | exists | The ranking of one person's faces by how unlike the rest each is, and the nearest face of another named person (Outlier Faces below) |
| `undo` | exists | The undo of a live merge (Undo Flow). `read_earlier` folds the merge's earlier undo rows into what they left, and `resolve_lost` finds a person whose create was never answered. `classify` reads a merge's journal entry, and what those runs left, against Immich as it is now. `UndoRun` is the journal-first run that recreates each person that is gone and moves its faces back. It also releases loose faces through a holding person, whose create and delete `HoldingRun` holds, and restores the anchor. `UndoManager` checks and journals one. `DryRunUndoExecutor` is its dry-run executor, and the live one is the `ImmichClient` that `merge` names |
| `moves` | exists | A move of faces to another person or to none, and its undo (Moving Faces below), as run kinds of `merge`'s machinery and journal. `classify_move_undo` reads a move's journal entry against Immich as it is now. `MoveRun` and `MoveUndoRun` are the runs, and `MoveManager` checks and journals both. A move that unassigns faces uses the holding person of `undo`'s `HoldingRun` |
| `merge` | exists | The run machinery every run kind shares (section 14, Apply). `Run` is a run on a background thread with Stop and its state document. `JournaledRun` adds the in-flight, unsent, and settled ids that a run journals before each write. It also holds the one face-group sender, the verified move of faces between two people, and the cover write. `RunKind` says how a kind's journal rows read and how the startup sweep closes them. `RunManager` holds one run of any kind at a time, the run reads, and the startup sweep. There is one for the server, and a run read answers only for the owner it is asked for. Work that is not a run, such as the face detection request, can hold its slot too. The merge flow is built on it. Its `MergeExecutor` protocol is satisfied by `ImmichClient` for a live run and by `DryRunExecutor` for a dry one. Its `UndoExecutor` protocol holds the writes of an undo, and `LiveExecutor` combines the two for the environment's one `live_executor` factory. `MergeEnvironment.gate` decides a run's mode from the settings, the key, and the version, for a merge and an undo alike. `MergeManager` validates and classifies a merge, and `MergeRun` is the journal-first merge run, with chunking and verification |
| `workbench` | exists | The face store, its source, the candidate engine, and the outlier ranking behind one lock. It holds the load state and the reads the API serializes: people, a person's faces, an asset's faces, and candidate search. Every re-read of assignments also brings the face set up to date. |
| `media` | exists | Face crops cut from Immich previews and the disk cache that holds them. Also the error for bytes that are not a picture |
| `duplicate_engines` | exists | Pure image code that judges whether two pictures are copies, behind a `PairEngine` protocol, and the category of an answered pair (section 15) |
| `keeper_rules` | exists | Pure code that chooses which copy of a duplicate group to keep, by ordered criteria, with the reason for the choice (section 15) |
| `duplicates` | exists | The search for likely duplicate pairs with its background thread, and the queue, answers, and export (section 15) |
| `duplicates_api` | exists | The `/api/duplicates` router, which `api` includes (section 15) |
| `photo_analysis` | exists | The background run that stores small features of each photo's preview (section 15, Analysis) |
| `analysis_api` | exists | The `/api/analysis` router, which `api` includes (section 15) |
| `orientation` | exists | The Orientation tab's suspect queue, its sources, its listing with the status reads, and its owner-scoped database reads. Also the apply and undo runs over asset edits, as run kinds of `merge`'s machinery and journal, and readiness (section 14) |
| `orientation_runs` | planned | The face phase's detection request (section 14) |
| `clip_detector` | exists | The CLIP detector's numpy core (section 14): the classifier and its training, the angle choice, and the image turning |
| `rotation_model` | exists | The ready-made rotation model: its input, its answer, and the confidence a turn is proposed above (section 14, Rotation Model) |
| `rotation_scan` | exists | The rotation model's scan (section 14, Rotation Model): its order, and what it stores |
| `background_scan` | exists | The lifecycle the CLIP scan, the rotation scan, and the photo analysis share. It holds one background thread at a time, its stop flag, its run mark, and its state document. It also says how a failure ends the scan, and when each run started and ended. It also holds a scan's Immich image call, the limit of skips in a row, and the stop wait. The duplicate search uses these too |
| `clip_scan` | exists | The CLIP scan (section 14): the model and reference checks, training, and the two stages |
| `orientation_schedule` | exists | The scheduled suspect scans: the background thread, the busy check, each tick's steps, and the search watermark (section 14) |
| `orientation_api` | exists | The `/api/orientation` router, which `api` includes. It holds the suspect, unpair, apply, undo, change, schedule, CLIP, and rotation scan routes (section 14) |

The synthetic corpus generator and its photo renderer are test code, in `tests/synthetic.py` and `tests/synthetic_images.py`.
They sit outside the package, so the image never holds them.

The frontend lives in `frontend/` and holds the workbench, people browser, inspector, lightbox, merge dialog, the Status and Settings pages, and the sign-in form.

### Configuration and State

Process configuration comes from environment variables.
`load_environment` never raises for a missing value.
An empty or unset `IMMICHMERGE_PORT` means 8080. Any other value must be a port from 1 to 65535, or startup stops with an error naming the variable.
The container health check probes the port `load_environment` returns.

| Variable | Meaning | Default |
| --- | --- | --- |
| `IMMICH_URL` | Internal Immich base URL | unset |
| `IMMICH_EXTERNAL_URL` | Browser-facing Immich URL for deep links | unset |
| `IMMICH_API_KEY` or `IMMICH_API_KEY_FILE` | Key for people, faces, merge, and images | unset |
| `IMMICH_ADMIN_API_KEY` or `IMMICH_ADMIN_API_KEY_FILE` | Optional admin key for settings reads and writes | unset |
| `DATABASE_URL` or `DATABASE_URL_FILE` | Read-only Postgres URL | unset |
| `IMMICHMERGE_CONFIG_DIR` | Directory for `settings.json` and `state.db` | `/config` |
| `IMMICHMERGE_CACHE_DIR` | Image cache directory | `/cache` |
| `IMMICHMERGE_PORT` | Listen port | `8080` |
| `IMMICHMERGE_SIGN_IN` | `true` lets only an Immich admin use the tool (section 5, Security). Any other value leaves sign-in off | unset |
| `IMMICHMERGE_STATIC_DIR` | Built frontend files | `/app/static` |
| `IMMICHMERGE_ROTATION_MODEL` | Path of the rotation model file, which the image sets (section 14, Rotation Model) | unset |
| `IMMICHMERGE_ALLOW_UNTESTED_VERSION` | `true` lifts the untested-version gate on every write to Immich, merges and settings changes alike (section 5, Compatibility Rules item 6). Any other value leaves it on | unset |
| `IMMICHMERGE_SCAN_INTERVAL` | Hours between the Orientation tab's scheduled suspect scans, a whole number from 0 to 168, where 0 turns the schedule off (section 14, Suspects). An empty or unset value means 6. Any value that is not a whole number from 0 to 168 stops startup with an error naming the variable | `6` |
| `IMMICHMERGE_ML_URL` | Immich machine-learning service URL for the CLIP detector, replacing the `machineLearning.urls` list it otherwise reads (section 14, CLIP Detector) | unset |

A secret read from `NAME_FILE` wins over `NAME`.
The `Environment` representation reports only whether each secret is set.
The file form is the documented one.

`settings.json` holds the tool's own settings, validated by pydantic.
It is created with defaults when absent and written atomically.
The Settings page edits every field except `schema_version`, through `PUT /api/settings`, which validates, writes atomically, and audits the change. No environment variable sets any of them.
It is applied live, with no restart, whether changed from the UI or by a hand edit detected through the file's mtime.
A run reads `dry_run` and `merge_chunk_size` once, when it starts.
A change affects only runs that start after it, so none is refused while a run is active.
An unreadable file keeps the last good settings.

| Field | Type and default | Meaning |
| --- | --- | --- |
| `schema_version` | integer, `1` | Version of the settings file layout |
| `default_distance_cap` | float above 0 and at most 1, `0.6` | Initial distance cap for a candidate search |
| `merge_chunk_size` | integer, 1 or more, `50` | People per merge call |
| `dry_run` | boolean, `true` | Simulates merges instead of sending them |
| `theme` | `dark`, `light`, or `system`, `dark` | UI theme |
| `allow_immich_config_writes` | boolean, `false` | The in-app toggle that gates Immich settings writes |

`state.db` is SQLite with a `schema_version` table and numbered migrations.
Each migration runs in one transaction with its version row.
The transaction takes the write lock before it reads the version, so two processes that start at once apply each migration once.
A process waits 5 seconds for the lock and otherwise fails to start, with no migration left half applied.
A current `state.db` opens without the write lock.
A `state.db` whose schema version is above the newest migration was written by a newer release, and the tool refuses to start on it.
It prints both versions and what to do, exits with status 1, and leaves the file as it is.
A newer schema can take an older release's write and store nothing, with no error.
Migration 1 creates three tables, and migration 2 adds `mode`, `finished_at`, and `results_json` to `merge_journal`.
Migration 3 adds `kind` to `merge_journal` and the Orientation tab's three tables (section 14, State and Routes).
Migrations 4 to 6 belong to the Orientation tab too (section 14, State and Routes).
Migration 7 adds the `dismissals` table.
Migration 9 adds the Orientation tab's `accepted_turns` table (section 14, State and Routes), and an index on `dismissals` for the candidate's side of a pair.
Migration 10 adds `acceptances` to `accepted_turns` (section 14, State and Routes).
Migration 11 adds the `decisions` table (Decision Record below) and `detector_json` to `orientation_suspects`.
Migration 12 takes the merges, undos, and dismissals made before it into `decisions`, and adds an index on its candidate.
Migration 13 takes the duplicate answers made before it into `decisions`.
Migration 14 adds the `confirmations` table (Outlier Faces below).
Migration 15 gives every user's row an owner, `owner_id`, the Immich user's id (Owners below).
It adds the column to `merge_journal`, `asset_edit_changes`, `immich_job_requests`, `decisions`, and `clip_classifiers`.
It rebuilds `dismissals`, `confirmations`, and the tables of sections 14 and 15 whose key two users could share, with `owner_id` first in that key.
It adds the `key_owners` table and an index on `decisions` by owner.
Every row made before it keeps its values and takes an empty owner.
Migration 16 adds the Orientation tab's `turn_opinions` table (section 14, State and Routes).
Migration 17 adds `rotation_marks`, the rotation scan's mark (section 14, Rotation Model).
Migration 18 adds `run_id` to `dismissals`, which names the face move that stored the pair and is null for one the user stored.
It fills in nothing for moves made before it.
Migration 19 adds `photo_features`, what the photo analysis found in each photo (section 15, Analysis).

| Table | Columns |
| --- | --- |
| `merge_journal` | `id`, `created_at`, `anchor_person_id`, `payload_json`, `outcome`, `mode`, `finished_at`, `results_json`, `kind`, `owner_id` |
| `immich_config_changes` | `id`, `created_at`, `path`, `before_json`, `after_json`, `outcome` |
| `settings_audit` | `id`, `created_at`, `before_json`, `after_json` |
| `dismissals` | `owner_id`, `id`, `created_at`, `anchor_person_id`, `candidate_kind`, `candidate_id`, `run_id` |
| `confirmations` | `owner_id`, `person_id`, `face_id`, `created_at` |
| `key_owners` | `key_sha256` (primary key), `owner_id`, `resolved_at` |

#### Owners

A row of `state.db` belongs either to one Immich user or to the server.
`immich_config_changes` and `settings_audit` are the server's.
`clip_checks` belongs to its classifier's owner.
Every other table but `key_owners` and `schema_version` holds users' rows, and every statement on one names `owner_id`.
A row id of another owner reads as an id that does not exist.
Cursors, counts, newest values, and watermarks are per owner.
The startup sweeps of open runs and pending job requests cover every owner's rows.
Each decision a sweep records takes the owner of its run's row.

The configured API key's user owns that key's rows.
`KeyOwner` looks the user up in Immich once per process, when a read of Immich's database first needs it.
The empty owner means a row of the configured key whose user is not known yet.
The first successful lookup does two things in one transaction.
It stores the key's SHA-256 with the user in `key_owners`, and gives the user every row with an empty owner.
Where the user already holds a row under the same key, the unclaimed row replaces it, since it is the newer one.
A failed transaction keeps nothing, and the next lookup tries again.

Scoping a read or write never calls Immich.
It takes the looked-up user, else the user `key_owners` holds for the key, else the empty owner.
So an earlier release's `state.db` works while Immich is down, and the owner is still known after a restart while Immich is down.
A key of another user reaches only that user's rows.
After a key change, the stored history reads as empty until the first successful lookup for the new key.
That lookup needs the database URL, the Immich URL, and a key that holds `user.read`.
With no key configured the owner is empty.
The key and its hash are never logged or answered.

A run, a CLIP scan, a duplicate search, a photo analysis, and a scheduled tick each keep the owner they started with.
Work that started with an empty owner follows its rows to the user when they are claimed.

#### Stored Pairs

A dismissal is a pair of Immich ids, kept as they were when the user dismissed the card.
A live face move that unassigns faces stores one too, for each face it is to send.
It stores it under the person the face leaves (Moving Faces below).
`candidate_kind` is `person` or `face`, and the owner, anchor, kind, and candidate are unique together.
A merge deletes its source people, and an undo recreates each deleted one with a new id.
Neither changes a stored pair.
A pair whose person or face no longer exists matches nothing and is kept.
A read never deletes a pair.
A person pair holds both ways, so it hides the second person under the first, and the first under the second.
A face pair is one-way, since a loose face is never an anchor.
Clearing a person pair deletes it in both orientations.
A dismissal is local state, so `dry_run`, the untested-version gate, and an active run do not apply to it.
Those decide whether a move is live, and so whether it stores one.

A confirmation is the answer that a face is the person it is on, stored by the person's and the face's Immich ids.
The pair is unique for its owner, and storing and clearing it are idempotent.
It has effect only while the face is on that person.
It stays when the face moves away, and counts again if the face returns.
A live face move is the exception, one that unassigns faces included: it deletes the confirmation of each face it sends (Moving Faces below).
A merge that deletes the person leaves the row, and nothing carries it to the anchor.
So the anchor's review shows that face again.
An undo recreates a deleted person with a new id, so the old row does not apply to it either.
Like a dismissal, it is local state.

### Decision Record

`decisions` in `state.db` is an append-only record of review decisions, so that a later detector, model, or threshold can be scored against real answers.
Nothing deletes a row, and nothing sends one anywhere or writes one to the log.
The one update is the claim of an unclaimed row, which sets its `owner_id` (Owners above).
`kind` is `turn` for a decision about turning a photo, and `person` for one about who a person or a face is.
It is `duplicate` for an answer on a pair of photos.

| Column | Meaning |
| --- | --- |
| `id` | The order of recording, never given twice |
| `owner_id` | Whose decision it is |
| `decided_at` | When it was decided, which for a row a migration took in is older than its order |
| `kind`, `action` | What was decided. Python types limit them rather than a CHECK, since SQLite cannot change one |
| `client` | `page`, `script`, `replay`, or `journal` for a row a migration took in, and null for an outcome |
| `bulk` | Whether the request named more than one photo, person, or face. Always for a bulk accept and what it drops, and for a clear of all dismissals. Null for an outcome |
| `mode`, `run_id` | For an outcome, a merge, a face move, or an undo of either, `live` or `dry_run` and the run's `merge_journal` row |
| `app_version` | The tool's version, null for a row taken in |
| `detail_json` | The fields below |

The actions of kind `turn`:

| Action | When | `detail` |
| --- | --- | --- |
| `accept` | A turn accepted, one by one or in bulk. A held turn accepted again adds one only where it is not the photo's last answer | The photo, `turn`, `edits`, `edits_fingerprint`, `proposed`, `opinions` |
| `take_back` | A turn removed, or a current one that a bulk accept drops and its request no longer names | `asset_id`, `turn` |
| `dismiss` | A suspect dismissed | The photo, `answer`, `edits`, `edits_fingerprint`, `proposed`, `opinions` |
| `restore` | A dismissed suspect returned to pending | `asset_id` |
| `flag` | A workbench flag, unless the same flag still stands | The photo, `edits`, `edits_fingerprint`, `proposed`, `opinions` |
| `applied`, `undone` | An apply's or an undo's outcome for one photo | `asset_id`, `change_id`, `undoes_change_id`, `before`, `after`, `outcome` |

The photo is `asset_id`, `sha1`, `exif_orientation`, `original_width`, and `original_height`.
`sha1` is the original file's, in lowercase hex, and null where Immich holds another hash, as for an external library's file.
The size is Immich's EXIF size, before the EXIF orientation.
The orientation is 1 to 8, and a missing tag is stored as 1, since both display alike.
It is null for another value and for a photo with no size.
`edits` is kept because a turn is relative to them.
`answer` is `upright`, the photo is already the right way up, or `unclear`, it has no clear way up.

`proposed` is `{source, turn, confidence, edits_fingerprint, detector}`, read from the suspect's row before the decision changes it.
It is null where the row has neither a proposed turn nor a detector.
`detector` is stored with the row, since retraining deletes a classifier.
For the CLIP detector it holds the classifier's id, model, Immich version, held-out accuracy, and stage 1 threshold.
For the duplicate scan it holds the name, and for a smart search the name and the prompt.
A prompt that is not one of the two built-in ones is stored as `custom`, since it can hold a person's name.
A row from before the migration has a detector only for a CLIP turn.

`opinions` lists what each picture detector says of the photo (Opinions, section 14), whether or not it proposed anything.
Each is `{turn, confidence, edits_fingerprint, detector}`, in the order of the detectors' names, and `detector` is what the opinion stores of it.
Only those judged against the record's `edits_fingerprint` are listed, so it is empty where there is none.
It is read in the decision's transaction, before the decision changes anything.
A record made before the field existed lacks the key.

A record is written in the same transaction as its decision, so neither exists without the other.
A decision that changes nothing adds none, and neither does an unpair or a turn the tool drops as out of date.
That includes a turn that is out of date when a bulk accept drops it, and one the request still names.
A photo the database read does not find is recorded with a null identity, `edits`, and fingerprint.
The photo is read from Immich's database just before that transaction, and a failed read refuses the decision with 502.
A write to Immich cannot share the transaction.
So the accept is recorded before the run and the outcome after the write, and the startup sweep records `interrupted`.
An accept with no `applied` record never reached Immich.
The last answer for a photo is the one that stands.

The migration takes in the applies and undos of the edit change journal, the accepted turns still waiting, and the dismissed suspects.
A taken-in accept's `proposed` is the CLIP detector's last check before it, which the user may not have been shown.
It is null where a change that landed since that check had cleared the proposal.
Such a row has no `sha1`, orientation, or size, and a dismissal no `answer`, `edits`, or time of its own.
A waiting accepted turn keeps its `edits_fingerprint`, and its `edits` are null.
A field such a row lacks is null or absent.

The actions of kind `person`, where the pair is `anchor_id`, `candidate_kind` (`person` or `face`), and `candidate_id`:

| Action | When | `detail` |
| --- | --- | --- |
| `merge` | A merge started, one record for each person and face it sends, a dry run included | The pair, `proposed` |
| `not_same` | A candidate dismissed, unless that is already the pair's last answer and still stored | The pair, `proposed` |
| `take_back` | A stored dismissal the user clears, one by one or all at once | The pair |
| `confirm` | A face confirmed as its person, unless it is stored and that is still the pair's last answer | The pair, `proposed` |
| `unconfirm` | A stored confirmation the user clears | The pair |
| `undo_merge` | An undo of a merge started, a resumed one included | `anchor_id`, `merge_id` |
| `move` | A face move started, one record for each face it sends, a dry run included | The pair, `target_id`, `target_created`, `proposed` |
| `unassign` | A face move that leaves its faces on no person started, one record for each face it sends, a dry run included | The pair, `proposed` |
| `undo_move` | An undo of a face move started, an unassigning one included | `anchor_id`, `move_id` |
| `ended` | The end of a merge, a face move, or an undo of either | `run_kind`, `outcome`, `not_landed` |

No record of this kind holds a name.
The pair of a confirmation has the person as `anchor_id`, `face` as `candidate_kind`, and the face as `candidate_id`.
Its `proposed` is `{own_distance, k, model, face, own_face, other}`, what the outlier ranking showed (Outlier Faces below).
`face` and `own_face`, the nearest of the person's other faces, hold the fields of `proposed.face` below.
`other` is `{person_id, distance, typical_distance, face}`, and null where there is no other named person.
`own_distance` is null and `own_face` too for a person with one face.
A confirmation whose evidence cannot be read is refused with 502, and nothing is stored.
A dismissal and a confirmation of one pair each count as another answer for the other.
A dismissal that a face move stores, or that its undo deletes, adds no `not_same` or `take_back` record, since `unassign` and `undo_move` say it.
One the user clears or dismisses again is recorded as any other.
A live `move` or `unassign` ends an earlier `confirm` of the same pair, so a reader of the record treats that answer as taken back.
A dry-run one, which its `mode` says, ends none.
A live move deletes the stored confirmation and adds no `unconfirm` record.
It does so for a face that a stopped or failed move never sent too, since the decision to move it stands.
The pair of a move has the person the face leaves as `anchor_id` and the face as `candidate_id`.
Its `target_id` is null where the move creates the person, which `target_created` says.
Its `proposed` is what `confirm` records, read before the first write.
The pair and the `proposed` of an `unassign` are those of a move, and it has no target fields.
A person pair is the same pair either way round.
`merge` and `not_same` record it the way the request gave it, and `take_back` the way the dismissal was stored.
Clearing a pair stored both ways records one `take_back`.
An id the merge does not attempt has no `merge` record, though it counts for `bulk`.

The `proposed` of a merge or a dismissal is `{distance, model, default_distance_cap, found_by, face, anchor_face, other}`.
`face` and `anchor_face` are the closest pair of faces and `distance` is theirs, whether or not it is within a cap.
`other` is `{person_id, distance, face}` for the nearest named person but the anchor and the candidate, warned about or not.
It is measured as the candidate's `also_close_to` is (Candidate Engine below), `face` is that person's face, and it holds no name.
It is null where there is no other named person, and a record made before the field existed lacks the key.
They are computed again for the chosen items alone, as a merge deletes the person they belong to.
Each holds `face_id`, the fields of its photo, its `box`, and the `image_width` and `image_height` the box is measured in.
`model` is the face model Immich is set to, null without an admin key or where Immich refuses it the config.
`default_distance_cap` is the tool's setting.
`found_by` is what the request said, `{source, cap}`, and null where it said nothing.
`source` is `candidates` or `groups`, and `cap` is the one the shown candidates came from.
The workbench sends its slider's value when the card is dismissed or the confirmation opens.
The Groups page sends the cap its group was found at.
`proposed` is null where the face store holds no face to compare, as for a dismissed id that is gone.

The `merge`, `move`, `unassign`, `undo_merge`, and `undo_move` records are written in the transaction that adds the run's journal row.
That is before the first write to Immich.
The evidence is read before that, and a read that fails refuses the merge, the move, or the dismissal with 502.
`ended` is written with the run's outcome, by the startup sweep for a run cut off by a restart.
`not_landed` lists `{id, kind, why, reason}` once for each person and face whose decision the run left undone, or cannot tell.
`why` is `failed`, `unverified` for a call whose result could not be read, `not_attempted`, `skipped`, `in_flight`, `unsent`, or `held`.
`held` is a face left on the holding person of an undo or of an unassigning move, unless the run knows that person is gone.
Where two apply, the first in this order stands, with `unverified` in the place of `failed`.
`reason` is the code the run gave for the item, such as `stopped` or `moved_since`, and null where it gave none.
The text of an error is not recorded here, as it can hold a name.
On a resumed undo, `moved_since` can also be a face that an earlier undo restored and that was moved again since.
A person is listed by the id it was merged under, also where the undo failed on the one it recreated.
A face that belonged to a merged person is listed by itself, as an undo moves each face back by itself.
An undo does not list what it skipped as `not_merged` or `already_restored`, since nothing was left to undo there.
The first is a person or face the merge did not take, and the second a person an earlier undo restored.
The anchor's name, hiding, and birth date, a cover, and the holding person itself are not listed.
So a `partial` run with an empty `not_landed` means that only such a step failed.
A `merge` record is the decision and `ended` the result.
So the decision stands where the run failed, and `ended` says which items did not follow.

Migration 12 takes in every merge and undo of the journal and every stored dismissal, with `proposed` null.
A dismissal cleared before it left nothing to take in.
A person pair stored both ways round is taken in once, as the earlier of the two.
A taken-in face has `candidate_asset_id` too, the photo the journal holds for it.
A run with no outcome gets no `ended` until the startup sweep closes it.

The actions of kind `duplicate` are the answers of the Duplicates page (section 15), `same`, `different`, and `skip`.
An answer unlike the pair's stored one adds a record, going back to an earlier answer included, and the stored answer given again adds none.
The `detail` of each is `{first, second, blind, proposed}`.
`first` and `second` are `{asset_id, sha1, width, height}`, with the size the pair was judged at.
An answer is about what the photos show and not how they are turned, so no EXIF orientation is kept.
`sha1` is read as above, and is null where the read does not find the photo.
`blind` is whether the answer was given before the page showed the engines' verdicts.
It is true for a first answer and for one that follows only skips, and false from the first change of a `same` or `different`.
`proposed` is `{source, clip_score, engine_key, verdicts}`, copied from the pair's row.
The last record for a pair is its answer that stands, and no answer is `bulk`, though it names two photos.
Migration 13 takes in each stored answer, with `sha1` null and `decided_at` the time it was last given.
The answers it had replaced are gone.
Verdicts that are not JSON are kept as their text.

### Export

`GET /api/export` answers one user's stored answers and decision record as one JSON document, with the photos, people, and faces they name.
It changes nothing, and `POST /api/replay/plan` reads the file back (Replay).
It is the attachment `immichmerge-export.json`, sent with `Cache-Control: no-store`.
It holds the names of people beside where their faces are, so it is private.
`format` is 1, `exported_at` is when it was made, and `app_version` is the tool's version.

| List | What it holds |
| --- | --- |
| `photos` | `{asset_id, sha1, exif_orientation, original_width, original_height, edits}` for every edited photo outside the trash. Also for every photo that `faces`, `dismissed_turns`, `accepted_turns`, or `duplicates` is about. Also for the subject of every `turn` or `duplicate` record. Also for every `candidate_asset_id` of a `person` record. `edits` is the photo's edit list now, in Immich's order, and empty for none. The other fields are those of the decision record |
| `people` | `{person_id, name, is_hidden, assembled}` for every named person, and each unnamed one that an answer or a `person` record names, or that a face they name is on |
| `faces` | `{face_id, asset_id, person_id, box, image_width, image_height, box_edited}` for every face of those people, and for each face that `not_same`, `confirmed`, or a `person` record names. `person_id` is null for a loose face |
| `not_same` | `{anchor_id, kind, id}` for every stored dismissal, those a face move stored included |
| `confirmed` | `{person_id, face_id}` for every stored confirmation |
| `unassigned` | `{person_id, face_id}` for every face you returned to unassigned from that person, where that still stands |
| `dismissed_turns` | `{asset_id, answer, proposed_turn, edits_fingerprint}` for every dismissed suspect. The last three come from the photo's last `dismiss` record, and each is null where that record lacks it |
| `accepted_turns` | `{asset_id, turn, edits_fingerprint}` for every accepted turn not yet applied |
| `duplicates` | `{first, second, answer}` for every answered pair |
| `opinions` | `{asset_id, turn, confidence, edits_fingerprint, detector}` for each opinion of the CLIP detector and the rotation model. Only for a photo with a `turn` record or a queue row, whether or not `photos` lists it (Opinions, section 14) |
| `decisions` | Every row that `GET /api/decisions` answers, over all its pages |

`opinions` is here since an opinion can be stored after the answer on its photo, where the decision record cannot hold it.
It covers only the photos that have a `turn` record or a queue row, so that the file stays small.
A queued photo nobody answered can have an opinion and no row in `photos`.
`rotation_mark` is `{revision, position, judged, above_threshold}` (section 14, Rotation Model).
`judged` counts the photos the model judged at or below that position, and `above_threshold` those of them above the threshold.
`rotation_mark` is null before the rotation scan has judged a photo of the rest or run to its end.
Both counts take in photos nobody answered, such as waiting ones, ones trashed since, and ones judged while edited.
So `above_threshold` is not the number to divide right finds by.
`scripts/rotation_score.py` scores the rotation model's opinions against the answers (Scoring the Rotation Model).

The lists but `decisions` are the current state, and `decisions` is the record.
The stored answers are read before the record.
Each answer is written in one transaction with its record, so an answer in the file has its record there too.

`proposed_turn` is the turn the detector proposed and the dismissal rejected, and not an answer as the `turn` of `accepted_turns` is.
It is also null where the record's `edits_fingerprint` and its proposal's are both known and differ, since that turn was never proposed for those edits.

The `person` records name a person by `anchor_id`, by `target_id`, or by `candidate_id` where `candidate_kind` is `person`.
They name a face by `candidate_id` where `candidate_kind` is `face`.
An id found only inside a record's `proposed`, or in the `not_landed` of an `ended` record, may have no row in the file.
Such an id can still be in Immich, so a missing row does not say that it is gone.
An unnamed person is listed to identify it, and being listed is no answer that its faces are right.
`assembled` says that you put faces on the person with the tool.
It is true where a live merge kept the person and its `ended` record shows an item that landed.
A merge does not count once an undo of it has started.
An item its `not_landed` lists did not land, whatever its `why`.
It is true too where a face that a live move sent is on the person now, unless an undo of that move started.
A face that is still on the person the move took it from does not count.
A live `unassign` of a face, unless an undo of it started, drops what earlier `move` records said of that face.
Whoever holds the face then got it from Immich's recognition or by hand, and a later `move` counts again.
The earlier records keep their word only where the unassign's `ended` record lists the face in `not_landed`.
The face must also still be on the person the unassign names as `anchor_id`, so one left on a holding person counts for none.

`unassigned` is read from the live `unassign` records, since a face on nobody was in most cases never on anyone.
A record stands unless an undo of its run started.
A later live `merge` or `move` of the face that no undo names is a newer answer, whether or not it landed.
The dismissal that the unassign stored must still be there, and the pair must not be confirmed since.
A face that is on the person now is left out, one that the unassign did not land included.
Recognition may have put it there or you by hand, and the file cannot tell, so a replay puts it on that person.
A face that recognition put on another person is listed, since it is still off the one you took it from.
An entry names the person by its id at the time, so one merged away since has no row in `people`.

An answer or a `person` record can name a face on a person nothing else names.
That person is listed too, with all its faces.
So every `person_id` in `faces` is in `people`.

A leftover holding person (Moving Faces) is no person of the file, unless it is `assembled` by a merge.
Its name would otherwise count as an answer, and a replay would build that person in the other library.
A face on it has a null `person_id`, and is listed only where something else in the file names it.

`box` is as Immich stores it, in a picture of `image_width` by `image_height`.
`box_edited` is true for a box in the edited preview's space, as `GET /api/assets/{id}/faces` answers it (Images).
The ids are the source library's, and are only labels inside the file.
A replay of the file must never look one up in the library it is replayed against.

The export has limits.

- It holds only the faces that Immich counts on its own pages and that have an embedding, so none of an archived or trashed photo.
- An edited photo in the trash is listed only where something else in the file is about it.
- A photo of an external library has no SHA-1.
- A person, face, or photo that Immich no longer has is left out, while the answer that names it stays.
  A missing row alone does not say that Immich no longer has it.

It answers 503 until the face store is ready, and 502 where a read of Immich's database fails.

### Scoring the Rotation Model

`scripts/rotation_score.py` reads one export and prints how the rotation model did against the answers in it.
It needs no running tool, and it prints totals only, with no id, name, or path of a photo.
The totals hold counts of one library, so they are for the person who runs it, and only their rates belong in a public place.
A CLIP opinion in the file is ignored.
These are its rules.

- **Truth.** It is the clockwise turn that makes the unedited picture upright, 0 included.
  It is read from answers alone, never from a photo's edits.
- **Answers.** An answer is an `accept`, or a `dismiss` whose `answer` is `upright` or `unclear`.
  A record whose `client` is `journal` is none.
  An `accept` whose `client` is `replay` is none, since a replay builds it from another library's edits and stored turns.
  A replayed `dismiss` is one, since it repeats an answer the user gave.
  A `bulk` accept is none until a live `applied` record whose `outcome` is `verified` follows it with no withdrawal between.
  That record's `after` must be the edits the accepted turn asks for, since an apply still running can land an older turn.
  An apply confirms the last accept before it, so any later accept or dismissal takes a `bulk` one's place.
- **Withdrawal.** A later `take_back`, `restore`, `flag`, or live `undone` that landed or may have withdraws every answer before it.
  The last answer not withdrawn stands.
- **No truth.** The standing answer gives one only where its `edits` is an empty list, and an `unclear` one gives none.
  A standing answer whose `edits` is null gives none either, since the edits were unknown when it was given.
  A photo without a truth is counted by its reason, never as upright.
  An accept that is none above, and a journal record, count as not answered one by one until a withdrawal.
- **Opinions.** The model's is read from the export's `opinions` alone, which is what `rotation_mark` counts.
  Only one against an empty edit list counts.
- **Sample.** It is the photos the rotation model judged under `rotation_mark.revision` at a position at or below the mark.
  Those with a truth are scored, whether or not anything else judged them.
- **Proposals.** The model proposes a turn other than 0 that is above its threshold.
- **By turn and confidence.** A table counts the proposals with a truth, and those that were right, for each proposed turn.
  `CUTOFFS` in the script names its confidence cutoffs, the first being the app's threshold, and a row takes its cutoff and above.
- **What is missed.** An answer exists mostly where something was proposed.
  So a sideways photo that nothing proposed is not counted as missed, and the script says so.
- **Cards to answer.** The suspect list's `compared` filter picks pending cards that both the model and CLIP have an opinion of.
  The script does not need it.
  The model's opinion is of the unedited picture, under the mark's revision, at or below its position.
  CLIP's opinion is of the unedited picture too.
  A card that shows any status but pending is left out, so the filter does not report what was answered.
  A card with an accepted turn that is not applied yet shows pending, so it stays listed.
  A pending card whose photo has edits now is left out, since a new answer would have no truth.
  The filter reads only the current opinions and no answer.
  So it omits an accepted card whose only unedited CLIP opinion is the one in its answer's record.
  It also omits a card accepted while unedited and edited by hand afterwards.

The file holds no opinion for a photo with neither a `turn` record nor a queue row.
So the photos above the threshold that no other reason explains are counted as having no answer.
The model's count of photos above the threshold with no answer given one by one takes in waiting cards.
It also takes in photos trashed since, judged while edited, or never queued.
The file cannot tell these apart, so that count need not reach 0.

### Replay

`POST /api/replay/plan` takes the export of one library and answers the requests that bring another towards its answers.
It reads only, and writes nothing to Immich or to `state.db`.
The body is `{export, export_keys?, import_keys?, matches?}`, with `export` the document of `GET /api/export`.
`export.format` must be 1, and `decisions` is not read and may be left out.
The export is the tool's own document, so it is checked for its format and for the lists that a plan reads, and no further.
A file that lacks one of those lists is refused with 422, which names it.
No id of the file is looked up in this library.

The caller sends the requests in order, to the existing routes, and waits for each run that a request with `run` true starts.
Then it asks for a new plan, until a plan holds no request.
A plan does not say what its requests leave behind, so whatever depends on them is left to the next plan.
A script sends `ImmichMerge-Client: replay` with them.

```json
{"format": 1,
 "requests": [{"step": "people", "path": "/api/merge", "body": {}, "run": true}],
 "waiting": 0,
 "matched": {"photos": 0, "faces": 0, "people": 0},
 "people": [{"person_id": "", "target_id": null, "faces": 0, "matched": 0, "extra": 0}],
 "matches": null,
 "unmatched": [{"kind": "face", "reason": "no_face", "ids": [[""]]}]}
```

`step` is `turns`, `people`, or `answers`, in that order.
`waiting` counts the faces and answers put off to a later plan.
`people` holds each answered person of the file, with the person here chosen for it.
`faces` counts its faces in the file and `matched` those found here.
`extra` counts the faces of the chosen person that are not among them.
They stay where they are, but for those the file lists in `unassigned`.
`matches` is null unless the body holds `matches: true`, and then names what of the file was found here as what.
Its `photos` holds `{file, here}` for each matched group, the ids of the file's photos and of the photos here.
Its `faces` holds `{face_id, here}` for each matched face of the file.
`here` holds `{face_id, person_id}` for each face here that it is, with the person it is on now, null for a loose one.
`unmatched` holds one entry for each kind and reason, and each item of `ids` holds the file's ids of one thing.
Every photo, face, person, and answer of the file is asked for, already so, waiting, or listed.

**Photos.** A photo's key is its SHA-1, or what `export_keys` or `import_keys` gives for it.
Each table maps the SHA-1 of one side to a key of the caller's choice, for a library whose files differ.
One key is for files that show the same picture, the same way up and uncropped, at any size.
Photos match where key and EXIF orientation are equal, and neither is missing.
Several photos of one side that match the same make one group.
The original size is not compared, since Immich 4.0 stores another size for some raw files than 3.x did.
Each side's boxes are scaled by its own size, so a match needs no equal size.
The orientation is compared, since another one can show the picture another way, and its boxes and turns with it.
A photo with no stored size has no known orientation, so it matches nothing.
On a cropped photo whose two stored sizes differ, a face near the far edge can fail to pair, and is then listed.
Only this key's photos outside the trash are found, and only by a SHA-1 of the file itself.

**Faces.** Boxes are compared in the unedited picture, each side scaled to 0..1 of it.
A box in the edited preview's space is mapped back through the photo's edits.
In each pair of photos, faces are matched one to one, best overlap first, at an intersection over union of 0.5 or more.
A face here that two faces of the file claim for two people is used for neither.

**Turns.** The wanted edits of a photo are the file's, with an accepted turn applied where its fingerprint matches them.
A photo of the file with no edits and no accepted turn asks for nothing.
A photo here that already shows the same picture asks for nothing either.
Without a crop, two edit lists show the same picture where they compose to the same turn and mirror.
A turn is asked for only of a photo with no edit, to a wanted list that composes to a plain quarter or half turn.
It takes a flag where the photo is not queued, then `POST /api/orientation/turns`, then one apply for all.
A plan never asks for a turn of a photo whose pair partner here it already asks to turn, going up by asset id here.
The file's photos of the one left out are listed as `cannot_turn`, as a later plan lists them once the turn landed.
A dismissal is asked for only where its answer is known and the photo here has the edits it was said of.
Those are also the edits the file's photo wants.
A photo that the file turned after dismissing it asks for the turn, and its dismissal is listed.
A dismissal of a turned picture waits while its photo is turned.
The tab then shows the photo fixed, so a later plan lists the dismissal as `cannot_turn`.

**People.** A person of the file is an answer where it has a name or is `assembled`.
Names are compared and sent without the space around them, and a name of space alone is none.
Its target is the person here that holds most of its matched faces.
A person with the answer's name is taken first, and each person here is the target of one answer only.
A target with another name leaves the answer listed, and nothing is asked for it.
Faces can be moved off a person here that is unnamed or has the answer's name.
They can also be moved off the target of another answer that has that answer's name.
Any other person is left alone, and the answer's faces on it are listed.
Every other person that holds some of the faces is merged into the target where all its faces are among them.
Otherwise those faces move to the target, at most 500 in one request.
Loose faces go with the merge.
A name and hiding go with the merge too, and hiding is asked only where the target is not hidden.
The faces of two or more answers can be all that a person holds, where it is no answer's target.
The largest of those parts then waits for the next plan.
An answer whose faces are all on people that other answers took moves them to a new person with its name.
One plan moves at most 500 faces off one of those people to the new person, and the rest wait.

**Returned faces.** A face of the file's `unassigned` is taken off the person here that stands for the one it names ([#571][issue-571]).
The request is `POST /api/face-moves` with `unassign` true, for at most 500 faces, and more take several requests.
It waits while the person of the file or the one here needs another request, or another request is to move the face.
Nothing is asked of a face that is on nobody here, or on a person that does not stand for that one.
A person here with another name than that one keeps the face, as under People, and the entry is listed.
A person here stands for one only by a face that the file has on it, so the request never leaves it with no face.
Where one here stands for two of the file, only one of them asks in each plan.
The request stores a dismissal of the face for the person here, as any live unassign does.
A face with such a dismissal is listed and never asked for, so recognition putting it back starts no second round.

**Answers.** A pair marked not the same, and a confirmed face, are asked once the people they name need no request.
A person that is not an answer stands for each person here that holds one of its faces and is no answer's target.
Every other face there must also be its own, or one the file's `unassigned` says was returned from it.
No answer names such a returned face while it is on that person.
A face candidate stands for the face here while it is loose.
Nothing is asked where the answer is already stored here, either way round for a pair of people.

| Kind | Reason | Meaning |
| --- | --- | --- |
| `photo` | `no_identity` | The file lacks its key or its EXIF orientation, which is unknown for a photo with no stored size |
| `photo` | `not_in_library` | No photo here has both |
| `photo`, `dismissed_turn` | `conflicting_edits` | Photos of one group want different edits, so none is applied |
| `photo` | `edits_differ` | This photo's edits are others than the file's, and a turn cannot bring them together |
| `dismissed_turn` | `edits_differ` | The dismissal was said of other edits than the file's photo wants, or than this photo has |
| `accepted_turn` | `edits_differ` | The turn was accepted of other edits than the file's photo has |
| `photo` | `cannot_turn` | The photo cannot be turned: it is not admitted, it or its partner shows fixed, or the plan turns its partner |
| `dismissed_turn` | `cannot_turn` | The dismissal cannot be asked: the photo or its partner shows fixed, or it is neither queued nor admitted |
| `photo`, `dismissed_turn` | `dismissed_here` | It is dismissed here, for a photo to be turned, or with another answer |
| `dismissed_turn` | `conflicting_answers` | Photos of one group were dismissed with different answers |
| `dismissed_turn` | `answer_unknown` | The file does not say which answer it was |
| `accepted_turn`, `dismissed_turn`, `face` | `photo_unmatched` | Its photo matched nothing here |
| `face` | `unplaceable_box` | Its box cannot be placed in the unedited picture |
| `face` | `no_face` | No face here overlaps it |
| `face` | `conflicting_people` | The face here is claimed for two people of the file |
| `face`, `person`, `unassigned` | `named_otherwise` | The person here has another name |
| `person` | `no_matched_face` | None of its faces was found here |
| `person` | `all_loose` | Every face found for it is loose, so there is no person to build on |
| `not_same`, `confirmed` | `no_target` | No person or face here can carry the answer |
| `unassigned` | `no_target` | No face here is it, or it is on a person here and none stands for the one it was returned from |
| `unassigned` | `dismissed_here` | It is on the person here again, or still, and is dismissed for that person here |
| `unassigned` | `conflicting_answers` | The file has the face on that person in another copy of the photo |
| `not_same` | `same_person` | Both sides are one person here |
| `duplicate` | `not_supported` | Duplicate answers are not replayed |

The plan has limits.

- A turn is the only edit it can ask for, and a crop or a mirror is listed.
- A face that Immich has not detected here cannot be matched.
- Faces that a target holds beyond the file's stay on it, but for those the file lists in `unassigned`.
- A face the file has on nobody is not taken off a person here unless `unassigned` lists it.
- A run that stopped or failed before it sent a returned face has dismissed it already.
  So a later plan lists that face as `dismissed_here`, and it has to be taken off by hand.
- The person a returned face was taken from is known by its id then.
  Where it was merged into another one since, the face is listed as `no_target`.
- A person that is not an answer keeps its faces wherever they are.

It answers 503 until the face store is ready, and 502 where a read of Immich's database fails.
A body that does not fit answers 422.

**The script.** `scripts/replay.py` is that caller, and README "Move Your Answers to Another Library" says how to run it.
It reads the export, leaves `decisions` out, and reads each key table from a CSV file of SHA-1 and key.
It is a dry run unless given `--live`, and a dry run sends no request but the plan's.
It stops before the plan where `/api/status` answers another `api_version` than the script's checkout holds.
A live replay also stops there where the tool's dry run setting is on.
It waits for the face store, then each run, for at most `--timeout` seconds each.
It exits 1 where a request is refused, a wait runs out, or a run is not live or does not end `completed`.
It then says what it had sent, counting a request that it got no refusal for, which the tool may have acted on.
It does the same where a plan asks for what the one before it asked for, and after 200 plans.
It sends no write again, and a second start goes on from the library as it is.
An interrupt ends the script alone, so a run the tool started goes on there.

### Scoring

A replay copies every answer from the file, so it never tests what the tool would propose by itself.
`scripts/replay_score.py` does that, by grading the tool's proposals against the export of another library.
It takes the export and the key tables as `scripts/replay.py` does, and writes a report.
It asks the plan route for `matches`, which say which face here is which face of the file.
It has the dry-run check, the stops, the exit status, the interrupt, and the client header of `scripts/replay.py`.

**The graded mode** is the default, and writes nothing to Immich or to the tool.
It asks for the candidates of the target of each answered person of the file, at `--cap` or the tool's default cap.
A person with no target here, or whose target has another name, is not asked for.
A candidate that the tool lists as dismissed is not a proposal, so it is left out, and ranks count the others.

**The accepted mode** takes `--live` with `--seeds`, and is for a fresh test library only.
It first reads `GET /api/people` for named people, hidden ones included, and stops before any write where there is one.
It reads them after a plan has re-read the library, and may miss a named person with no face in the tool.
That is left so, since no request can reach such a person.
So a run that stopped halfway starts again on a fresh library.
The seeds file holds face ids of the export, one a line.

1. **Seed.** The export is cut down to the seed faces, their people, and their photos, with nobody hidden.
   Before anything is sent, the script keeps only the seeds that a plan of the cut export matches as the full one does.
   Such a seed is matched to the same faces here by both, at least one, and the cut is made again until all are kept.
   The script sends the `people` requests of its plan until none is left.
   A seed is placed where a plan of the full export matches its face to a face on its person's target.
   Each seed is judged by itself, and a person's target is the one the plan of the cut export chose.
2. **Rounds.** It grades the candidates of every person with a placed seed.
   It dismisses the wrong ones, for all people, then merges the right ones of one person at a time.
   It repeats until a round has no right one.
   It stops where a merged candidate is proposed again, and after 200 rounds.
3. **Measure.** It asks for a last plan of the full export, and sends none of it.

**Grades.** A candidate is graded for one person of the file, by its faces here that a face of the file matches.
Each such face counts by the person that the file puts it on.

| The face's person in the file | Counts |
| --- | --- |
| The person itself | For |
| Another answered person, or one marked not the same as the person | Against |
| Any other, or none, where the face is marked not the same as the person | Against |
| Any other, or none | Not covered |

A face here without a match is not covered either.

| Grade | Its faces |
| --- | --- |
| `right` | Some count for, and none against |
| `wrong` | Some count against, and none for |
| `mixed` | Both |
| `unknown` | Neither |

A mixed or unknown candidate is listed, and never merged or dismissed.

**Turns.** Both modes compare the Orientation tab's queue with the file, for each matched photo with no edits here.
The script starts no scan, so a queue that no source has filled proposes nothing.
The file's turn of a photo is what its edits compose to, with an accepted turn applied.
`upright` is a dismissal with that answer, said of the edits the file's photo wants.
A photo with a crop or a mirror, or with photos of its group that differ, has no answer.

| Outcome | Meaning |
| --- | --- |
| `right` | The proposed turn is the file's |
| `wrong` | The proposed turn is another, or the file dismissed the photo as upright |
| `missed` | The file has a turn, and no pending suspect proposes one |
| `unknown` | A turn is proposed, and the file has no answer |

**The report** is JSON, and its ids are the file's own, so the reports of two libraries can be compared.
It holds no name, and it is as private as the export.

```json
{"format": 1, "mode": "graded",
 "tool": {"version": "", "api_version": 0, "immich_version": ""}, "cap": 0.6,
 "seeds": null,
 "people": {"counts": {"right": 0, "wrong": 0, "mixed": 0, "unknown": 0},
            "candidates": [{"person_id": "", "round": 1, "rank": 1, "distance": 0.0, "kind": "person",
                            "outcome": "right", "faces": [""], "not_covered": 0}],
            "known": [{"person_id": "", "has_target": true, "faces": 0, "matched": 0, "on_target": 0}],
            "faces": {"faces": 0, "matched": 0, "on_target": 0},
            "never_proposed": [""],
            "misplaced": [{"face_id": "", "person_id": "", "on": ""}],
            "split": [{"person_id": "", "parts": 2}]},
 "turns": {"counts": {"right": 0, "wrong": 0, "missed": 0, "unknown": 0}, "queue_empty": false,
           "photos": [{"asset_id": "", "proposed": 90, "answer": 90, "outcome": "right"}]}}
```

`mode` is `graded` or `accepted`.
`seeds` is null in the graded mode, and else `{placed, not_placed}`.
`placed` holds face ids, and `not_placed` holds `{face_id, reason}`.
The reason is the plan's for the face or else its person, and `not_on_target` where neither has one.
It is `loose_in_file` or `not_an_answer` for a seed that the file puts on no person, or on one with no answer.
A candidate is listed once for each person, in the round that first shows it, and `faces` holds its matched faces.
`known` and `never_proposed` are about each answered person in the graded mode, with a target or not.
In the accepted mode they are about each answered person with a seed, placed or not.
`known` holds `{person_id, has_target, faces, matched, on_target}` for each of those people.
`faces` counts the person's faces in the file, `matched` those found here, and `on_target` those on its target.
A face that is matched to several faces here is on the target where all of them are.
`people.faces` holds the sums of `faces`, `matched`, and `on_target` over `known`.
Each matched face of the file is in one of three states.
It is on target, or it is in `never_proposed`, or else it was proposed.
`never_proposed` holds each one that is not on target, where no face here that it matches was in a candidate of the person.
All matched faces of a person with no target are among them.
So `matched` is `on_target`, the person's faces in `never_proposed`, and those that were proposed, added up.
`misplaced` holds the matched faces on the target of another answer, which `on` names.
`split` holds each answered person whose matched faces are on more than one person here, and on how many.
In the graded mode those two describe the library as it is.
In the accepted mode a person with a placed seed has the target it was seeded on, and one with none placed has no target.
Any other target is the last plan's.
`answer` is a turn, `upright`, or null, and `asset_id` is the first of the group's ids in the file.
`queue_empty` says that the queue held no suspect.
A run that stops writes no report.

### Compatibility Rules

The coupling to Immich is kept small and in two files, so a new Immich version is a bounded change.

1. **Never query through the vector index.**
   No distance operator, no `vchordrq` setting, no index hint.
   The tool reads the embedding column and does the math itself.
   A change of index type, vector extension version, or Postgres major version does not reach it.
2. **Read embeddings as a core Postgres type.**
   Select `embedding::real[]` rather than depending on the vector extension's wire format, and take the dimension from the data.
   All embeddings must share one dimension, or startup fails saying so.
3. **All SQL lives in `immich_schema`, all REST calls in `immich_client`.**
   Nothing else knows a table, column, or route name.
4. **The REST surface is:**
   - server version, current user, and key permissions (`GET /api-keys/me`),
   - `POST /auth/login` and `POST /auth/logout`, for the optional sign-in and the API key grant,
   - `GET /api-keys` and `PATCH /api-keys/{id}`, for the API key grant (Security),
   - `POST /people/merge`,
   - `POST /people`, `PATCH /people/{id}`, and `DELETE /people/{id}`,
   - `PUT /faces/{personId}` to put a loose face on a person,
   - asset images (`GET /assets/{id}/thumbnail` with `size` and `edited`, and `GET /assets/{id}/original` where `fullsize` redirects to it),
   - `GET /admin/config`, `PUT /admin/config`, `GET /admin/config/defaults`, and `GET /admin/config/fields`,
   - `GET /users/me/preferences` and `PUT /users/me/preferences`,
   - `GET /queues`,
   - `GET /assets/{id}/edits`, `PUT /assets/{id}/edits`, and `DELETE /assets/{id}/edits`,
   - `POST /assets/jobs` with `refresh-faces` only,
   - `POST /search/smart`.

   The CLIP detector also calls Immich's machine-learning service, `GET /ping` and `POST /predict`, which is internal rather than API (section 14, CLIP Detector).
   Those calls live in `immich_client` too.

   People, faces, and the Orientation tab's assets are listed from the database, not from paginated list endpoints.
5. **Only non-deprecated endpoints are used**, always with a JSON content type.
   The machine-learning service's `/predict` takes a multipart form, so it is the one exception to the content type.
   A `null` or empty person name both mean unnamed.
6. **The status check verifies the schema, and every write to Immich checks the server version.**
   A missing table or column is reported by `/api/status`, naming it.
   Each release carries the range of Immich versions its Tier 2 suite passed on, in `tested_versions.py`.
   The range is the inclusive span between the lowest and highest `reported` value in `tests/tier2/versions.json`, compared as major, minor, and patch integers.
   A test fails when the packaged range and the matrix disagree.
   The suite has passed on every version in that file, each at minimum recognized faces 1 and 3.
   A 4.0.0 release candidate reports `4.0.0`, the same as the final release.
   So the two cannot be told apart at runtime (`v4.0.0-rc.0`, `v4.0.0-rc.1`, and `v4.0.0-rc.3` all report it).
   So the range does not try to.
   On a version outside that range, every write to Immich is refused, the API key grant aside (Security).
   A live merge request is refused with 403 before anything is journaled.
   A settings preview or apply is refused with 409 before anything is journaled or sent.
   Each refusal names the version, the tested range, and `IMMICHMERGE_ALLOW_UNTESTED_VERSION`.
   A server version that cannot be read is treated the same way.
   A dry run is still allowed, since it sends nothing to Immich.
   The Orientation tab's apply, undo, and face detection request are writes too (section 14).
   Each refuses a live request with 403 and reads the version at its start.
   The variable set to `true` lifts the refusal, and then the version is not read for the gate.
   The Orientation tab still reads it for its own records (section 14).
   The version is read from Immich at the start of each merge run, and for each explorer load, settings preview, and settings apply.
   It is read too at the start of each Orientation run and detection request.
   It is never read once at startup and kept.
   So a stack restart that brings Immich up after this tool cannot leave the tool stuck.
   `/api/status` reports the tested range, whether the current version is inside it, and whether the override is set, as `version_check`.
   Its `merge_allowed` field covers every write despite its name, and `modes.settings_writable` is false whenever `merge_allowed` is.
   The merge confirmation dialog shows the reason and disables the live merge button.
   The explorer shows the same reason as each setting's write block.
   The Status page shows it in the Setup card's version item, and in the API key card under the merge mode.
7. **Tier 2 runs against every supported version** (section 8), the ones `tests/tier2/versions.json` lists.

### Database Reads (read-only)

The required schema in `immich_schema` is verified against Immich 4.0.0.
It lists exactly the columns the queries read, and a test derives that list from the queries.
The list is split into required columns and optional ones, and the test compares the two together with what the queries read.
Only a missing required column fails the check.
The optional table is reported on its own, as granted, missing, or not granted, and its columns are not checked.
`smart_search` is the one optional table.
The schema check opens its session through the same read-only helper as the face source.

- `face_search("faceId", embedding)`
- `asset_face(id, "assetId", "personGroupId", "boundingBoxX1/Y1/X2/Y2", "imageWidth", "imageHeight", "deletedAt", "isVisible", "ownerId")`
- `person("ownerId", "personGroupId", name, "faceAssetId", "isHidden", "birthDate", "isFavorite", color, "createdAt")`
- `asset(id, "ownerId", "localDateTime", "deletedAt", visibility, width, height)`, and for the Orientation tab also `type`, `"livePhotoVideoId"`, `"originalFileName"`, and `"duplicateId"`, and for the decision record and the replay plan `checksum` and `"checksumAlgorithm"`. The photo analysis also reads `"updatedAt"`
- `asset_edit("assetId", action, parameters, sequence)`
- `asset_exif("assetId", "exifImageWidth", "exifImageHeight", orientation)`, for the original size a crop is measured in and for the decision record
- `smart_search("assetId", embedding)`, for the Orientation tab's CLIP detector and the duplicate search, reported apart from the tables the workbench needs.
  It is `halfvec` at 4.0 and `vector` before it, both read as `real[]`.

Every table above except `smart_search` and `asset_exif` was compared column by column at `v4.0.0-rc.0`.
`smart_search` was compared at `v4.0.0-rc.1` and `asset_exif` at `v4.0.0-rc.3`, on 2026-12-17.
`asset_edit` was compared on 2026-12-10, `smart_search` on 2026-12-13, and the rest but `asset_exif` on 2026-12-06.
`checksum` and `"checksumAlgorithm"` were read at `v4.0.0`, on 2026-12-23.
`"updatedAt"` was read at `v4.0.0`, on 2026-12-29 (section 15, Analysis).
The person columns `"birthDate"`, `"isFavorite"`, and `color` are the journal's undo fields, named from the `v4.0.0` server source in #294.
The Orientation tab's added columns were compared at `v4.0.0-rc.1`, the 4.0 tag the tab was read at, on 2026-12-11.
The recognition distance shown as a marker on the slider comes from `GET /admin/config` through `/api/face-settings`, not from the database.

Faces are read with the filter Immich applies to its own person face counts, so the tool's counts match Immich's pages.
A face is read when `asset_face."deletedAt"` is null, `asset_face."isVisible"` is true, `asset.visibility` is `timeline`, and `asset."deletedAt"` is null.
The merge journal's read of each merged person's faces is the one exception, and it reads every face whose `asset_face."deletedAt"` is null.
`isVisible` is false only for a face outside an edited photo's crop.

The status counts are faces, people, named people, and loose faces.

The edit lists of the owner's assets are read with the assignments, one entry per edited asset.
Each entry holds the crop and the rotate and mirror edits in sequence order.
It holds too the asset's `width` and `height`, which are the size after orientation and edits.
It holds the original image's size too, from `asset_exif`.
The dimensions are swapped where the EXIF orientation is 5, 6, 7, 8, 90, or -90, as Immich's `getDimensions` does.
A size Immich has not recorded reads as 0 by 0.
An edit changes how a face is cropped and not which faces exist, so a changed edit does not move the assignment generation.
The face image route reads the edits without the lock, from the mapping the last assignments read replaced.

Every query is scoped to one owner, the owner of the API key.
The app passes `PostgresSource` a resolver that looks up the key's current user, and the source calls it at the start of the first load.
The owner it returns is kept, so later reads and `load_faces_by_id` reuse it.
A connection error, a timeout, or a 5xx from Immich retries with a backoff that starts at 2 seconds and doubles to 30 seconds.
The retries last about 3 minutes in total.
The load's checkpoint runs between attempts, so Cancel stops the wait.
A 401, a 403, or an answer with no valid UUID id fails at once.
The error says the key cannot read its user and needs `user.read`.
A load that gives up ends in the `error` state, and Refresh starts it again.
Faces are filtered on `asset_face."ownerId"` and people on `person."ownerId"`, and a face's person is the `person` row that matches on both `"personGroupId"` and `"ownerId"`.
Another owner's faces and people are never read, even where their person shares a `"personGroupId"` with one of the key owner's.
The workbench is unconfigured only where configuration is missing, meaning no database URL, no Immich URL, or no API key. Each has its own reason, and a missing Immich URL is named before a missing key, since no key can be used without it.
A failed user lookup is never unconfigured, since Immich may simply be starting.

A face is in the store only if it also has a `face_search` row, which an inner join enforces.
A face with no embedding, such as one whose source is EXIF, is not in the store.
The status counts on the Status page stay Immich's own counts, so they can exceed the number of faces the store holds.
The loading panel's estimate is therefore not the Status page's face count but the load's own: the owner's store face count that the load reads.

Embeddings load once at startup through a binary `COPY` of `embedding::real[]`.
`PostgresSource` sets the session read-only and counts the store faces first.
It reports that count to the workbench before reading any row, and `/api/store` carries it as `expected_faces` while the load runs.
It allocates one float32 matrix of `count + max(1024, count // 100)` rows, and the extra rows are spare capacity.
The reader parses the array's binary wire format and copies each embedding into its row with numpy, never one Python float per value.
Every embedding must have the same dimension, or the load fails naming the two dimensions found.
The load calls a checkpoint every few thousand rows, so the UI's Cancel stops a long `COPY`.
The store adopts the matrix without copying it and normalizes it in place, so no second full-size copy exists in steady state.
A test library of 343,587 store faces at 512 dimensions loads in 28.8 s.
The peak resident size of the process is 787 MB after the faces are read.
The peak is 944 MB once the assignments (147,691 people) are read and the store is built over the matrix.

A face's embedding never changes, so a refresh only adds new face ids and drops vanished ones.
Person assignments are re-read with one query whenever an anchor is selected and after every merge chunk.
The query returns every store face with its person, and a face mapped to none is loose.
A store face the query no longer returns has vanished, and a face it returns that the store lacks is new.
The re-read loads the assignments, diffs the face ids, and fetches the new faces by id into spare rows.
Their assets are appended, deduplicated by asset id.
Then it swap-removes the vanished faces, and only then applies the assignments.
An asset left with no faces stays in the asset list.
Any change of the face set moves the assignment generation, so the engine's caches invalidate.
Where the new faces exceed the spare rows, the workbench releases the store and reloads it in the background with the loading state.
So two full matrices never coexist.
The initial load and a reload reconcile the same way.
The faces and the assignments are two reads, so faces that appeared or vanished between them are added or removed before the assignments apply.
Where the new faces exceed the spare rows, the load runs again, at most three times.
It then ends in the error state naming the reason.
The UI shows load progress while the store is not ready.

### Candidate Engine

- **Input:** anchor person id and a distance cap (default from `default_distance_cap`).
  Filtering by kind, name, and hidden flag happens in the browser, so the engine takes no filters.
- **A candidate is either a person or a loose face** (a face on no person).
  Both are ranked in one list by the same distance, and each carries its kind.
  A loose face is a candidate of exactly one face.
- **Computation:** cosine distance between every anchor face and every candidate face, as chunked matrix products.
  For each candidate keep the best (minimum) distance and the candidate face that achieved it.
  Also keep the anchor face it matched and how many of the candidate's faces fall inside the cap.
- **Why minimum face-to-face distance:** it is the same test Immich's recognition applies.
  A candidate under 0.3 is one Immich would have joined had its approximate search not missed it.
  A centroid per person fails for an anchor whose faces span decades.
- **Cost control:** when anchor faces times candidate faces exceeds a budget (2 billion by default), select up to 256 anchor exemplars by farthest-point sampling.
  Each exemplar carries a radius, the largest Euclidean distance from it to the anchor faces assigned to it.
  Cosine distance is not a metric, so the bounds use the Euclidean distance e = sqrt(2d) on unit vectors.
  A candidate face survives when, for some exemplar x, e(c, x) minus the radius of x is within the cap.
  By the triangle inequality every face within the cap of any anchor face survives, and the survivors are then recomputed exactly against all anchor faces.
  The exemplar path is therefore exact, not an approximation, and the response states which path ran.
  Its value is in skipping most of the product at small caps, because a large cap lets nearly every face survive.
- **Targets:** under 5 s for a 2,000-face anchor and under 20 s for a 36,000-face anchor.
  Results are cached per anchor, cap, assignment generation, and the leftover holding persons left out, until assignments change.
  The targets are for the synthetic corpus below with its 20 named people.
  The "Also close to" step below grows with the faces on named people.
  With every person named, the 2,000-face target is missed at cap 0.6, and the 36,000-face one can be.
- **Measured** on a 64-core Linux host with the large synthetic corpus (348,000 faces, 146,000 people, 512 dimensions), store load 0.5 s.
  Each figure is the range over repeated runs on a host with other load, without the "Also close to" step:

  | Anchor faces | Cap | Method | Survivors | Seconds |
  | --- | --- | --- | --- | --- |
  | 1,934 | 0.6 | exact | 346,551 | 0.9 to 1.0 |
  | 35,030 | 0.6 | exemplar | 313,455 | 13.5 to 18.6 |
  | 1,934 | 0.3 | exact | 346,551 | 0.6 to 1.0 |
  | 35,030 | 0.3 | exemplar | 7,170 | 1.5 to 2.6 |

  At cap 0.6 the exemplar filter keeps every face.
  So the 36,000-face search costs the exemplar pass (about 2.6 s) plus the full exact product (about 14 s).
  With 1,024 exemplars the sampling pass alone took about 9 s and pruned nothing more, which is why the default is 256.
  The process peaked at 3.1 GiB resident, that step and the generator's own tables included, and the store itself is about 0.7 GB.
- **Output per candidate:** kind, person id where there is one, name, hidden flag, and face count.
  It also carries best distance, best face (id, asset id, box), matched anchor face, and in-cap face count.
  Further fields are the photo date, a co-occurrence count, the in-cap distances, and a known-companion count.
  `also_close_to` is null, or `{person_id, name, is_hidden, distance, face_id}`, where `face_id` is that person's matched face.
- **Also close to** warns that a candidate is nearly as close to another named person as to the anchor, or closer ([#298][issue-298]).
  The other distance is the smallest from any of the candidate's faces, in the cap or not, to any face of another named person.
  That person is neither the anchor nor the candidate, and hidden named people count, so it is what a search from them would show.
  A leftover holding person is never that person (Moving Faces below).
  A loose face gets the same warning, and an unnamed anchor works the same way.
  The candidate is warned when `other distance - best distance <= CLOSE_MARGIN`, 0.05 in cosine distance, and the server owns the rule.
  The maintainer set the margin on 2026-12-25 as provisional, one distance band of the grid, since no recorded decision held that distance.
  Each merge and dismissal records the other distance, warned or not (Decision Record), so the margin can be scored from real answers.
  It is computed with the search, for the candidates in the cap only, so it is cached with the result and needs no second request.
  Its cost is the candidates' faces times the named faces, on top of the anchor search.
  Measured on the large synthetic corpus above, on a host with other load, with its 20 people named:

  | Anchor faces | Cap | Candidates' faces | Added seconds |
  | --- | --- | --- | --- |
  | 1,934 | 0.6 | 40,266 | 2.1 to 3.1 |
  | 35,030 | 0.6 | 7,170 | 0.2 |
  | 1,934 | 0.3 | 266 | 0.1 to 0.2 |
  | 35,030 | 0.3 | 4,970 | 0.1 |

  With all 146,156 people named, the most it can compare, the rows above added these instead.
  In table order they are 18 to 25 s, about 3 s, about 1 s, and 2 to 3 s.
  `scripts/bench_candidates.py --name-everyone` measures that case.
  A merge or a dismissal computes `other` again for the chosen items, which reads every named person's faces too.
  Measured for a dismissal of one item on the same corpus, under heavy other load, with the anchor of 1,934 or 35,030 faces:

  | Dismissed | 20 people named | Everyone named |
  | --- | --- | --- |
  | A loose face | 0.1 s | 1.4 to 2 s |
  | A person of 10 faces | 0.2 to 0.3 s | 1.7 to 3.2 s |
  | A person of 870 faces | 0.3 to 0.8 s | 4 to 6.5 s |

  These are the whole comparison, the anchor's included.
- **Co-occurrence** is the number of photos containing both an anchor face and a candidate face.
  One person rarely appears twice in a photo, so a nonzero count is a strong "different person" warning.
- **In-cap distances** are the best distance of each of the candidate's faces that lies within the cap, ascending and rounded to 4 decimals.
  A loose face has one entry, and the length always equals the in-cap face count.
  The browser counts the entries at or below the slider for the "Matching faces" sort.
- **Known companions** are the distinct named people who have a face on any photo holding any of the candidate's faces.
  The anchor and the candidate itself are not counted.
  All of the candidate's faces count, not only those in the cap.
  "Named" means a non-empty name, and hidden named people count.
  A leftover holding person does not (Moving Faces below).
  A face in a crowd of people the reviewer knows is less likely to be a stranger.
  Both fields are computed in the engine beside the co-occurrence count, as joins over the photo table.
  On the large synthetic corpus the largest anchor (35,030 faces, cap 0.6) searched in the same 12 to 13 s as before.
  Its response grew from 2.37 MB to 2.64 MB.
- **The store and engine are not thread-safe.**
  The workbench serializes every search, assignment re-read, and store read behind one lock, because FastAPI runs its sync endpoints on a thread pool.
- **The whole candidate list up to the cap is returned in one response.**
  Filtering by distance is then done in the browser.
  This is the structural fix for the flicker.

Distances are shown in Immich's own unit (cosine distance, two decimals), never as a percentage.
The slider and Immich's "Maximum recognition distance" setting then mean the same thing.

### Groups of Unnamed People

Groups people who resemble each other with no anchor person ([#296][issue-296]).
It lives in `grouping.py`.
Immich clusters faces into people one at a time, so one stranger is often split into many unnamed people.
This mode finds those splits, so the whole set merges in one action.

- **Scope.**
  Only people with an empty name who are not hidden are grouped.
  Named people, hidden people, and loose faces are left out.
  Grouping loose faces is Immich's own clustering job.
- **Distance.**
  Two people are linked when their closest pair of faces is within the cap, the same face-to-face cosine distance as the candidate engine.
  The link distance is that closest distance.
  The face product runs in blocks over the upper triangle of face pairs.
  The engine's `row_step` sizes each block, so the work is exact.
  A block of 64 million cells holds a 256 MB product and a 64 MB mask.
  The index arrays from `np.nonzero` take 16 bytes per match, up to 1 GB when every cell matches.
  The keys built from them add more.
  So a block's peak is a few hundred megabytes at a sensible cap and can pass 2 GB at a cap where most faces match.
  There is no exemplar pruning, since every pair of eligible faces is tested.
  Grouping has its own default cap of 0.30, not the setting's `default_distance_cap`, which ships as 0.6.
  At 0.30 both methods score 1.000 precision and recall in the measurement below.
  The cap is held to at most 0.5, because at 0.6 both methods merge the look-alike pairs.
  A run that finds more than 60 million links ends in the `error` state with a message to lower the cap.
  Links are reduced to one per pair once the held rows pass twice the last reduced count, or 4 million rows.
  So at the limit up to about 120 million rows are held, plus one block's reduced rows.
  At 12 bytes each that is a little over 1.4 GB.
  A block adds at most as many rows as it has cells, 64 million, or 0.8 GB, though a reduced block holds far fewer.
  A reduce then needs about 4 GB in all, with the joined copy and the sort.
  A stop is checked before and after a reduce, not inside it.
  A reduce of 120 million rows takes about 20 s here, so the reload join waits it out in slices.
  So link memory has a limit.
- **Methods.**
  Both are implemented and the request names one, with `majority` the default.
  `single` is single linkage: two people share a group when a chain of links joins them.
  `majority` takes people largest first.
  A person joins a group only when it is linked to more than half of the group's members so far.
  Where it qualifies for several groups it joins the one it is linked to most, then the earliest started.
  Otherwise it starts a group.
  Its result depends on that order, which is face count descending, then oldest, then id.
  So it does not depend on the store's row order.
- **Measurement.**
  The synthetic corpus knows each face's identity.
  Each person is given the identity of most of its faces.
  A pair of people in one group is right when they share an identity.
  The table sums five corpora, seeds 0 to 4, of the small corpus, which holds about 520 eligible people in all.
  Wrong pairs are pairs in one group that do not share an identity, and a mixed group holds more than one identity.

  | Cap | Method | Groups | Mixed groups | Precision | Recall | Wrong pairs |
  | --- | --- | --- | --- | --- | --- | --- |
  | 0.30 | majority | 124 | 0 | 1.000 | 1.000 | 0 |
  | 0.30 | single | 124 | 0 | 1.000 | 1.000 | 0 |
  | 0.45 | majority | 123 | 11 | 0.908 | 0.959 | 101 |
  | 0.45 | single | 109 | 15 | 0.722 | 1.000 | 401 |

  At 0.30 the two agree, since identities sit about 1 apart and a look-alike pair 0.6 apart.
  At 0.45 single linkage chains look-alike identities through their overlapping modes, with 401 wrong pairs and 15 mixed groups.
  The majority rule gives 101 wrong pairs and 11 mixed groups, at a recall of 0.959.
  At 0.60 both rules merge the look-alike pairs, and neither is safe, so the cap stops at 0.5.
  Precision wins over recall here, because a missed join leaves a second group and a wrong one makes a bad merge.
  So `majority` is the default.
  `single` stays because keeping it costs one small function and a request field, and it is the tighter-recall choice.
- **Cost and cache.**
  A grouping compares every eligible face with every other, which is far more work than one anchor search.
  So it runs as a background job over a copy of the eligible faces, and holds no workbench lock while it computes.
  Progress is the face blocks done out of the blocks in all.
  The result is cached in memory per (cap, method, assignment generation), as anchor searches are.
  So a merge makes it recompute only when the groups are asked for again.
  A request for other settings replaces a run in flight.
  A reload of the store, which restarts the assignment generation, clears the results and stops any run.
  A change of the assignment generation seen on a re-read does the same, since a run over the old assignments would publish a stale result.
  The reload waits for every run still stopping, replaced ones included, before it allocates the new matrix.
  It logs a warning for each 60 s that passes.
  A new run first joins the run it replaced, so two runs never hold reduce memory at once.
  A stopped run ends within one block or one reduce, so the wait is finite.
  A run checks for a stop at each block, around each reduce, between its phases, and every 1,024 people of the majority walk.
  The medium synthetic corpus (17,129 eligible faces, 8,672 people) links in 1.9 s.
  The large corpus has 275,509 eligible faces and 131,435 people.
  Linking takes 136 s at cap 0.30 and 143 s at cap 0.45.
  The reduce sorts one int64 key array and takes each pair's minimum with `reduceat`, which is about 2.5 times faster than a `lexsort`.
  It finds 25.9 and 27.4 million links, since the anchor identities' strays link to each other.
  Grouping the links then takes 3 s or less for either method.
  The links are packed arrays of two int32 person numbers and a float32 distance.
  While accumulating they are one int64 pair key per link, reduced to the closest distance per pair.
  The process held 3.0 GB before linking, which is the store, the copy of the faces, and the source corpus.
  It peaked at 4.2 GB at cap 0.30 and 4.3 GB at cap 0.45, so a run adds about 1.3 GB.
  An earlier version that held the links in a dictionary peaked at 10.8 GB.
- **Output.**
  Each group lists its people, largest first by face count, then oldest, then id.
  A person has its id, face count, and a representative face (id, asset id, box).
  That face is its feature face when it is still the person's, else its first face.
  Groups run largest first by total faces, and groups of one person are not returned.
  `target_id` is the proposed merge target, the person with the most faces.
  A tie goes to the oldest person by Immich's `person."createdAt"`, which both 3.4.2 and 4.0.0 carry.
  A person with no creation time goes after the others, and a remaining tie goes to the lowest id.
  `max_distance` is the largest link inside the group, which is at most the cap.
  Under single linkage two members of a group may be further apart than that, since a chain joins them.
- **Hiding or naming a group.**
  The groups page (Groups Page in section 7) merges a group into its target.
  Its "Merge and hide" and "Merge and name" send `hide` or `name` with the merge request.
  That sets Immich's hidden flag or the name on the target once the merge is done (Merge Flow).
  The undo restores both (Undo Flow).
  Every grouping route reads Immich's data only through the store and writes nothing.

### Outlier Faces

Ranks one person's faces by how unlike the rest of them each is, so that a wrong face comes first ([#297][issue-297]).
It lives in `outliers.py`.
The ranking, the stored answers, the move with its undo, and the page are built.
The page's decisions are under Outlier Page Decisions in section 7.

- **Own distance.**
  A face's `own_distance` is the mean cosine distance to its 20 nearest faces among the person's others.
  A person with 20 faces or fewer compares each face with all the others, and `k` says how many that is.
  A person with one face has no own distance.
  A centroid is never used, since it fails for a person whose faces span decades.
  A face is left out of its own neighbors by its row, so an identical face still counts.
- **The other person.**
  For every face, the closest face of any named person but this one is found, hidden named people included.
  A leftover holding person is not one of them (Moving Faces below).
  It gives that person, the face, and `distance`.
  `typical_distance` is the mean distance to that person's nearest faces, over up to `k` of them.
  A person with fewer than `k` faces gives all of theirs.
  The calculation is `nearest_named_faces` in `candidates.py`, which the candidate search also calls (Candidate Engine above).
- **Orders.**
  `unlike`, the default, is `own_distance` descending.
  `closer_to_other` is how much smaller the distance to the other person is than the own one, largest first.
  The own side is `own_distance` itself, and is never cut to the other person's face count.
  A face with no value for the order comes last, and ties go by face id.
- **Cost and cache.**
  The faces are compared in blocks sized by the engine's `row_step`, so no n by n matrix is held.
  Each block's nearest faces are selected on up to 8 threads, since NumPy partitions on one core.
  The ranking is cached in memory per (person, assignment generation, people left out as holding persons), eight at most.
  Both orders share it, and a confirmation changes only what is filtered from it.
  A confirmation reads the cached ranking where there is one.
  Otherwise it computes the named faces alone, through the same functions, and caches nothing.

**Measurement of k.**
`scripts/outlier_bench.py` mixes faces of other identities into a person of 30, 100, 1,000, or 4,000 synthetic faces.
It sums three seeds with five trials for each size and kind.
A group is one face of the other identity and the faces nearest to it, which is the hardest group to find.
The other identity is unrelated, or a look-alike at distance 0.6.
The columns count the mixed-in faces ranked in the top N, with N the number mixed in.
The last counts those in the top 5 percent.

| k | Statistic | Group of 5 | Group of 10 | Group of 10, look-alike | 30-face person | All kinds | All kinds, top 5 percent |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | either | 44.0 | 45.7 | 27.2 | 17.4 | 42.3 | 48.9 |
| 3 | mean | 54.3 | 53.0 | 38.3 | 36.7 | 65.1 | 66.1 |
| 3 | median | 55.7 | 52.5 | 38.7 | 25.1 | 59.4 | 61.9 |
| 5 | mean | 100 | 56.5 | 44.5 | 56.8 | 78.5 | 73.5 |
| 5 | median | 63.3 | 55.8 | 45.0 | 37.2 | 69.2 | 68.0 |
| 10 | mean | 100 | 100 | 75.0 | 78.3 | 94.6 | 79.9 |
| 10 | median | 100 | 61.8 | 52.8 | 56.5 | 81.4 | 75.2 |
| 20 | mean | 100 | 100 | 100 | 100 | 100 | 81.0 |
| 20 | median | 100 | 100 | 100 | 100 | 100 | 81.0 |

A single face of another person is found at every k.
A group is its own nearest neighbors, so it is found only where k is well above its size.
So k is 20, the largest tried.
The mean is used, since a median of k sees nothing of a group above about half of k.
The mean and the median scored alike at 20.
The top 5 percent of a 30-face person is 2 faces, which caps the last column.

**Measurement of the two distances.**
The table counts the person's own faces flagged at the threshold that catches the same share of the mixed-in faces.
Each row is of 769,500 own faces.
Face spread is how far a synthetic face sits from its appearance mode.

| Look-alike distance, face spread | Recall | Own distance alone | Nearest single face of the other | Mean of up to 20 on each side |
| --- | --- | --- | --- | --- |
| 0.6, 0.1 | 100% | 0 | 0 | 0 |
| 0.3, 0.3 | 100% | 385 | 0 | 0 |
| 0.1, 0.3 | 100% | 7,794 | 1,022 | 441 |
| 0.1, 0.3 | 90% | 6,604 | 513 | 342 |
| 0.1, 0.5 | 100% | 113,325 | 43,184 | 2,134 |
| 0.1, 0.5 | 90% | 103,147 | 25,046 | 1,153 |

So `closer_to_other` compares a mean with a mean.

**The other person with few faces left.**
Most of a person's faces can be on the wrong person, leaving only a few on their own.
`scripts/outlier_bench.py --faces-left` keeps that many faces of each other person, chosen at random.
The last column is the rule that was rejected, which also cuts the own mean to that number.
Each row is of 769,500 own faces, at the threshold that catches every mixed-in face.

| Look-alike distance, face spread | Faces left | Own distance alone | Nearest single face of the other | Mean of up to 20 on each side | Own mean cut to the faces left |
| --- | --- | --- | --- | --- | --- |
| 0.3, 0.1 | 1 | 212 | 0 | 0 | 5 |
| 0.3, 0.1 | 3 | 212 | 0 | 0 | 0 |
| 0.3, 0.1 | 10 | 212 | 0 | 0 | 0 |
| 0.3, 0.3 | 1 | 385 | 25 | 25 | 2,740 |
| 0.3, 0.3 | 3 | 385 | 3 | 0 | 9 |
| 0.3, 0.3 | 10 | 385 | 1 | 0 | 1 |
| 0.1, 0.1 | 1 | 2,071 | 50,112 | 50,112 | 50,138 |
| 0.1, 0.1 | 3 | 2,071 | 95,329 | 10,638 | 23,283 |
| 0.1, 0.1 | 10 | 2,071 | 60,468 | 1,501 | 2,159 |
| 0.1, 0.3 | 1 | 7,794 | 51,756 | 51,756 | 61,423 |
| 0.1, 0.3 | 3 | 7,794 | 84,923 | 21,571 | 28,933 |
| 0.1, 0.3 | 10 | 7,794 | 46,182 | 2,301 | 2,772 |

Cutting the own mean makes a wrong face's own side the distance to the other wrong faces beside it.
Its difference then falls to about zero, so it no longer stands clear of the person's own faces.
With a look-alike at 0.1 and 1 or 3 faces left, both rules flag more own faces than own distance alone.
So `closer_to_other` can do worse than `unlike` where the other person is very like this one and nearly empty.

**Limits.**
Synthetic faces show the geometry only, and not how real faces behave.
A group of more than 20 faces of one other person can sit wholly among its own neighbors, which `unlike` then misses.
An appearance the person has in fewer than 20 faces, such as a few childhood photos, ranks as unusual.
The synthetic appearance modes are of equal size, so that was not measured.

**Timing.**
Measured on a 64-core Linux host with the large synthetic corpus, over three runs.
The host was loaded by other work, with a load average near 90.
In the same conditions the candidate search of the 35,030-face anchor took 25 s, against its 13.5 to 18.6 s above.
The corpus names 20 people, so the second row of each size names every person as the worst case.

| Person's faces | Named people | Seconds |
| --- | --- | --- |
| 1,934 | 20 | 0.6 to 1.0 |
| 1,934 | 146,156 | 2.0 to 3.3 |
| 35,030 | 20 | 5.4 to 6.5 |
| 35,030 | 146,156 | 22 to 28 |

### Moving Faces

Moves some of one person's faces to another person, existing or new, or to none, and undoes that ([#297][issue-297]).
It lives in `moves.py`.
A move is a run of kind `face_move` and its undo one of kind `face_move_undo`.
Both use the merge's run machinery and journal, with the person the faces leave as the row's anchor.
A move to none unassigns the faces ([#439][issue-439]).

**Refusals**, all before anything is journaled.
404 for an unknown person.
422 unless exactly one of a target, a new person, and `unassign` is given, and for the person itself or an empty new name.
422 too for a target that is a leftover holding person (below).
422 too for a selection that would leave the person with no face, those the store leaves out included.
Immich deletes a person with no faces at night (section 12), and moving every face to another person is a merge.
409 where none of the faces is on the person now.
A live move needs `face.update`, and `person.create` for a new person.
One that unassigns needs `face.update`, `person.create`, and `person.delete`.
Otherwise the mode is decided as a merge's is.

**The move.**
A face that is not on the person now is not attempted: `moved_since` where it is elsewhere, and `gone` where it is not.
A face on the person that the store leaves out is `unverifiable`, since it cannot be shown or compared.
The journal row records both people, each face with its asset, and the person's cover, before any write.
A new person is then created, journaled as in flight as kind `new_person`, and its id is journaled as soon as it is known.
A create that ends in a 5xx answer or a transport error ends the run as `failed` with no face sent.
The report says that a person with no faces may exist, which Immich removes at night.
The faces go out in groups of 50, each re-read before and verified after, by the sender the merge undo uses.
Stop is checked before the create and between groups, never between the create and the first group.
A move halts as `failed` where sending the next group would leave the person with no face, with reason `last_face`.
That is checked before the create too, so no person is made only to stay empty.
A face that leaves the person between that re-read and the write can still leave it with none.
The move records as `cover_left` the cover the person showed at the last re-read that verified a group.

**Unassigning.**
Immich has no call that returns one face to unassigned, and deleting a person leaves its faces on none.
So the run creates a hidden holding person, sends the faces to it, and deletes it.
The undo of a merge does the same for loose faces (Undo Flow step 6).
It is the same code, and the holding person has the same name, "ImmichMerge holding".
The order is the stop check, the check that the person keeps a face, the create, the groups, the delete, and the re-read.
No stop is checked between the create and the first group.
A halt, a stop, or an error after the create still deletes the holding person, so the faces moved so far are released.
The create is journaled as in flight as kind `holding`, and so is the delete.
A delete that Immich refuses, or that a re-read does not confirm, makes the outcome `partial` and records a failure of kind `holding`.
The faces then stay on the hidden person, and `holding.deleted` is false, or null where the check of the delete failed.
The run is a `face_move` like any other: `target_id` is the holding person's id once known, and `target_created` is true.

**A leftover holding person** is no real person, so it is not offered as the target of a move ([#578][issue-578]).
It is one whose id a live unassigning move or merge undo of this owner recorded, and whose name is still "ImmichMerge holding".
Both are needed, since a user may give that name to a person of theirs, and may rename a leftover to a real one.
`leftover_holding` in `face_store.py` holds the rule, and reads the journal only where some person has the name.
The "Move to..." search leaves it out, it is never the other person of Outlier Faces, and a move to it is refused.
The candidate search does not offer it for a person its faces left, since a merge there would put them back ([#581][issue-581]).
That is the person the move took them from, or the person whose merge was undone.
For everyone else it stays a candidate, because its faces may belong there and a merge places them all at once.
The maintainer decided that on 2026-12-28.
Its name counts for nobody in the search: it is never "also close to", in a decision record either, and never a known companion.
The people browser lists it like any other, so it can be found and deleted.
The export leaves it out of `people` (Export).

A live run dismisses each face it is to send for the person the face leaves.
So the face is not offered back there as a candidate.
It stores those in the transaction that adds its journal row, before any face lands, since starting the move is the answer.
So a face that a stopped or halted run never sent has one too.
A run that is cut off needs no further step, and a dismissal of a face still on the person hides nothing.
A move that moved nothing cannot be undone.
Its dismissals stay until the user restores them, or a later move of the same face takes them over.
A pair that the user stored is left as it is.
A pair that an earlier move stored takes this run's id, so the newest move owns it.
The user dismissing the pair again makes it their own, which no undo deletes.

**The undo** moves the faces the move took back to the person they came from.
A face is returned only where all of these hold.

- The move took it.
  It recorded the face as moved, or it cannot vouch for the write and the face is on the target now.
- It is on the target now.
  For a move that unassigns, that is on its holding person or on no person.
- No newer run claims it.
- No earlier run of the undo landed it, as far as the inference below can tell.

A newer live merge or face move that recorded the face as moved claims it, wherever it went.
A newer face move that cannot vouch for its write claims it where it was to go to the same target.
Two moves that unassign faces go to the same target, which is no person.
It claims it too where the face is on the newer move's own target now, since that write landed.
That second kind of claim, on either target, is not made where an undo of an older run holds the face against the newer move.
The newer move's undo cannot take the face then, and neither undo could finish.
A newer merge that cannot vouch for its write claims the face only where it was to go to the same target.
A claim ends once the newer run's own undo returned the face.
A merge's claim also ends once its undo ended, and only a run of that undo that wrote something, or one after it, ends it.
An undo begun after a run, of an older run, claims a face it returned, found back, restored, or may have sent there.
That holds against the undo of a merge too, also where no move is involved.
For a run that unassigned faces, that includes a loose face an older merge's undo may have released.
It is claimed only while it is on no person, since only there would the run's undo take it from.

A face that an earlier run of the undo returned is never taken again.
Nor is one that was in flight when a run ended and is found back on the person it came from.
A face sent before such a one in the same group had landed, so it counts as returned where it is off the target.
One on the target now may have been put back by hand, which cannot be told from a write that did not land.
It is skipped with `moved_since`, never sent, and keeps the undo open.
A face that a later run of the undo sent or returned leaves the earlier group, and proves nothing about it.
A face that a newer run claims is neither that proof nor counted this way, since that run may be what put it there.
The undo can run again after a partial, stopped, failed, or interrupted run, and does what is left.
It is finished, and answers 409, once a run left no face the move took unreturned and failed on no cover.
It answers 409 where the person the faces came from is gone, and recreates nothing.
Where the target is gone, every face is skipped.

**The undo of an unassigning move** differs in these.

- A holding person that is gone is the normal case, and never `target_gone`.
- A face it moved that is back on the source and unclaimed is settled with `already_restored`.
  Immich's recognition takes every face on no person, so it can put one back by itself.
- A face on any other person is `moved_since` and keeps the undo open, and one the store does not hold is `unverifiable`.
- Faces still on a holding person that was not deleted go back first, then those on no person, each in groups of 50.
- It needs no `person.create`, and an emptied holding person is left for Immich to remove at night.
- A live one deletes the dismissals that the move still owns, all of them, in the transaction that adds its journal row.

The cover is put back only where the move took the cover face, the face is back, and the person shows `cover_left`.
Any other cover is left.
Its status is `maybe_moved` where the move ended with a face in flight or unverified, since that cover may be the move's own.
It is `changed_since` where the move ended with no such face.
Neither is a failure, and neither keeps the undo open.
Moves of one person undone newest first put each cover back.
Undone oldest first, they can end on a cover that is the person's own but not the original one.
Only putting a cover back needs `person.update`, and the undo needs no `person.delete`.
A person the move created is left where the undo empties it, and Immich removes it at night.

The undo of a merge knows about moves.
A face that a newer live move put on the merge's anchor is a newer decision, so that undo leaves it there.
A face that such a move put on a person the merge undo restored is no proof of what that undo sent before it.
A person a move created is never taken for the lost create of a merge undo.

The state document of a move holds `person_id`, `target_id`, `target_created`, `unassign`, `holding`, `totals`, `done`,
`moved`, `failed`, `not_attempted`, `error`, `in_flight`, `unsent`, `undo_run_id`, and `unfinished_undo_id`.
`holding` is null for a move to a person, and `holding.face_ids` holds the faces that landed on the holding person.
One read by id adds `person`, `target`, and `new_person`.
That of an undo holds `move_id`, `unassign`, `person_id`, `target_id`, `totals`, `done`, `returned`, `returned_before`, `skipped`,
`failed`, `not_attempted`, `cover`, `remaining`, `target_emptied`, `error`, `resumes`, `in_flight`, and `unsent`.

**Limits.**

- A person that a merge removed and its undo recreated has a new id.
  A move that named the old id cannot be undone to it, so the undo answers 409 or skips the faces.
- A create that was never answered has no id in the journal.
  An undo of a merge may then take that empty person for one of its own lost creates, where its fields match.
  It holds no face, so reusing it mixes nobody's faces.
- Merge S into A, move a face from A to B, and undo the merge, which skips that face.
  Undoing the move afterwards puts the face on A, and the merge cannot be undone again.
  Undo the move first, or move the face to the restored person with a face move.
- After a cut-off undo with one face in flight, a face put back on the target by hand reads as one that never returned.
  Running the undo again takes it again.
- After a cut-off undo, faces on the target that may have been put back by hand are left there, and the undo stays open.
  A face move takes them back.
- Recognition may assign an unassigned or returned face again, to the same person included.
  It does so at its next run: nightly where a face was added since the last one, or "Missing".
- After a cut-off undo of an unassigning move, a face that recognition put on the source reads as proof.
  It shows that the undo landed the faces sent before it.
- A leftover holding person and the person its faces left are both known by the ids they had at the run.
  A merge that removes either one, and its undo, gives that one a new id.
  The candidate search then offers the holding person to the person its faces left.
  Where the holding person has the new id, it counts as any named person everywhere.
- A face returned to unassigned is hidden from the candidates of the person it left, where Restore shows it.
  Recognition can still put it back on that person.
  The export carries the dismissal, and a replay asks for it where the face is loose in the other library.
  Where the face is on that person there, a replay takes it off (Replay, Returned faces).
- A newer merge onto the move's target can land nothing and still keep its claim on a face it lists.
  That happens where its write got a 5xx answer or a transport error, and also where it was cut off before its write.
  It keeps the claim also after an undo of that merge that wrote nothing, whether that undo ended `completed` or `partial`.
  The move's undo then leaves the face on the target and stays open, and a face move takes it back.
- A move can be cut off after a face landed, and before that was saved.
  Where its target is then merged away, and that merge undone, the target has a new id.
  The move's undo reports the face as `not_moved` and is finished, with the face on the recreated target.
  A face move takes it back.
- A move's write may have landed, as far as its journal shows, where it did not.
  Where the user then moves the face to the target by hand, the move's undo takes it back to the source.

### Images

- `GET /img/face/{faceId}?s=160|320` returns a square crop with about 40 percent padding.
  The side is 1.4 times the longer box edge, centered on the box center.
  Where the square leaves the image it is filled with neutral gray, and it is never shifted.
  It is cut server-side from an Immich `preview` image, by scaling the stored box by the fetched size over `imageWidth` and `imageHeight`.
  The box is in the preview's own pixels, which already carry the EXIF orientation, so no EXIF transpose is applied.
- **The crop follows the asset's whole edit list**, so a face shows as the edited photo does (section 2).
  The list is the crop, then each rotate and mirror edit in sequence order.
  The rotate and mirror edits fold into one of the eight orientations of a photo, which is one Pillow transpose or none.
  A clockwise quarter turn is Pillow's 270 degree transpose.
  A mirror applied after a turn reverses that turn, and a `vertical` mirror is a left to right one plus a half turn.
  The clockwise direction and the mirror axes are read from `server/src/utils/transform.ts` at tag v3.4.2.
  Tier 2 confirms them on real photos at each tested version.
  A box with no edit, or one from before the edit, is cut from the unedited preview (`edited=false`) and transposed by the whole orientation.
  A box detected after the edit is cut from the edited preview (`edited=true`) as it is.
  An asset whose edits leave the photo as it was, with no crop and an identity orientation, is cut as unedited with no transpose.
- **The size test tells the two spaces apart by aspect ratio.**
  Immich 4.0 stores a detected face before the edits.
  A library upgraded from 3.x can hold a face detected after an edit, stored in that edit's space.
  The upgrade does not convert face boxes.
  The size test places each face, and it is the only rule that does.
  The unedited aspect is the original image's, which is its size after the EXIF orientation, read from `asset_exif`.
  Where that size is not recorded and there is no crop, it is the edited size with a quarter turn undone.
  The edited aspect is the asset's `width` and `height`, which are the size after the edits.
  Any size of 0 makes the box unedited.
  Where the two aspects differ by less than 0.005 in natural log, no stored field tells the spaces apart.
  Such a box is taken as unedited, which is what Immich itself assumes.
  That covers a half turn, a mirror alone, a square photo, and a crop of the photo's own shape.
  It covers a crop to the turned shape with a quarter turn too, since the two cancel in aspect.
  Otherwise the box is edited when its stored size has an aspect nearer the edited aspect in natural log, and a tie is unedited.
  On a rotate-only asset this keeps the older answers: a quarter turn of a photo that is not square goes by orientation.
  On 4.0 a box detected after an edit is stored in the unedited space.
  Only a face a 3.x detection stored before an upgrade stays in that edit's space.
  Where the edit is later changed, such as from 90 to 270 degrees, or removed, that box is cut wrong.
  The edit warning covers an apply or undo, and not an edit changed in Immich's own editor.
  No stored field tells this case apart either.
  The square is cut whole from the unedited preview.
  So a box near the edge of a crop edit can show pixels the crop removed.
- **The verify views draw each box where the server puts it.**
  The views, the inspector and the lightbox, show the edited preview (`edited=true`) of any asset that has an edit.
  `GET /api/assets/{id}/faces` decides each box's space by the crop's own rules and returns the box on that preview.
  A box in the edited space goes as it is.
  A box in the unedited space goes through the same mapping Immich's `transformFaceBoundingBox` applies.
  The box is scaled from its stored size to the original size, and the crop's offset is taken off.
  Then each rotate and mirror is applied around the current center.
  The edited size is the crop's size, with width and height swapped by each quarter turn.
  The result is truncated, as Immich truncates it, and clipped to the preview.
  Where nothing of the box is left, or where the original size is unknown, the face's `view_box` is null and the views skip it.
  Tier 2 checks the boxes against `GET /faces?id=` of Immich within 2 pixels.
  A box on an asset with no edit is drawn as stored.
- **A face detected after an edit is placed by its stored size.**
  A 3.x detection stored it in the edited preview's pixels with that preview's size.
  So it is planned as edited when the size test can tell.
  On 4.0 detection maps the box back to the original and stores the original size, so it is planned as unedited.
  Tier 2 runs detection again on an edited photo and checks that the new face overlaps the view box of the face it re-detected.
  The edit list is read with the assignments, so an edit changed later in Immich gets a new crop at the next read.
  These rules were read on 3.4.2 and 4.0.0-rc.3.
- The crop is resized to the requested size with Lanczos and encoded as JPEG at quality 85.
  It sits in a size-bounded disk cache under `/cache/faces`.
  Its key names the face id, the size, the crop rules version, the preview, and a fingerprint of the asset's edit list.
  So an edit made later in Immich, read at the next assignments read, gets a new cache entry rather than the old crop.
  The frontend's face URL carries `v` from `frontend/src/api.ts`, which the server ignores.
  It exists once, to get past the crops the 0.1 releases served as immutable for a year.
  A later change to how a crop is cut from the preview it names raises `CROP_RULES_VERSION` in `media` instead.
  Both the ETag and the cache key carry it.
  A change only to which preview and edits a face takes needs no raise, since the key and ETag name both.
  Responses carry `Cache-Control: no-cache` and an `ETag` naming the crop rules version, the preview, and the edit list's fingerprint.
  A request whose `If-None-Match` matches that tag answers 304 with no Immich call.
  The cache is 2 GiB by default and writes atomically.
  Once over the bound it evicts the oldest entries by mtime down to 90 percent.
  A hit refreshes an entry's mtime.
  A second request for a face makes no Immich call.
  A face id not in the store answers 404.
- `GET /img/asset/{assetId}?size=preview|fullsize&edited=` is a streamed proxy.
  `edited` defaults to false and asks Immich for the unedited image, and true asks for the image with the asset's edits applied.
  The frontend's asset URL also carries the fingerprint of the asset's edit list as `e`, which the server ignores.
  It makes a crop, rotate, or mirror change a new URL, since the proxy lets the browser cache an image for a day.
  An asset awaiting the redraw of an Orientation tab change is served with `no-cache` instead (section 14, Then Faces).
  The browser never talks to Immich, so the API key stays on the server.
  An asset not in the store, the orientation queue, or a duplicate pair answers 404.
  So the browser cannot make the server fetch an arbitrary asset.
  Only `image/jpeg`, `image/png`, `image/webp`, `image/avif`, and `image/gif` are relayed, and any other type answers 502.
  Every `/img` response carries `X-Content-Type-Options: nosniff`.
  `fullsize` may answer with a redirect to `/assets/{id}/original`, which needs `asset.download`, and the client follows redirects that stay on Immich's origin only.
  The lightbox and the Duplicates page ask for `fullsize` once a zoom shows the preview at more than its own pixels.
  They keep the preview where that request fails.
  Without `edited`, an asset whose original a browser cannot display gets no larger picture than its preview unless Immich generates full-size files.
  `edited=true` is sent only for an asset with edits, since Immich answers it for an unedited one with the preview.
  Immich keeps `edited` through its redirects, so a full picture shows the same edits as the preview under it.

### HTTP API

Every route but the session ones uses the main key, and none sends a key to the browser.
Until the store is ready every workbench route answers 503 with `{"detail": {"state": ..., "error": ...}}`, and `/api/store` reports the state.
An id that is not in the store answers 404.
Immich failures on the `/img` routes answer 502 with the failure text.
A failed read of Immich's database answers 502 with its reason on every route that does not handle the failure itself.

| Route | Answer |
| --- | --- |
| `GET /api/status` | `{api_version, tool, settings, immich, key, admin_key, modes, version_check, database}`. `api_version` is the version of the supported API (Scripts) |
| `POST /api/key/permissions` | Body `{email, password, permissions}`, the sign-in of the account that owns the API key and the permissions to add to the key (Security). 200 with `{permissions}`, what the key holds then. 422 for a body that does not fit, an empty list, or a name the tool does not use. 401 with Immich's reason where Immich refuses the sign-in. 403 where the account does not own the key. 502 where no key is configured, where Immich cannot answer or refuses the change, and where the change cannot be confirmed |
| `GET /api/decisions?after=&limit=` | `{decisions, newest}`. `decisions` holds the decision record's rows with an id above `after` (default 0), oldest first. `limit` is 1 to 1,000 with a default of 500. Each row is `{id, decided_at, kind, action, client, bulk, mode, run_id, app_version, detail}` (Decision Record). `newest` is the highest id of the key's user (Owners), 0 where that user has no record. It is 0 with a new key until Immich first answers. A `newest` below the caller's last id has one of three causes. `state.db` was replaced, the key is another user's, or a new key awaits Immich's first answer. It answers while the store loads and while the Orientation tab is unconfigured |
| `GET /api/export` | The stored answers and the decision record with what they name, as an attachment (Export) |
| `POST /api/replay/plan` | Body `{export, export_keys?, import_keys?, matches?}`. The requests that bring this library towards the export, and what cannot be (Replay) |
| `GET /api/store` | The workbench state (`unconfigured`, `loading`, `ready`, `error`, or `cancelled`), its error, and the counts: faces, people, named people, loose faces, dimension, and assignment generation. While loading, `expected_faces` is the number of faces the load reads, once the source has counted them, and `null` before that and outside `loading` |
| `POST /api/store/cancel` | Body `{}`, a JSON object with no fields, so a cross-site form post is refused with 422. Sets a flag that the load thread checks between its steps (faces, assignments, the store, publishing). It returns the document, which still reads `loading` until the thread notices. A load that saw the flag publishes nothing and the state becomes `cancelled`. Outside `loading` it answers 409. |
| `POST /api/refresh` | Body `{}`, the same empty JSON object as the cancel request, so a cross-site form post is refused with 422. Re-reads assignments and returns the same document. In the `error` and `cancelled` states it restarts the background load instead and returns the document, which then reads `loading`. In `loading` and `unconfigured` it answers 503. |
| `GET /api/people?q=&limit=&offset=&named=&hidden=&min_faces=&sort=&holding=` | `{total, people}` for people with at least one face, where `total` counts the filtered set and `people` is the page. `q` matches a name substring or an id prefix. `limit` is 1 to 500 with a default of 50, and `offset` is 0 or more. `named` is `named`, `unnamed`, or `all` (default). `hidden` is a bool that defaults to true and means hidden people are included. `holding` is a bool that defaults to true, and false leaves leftover holding persons out (Moving Faces). `min_faces` is 1 or more. `sort=name` (the default) puts named people first by name and then unnamed by face count. `sort=faces` is face count descending with ties by name. Any other value answers 422. Each person has `id`, `name`, `is_hidden`, `face_count`, and `thumbnail_face_id`, which is the feature face when Immich has one, else the first face. |
| `GET /api/people/{id}` | One person of the same shape |
| `GET /api/people/{id}/faces?near=&limit=` | `{person_id, total, faces}`, each face with `id`, `asset_id`, `box`, `image_width`, `image_height`, and `photo_date`. Faces are ordered by distance in time from `near`, else by date ascending. |
| `GET /api/candidates?anchor=&cap=` | The engine's result for the anchor. `cap` defaults to `default_distance_cap` and an explicit one outside 0 to 1 answers 422. The document holds `anchor_id`, `cap`, `method`, `anchor_faces`, `candidate_faces`, `survivors`, `seconds`, `assignment_generation`, `dismissed`, and `candidates`. `dismissed` lists `{kind, id}` for every stored dismissal of the anchor, people before faces. It is read from `state.db` on each request and never held with the cached result. A pair that matches no candidate is listed too. Each candidate is as in the candidate engine's output with ISO 8601 dates, including `in_cap_distances`, `known_companions`, and `also_close_to`. |
| `POST /api/groups` | Body `{cap?, method?}`, with `cap` defaulting to 0.30 (0 to 0.5, else 422) and `method` `single` or `majority` (default, else 422). Starts grouping the unnamed, visible people (Groups of Unnamed People) and answers 202 with the status document. A cached result for the settings and the current assignment generation answers `done` at once. A run already going for them is reported as it is. 503 until the store is ready. |
| `GET /api/groups/status` | `{run, state, cap, method, assignment_generation, done, total, seconds, error, groups}`. `run` names the started run, and is null for a cached result. `state` is `idle`, `running`, `done`, `error`, or `cancelled`, `done` and `total` count face blocks, and `groups` is the group count once done. It answers while the store loads. |
| `POST /api/groups/stop` | Body `{}`. Asks the run to stop at its next block and answers the status document, which a finished run answers unchanged. |
| `GET /api/groups?cap=&method=` | The cached result for the settings, with the same `cap` default and limit, at the current assignment generation, else 404 with no result to show. The document holds `cap`, `method`, `assignment_generation`, `eligible_people`, `eligible_faces`, `links`, `seconds`, and `groups`. Each group has `target_id`, `total_faces`, `max_distance`, and `people`, each with `id`, `face_count`, and `face` (`id`, `asset_id`, `box`). |
| `POST /api/dismissals` | Body `{anchor_id, kind, id}`, with `kind` `person` or `face`, and the optional `found_by` of the decision record. Stores the dismissal, which is idempotent, and answers the entry. 422 for an empty id, an unknown kind, or an extra field. It never answers 404, since a stored pair may name a person that is gone. 502 where the evidence for the record cannot be read, and 503 until the store is ready. |
| `POST /api/dismissals/clear` | Body `{anchor_id, kind, id}`. Clears one dismissal, both orientations for a person, and answers the entry with `cleared`, the number of rows deleted. It is a POST rather than a DELETE with a body because the browser client sends JSON bodies on POST and PUT only. |
| `GET /api/people/{id}/outliers?order=&limit=&confirmed=` | The person's faces, most unusual first (Outlier Faces). `order` is `unlike` (default) or `closer_to_other`, and `limit` is 1 to 5,000 with a default of 500. `confirmed` defaults to false, which leaves confirmed faces out. It re-reads assignments first. The document holds `person_id`, `assignment_generation`, `k`, `total`, `confirmed` (the number of the person's faces that are confirmed), `seconds`, and `faces`. Each face has the fields of `/api/people/{id}/faces`, `own_distance`, `closest_own_face_id`, `confirmed`, and `other`, which is `{person_id, name, is_hidden, face_id, distance, typical_distance}` or null. 404 for an unknown person, 422 for another `order` or `limit`, 502 where the assignments cannot be read, and 503 until the store is ready. |
| `POST /api/confirmations` | Body `{person_id, face_ids}`, with 1 to 500 ids. Stores each face as being that person and answers the body, repeated ids once. 422, with nothing stored, where any face is not on that person at the time, which includes an unknown person. 502 where the evidence for the record cannot be read, and 503 until the store is ready. |
| `POST /api/confirmations/clear` | The same body. Clears each stored confirmation and answers the body with `cleared`, the number cleared. It does not check where the faces are, and answers while the store loads. 422 for an invalid body. |
| `POST /api/dismissals/clear-all` | Body `{anchor_id}`. Clears every pair that hides something under the anchor, which includes the person pairs stored the other way round, and answers `{cleared}`. |
| `GET /api/pipeline` | The pipeline document: `{checks, queues, queues_error, queues_url, steps}` (section 16). It answers while the store loads, and reports every failed read in the document. It reads the admin config and queues with the admin key, and starts nothing. `work=false` leaves out the orientation and analyze counts |
| `GET /api/assets/{id}/faces` | `{asset_id, photo_date, edited, edits_key, faces}`. `edited` says the verify views show the edited preview, which they do for any asset with an edit. `edits_key` is a fingerprint of the asset's edit list, empty for none. Each face has its box, image size, person id, name, and hidden flag. It has `box_edited` too, true for a box in the edited preview's space. And it has `view_box`, the box on the shown preview. That box is clipped to it and null where nothing is left. `view_width` and `view_height` give that preview's size (Images) |
| `POST /api/merge` | Starts a merge run (Merge Flow). The body is the JSON model `{anchor_id, person_ids, face_ids}`, with the optional `name` and `hide` that name or hide the anchor afterwards. With no id in either list, a `name` or `hide` is all the run does. It also takes the optional `found_by` of the decision record. The answer is 202 with the run's state document. 422 for an invalid request, a name that is empty once stripped included, and a request with no id, `name`, or `hide`. 422 too for a `name` when the anchor already has one or a person to be merged is named. 404 when the anchor is gone. 403 when a live request meets a key whose permissions Immich does not report, or an untested Immich version (Compatibility Rules item 6). 403 too when one with faces meets a key lacking `face.update`, and one with a `name` or `hide` a key lacking `person.update`. 409 while a run of any kind is active, and 503 until the store is ready. 502 when a live request finds the key or `IMMICH_URL` unset, or reading the key's permissions fails. 502 too where the evidence for the decision record cannot be read. |
| `POST /api/merge/{run_id}/undo` | Body `{}`. Starts an undo of the live merge with that journal id (Undo Flow), and answers 202 with the undo run's state document, of kind `merge_undo`. 404 for an id that is not a merge, and 422 for a dry-run merge. 403 when a live undo meets an untested Immich version or a key whose permissions Immich does not report. 403 too for a key lacking `person.create`, `person.update`, `face.update`, or `person.delete`. 409 for an anchor that no longer exists or a merge that is already undone. 409 too for a resume that cannot tell whether an earlier create landed, with the ids to look at. 409 too for an active run of any kind, and 503 until the store is ready. 502 when a live request finds the key or `IMMICH_URL` unset, or reading the key's permissions fails, as for a merge. |
| `GET /api/merge/current` | The active run's state document, whatever its kind, or the held document while the face detection request holds the slot (section 14), else 404 |
| `GET /api/merge/{run_id}` | A run's state document, of any kind, from memory for a run started since the process began and else from the journal. 404 for an unknown id. |
| `POST /api/face-moves` | Body `{person_id, face_ids, target_id}`, `{person_id, face_ids, new_person: {name}}`, or `{person_id, face_ids, unassign: true}`, with 1 to 500 ids and a `name` that may be null. Starts a face move (Moving Faces) and answers 202 with its state document. 404 for an unknown person. 422 for an invalid request, a target that is a leftover holding person, or a selection that leaves the person no face. 409 where no face is on the person, or while a run of any kind is active. 403, 502, and 503 as for a merge |
| `POST /api/face-moves/{run_id}/undo` | Body `{}`. Starts the undo of a live face move and answers 202 with its state document. 404 for an id that is not a move, and 422 for a dry run. 409 for one still running or already undone, one that moved no face, a person that is gone, or an active run. 403, 502, and 503 as for a merge |
| `POST /api/merge/{run_id}/stop` | Body `{}`. Asks the run to stop after its current chunk or face group, or a run of another kind after its current item. It answers the state document, which a finished run answers unchanged. 404 for an unknown id. |
| `GET /api/merges?limit=&kind=` | Journal rows of one kind newest first as state documents, `limit` 1 to 500 with a default of 50, with no payload. `kind` defaults to `merge`, and a kind the tool does not run answers 422. `merge_undo` lists the undo runs of merges, `face_move` the face moves, and `face_move_undo` their undos |
| `GET /img/face/{faceId}?s=` | The face crop. `s` is 160 or 320 and any other value answers 422. |
| `GET /img/asset/{assetId}?size=&edited=` | The asset proxy. `size` is `preview` or `fullsize`, and `edited` is a bool that defaults to false. |
| `/api/orientation/...` | The Orientation tab's routes (section 14, State and Routes) |
| `/api/duplicates...` | The duplicate pair routes (section 15, State and Routes) |
| `/api/analysis...` | The photo analysis routes (section 15, State and Routes) |

The merge body and the empty bodies of cancel, refresh, and stop are pydantic models.
A request whose content type is not JSON is refused with 422 before anything runs.
That is the cross-site form guard while sign-in is off.

With sign-in on, the sender of a request is checked where the request changes something.
Any method but `GET`, `HEAD`, and `OPTIONS` does.
The check covers a request let in by the cookie, and signing in and out.
`Sec-Fetch-Site`, where present, must be `same-origin` or `none`.
Without it, the host and port of `Origin`, where present, must equal the `Host` header.
A request with neither header is allowed, and a refused one answers 403.
A request let in by an API key is not checked, since another site cannot make a browser send that header.

The session routes are not in `openapi.json`.

| Route | Answer |
| --- | --- |
| `GET /api/session` | `{required, signed_in, name}`. `required` is false with sign-in off |
| `POST /api/session` | Body `{email, password}`. 200 with the same document and the session cookie for an Immich admin. 401 with Immich's reason where Immich refuses. 403 for a user who is not an admin. 502 where Immich cannot answer. 422 for a body that does not fit. 409 with sign-in off |
| `POST /api/session/end` | Body `{}`. Ends the session and clears the cookie, and answers 200 where there was none |

A search re-reads assignments first, which is the re-read whenever an anchor is selected (Database Reads).
The `/img` routes are registered before the frontend's catch-all route.
The store loads on a background thread at startup.
Face and asset lookups read an immutable snapshot and never wait for a search.
Production wiring uses `PostgresSource` once a database URL, an Immich URL, and an API key are set, at startup, and the workbench is `unconfigured` otherwise.

### Scripts

A script may rely on the routes one full pass needs, and on nothing else.
They are the status, the settings, the store and its refresh, people, candidates, groups, dismissals, and outliers.
They are also the confirmations, the decision record, the export, and the replay plan.
A merge, a face move, their undos, the run routes, and the Orientation tab's routes are the rest.
`scripts/replay.py` is one script that relies on them (Replay).
`scripts/replay_score.py` relies on them too, beside the candidate and Orientation routes (Scoring).
A request can name its sender in the `ImmichMerge-Client` header. That covers a turn, a merge, a face move, their undos, a dismissal, and a confirmation.
The sender is `page`, `script`, or `replay`.
Without it the sender is `script`, and any other value answers 422. The pages send `page`.
Every other route is internal and can change at any time.
Those are `/healthz`, the pipeline, the key grant, the face settings, an asset's faces, the `/img` routes, and the duplicate pair routes.

- **The contract is `openapi.json`**, committed at the root of the repository and served at `/openapi.json`.
  An internal route is declared with `include_in_schema=False`, so it is in neither.
- **Its version is one whole number**, `API_VERSION` in `api_models`, which `GET /api/status` answers as `api_version` and the document holds as its version.
  Any change to the contract raises it by one, an added field included.
  A change of wording alone does not.
- **A test holds the file, the app, and the version together.**
  It fails when the file does not match the app, and its message gives the command that writes the file.
  The command refuses while the contract differs and the version does not.
- **The answers are described and not checked while the app serves.**
  Each supported route names a model of `api_models` through `answers`, which gives OpenAPI the schema and leaves the answer as the route built it.
  Checking them made writing an answer to JSON two to three times as long, and put the keys of some answers in another order.
  On the large synthetic corpus it added 5 percent to a whole candidate request at the default cap.
  At a cap of 1 it added 14 percent.
- **The tests check them instead.**
  A fixture around every test reads each answer of a supported route through its model, for every status it declares.
  It fails the test for a field that is missing, added, or of another type, and for a status or a route with no model.
  One test calls every supported route, so none goes unchecked.

An apply takes only turns that are stored as accepted (section 14), so a script accepts a turn before it applies it.

### Security

- **Credentials come from files** (`IMMICH_API_KEY_FILE`, `IMMICH_ADMIN_API_KEY_FILE`, `DATABASE_URL_FILE`), never from plain environment values in the documented setup.
- **The database role is read-only**, with `SELECT` on the tables above and nothing else.
  The README gives the SQL to create it.
  The generic form is:

  ```sql
  CREATE ROLE peoplemerge_ro LOGIN PASSWORD '<password>';
  GRANT CONNECT ON DATABASE immich TO peoplemerge_ro;
  GRANT USAGE ON SCHEMA public TO peoplemerge_ro;
  GRANT SELECT ON face_search, asset_face, person, asset, asset_edit, asset_exif, smart_search TO peoplemerge_ro;
  ```

  `smart_search` is read only by the Orientation tab's CLIP detector and the duplicate search.
  A role without it still passes the schema check.
  A change to these tables follows "Change the Read-Only Role's Grants" in `OPERATIONS.md`.

- **Two keys with separate powers.**
  The main key carries the people, face, and asset permissions.
  The optional admin key carries `adminConfig.read`, and `adminConfig.update` only when settings writes are wanted.
  Neither key is ever sent to the browser.
- **Writes are derived from the key, live.**
  At startup the app reads `GET /api-keys/me`, which needs no permission of its own.
  It returns the key's permissions as a flat list of strings such as `person.merge`, and a full-access key reads `["all"]`.
  A key without `person.merge` forces dry-run mode, and the UI says so.
  The `dry_run` setting forces it regardless.
  A key whose permissions Immich does not report forces nothing, since whether it holds `person.merge` is unknown.
  With `dry_run` off, merging is refused until that is resolved, by the UI and at run start alike.
- **The Status page can add the permissions the key lacks.**
  Immich lets an API key grant only what it holds itself.
  It lets a signed-in user set any permission on a key of their own.
  So the grant takes the email and password of the account that owns the key, and uses them once, as signing in does.
  It reads the key with `GET /api-keys/me` for its id before the password is sent anywhere.
  It signs in with `POST /auth/login` and reads that user's keys with `GET /api-keys`.
  A list without the configured key's id means another account owns it, and the request is refused, naming nobody.
  The admin role is not asked for.
  `PATCH /api-keys/{id}` then sends the permissions that list holds for the key and the chosen ones after them, so it removes none.
  A key that already holds every chosen one, or `all`, is not written.
  Only the permissions the tool uses can be chosen, so none that only a step not built yet would use.
  The session is ended with `POST /auth/logout` on every outcome, and a failed logout is logged and does not fail the grant.
  The key is read again with `GET /api-keys/me`, and only a key that holds what was chosen answers success.
  A change that Immich did not refuse and that cannot be read back is reported as unconfirmed.
  It changes the key and no photo, face, or person, so dry run and the untested-version gate do not stop it.
  The dialog says that it changes the key at once.
  With sign-in on, the route is protected as every other `/api` route is, with the same cross-site check.
  With sign-in off, the Immich password is what guards it, and the tool does not limit how often one can be tried.
  A JSON body is required, so another site's form post is refused.
  Where Immich has password login turned off, the key is edited by hand in Immich.
- **Main key permissions needed:**
  `user.read`, `person.merge`, `face.update` (to put a loose face on a person), and `asset.view`.
  `asset.read` is for the Orientation tab's smart search.
  `userPreference.read` shows the key owner's People preferences, and `userPreference.update` changes them.
  `person.read` and `face.read` are not used, since people and faces are read from the database.
  `asset.download` is optional, and is used only by the `/img/asset` route's `size=fullsize`, which may redirect to the `original` route.
  The lightbox and the Duplicates page request it on zoom, and without the permission they stay at preview resolution.
  A key with `person.merge` but not `face.update` can merge people while loose faces stay view-only, and the UI says so.
  `person.update` is also needed to name or hide the anchor as part of a merge, and only for a request that asks for it.
- **Main key permissions for undoing a merge:**
  `person.create` recreates a person, `person.update` sets its fields and feature face, and `face.update` moves its faces back.
  `person.delete` deletes the holding person that returns loose faces to unassigned.
  A key lacking any of the four is refused with 403 naming it, before anything is journaled.
- **Main key permissions for a face move and its undo:**
  `face.update` moves the faces, and moves them back.
  A move to a new person needs `person.create` too.
  A move that unassigns faces needs `person.create` and `person.delete` too, for its holding person.
  A live undo with a cover picture to put back needs `person.update` too, and is refused without it.
- **Main key permissions for the Orientation tab:**
  `asset.edit.get` reads an asset's edits, and `asset.edit.create` writes them.
  `asset.edit.delete` removes an asset's only edit, which a turn back to 0 or an undo can need.
  A key without `asset.edit.get`, `asset.edit.create`, or `asset.edit.delete` makes every apply a dry run, and the tab says so.
  `job.create` sends the face detection request, and a key without it gets the link to Immich instead.
- **Admin key permissions:**
  The key must belong to an admin, since every admin config route and `GET /queues` require one.
  `adminConfig.read` shows live settings, and lets the Orientation tab's CLIP detector read its model and service URLs.
  `adminConfig.update` plus the in-app toggle enables settings writes on an Immich version in the tested range.
  `queue.read` shows queue status.
- **The container runs non-root with a read-only root filesystem** and writable volumes only for `/config` and `/cache`.
- **Sign-in is off by default.**
  The tool then must sit on a trusted network behind a reverse proxy, the same exposure power tools has today.
  The README states this plainly.
- **With `IMMICHMERGE_SIGN_IN=true`, only an Immich admin gets in.**
  A pure ASGI middleware refuses every path under `/api/` and `/img/` except the session routes, so a new route is covered by itself.
  `/healthz`, `/openapi.json`, and the frontend's files stay open.
  It reads the path the router matches on.
  A request passes with a valid session cookie, or with an `x-api-key` header holding an admin's Immich API key, which needs `user.read`.
  It is answered 401 with no accepted credential.
  A key whose user is not an admin, or cannot be read, is answered 403.
  Where Immich cannot be reached to check a key, the answer is 502.
  An accepted key's SHA-256 is remembered for 60 seconds, and a refusal never is.
- **Signing in** sends the email and password to `POST /auth/login`.
  It ends that Immich session with `POST /auth/logout` before answering, for a user who is not an admin too.
  A failed logout is logged and does not fail the sign-in.
  Neither the password nor Immich's token is stored, logged, or answered.
  The tool does not limit how often a password can be tried.
  OAuth is not supported, so an Immich with password login turned off cannot be signed in to.
- **A session is held in memory** by the SHA-256 of a random token, for 7 days, so a restart signs everyone out.
  The cookie is `HttpOnly` and `SameSite=Strict`, and `Secure` where the request's `Origin` is https.
  A user who stops being an admin keeps access until the session ends, since Immich is not asked on every request.
  TLS in front of the tool is the operator's part.

## 6. Face Settings Explorer

The explorer is a Settings page that shows Immich's ML face options, explains them, and optionally changes them.
It deep-links the follow-up jobs rather than starting them (section 3).

### Settings Covered

- `machineLearning.enabled`
- `facialRecognition.enabled`
- `facialRecognition.modelName`
- `facialRecognition.minScore`
- `facialRecognition.maxDistance`
- `facialRecognition.minFaces`
- User preference `people.enabled`
- User preference `people.minimumFaces`

### What Each Setting Shows

- **Live value**, read from `GET /admin/config` (or `/users/me/preferences` for the user preferences).
- **Default**, read from `GET /admin/config/defaults`.
- **Source** (default, database, or file), from `GET /admin/config/fields`.
  A field that route does not list shows as unknown.
- **Meaning** in plain language.
- **Effect on existing data.**
- **Required follow-up**, which names the job and mode to run in Immich.

Each explanatory statement is sourced from Immich server code at the tested tag.
The citation is kept in a code comment next to the statement.

### Effects and Follow-Ups

The statements below derive only from the job semantics in section 2.

| Setting | What it does | Changing it affects | What to run afterwards |
| --- | --- | --- | --- |
| `facialRecognition.maxDistance` | Largest embedding distance at which two faces join one person | Faces processed from now on | Face Recognition "Missing" applies it to faces on no person. "Reset" re-clusters everything and deletes people left empty, named ones included. |
| `facialRecognition.minFaces` | Neighbors a face needs before it becomes a person | Faces processed from now on | Face Recognition "Missing" applies it to faces on no person. "Reset" re-clusters everything and deletes people left empty, named ones included. |
| `facialRecognition.minScore` | Detection confidence threshold | Detection of faces from now on | Face Detection "Missing" applies it to assets not yet processed. "Refresh" re-detects every asset and keeps existing faces. "Reset" deletes every ML face and their people first. |
| `facialRecognition.modelName` | Model that produces embeddings | Every embedding, since embeddings differ per model | Re-detect everything, which is detection with force and deletes every ML face and their people, then run recognition |
| `facialRecognition.enabled` | Turns face detection and face recognition on or off together | Whether either job runs | Face Detection "Missing", then Face Recognition "Missing", after turning it back on |
| `machineLearning.enabled` | Turns all machine learning on or off | Whether detection and recognition can run | Face Detection "Missing", then Face Recognition "Missing", after turning it back on |
| `people.minimumFaces` | Fewest faces an unnamed person needs to appear on the user's People page, applied by the server's People query | Which unnamed people appear on that page | None, since no job is needed |
| `people.enabled` | Shows or hides People in the user's web sidebar and command palette. The server stores it and never reads it | The user's web view only | None, since no job is needed |

`facialRecognition.minFaces` does not decide which people the People page shows.
A migration copied it once into each user's `people.minimumFaces`, which decides that from then on.
The code beside each statement in `face_settings` cites the Immich source it rests on.

The tool never needs a Reset to do its work.
Merging does not depend on recognition settings, so the explorer presents Reset as destructive and rarely wanted.

### Write Flow

A write is possible only when all four gates hold.

1. The admin key has `adminConfig.update`.
2. The `allow_immich_config_writes` setting is on.
3. The Immich version is inside the tested range, or `IMMICHMERGE_ALLOW_UNTESTED_VERSION=true` is set (section 5, Compatibility Rules item 6).
4. The field is not locked.
   A field whose `GET /admin/config/fields` entry has `isEditable` false is locked, since the config file or an environment variable sets it.
   A field the route does not list is locked too.
   A failed read of the route leaves every field locked with that reason, rather than read as unlocked.

Every gate is checked again on the server at preview and at apply, not only by the page.
Applies run one at a time, since two built from the same config would each PUT the full object. The later one would undo the earlier one.
The page holds edits as pending and sends them as one batch, to `POST /api/face-settings/preview` and then `/apply`, each taking a list of changes.
A batch is refused whole, naming the key, when any change is blocked, repeated, or equal to the current value.
The preview's fingerprint covers a scope's whole document, so one fingerprint is returned per scope present, admin and user.
The flow for a batch is:

1. GET the full config, and the preferences when the batch has user changes.
2. Change exactly the requested fields and show every diff, with one fingerprint per scope.
3. On confirmation, GET each scope again and abort, writing nothing, if any fingerprint differs from the preview's.
4. Journal each change in `immich_config_changes` with before and after values and outcome `sent`.
5. PUT the full config once, which `PUT /admin/config` requires, holding every admin change.
   Then, only if that verified, PUT the user preferences once, holding every user change.
   A failed admin write leaves the user changes not attempted, and unjournaled.
6. GET again and verify that the re-read differs from the first read in exactly the set of expected changes, each with its new value.
7. Record each change's outcome:
   - `verified`.
   - `refused`, with Immich's reason, when Immich answered the PUT with a 4xx.
   - `not applied`, when the PUT got no answer or a 5xx and the re-read shows no change.
     It is also the outcome of a change in a batch that did not verify, when the re-read shows its field at the old value.
     That row holds the field's re-read value and the names of any other fields that changed.
   - `unknown`, when the re-read after the PUT failed.
   - `mismatch`, when the batch did not verify and the change's own field does not read its old value.
     That is a field that reads its new value while another field also changed, or one that reads some other value.
     The row holds the field's re-read value and only the names of any other fields that changed.
     That is because the config also holds secrets such as the SMTP password.

   A PUT that got no answer or a 5xx is judged by the re-read, since Immich may have applied it.
8. Show the required follow-up from the table above.

User preferences go through `PUT /users/me/preferences` with the same steps, sending only the changed fields, since every field of that body is optional.
The apply answers one result per change.
`verified` is confirmed by the re-read.
`failed` was refused by Immich or is not applied, so it stays pending on the page.
`unverified` was sent but the re-read failed or did not match, so Immich may hold it.
An unverified change leaves the pending list, since sending it again could write twice, and the page asks the user to check the current value.
`not_attempted` is a user change after a failed or unverified admin write, and stays pending.

### Queue Status

The page shows queue status read-only from `GET /queues`, read with the admin key.
A warning appears while detection or recognition is running, because merging during a recognition run can race.
The page deep-links to Immich's settings and Job Queues pages using `IMMICH_EXTERNAL_URL`.
It starts no job, since every follow-up in the table above is a library-wide run (section 3).

## 7. User Experience Specification

### Layout

```text
+--------------------------------------------------------------------------------------------+
| (face) Name  12,404 faces [Change person]  [Unnamed only] [Hidden] [Min faces]  Sort: Distance |
| Distance  0.20 |--#####=====O-------------| 0.60   0.42      412 candidates  37 selected    |
|                 histogram under the track, marker at Immich's maxDistance  [Merge 37 -> Name]|
+----------------------------------------------------------+---------------------------------+
| 0.30 to 0.35   (84)                    [select band]     | COMPARE                         |
| [face][face][face][face][face][face][face][face][face]   | [candidate face] [anchor face]  |
| [face][face][face][face][face][face][face][face][face]   |  distance 0.34   matched face   |
| 0.35 to 0.40   (131)                   [select band]     +---------------------------------+
| [face][face][face][face][face][face][face][face][face]   | SOURCE PHOTO  boxes, Enter opens|
| [face][face][face][face][face][face][face][face][face]   |                                 |
| ...  virtualized, thousands of rows                      | [other faces of this candidate] |
|                                                          | [anchor faces near this date]   |
|                                                          | 2014-07-03, 1 face, Open in Immich|
+----------------------------------------------------------+---------------------------------+
```

- **Pages.**
  The pipeline page is the landing page at `#/`, first in the navigation (section 16).
  An empty or unknown hash opens it.
  The workbench above lives at `#/workbench`.
  The anchor is the `anchor` query of that hash, with the preset in `mode` (see "People Browser").
  Without an anchor the same page shows the people browser.
  Groups lives at `#/groups`, right after the workbench in the navigation (Groups Page below).
  Duplicates lives at `#/duplicates`, right after Orientation (section 15).
  Status lives at `#/status` and Settings at `#/settings`.
  The Orientation tab lives at `#/orientation` (section 14).
  A Settings page holds the Face Settings explorer (section 6) and the tool's own settings.
  A Status page shows the setup items (section 16).
  It also shows the Immich URL and version, key permissions and the derived modes, the schema check result, counts, and the tool version.
- **Page widths and text:**
  Pipeline, Status, and Settings share one centered column, 896 px wide at most, with the page title inside it.
  The Workbench, Groups, Orientation, and Duplicates pages take the full width.
  In a card of the column pages, a value stands right after its label, which has a fixed width.
  Under 640 px wide the value goes under its label.
  The page links then take a second header row that scrolls by itself, with the current page's link in view.
  No page scrolls sideways at 390 px.
  No text is smaller than 13 px: `index.css` sets Tailwind's `--text-xs` to that size, and no class sets an arbitrary text size.
  Explanations in sentences take the next size up, 14 px.
- **Top bar:** the anchor's thumbnail, name, and face count with a "Change person" button, filter chips, and sort.
  It also holds the distance slider, live counts, and the primary merge button.
- **Grid:** a virtualized contact sheet, grouped under distance-band headers.
  Each card is a square face crop with a distance badge and a face-count badge when above 1.
  A mark distinguishes a loose face from a person, and a warning mark shows co-occurrence.
  A mark of its own shape, two heads, shows a candidate also close to another named person, and names both distances on hover.
  There are three density levels.
  A filter chip shows people, loose faces, or both (the default).
- **Inspector:** resizable, about 35 percent of the width, collapsible.
  It shows the focused candidate: the candidate face beside the anchor face it matched, and the source photo with every face boxed and named.
  It also shows the candidate's other faces and anchor faces closest in date to this photo.
  For a candidate also close to another named person, a note names them with both distances, beside their matched face.
  It says where the candidate is closer to them than to the anchor, and where they are hidden in Immich.
  Links open the person and the photo in Immich.
- **Lightbox:** a full-viewport photo viewer that opens zoomed to the face, steps through candidates with the arrow keys, and toggles selection without leaving it.
  The wheel zooms at the pointer and a drag pans, up to 12 times the fitted photo.

### Behavior Rules

1. **The result set is fetched once per anchor and held.**
   Slider, filters, and sort act on it in the browser.
   Dragging the slider makes no network request.
2. **Existing content stays until its replacement is ready.**
   A refetch keeps the previous grid visible.
   Superseded requests are cancelled, and a response is applied only if it matches the current anchor.
3. **Nothing is selected by default.**
   Selection is by click, by Space, by Shift range, or by a band's "select band" action.
4. **Clicking a card toggles its selection and focuses it.**
   Hovering previews it in the inspector after a short dwell.
   Moving the pointer from a card to the inspector must not change what the inspector shows.
5. **Dismiss ("not this person") is stored** in `state.db` for the anchor and the candidate, and hides the card in later sessions too.
   A dismissed card is hidden by default, and a chip with the count shows them dimmed.
6. **After a merge the grid removes the merged cards.**
   Closing the report refreshes the store and searches again for the anchor, since the anchor now has more faces and new candidates may exist.
   The merged ids leave the selection, and failed and not-attempted ones stay selected.
   A banner above the grid states the outcome (see "Merge Flow").
7. **Named candidates are hidden by default.**
   Selecting one, or one with a co-occurrence or "also close to" warning, is called out in the confirmation.

### Scan Rows

Each thing that runs in the background has one row, which `ScanRow` in `ScanControls.tsx` draws.
That covers the CLIP scan, the rotation scan, the automatic scans, the photo analysis, and the duplicate search.
The Groups page and the workbench do not use the row yet.

On the Orientation tab the rows stand in the **Find photos** panel, and stay mounted while it is closed.
Each row tells the panel what runs, its figures, its failures, and its notes (`scanPanel.ts`).
The closed line shows those, and a screen reader is told only the names of what runs.
A scan that a row starts or ends makes the other rows read at once, so none waits for its idle poll.
While the schedule runs, the rotation row reads at the running pace, since the schedule may start a rotation scan at any moment.

A row holds its name, one button, a spinner, the state, the progress, the counts, and its own messages.
The spinner is the one `Busy.tsx` draws, a still icon under reduced motion.
A progress bar shows while the run has a total.

- **The button** reads Start while idle and Stop while running, and Find pairs starts the duplicate search.
  Both labels share its width, so nothing beside it moves.
  It is never removed or natively disabled, so it keeps the focus.
  While it waits it is `aria-disabled`, and its title gives the reason.
  It waits from a press until the answer shows the new state, and for 700 ms after its label changes.
  So a double click never undoes its first click, and a held key does not repeat.
- **A start** that gets no answer in 60 seconds is given up, and a stop or Scan now in 15.
  The row says that the server did not answer, reads the state again, and the button follows that read.
  A stop names the run the row shows, so it never stops a later one.
  A 409 shows as a plain note, and any other refusal as an alert, and both give the button back.
  The note goes with the next read, except that of a refused stop, which stays while another run is read running.
- **A read** that gets no answer in 15 seconds counts as a failed poll.
- **The time left** reads as "about 15 minutes left", from the polls of the last 90 seconds.
  It shows nothing before 20 seconds and three polls with progress.
  It starts over for another run, phase, or total, and after a gap of over 30 seconds between polls.
  It also starts over after a computer sleeps, which only the wall clock counts.
  It goes away once a run makes no progress for 30 seconds, while a stop finishes, and while polls fail.
  A run with further steps to come says it is for this step.
  The duplicate search can also end at a limit of what it adds.
  The row takes the sooner end, and counts the limit only once it moved by 5 in the window.
- **How the last run ended** shows as finished, stopped, or failed, and how long ago.
  The server holds `started_at` and `ended_at`, and a restart loses them with the rest of the document.
- **Who started it** shows as "Started automatically" for a rotation scan the schedule started.
  Scan now counts as a person, and no schedule starts the other scans.
- **A run that ended as planned is no error.**
  Its `note` shows as plain text, and only a failed run's `error` shows as an alert.

### Keyboard

| Key | Action |
| --- | --- |
| Arrows | Move focus |
| Space | Toggle selection |
| Shift + arrows or click | Range select |
| A | Select the focused band |
| X | Dismiss the candidate for this anchor, stored across sessions, or clear a shown dismissal |
| Enter | Open the lightbox |
| Z | Toggle zoom between face and whole photo |
| C | On a person's faces, say the faces are that person, or take that back |
| M | Open the merge confirmation, or on a person's faces the move dialog |
| Esc | Close, else clear the selection, else return to the people browser |
| ? | Shortcut help |

On a person's faces `A` and `X` do nothing.
The Duplicates page has keys of its own, listed under Page in section 15.

In the people browser the arrows move focus over the cards.
There Enter or a click adds faces, `U` tags unknown faces, `/` focuses the search, and `?` shows help.
`Esc` in the workbench closes the viewer, help, or a dialog first, then clears the selection.
With nothing open and nothing selected it returns to the people browser, the same as the "Change person" button.
Out of view selected cards count as selected, so they are cleared before Esc leaves.

### Workbench Behavior Decisions

- **One fetch per anchor.**
  The browser asks for `/api/candidates?anchor=` once, with no `cap`, so the server's `default_distance_cap` applies.
  An `AbortController` per fetch cancels a superseded anchor, and a response is applied only when its `anchor_id` is the current anchor.
  The previous grid stays visible until the replacement is ready.
  While the first search for an anchor runs, the grid pane shows the shared `Busy` indicator ("Finding candidates for the name") with a Cancel button.
  Cancel aborts the fetch and returns to the people browser.
  The server search runs to completion regardless, because the engine cannot be interrupted, and its result is cached for the next request.
- **The slider track** runs from the smallest candidate distance, floored to 0.05, up to the response `cap`.
  When the cap is above the marker's distance the track starts no higher than the marker, so the marker always shows.
  The histogram has empty bins below the data.
  Its default is the smaller of the cap and 0.40.
  A histogram of best distances in 0.01 bins sits under the track, with a marker at the library's configured `machineLearning.facialRecognition.maxDistance`, labeled as the Immich setting.
  The value comes from the `/api/face-settings` document, which reads it with `GET /admin/config`.
  When that read fails, or the admin key cannot read the config, the marker sits at Immich's default 0.50 and is labeled as the default.
  The marker is hidden while the read is pending, and the track extends down to it once the read settles.
  It is omitted only when it lies above the cap.
  The slider, the chips, and the sort act on the held result only, in memoized steps: sort once per sort key, filter per control change.
- **Defaults of the chips:** both kinds shown, "Unnamed only" on or off by the preset, "Hidden" on, and a minimum of 1 face.
  Hidden people are included and carry the hidden mark.
  A new anchor or preset starts the chips again from the preset.
  "Near others" is off by default and shows only the candidates with `also_close_to`.
  Its count is those that pass every other filter and the slider, so it is what pressing it shows, and it may be 0.
  The chip is there where any candidate of the held result is warned, or while it is pressed.
  So dragging the slider never adds or removes it.
  Sort is Distance by default.
  Distance sort groups cards under 0.05 band headers.
  Matching faces, Known people in photo, Face count, and Date sort give one list with no headers.
- **The sorts** are Distance, Matching faces, Known people in photo, Face count, and Date.
  Matching faces orders by the number of the candidate's `in_cap_distances` at or below the slider, descending, ties by best distance.
  It follows the slider, so a slider step re-sorts the held result in the browser, within the 50 ms budget.
  Known people in photo orders by `known_companions` descending, ties by best distance.
  The card footer shows the value the active sort orders by (the matching count, the companion count, the face count, or the date).
  Distance shows none.
  The inspector's "best of N faces in range" counts the faces at or below the slider.
- **The grid** is virtualized with `@tanstack/react-virtual`.
  A band header row and card rows are flattened into rows, and the column count comes from the measured width and one of three densities.
  Cards are squares showing `/img/face/{id}?s=160`, or `s=320` at the largest density.
  The column count is the most whole cards of the density's size that fit.
  The card edge stretches from that size so the columns fill the row width.
  Distance and every mark are text or a shape, never color alone.
  Only the focused card is in the tab order, and the arrow keys move in two dimensions and cross band headers into the neighboring band.
- **Selection** survives the slider.
  A selected card that the slider or a chip hides stays selected and is counted apart as "out of view".
  The merge button counts only selected cards in view, so a merge never includes a card the reviewer cannot see.
  Escape clears the whole selection, and a further Escape returns to the people browser.
- **Everything tied to the anchor follows the result on screen.**
  The merge target, the inspector's anchor, and the anchor faces come from the anchor of the held result.
  An open confirmation keeps the target and the candidates it opened with, so a result that arrives behind it changes neither.
  Only the header's name follows the URL.
  While another anchor loads or fails, a notice names both anchors.
  A URL with no anchor shows the people browser, not the previous grid.
- **A Shift range** is the selection before the range plus the cards from its start to the focus.
  So it shrinks when the focus moves back.
- **The focus** stays on its candidate through a new result of the same anchor, and so does an open viewer.
  A result of another anchor starts the focus over.
- **A focused card that the slider hides**, or that a new result no longer lists, makes Space, X, A, and Enter do nothing.
  The next arrow key moves focus to the nearest visible card.
  The inspector keeps a hidden card, and shows the first card in place of one that is no longer listed.
  A viewer open on a candidate that is no longer listed closes.
- **The hover dwell** starts only on a pointer that moved, so scrolling under a resting pointer does not swap the inspector.
- **Dismissed cards** are hidden by default and drop out of the selection.
  The "N dismissed" chip in the filter row counts the candidates of the held result that are dismissed, and shows them dimmed and unselectable.
  The stored pairs that match no candidate of the result are left out of the count.
  X stores the dismissal for the anchor, and X on a shown dismissed card clears it.
  The card changes at once, and a refused request puts it back and shows the error above the grid.
  A dismissal that answers after another result is on screen changes nothing there.
  Hiding a card moves the focus to its neighbor.
  "Clear all" sits beside the chip and is enabled while the count is above 0.
  It asks first, and then clears every stored dismissal of the anchor, the unmatched ones too.
  Dismissals arrive with each result.
  Selections belong to one result and are dropped when a new result arrives, including a return to an earlier anchor.
- **The inspector** shows the hovered card after a 300 ms dwell, else the focused card.
  Leaving a card cancels a pending dwell and keeps what is shown, so moving to the inspector changes nothing.
  Focus changes clear the preview.
  The source photo's boxes are placed by the rendered size over `image_width` and `image_height`, and EXIF is not applied.
  On an edited asset the photo is the edited preview and each box is the server's `view_box` on it (Images).
  The photo waits for the asset's faces, which say which preview to show, and falls back to the unedited one when they fail to load.
  Each box's name label takes the first free spot of: above the box, below it, above right-aligned, below right-aligned, inside its top-left corner.
  All spots are kept inside the photo.
  Labels are placed in the order target face, anchor faces, then left to right.
  A label with no free spot is hidden and its text moves to the box's `title` and `aria-label`.
  The lightbox draws the same overlay.
  Links into Immich are built from `immich.external_url` and are hidden when it is unset.
- **The lightbox** opens zoomed to the face, steps through the visible candidates in grid order.
  It also clamps the zoom and the pan so the photo never leaves an empty margin.
  A view set by the wheel or a drag lasts until `Z` is pressed or another candidate is shown.
- **The primary merge button** shows the count of selected cards in view and is disabled with nothing in view selected.
  The `M` key does the same and does nothing with nothing selected.
  Both open the confirmation (see "Merge Flow").
- **Store states:** `unconfigured` names the reason the server gives.
  `loading` shows `Busy` ("Indexing faces") with the store's `expected_faces` and the elapsed time, or "every face" until the load has counted them.
  `error` shows the message with a retry that posts `/api/refresh`, which restarts the load and re-reads every face.
  Cancel on the loading panel posts `/api/store/cancel` and waits, as "Cancelling...", until the store reports `cancelled`.
  `cancelled` shows "Loading was cancelled" with a "Load" button that posts `/api/refresh` and so restarts the load.
  A refresh request in flight shows `Busy` whose Cancel aborts the fetch.
  A failed retry shows its own error inside the panel.
  The server reports how many faces the load reads, but not how many it has read so far.
  So there is no true progress to show, and no progress bar.
- **Themes:** the `dark` class on the root follows `settings.theme`, and every page paints with semantic color tokens.
  `system` follows the browser's `prefers-color-scheme`, and an open page follows a change to it.
  A page that has not read the settings is dark, the sign-in form of a fresh load included.
- **The icon** is `frontend/public/icon.svg`, both the favicon and the drawing beside the name in the header and the sign-in form.
  It is a static file, so it loads without a sign-in.

### Outlier Page Decisions

The page is the workbench's second view of the open person, "This person's faces", beside "Candidates" ([#297][issue-297]).

- **The view is in the URL** as `view=faces`, so a reload and Back keep it, and a URL without it shows the candidates.
- **The candidate view keeps its state** while the faces are shown.
  It stays mounted for the same person, draws nothing, and handles no key.
  So its result, slider, chips, and selection are there on the way back.
  A merge that finished meanwhile is reported then.
  A live move or move undo that ends while it is hidden drops it, so the candidates are searched again when next shown.
  One that ends while it is shown searches them again at once, and keeps the selection.
  It is not mounted for a person whose candidates were never opened, so opening the faces searches for none.
- **The orders** are "Most unlike" (the default) and "Closer to someone else", the two of Outlier Faces in section 5.
  The first 500 faces load, and "Load more" adds 500 at a time up to 5,000.
  The header counts the faces shown of the faces there are.
- **A card** shows the face, its own distance, and the nearest other named person with that person's distance.
  A face nearer to that person than to its own carries a mark that is a shape and the word "Closer".
  The distance to the other person is the mean to their nearest faces, or to their closest face where there is no mean.
  A small card keeps the own distance and the mark, and has the rest in its title and accessible name.
- **The inspector** shows the face beside the person's closest face to it and the other person's closest face, with both distances in words.
  The source photo has its boxes, without the "Anchor" label.
- **Selection** is by face id, and survives the order, "Load more", and the confirmed chip.
  A selected face that is not in view is counted apart and is never acted on.
- **A focused face that leaves the grid** leaves no focus.
  The inspector keeps it, `C`, Space, and Enter do nothing, and an arrow key goes to the nearest card.
  `C` on the focused face hands the focus to its neighbor.
- **"This is them"** (`C`) acts on the selected faces in view, else on the focused face.
  The faces change at once, and a refused request puts them back, selected again, with the error above the grid.
  The answers are sent one after another, so taking one back never overtakes it.
  An answer on its way is kept across a switch of view or of person.
  What is pending and what was refused are held for each person, and the refusals of one add up until dismissed.
  The "N confirmed" chip shows the confirmed faces dimmed, and `C` on those takes the answer back.
  Nothing is written to Immich.
- **"Move to..."** (`M`) acts on the selected faces in view, at most 500, the API's limit for one move.
  The dialog suggests the people the chosen faces are closest to, searches every person including unnamed ones, and offers a new person and "No person".
  Nothing is chosen in advance.
  "No person" returns the faces to unassigned, and a note says that Immich's recognition can put them on a person again.
  The note is always laid out and only shown when chosen, so choosing moves nothing below it.
  A live move to no person needs `face.update`, `person.create`, and `person.delete`, and a blocked dialog names each one missing.
  An unnamed person is shown with a picture, a face count, and the tail of the id, and a chosen one stays listed.
  With dry run on it says the move is simulated.
  Where the key or the Immich version forbids the move, it says why, and a move is never turned into a simulation on its own.
  The API refuses a move that would leave the person with no face.
  The page leaves that to the API, since it does not know the faces the store leaves out.
- **The report** lists what moved, failed, was not attempted, may have moved, and was not sent, with a plain sentence for each reason.
  It links to the person the faces went to, and offers the undo.
  A simulation has neither.
  Where a new person's create was interrupted or unanswered, it says that a person may have been created.
- **A move to no person** is reported as from the person "to no person".
  Its report has no link, and reads nothing by the holding person's id.
  The moved faces are listed as "Returned to unassigned" where the holding person is confirmed deleted or the run is simulated.
  Else they are listed as "Taken off the person".
  A face found on a person again also failed.
  "Returned to unassigned" leaves it out, so it is listed only under "Failed", and "Taken off the person" keeps it.
  Where faces may still be on the holding person, an alert says so.
  The ways out it gives are undo and deleting that person in Immich.
  Where the delete was sent and could not be checked, the alert says that instead.
  After an unfinished undo it says that faces not back on the person may still be there, and offers to resume the undo.
  A partial run's headline says that some faces may not be unassigned where faces may still be held.
  It says so too where a moved face is on a person again.
  Where the holding person's create was not answered, it says that a hidden person with that name may exist.
  The undo and its report say "from no person", and use their own sentences for a face moved since or already back.
  The history row says "to no person".
- **A started move or undo has one owner**, above both views and the people browser.
  It takes the run from the moment the request is sent, follows it to its end, and acts on that end once.
  So it does not matter which view is shown when the answer arrives, or whether a dialog is open.
  No other move starts while a request is unanswered.
- **After a live move or move undo** the store and the people list are read again, once for each run.
  The view stays on the person.
  The faces the move took leave the selection, and every other selected face stays.
  A dry run changes nothing.
  A banner keeps the run's report a click away, and says when the move was undone or partly undone.
- **A move or undo left before its report was closed** is told wherever the user is in the workbench.
  The faces of that person open its report again.
  The people browser shows its progress and report, as it does a merge's.
  The candidate view and another person's faces show a banner with "View report" once it ends.
  No dialog opens over what is being done there.
  A refusal that arrives after the dialog is gone is shown the same way.
- **One run at a time.** While another run is active, the page names it, and no move starts.
  A move or move undo of this person that is running when the page opens shows its progress.
  A run that starts elsewhere while the faces are open holds off Move to and is named, and opens no dialog.
  The faces are ranked again when a named run that has a run id ends.
  The face detection request has no run id and moves no face, so its end ranks nothing again.
- **Recent merges and moves** on the Status page lists moves and their undos with the merges.
  An old move can be opened, undone, or resumed there.

### People Browser

- **It is the workbench's view when no anchor is chosen.**
  It lists every person with at least one face in a virtualized grid of cards.
  It replaces the anchor dropdown, which does not scale to thousands of faces.
- **A card** shows the person's thumbnail crop, the name or "Unnamed", the face count, and a mark for a hidden person.
  Size S, M, and L reuse the workbench's card sizes and stretch to fill the row width.
- **Controls:** a search box (name substring or id prefix, debounced), Named, Unnamed, or Both, a Hidden toggle, and Min faces.
  Sort is by Face count (descending, the default) or Name.
  The filtered total is also shown.
  Pages of 100 load as the virtualizer reaches them, with the first page giving the total.
  A change to any control starts a new listing at its top.
- **Two actions per card** appear on hover and on keyboard focus.
  "Add faces" opens the workbench on that person with every candidate, which means the Unnamed only chip off.
  "Tag unknown faces" opens it with the Unnamed only chip on.
  Both leave the People, Loose, and Both control on Both, and every chip stays changeable afterwards.
  A click on the card or Enter does "Add faces", and `U` does "Tag unknown faces".
- **The preset is in the URL** beside the anchor as `mode=add` or `mode=unknown`, so a reload keeps it.
  A URL with an anchor and no mode behaves as `unknown`.
- **Change person** in the workbench header returns to the browser with its scroll position, search, filters, and size as they were.
  The browser's state lives above the workbench for that reason.

### Groups Page

The Groups page finds unnamed people who resemble each other with no anchor person (Groups of Unnamed People in section 5).
It merges, names, or hides each group in one action.
It adds no write path of its own.
Every action goes through the confirmation, run, report, and undo of the Merge Flow and Undo Flow below.

- **The grouping job.**
  A distance cap control defaults to 0.30 and stops at 0.5, and no method is offered, so the backend's default ships.
  The Group button starts the job, and the Stop button is on only while it runs.
  The state and the `done` of `total` progress come from `/api/groups/status`, shown as the CLIP scan shows its job.
  Leaving the page stops the polling and never the job, and coming back shows the job's current status and result.
  The page never starts a job on its own.
- **The list.**
  It holds the groups in the backend's order, largest first.
  Each row shows the target's representative face, the number of people, and the total faces.
  The list shows 100 rows and a "Show more groups" button adds the next 100.
- **Out of date.**
  The result is read at the job's own cap when the page opens, when the job finishes, and after a live run or an undo.
  It is read again each time a group is opened.
  That answers 404 once the library has changed since the job, after a merge for example.
  The backend then resets its job to idle, which the page reads the same way.
  The page remembers the last cap that finished, says the groups are out of date, and offers "Group again" at that cap.
- **An open group** shows its members in the workbench's grid.
  The target is the anchor, and every other member is a person candidate, all selected.
  The selection, the inspector, and the lightbox are the workbench's, and a click on a card deselects it.
  The groups answer holds no distance per member and no photo date, so the cards, the inspector, and the lightbox show neither.
  The header shows the group's widest link once, as "all within" that distance.
  The cards are ordered by face count, and Esc goes back to the list.
  The open group is a snapshot read when it was opened, so no status answer closes it while a confirmation or a run is open.
  A change made in Immich before that read shows the out of date notice instead of the group.
  The groups may also have been found again since, for example from another tab.
  Where the clicked group is not among them, the page says so and lists the current groups.
  A change made after that read is not seen, as for an anchor open in the workbench.
- **Three actions** each open the Merge Flow's confirmation for the selected members.
  Merge sends the request as the workbench does.
  Merge and name takes a name typed in a field, which must not be empty once stripped, and sends it as `name`.
  Merge and hide sends `hide`.
  The confirmation says the target will be named or hidden in Immich too, and a dry run says it is simulated.
  The server's 422 for a name when the target or a member is named shows in the confirmation as any refusal does.
  So do its 403 and 409.
- **Disabled states.**
  Every action is off while a merge confirmation or report is open, and while any other run is active, with the reason as hover text.
  A live key whose listed permissions lack `person.update` turns Merge and name and Merge and hide off.
  A dry run needs no permission.
  A run that starts while the group is open opens no dialog, and a merge run is named with a "Show progress" button.
  A key whose permissions are unknown is refused by the merge's own "Merging is off" notice.
- **After a run** the page shows the run's banner, which opens its report.
  The open group closes when the run merged into one of its people or merged one of them away.
  After any other run it stays open, with its selection and typed name, and the banner shows on the list.
  A live run reads the store again and asks for the result again, so the list shows the out of date notice.
  A stopped or halted run sends no name or hide, and the report says so (Merge Flow).
  Recent merges and moves on the Status page lists the run, where its undo is offered.

### Merge Flow

1. **Confirmation** is a modal dialog with the lightbox's focus trap.
   Esc and Cancel close it and send nothing.
   It shows:
   - the anchor's thumbnail, name, and face count.
   - what will be sent, as "N people (F faces) and L loose faces", counting only the selected cards in view.
   - the mode, announced from `/api/status` before the run exists, since the server decides it at the start.
     In dry run it says why ("Dry run is on in Settings, This tool" or "The API key lacks person.merge") and the button reads "Simulate merge".
     Live, the button reads "Merge N people and L faces".
     With dry run off and the key's permissions unreadable or no key set, no mode is announced, since the permissions are unknown.
     The dialog shows "Merging is off" with how to proceed, and the disabled button reads "Merge".
     This reason comes before the untested-version one when both apply.
     The Status page's merge mode then shows it in place of the version refusal, beside the version note.
     On an untested Immich version a live merge shows "Merging is off" with the version, the tested range, and the override.
     The button is disabled and reads "Merge".
   - warnings, each counted and listed.
     They cover selected candidates that share a photo with the anchor, and named people among the sources.
     They cover selected candidates also close to another named person, each listed with that person's name.
     Immich keeps the anchor's name and copies a source's name only where the anchor has none.
     They also cover hidden people, and selected candidates the slider or a filter hides, which are not sent.
   - loose faces that a live key without `face.update` cannot assign.
     The warning says confirming merges the people only, and the request carries `face_ids: []`.
   - a contact sheet with one tile per selected candidate, not per face.
     Each tile has its best face crop, its face count, and the marks the grid cards carry.
     The sheet is virtualized, so thousands of selected candidates stay smooth.
   Confirming posts `/api/merge` with person candidates in `person_ids` and loose faces in `face_ids`.
   A refusal shows its detail in the dialog and leaves the selection intact, and a 409 offers "Show the running merge".
2. **The mode is decided when the run starts.**
   With `dry_run` set the run is a dry run, and Immich is asked for nothing but the face model that the decision record holds.
   Otherwise the key's permissions are read from Immich at that moment.
   A key whose permissions Immich does not report is refused with 403 before anything is journaled, since whether it holds `person.merge` is unknown.
   The refusal's detail is the reason the confirmation dialog gives for the same state.
   A key whose permissions were read and lack `person.merge` makes a run with ids a dry run.
   A request with loose faces against a key lacking `face.update` is refused with 403 before anything is journaled.
   So is a request to name or hide the anchor against a key lacking `person.update`, which the refusal names beside `face.update` where both are needed.
   A dry run needs neither.
   A live run then reads the server version.
   A version outside the tested range, or one that cannot be read, is refused with 403 before anything is journaled unless `IMMICHMERGE_ALLOW_UNTESTED_VERSION=true`.
   An untested version refuses rather than forcing a dry run.
   So a request meant to merge never quietly becomes a simulation the user has to notice.
   A run that is already a dry run, by setting or by key, is not refused on any version.
   A dry run uses `DryRunExecutor`, which answers success for every id and calls nothing, and a live run uses the `ImmichClient` directly.
   The run records its mode, `live` or `dry_run`, in the journal and in its state.
3. **The request is classified before any write.**
   Assignments are re-read, and each requested id is checked against them.
   A person that no longer exists is not attempted with reason `gone`.
   A face that no longer exists is `gone`, and a face that now belongs to a person is `assigned_since`.
   Only the rest go into the journal and are sent.
   What was proposed for each of those is read next, and the journal row and the decision records are written together (section 5, Decision Record).
   A request may also carry `name`, `hide`, or both.
   They name the anchor and hide it in Immich once the merge is done, as the groups view's "Merge and name" and "Merge and hide" do.
   A request with no id in either list only names or hides the anchor.
   It needs `person.update` and not `person.merge`, and it records no `merge` decision, only its `ended`.
   The name is stripped, and a name that is empty after that answers 422.
   Immich sets no length limit on a person's name, so the tool sets none.
   A name for an anchor that already has one answers 422, so that the undo's name restore is always a clear to empty.
   So does a name when any person to be merged is named, since merging gives the target that person's name.
   So a 409 on this route always means a run holds the slot.
   Each of these checks comes before anything is journaled.
4. **The journal entry is written first** to `merge_journal`, before the first merge request.
   `payload_json` is the immutable record of the state before any write.
   It holds the time, the anchor id and name, the assignment generation, and the mode.
   It carries `payload_version`, which is 2.
   An absent key means version 1, which lacks the fields below.
   A request that names or hides the anchor also records `anchor_update`, `{"name": string or null, "hide": bool}`.
   An absent key means no update, so the version stays 2 and every older journal reads as before.
   The `anchor` object holds the anchor's id, name, birth date, hidden flag, favorite flag, color, feature face id, and feature face asset id.
   Each person holds the same fields, plus every face id.
   The birth date is an ISO `YYYY-MM-DD` string or null.
   The feature face asset id comes from the same person query.
   For each loose face it holds its id and asset id.
   It also holds the ids that were not attempted with their reasons.
   This is the recovery record and the basis for undo (Undo Flow below).
   `results_json` holds what the run has done so far.
   It is rewritten before and after every chunk, listing the ids about to be sent as in flight.
   A face group is rewritten before its first face request, listing its loose faces as in flight, and again after its re-read.
   The rest of a group that a 5xx answer or a transport error splits off is written the same way.
   A crash may then name a face that was never sent as in flight, but never names a sent face as unsent.
   So a crash leaves a true record of what may have reached Immich.
   It also holds `kept`, the failed people that the merge is known not to have moved.
   A person is listed where Immich answered, per person or with a 4xx, and the re-read still shows one of its faces on it.
   Immich moves a person's faces all together or not at all, so one face still there means none moved.
   Only the undo of this or an earlier merge reads the list, so no state document carries it.
   At the end the run sets `outcome` and `finished_at`.
   At startup every row still without an outcome, of any kind, is set to `interrupted`.
   For a merge row that sweep keeps the row's `in_flight` list, the people and faces that may already be merged in Immich.
   It also adds an `unsent` list, the payload's people and faces that were never sent and are not settled.
   Both lists appear in the run's state document, so an admin can tell what to check in Immich and what to re-run.
5. **People go first, in chunks of at most `merge_chunk_size` ids (default 50) one at a time** as `POST /people/merge` with `[anchor, ...chunk]`.
   Chunks never run concurrently, and only one run of any kind is active at a time.
   Immich makes the first id that passes its access check the target (section 12).
   A vanished anchor therefore turns a chunk into a merge of the candidates into each other.
   The anchor's existence is therefore confirmed in the assignment re-read immediately before each chunk, and the run stops when it is gone.
6. **Loose faces go out after the people, one call per face**, `PUT /faces/{anchorId}` with body `{"id": faceId}`, sequentially and verified in groups of 50.
   The same anchor check runs before each group, and the group's faces are re-read after it.
   The journal records them alongside merged people.
   **The anchor update goes last**, as one `PATCH /people/{anchorId}` holding `name` and `isHidden: true`.
   It is journaled as an item of kind `anchor`, through the same in-flight write as any other.
   It is sent only when the run was neither stopped nor halted, with the stop checked just before it.
   A face or person that was `gone` or `assigned_since` does not block it, but a failure that halts the run does.
   The update is built from the anchor as re-read just before it is sent, with the stop checked again after that read.
   Immich offers no conditional update, so an edit made in the instant between the read and the write is still overwritten.
   A name is left out where the anchor is named by that read.
   The flag is left out where the anchor is hidden by that read.
   Each field left out is recorded with its reason: `named_since`, `hidden_since`, or `already_hidden` where the anchor was hidden when the merge began.
   Where nothing is left to send, nothing is sent and the status is `unchanged`.
   A live update is verified by a re-read of the anchor, which also brings the workbench's store up to date.
   Grouping leaves out named and hidden people, so a stale store would list the merged group again.
   The outcome is the results' `anchor_update`, `{"name", "hide", "status", "sent", "dropped"}`.
   `name` and `hide` are the request, `sent` holds the fields the update actually carried, and `dropped` the fields left out.
   The undo works from `sent`.
   Its status is `pending` until the update runs.
   It then becomes `sent`, `failed` for an answer Immich refused, or `not_attempted` for a run that ended before it.
   A transport error leaves the re-read to decide.
   An update Immich accepted that the re-read does not fully confirm is `unverified`, since it may or may not have been applied.
   For this update only a 4xx answer is a refusal, and it is `failed`.
   Its `sent` stays so that the report names what was refused.
   A 5xx answer may follow a write that landed, so it is treated like a transport error.
   The undo's anchor update follows the same rule, as the Undo Flow says.
   Undo skips a `failed` update.
   Where Immich answered and the re-read shows a field not applied, that field leaves `sent`.
   After a transport error `sent` keeps every field, since the write can still land after the re-read.
   A dry run sends nothing and reports `would_send`.
   A refused or unverified update is also a failed item of kind `anchor`, so the run ends `partial`.
   The `sent` fields are journaled before the write goes out, so an in-flight journal row holds them.
   A process that ends while it is in flight leaves the anchor in `in_flight`.
   The sweep settles a `pending` update.
   It is `unverified` where the anchor is in `in_flight`, and `not_attempted` where it is not.
   A dry run sends nothing, so its in-flight update settles as `would_send`.
   The undo confirmation names a name or hide that the run sent.
   To the user it is one action: the button reads "Merge 37 people and 12 faces".
   After the 202 the dialog becomes the progress view.
   The total is known, so it shows a determinate bar.
   It also shows text such as "Merging chunk 2 of 3: 50 of 120 people, 0 of 12 faces" ("Simulating" in a dry run).
   The state is polled from `GET /api/merge/{run_id}` every 500 ms until the dialog unmounts.
   "Stop after this chunk" posts the stop and then reads "Stopping..." and stays disabled.
   The dialog cannot be dismissed while the run is going.
   A page load that finds a run from `GET /api/merge/current` reopens the progress view whatever anchor is open.
   A page with merge, move, or turn actions also watches that route while it is open, with one poll that the page's actions share.
   It polls every 3 s while the run slot is free and every 1 s while a run holds it.
   It does not poll while the page is hidden.
   It reads at once when the page shows again, and when a run this tab follows ends.
   A run that starts elsewhere opens no dialog.
   It turns the merge, move, and turn actions off, with hover text naming it, and a line under the actions names it too.
   For a merge run, the workbench and the group view add a "Show progress" button to that line.
   The button opens the progress view.
   Closing the report it ends in follows the same rules as for a run started here.
   A run that the page's own dialog shows is not named behind it.
7. **Each chunk is verified before the next.**
   The anchor's own result must be present and successful before anything else is trusted.
   Otherwise the run stops and the chunk's ids are recorded as failed and unverified.
   Every other id must report success.
   A re-read of assignments must then show every store face the journal recorded for the chunk's people on the anchor and those people gone.
   The faces outside the store are recorded for undo but are not verified.
   A mismatch stops the run after the per-id detail is recorded.
   A dry run skips the re-read verification, since nothing moved, and keeps the anchor check, which only reads.
   When Immich cannot be reached during a chunk, the re-read decides which of its ids merged, so the record never guesses.
8. **Stop** is a request that sets a flag checked before each chunk and each face group.
   The run finishes the chunk in progress and ends with outcome `stopped`, the rest not attempted with reason `stopped`.
   A stop that arrives during the last chunk or group has nothing left to stop in a run with no anchor update.
   That run ends as it would have.
   In a run with one, a stop that arrives before the update still prevents it and ends the run `stopped`.
9. **A final report** lists merged, failed, and not-attempted people and faces.
   The not-attempted reasons are `gone`, `assigned_since`, `stopped`, `anchor_gone`, and `earlier_failure`.
   A run with an anchor update adds one line on how it went.
   The line says whether the anchor was named, hidden, or both, or would be in a dry run, or was not.
   The report dialog opens with one headline per outcome in plain words.
   The headline has the same text for success in both modes, with "Simulated" in front in a dry run.
   It is in the muted good or attention color with an icon.
   A run asked for no people and no faces says what its update did instead, such as "Named Ann" or "Could not hide Ann".
   Its banner, its progress line, and its row in the Recent merges list say the same.
   Its undo dialog, resumed or not, leaves out the warning about new ids and the sentence about moved faces.
   An undo with nothing to count leaves the counts out of its progress line, its journal line, and its Recent merges row.
   Below it are the three lists, each row with a thumbnail, the name or "Loose face", and a plain-word reason or the error.
   Then come the journal id and a Close button.
   A person that has merged away has no record in Immich to read a name or a thumbnail from.
   The journal keeps each person's name and feature face id as captured at confirmation.
   `GET /api/merge/{run_id}` returns them as `people`, a list of `{id, name, feature_face_id}` with `name` null for an unnamed person.
   A live run's state document carries the same list, and the history listing at `GET /api/merges` leaves it out so that the listing reads no payloads.
   A report row takes its label and thumbnail from the grid's candidate when the grid holds one.
   The grid holds one for a report of a run started here.
   Otherwise it takes them from `people`.
   A report opened from the Status page's history therefore shows the recorded name or "Unnamed person" and the feature face's thumbnail.
   The id tail is beside them.
   A person with no feature face id, or whose face no longer exists in Immich, shows the plain placeholder in place of a broken image.
   Closing the report of a run in the workbench refreshes the store and searches again for the open anchor.
   It does so even when the run had another anchor.
   After a live run it also removes merged ids from the selection, which keeps failed and not-attempted ids selected.
   A dry run moved nothing, so it keeps the whole selection.
   A banner above the grid then states the result ("Merged 37 people and 12 faces into the anchor", "Simulated: ...", or "Merge stopped: 50 of 120 people merged"), with "View report" and a dismiss button.
   A report opened from the banner or from the Status page's history changes nothing when it closes.
   A completed or simulated result names the anchor the run recorded, even when a reattached run ends while another anchor is open.
   A partial, failed, stopped, or interrupted outcome uses the attention style, and the banner stays until it is dismissed or the anchor changes.
   The Status page lists the ten newest runs, merges, face moves, and the undos of both together.
   Each shows its time, anchor or the two ends of a move, mode, outcome, and counts.
   It reads `GET /api/merges?limit=10` and the same with `kind=merge_undo`, `kind=face_move`, and `kind=face_move_undo`.
   A click opens that report read-only.
   A merge's report offers its undo (Undo Flow).
   The journal records the outcome, which is the first rule that applies:

   | Outcome | When |
   | --- | --- |
   | `interrupted` | The process ended before the run did, set at the next startup |
   | `failed` | The run halted on something other than Immich reporting an id as failed. The cause was the anchor vanishing, the anchor's own result missing or failed, a verification mismatch, an Immich error, or an unexpected error |
   | `stopped` | A stop request ended the run before everything was sent |
   | `partial` | One of two causes. Immich reported an id as failed and the re-read agrees with the rest, which stops the run. Or some requested ids were not attempted because they were gone or assigned |
   | `simulated` | A dry run with nothing failed or not attempted |
   | `completed` | A live run with nothing failed or not attempted |

### Undo Flow

An undo replays a live merge's journal entry in reverse, as a run of its own kind, `merge_undo`, with its own row in `merge_journal`.
Immich offers no call that undoes a merge.
The run recreates each merged person that is gone and moves its recorded faces back, one call at a time.
A merged person that Immich emptied and failed to delete is not created, and takes its own faces back.
It is not atomic, and a partial undo is journaled and reported like a partial merge.
A stopped, failed, or interrupted undo is resumed by another run, which restores what is left (Resuming below).
The kind is named `merge_undo` because the Orientation tab already runs a kind named `undo`.

1. **Starting.**
   The report of a live merge shows "Undo this merge", both for a run that just finished and for one opened from the Status page's history.
   The button is absent for a dry run, for a run still going, and for a merge that is undone.
   It reads "Resume undo" where an earlier undo left something to restore, and the report then names that run.
   The merge's state document says so with `undo_run_id`, `unfinished_undo_id`, and `payload_version`.
   `undo_run_id` is the journal id of the live undo run that ended the undo, or null.
   `unfinished_undo_id` is the newest live undo run that wrote something, where none has ended the undo, or null.
   A run ends the undo where it took every step, its outcome being `completed` or `partial`, and it or an earlier run wrote something.
   A run that skipped a face as `maybe_returned` does not end it (Resuming, below).
   A `partial` run took every step too, and its report names what it left, such as a face moved since the merge.
   One kind of `partial` run does not end the undo, since a resume makes its failed write again.
   That is a run where a cover, an anchor field, or the delete of the holding person failed.
   A dry-run undo, and a live one that wrote nothing, count for neither field.
   A run wrote something where it restored a person, created the holding person, moved a face, or has an id in flight.
   It also did where it restored an anchor field, which an undo of a merge that moved nothing can do.
   A write that failed as unverified counts too.
   The dialog reads the merge again when an undo ends, so it shows the server's answer.
   The button opens a confirmation that states the counts the merge moved and that each recreated person gets a new id.
   It also states what a version 1 journal cannot restore.
   For a resume it names the unfinished run and says that a person already recreated is not created again.
   Confirming posts `POST /api/merge/{run_id}/undo`, and the dialog follows the run as a merge's does, with Stop, a progress view, and a report.
2. **Refusals come before anything is journaled.**
   A request for an id that is not a merge row answers 404, and one for a dry-run merge answers 422, since it moved nothing.
   A merge that is undone answers 409 naming the run that ended its undo, and one still running answers 409.
   A resume that cannot tell whether an earlier create landed answers 409 too (Resuming below).
   A run of any kind that is active answers 409, the same as for a merge.
   With `dry_run` off, the key's permissions are read.
   Unreadable permissions answer 403.
   A key lacking any of `person.create`, `person.update`, `face.update`, and `person.delete` answers 403 naming the missing ones.
   An undo has no counterpart to a merge key that lacks `person.merge`, so a missing permission never downgrades it to a dry run.
   The version gate is then the live merge's.
   A version outside the tested range, or one that cannot be read, answers 403 unless `IMMICHMERGE_ALLOW_UNTESTED_VERSION=true`.
   With `dry_run` set the run is a dry run.
   It writes nothing to Immich, answers success for every write, and gives each created person a synthetic id.
   Its outcome is `simulated`, and it is not refused on any version.
   A dry-run undo moved nothing, so it does not count as the merge's undo, and a live one can follow it.
   A dry run of a resume reads the earlier runs like a live one, and it does not count either.
3. **What the merge did is classified before any write.**
   A person or a face is returned only where the answer to each of three questions is yes.

   - **Did this merge take it?**
     At most one merge took each person, and only that merge's undo may recreate it.
     Immich moves a person's faces in one step and then deletes the person, which can fail.
     So a person whose old id still exists was taken only where the merge emptied it.
     Such a person holds none of the faces the merge lists, and at least one of them is on the anchor now.
     One that an earlier run of the merge's undo gave a face back to stays taken.
     A merge that recorded a person or a loose face as merged took it.
     Any other merge may have taken only what it reached.
     That is what was in flight when it was interrupted, and a face whose write failed as unverified.
     It is also a failed person that the merge did not list in `kept`.
     The newest merge that reached one of these took it, into whichever anchor.
     A newer merge reaches a person only where it found a face on it.
   - **Is it still to be returned?**
     A face that an earlier run of this undo returned is not moved again (Resuming below).
   - **Is it free of a newer merge's claim?**
     A newer live merge into the same anchor claims the faces it took, by the first question, until its undo has ended.
     The end of that undo ends the claim only, so it changes neither of the first two answers.

   What the merge did not take is skipped as `not_merged`, so a second merge into the same anchor is left alone.
   Assignments are re-read, and each person the merge took is checked first.
   Each of its faces is then one of these:
   - On the anchor now, so it is restored.
   - On another person or unassigned now, so it is skipped with `moved_since`.
   - Not placed by the re-read, so it is skipped with `unverifiable`.
     The store leaves out some faces that Immich holds, such as hidden ones.
     A face that is neither on the anchor nor in the store may be deleted, or may be one of those.
   The safety rule is that a face is sent only if a re-read showed it on the anchor.
   That re-read is the one just before its group, of at most 50 faces.
   A face the re-read cannot place is never sent.
   A face moved after the classification is skipped at that group's re-read.
   A person with no face to restore is not recreated, with reason `nothing_to_restore`.
   A face that a newer merge claims is skipped with `moved_since`, and undoing that merge returns it.
     A face that a newer face move put on the anchor is skipped the same way (Moving Faces).
   A loose face the merge assigned is restored when it is on the anchor now.
   One that is on another person or unassigned now is `moved_since`, and one the store no longer holds is `gone`.
   A loose face the merge did not take is `not_merged`.
   So is a loose face the merge did not record as merged that is unassigned now, such as one in flight that never went out.
   The plan also records the anchor's cover as the undo finds it, before any face moves.
   An anchor that no longer exists answers 409.
4. **The journal entry is written first.**
   The row's `payload_json` holds `payload_version`, which is 1 for an undo, and the merge's id and payload version.
   It holds the anchor id and the classified plan.
   `resumes` lists the earlier undo runs it continues, and `newest_person` is when Immich made its newest person.
   That is read before the run creates any person, and it comes from Immich's own database, so no two clocks are compared.
   The plan lists each person to restore with its old id and the fields to restore.
   It lists the person's faces to restore, and its skipped faces with their reasons.
   It lists the people skipped, the loose faces to restore and those skipped, and what the anchor's own restore may do.
   `results_json` is rewritten before and after every write, so a crash never names a sent write as unsent.
   Each created person's new id is recorded the moment its create returns.
   A face group is journaled as in flight before its first request, as a merge's is.
   A person's create is journaled as in flight with the person's name, so a crash right after it still names the person.
   The holding person's id is recorded as soon as it exists, and whether it was deleted.
   The restored people and the holding person record the faces moved, so a sweep can tell them from the faces never sent.
   Each restored person records the cover it showed after its last face group, and `anchor_cover` is the anchor's.
   The startup sweep sets an unfinished undo row to `interrupted`, keeps its results, and adds `unsent`.
   `unsent` lists the planned people and faces that no result accounts for, and `in_flight` lists those that may already be done.
   A running undo's state document carries both.
   The outcomes are the merge's: `completed`, `partial`, `failed`, `stopped`, `simulated`, and `interrupted`.
   A run is `partial` when a write failed or an id was not attempted.
   It is `partial` too when a face was skipped for a reason other than `not_merged`, or the holding person was not deleted.
5. **People go first, one at a time.**
   A person's faces are read again just before its create.
   If none is on the anchor now, the person is skipped as `nothing_to_restore` and never created.
   If the anchor is gone, the run ends as `failed`.
   A person that Immich emptied and did not delete is not created, and its faces move back to it under its old id.
   Its fields are left as they are, and it is created only where Immich deleted it by its turn.
   Otherwise `POST /people` sends the name, birth date, hidden flag, favorite flag, and color, and the new id is journaled.
   A version 1 journal holds the name and the hidden flag alone, so only those are sent.
   The person's faces then move back with `PUT /faces/{newPersonId}` and `{"id": faceId}`, in groups of 50.
   A re-read after each group must show every sent face on the new person.
   It reads the full face lists of the new person and the anchor, which hold faces the store leaves out.
   A face found on the anchor or on another person after its call is a mismatch that stops the run.
   A face found on neither list, and absent from the store, no longer exists.
   It is recorded as failed, as a merge records it, and the run goes on.
   For every write of an undo, and for a merge's face moves, only a 4xx answer is a refusal.
   A 5xx answer or a transport error may follow a write that landed.
   Neither stops the run on a face when that re-read shows the face landed, and the faces after it follow.
   Only a refusal, or a face the re-read shows elsewhere, stops it.
   An undo's face whose own call was not answered, and that is still where it was, is `unverified`, as the write can still land.
   A merge records its own such face as a verification failure.
   The merge's face groups use the same sender, and both record a face that no longer exists as failed without stopping.
   Then `PATCH /people/{newId}` sets `featureFaceAssetId` from the recorded asset id, only when the recorded feature face is among the faces restored.
   A re-read checks that the person's feature face is the recorded one, and it decides after a 5xx answer or a transport error too.
   A feature face that fails to restore is recorded and does not stop the run.
   A create or a face move that Immich refuses stops the run as `failed`, with the rest not attempted for `earlier_failure`.
   An unexpected failure first records the faces already sent as failed and unverified, so none is listed as not attempted.
   Stop is checked between people and between face groups.
   It is not checked before a person's first group.
   After a stop, or a halt other than the anchor's disappearance, the anchor step still runs if a face landed.
   After an unexpected exception it does not run, and the report shows the anchor as not reached.
   The admin then checks the anchor's name and cover.
   So the anchor does not keep a name that now sits on two people.
   The halt or stop that ended the run stays its outcome and reason, and its error comes first.
   The anchor step may then fail, for example where the anchor vanished or a re-read failed.
   That failure is recorded after the error as its own text.
   A stopped run therefore still ends `stopped`, and its unsettled items still read `stopped`.
   A person left empty is deleted with `DELETE /people/{id}`, journaled as its own write.
   That happens when its faces left between the reads, or when the run halted, was stopped, or failed before any face landed.
   The report then lists it as created and removed.
   The reason is `nothing_to_restore` where no face was still on the anchor, and `run_ended` where the run ended before a face moved back.
   An empty recreated person is kept, not deleted, where a face sent to it failed as `unverified`, since Immich can still apply that write.
   The report lists that person as restored with no faces, and the undo stays open.
   A resume uses it, or creates it again where Immich has deleted it and the face is still on the anchor.
   After a 5xx answer or a transport error on the delete of an empty person, a re-read decides whether the person is gone.
   Where the delete is refused, or the re-read still finds the person, the report names the new id so an admin can remove it.
   A person an earlier run recreated is never deleted this way.
   A create that ends in a 5xx answer or a transport error may have left a person whose id is unknown.
   The report says so, naming the person.
6. **Loose faces return to unassigned through a holding person.**
   No Immich call returns one face to unassigned.
   Deleting a person leaves its faces unassigned, since the group's reference in each face is set to null on delete.
   The run creates one hidden person named "ImmichMerge holding" and journals its id.
   It moves the loose faces to it in groups of 50 with the same verification.
   It then calls `DELETE /people/{id}`, which needs `person.delete`, and re-reads.
   The holding person must be gone, and each face that the re-read still holds must be unassigned.
   A face the re-read does not hold counts as released without a check, but only once the holding person is confirmed gone.
   While it still exists, its faces still sit on it, so none counts as released.
   A stop or a failure during the moves still deletes the holding person, so the faces moved so far are released.
   A delete that Immich refuses, or that a re-read does not confirm, makes the outcome `partial`.
   A 5xx answer or a transport error on the delete leaves the re-read to decide whether the person is gone.
   `delete_sent` is journaled before the request goes out, so an interrupted run reads "may have been deleted".
   Where the re-read itself fails after the delete was sent, the holding record has `delete_sent` and an unknown `deleted`.
   The report then says the request was sent and its effect is unchecked, and the run ends as `failed`.
   The report names the holding person's id and says that an admin can look for it in Immich.
   A create that ended in a 5xx answer or a transport error may have left the holding person, and the report says it may exist.
7. **The anchor comes last.**
   Its cover is restored only where the undo moved the cover face away.
   Immich picks a random replacement when a cover face moves away.
   The status is `unchanged` where the starting cover face is not one the undo moved, or the cover is the recorded one already.
   A cover the user picks during the run, when the starting cover was a face the undo moves back, is overwritten.
   That cannot be told apart from Immich's own replacement.
   Otherwise the cover goes to the cover the merge recorded, if that face is still on the anchor.
   That uses `PATCH featureFaceAssetId` and a re-read, and the write is settled as soon as it is verified.
   With the recorded face not on the anchor the cover is left and the status is `not_restored`.
   A resume can also find that an earlier run moved the cover, and that the anchor shows another cover than that run left.
   It leaves that cover, with the status `changed_since` or `maybe_moved` (Resuming, below).
   A merge that named or hid the anchor is reversed by the same step, from the merge's `anchor_update`, and only for what the run set. A run that only named or hid the anchor is undone by that step alone, and it needs the same permissions as any undo.
   An update Immich refused, dropped, or never sent set nothing.
   One that is `unverified`, or `pending` with the anchor in `in_flight`, counts as set for the fields it carried, and the current values decide.
   A `pending` update with no anchor in flight is treated as never sent, for a journal the sweep did not settle.
   The name is cleared only where the anchor still holds the name the run sent, and it takes the place of the copied-name rule below.
   The hidden flag goes back to `false`, its value when the update was sent.
   That happens only where the anchor is hidden now and the run sent the flag.
   A name changed since is `changed_since` and a flag changed since is `unchanged`, and neither is written.
   A field that a later live merge into the same anchor set is that merge's, as a face is.
   That merge's journal records the anchor as it began.
   So a name or birth date that was empty then, or a flag that was off, was not left by this merge.
   A value there now is kept, whether the later merge sent it, copied it, or the user set it since.
   A later merge that was asked to hide an anchor already hidden sent nothing, but it wants the anchor hidden too.
   While a later merge that hid the anchor or was asked to is not undone, the flag stays, with the status `later_merge`.
   So undo such merges newest first to get the anchor back.
   Undoing the older one first leaves the anchor hidden, since the newer one sent no flag to reverse.
   If none of the newer merge's faces are left to move, its undo writes nothing and never counts as finished.
   The older undo then keeps reporting `later_merge`, and the user unhides the anchor in Immich.
   The report's `hidden` status uses the same words as the others.
   A merge copies only the first merged person's name, and the first birth date, onto an anchor that has none.
   The undo therefore clears the anchor's name or birth date only in one case.
   The anchor had none before the merge, and the current value equals the one Immich copied.
   The person it came from must also have a face this run, or an earlier one it resumes, restored.
   A person skipped at its own re-read, or created and removed empty, does not count.
   The status is `kept` where the anchor had its own, and `changed_since` where the value is not that one.
   The anchor is read again just before the comparison, so a rename made meanwhile is kept.
   Clearing is one `PATCH` with an empty name, a null birth date, and `isHidden: false` where the merge hid the anchor.
   Immich's update accepts these at `v4.0.0` (`dtos/person.dto.ts`, `services/person.service.ts`).
   A re-read then checks that they are cleared, and a field that is not is reported as failed.
   An anchor that vanishes meanwhile ends the run as `failed`.
   A refused update is `failed` with no re-read.
   A 5xx answer or a transport error may follow a clear that landed, so the same re-read decides each field.
   A field it shows not cleared is `failed` with an `unverified` failure, and a field it shows cleared is `restored`.
   Where that re-read itself fails after the clear was sent, the report records the clear as unverified and the run ends as `failed`.
   The report then shows each field the clear covered as `failed`, since its effect is unchecked.
   A version 1 journal holds the anchor's name but no birth date and no cover.
   Its name is cleared by the same rule, using the first merged source's name.
   Its birth date is `not_recorded`, and its cover is left.
8. **The report** is the run's state document, and `GET /api/merge/{run_id}` serves it from memory or the journal.
   It lists the restored people with the old id, the new id, the name, the faces restored, and the feature face's status.
   It lists the skipped people and faces with a plain-word reason, the failed writes, and the ids not attempted.
   An interrupted run lists its in-flight ids as "May already be done in Immich" and its unsent ids as "Not sent to Immich".
   It hides an empty "Not attempted" list then.
   It gives the anchor's three statuses, the holding person's id and whether it was deleted, and the loose faces released.
   For a version 1 merge it lists what could not be restored.
   That is the birth date, favorite flag, color, feature face, and the anchor's birth date.
   The reasons are `not_merged`, `moved_since`, `maybe_returned`, `unverifiable`, `nothing_to_restore`, `run_ended`, `gone`, `stopped`, `anchor_gone`, `earlier_failure`, and `restored_person_gone`.
   A resume adds `already_restored`.
   A run with no earlier one gives `restored_person_gone` only for an emptied person that vanished during the run.
   That person held another face when the run classified it, since one with no face is created again.
   A person that Immich had not deleted has the same old and new id.
   It marks each person an earlier run recreated as `resumed`, and `faces_resent` counts the faces it sent again.
   The Status page's history lists undo runs with the merges, newest first, each marked "Undo of merge N".
   The merge's report then says which run undid it.
   A new person has a new id, so anything outside the tool that pointed at the old id does not follow.
   Immich's sharing rows on the deleted person are not restored.

**Resuming.**
A resume is an undo run like any other, with its own row and the steps above.
It first reads every earlier live undo row of the merge that wrote something, oldest first, so it works from `state.db` alone after a restart.
Those rows and one fresh read of Immich decide its plan, which holds only what is left.
A face or person an earlier run restored that is still in place is not planned again.
Such a person is listed as `already_restored`.

- **One person for each merged person.**
  The rows map each merged person's old id to the one person that takes its faces.
  That is the one an earlier run recreated for it, or the merged person itself where Immich had not deleted it.
  That person takes the rest of the faces, and nothing is created.
  It keeps the name and fields it has now, so a rename made meanwhile stays.
- **A restored person that is gone.**
  Where a face reached it, the user deleted it or merged it into someone, so it is not created again.
  That would split the merged person or reverse the user's choice.
  Its faces still on the anchor stay there, with the reason `restored_person_gone`.
  The report counts them, says why, and lists each one, so the user can reassign them in Immich.
  Where no face reached it, it is created again, since Immich deletes a person with no faces each night (section 12).
  A run cut off before the first face landed leaves such a person, and it is normally gone the next day.
  No face reached it where none is recorded on it and every face in flight to it is on the anchor now.
  A face in flight that a merge begun after that run lists had reached it, as below, so that person is not created again.
- **A create that was never answered.**
  A crash, a 5xx answer, or a transport error can leave a person whose id is unknown.
  Faces move only after the answer, so such a person holds no face, and it was made after the run's `newest_person`.
  The resume looks among the people made since then that no undo run, of this merge or another, has journaled.
  It also leaves out a person that a later merge lists with a face, since that one can be somebody else.
  Where it was the lost one after all, two people of one name are left, and the user can merge them.
  It takes the one that holds no face and has every field the create sent.
  With no match the create never landed, or Immich deleted the empty person since, and the person is created.
  Merged people with equal fields send equal creates, so several people can match, and none is taken twice.
  Each takes the oldest match left, so a create lost in an older run does not take the person a newer run made.
  More matches than there are such creates answer 409 with their ids, and the user deletes them in Immich and resumes.
  A new person of the same name that holds some of the merged person's faces answers 409 too.
  Someone moved them there by hand, so the user moves them back to the anchor and resumes.
  A merged person with no face left on the anchor is not looked for, since nothing would be created for it.
- **A change made between the runs is kept.**
  A face an earlier run restored that is on the anchor again was put back there since, so it is skipped with `moved_since`.
  An anchor field that an earlier run cleared, or found empty, is settled, and a value there now is the user's.
  A cover is set only where it is still the one the earlier run last saw, on the anchor and on a restored person.
  The anchor may show another cover while the one the run last saw is still among its faces.
  The user picked that cover, so it is `changed_since`.
  A run cut off within a group can also move the cover away before it reads what Immich put in its place.
  That cannot be told from the user's pick, so the cover is left and its status is `maybe_moved`.
  A name or birth date copied from a person that an earlier run restored is cleared too.
  That person must still hold one of its own faces.
- **The faces in flight when a run ended.**
  A run sends one group at a time, so this is at most one group of 50 faces for each run.
  One of these faces that is on the anchor now never landed, or landed and was put back by hand.
  The faces go out one at a time and in order.
  So a later face of a group found on the new person shows that the earlier ones of that group landed.
  A merge lists only faces that are off its anchor, the anchor's own entry in a merge of the anchor into another person aside.
  So one that a merge begun after that run lists had left the anchor, and was returned.
  Neither kind is sent again.
  One that only the order shows as returned, and that is on the anchor now, may never have moved back.
  A later face moved to the new person by hand looks the same as one the run landed there.
  It is skipped as `maybe_returned`, unless a newer merge or face move claims it, which leaves it `moved_since`.
  The run is then `partial`, and the undo stays open.
  A loose face is judged the same way, by the loose faces sent after it.
  A later resume ends the undo once each such face is off the anchor, through `Move to...` or by hand.
  Where the later faces that showed it are back on the anchor, the resume sends it again instead.
  They must be put back in Immich itself.
  A face put back with `Move to...` is claimed by that move, so it stays, and the resume ends the undo.
  A loose face that a run recorded as released stays proof wherever it is.
  One on no person that no run recorded as released proves nothing in one case.
  That is where a face move begun after the newest run with loose faces in flight unassigned it, and has not returned it.
  A face that no run recorded as released, and that the store no longer holds, is no proof.
  The rest are sent again, and the report says how many.
  The groups of several runs that were cut off are kept apart, since a face of one proves nothing about another.
  A face stays in doubt until a run records it or sends it again.
  So where no later face of its group shows it returned, a face that someone put back by hand can move again.
  Nothing in Immich or the journal tells the two cases apart.
- **A holding person that was left.**
  The resume uses it for the rest of the loose faces and then deletes it.
  It does so only where the person still has the holding name and holds none but this merge's loose faces.
  Any other is the user's by now, and is left alone with its faces.
  One that was left empty may be gone, since Immich deletes it, and the resume then creates another for the faces left.
  One whose create was never answered is not looked for, since an empty hidden person splits nobody.

**Limits.**
An undo reads the journal and Immich as it is now, which leaves these cases.

- Undo the newest merge first.
  An older merge undone first skips the faces the newer one claims, and its undo cannot run again once it has ended.
- Where Immich gave no answer for a person, the tool cannot tell its own merge from one made by hand.
  The same holds for a merge journaled with no `kept` list.
  Its undo may then recreate a person that the user merged by hand, or give back every face the user moved off one.
- A face in flight when an undo was cut off, then put back by hand, can move again where nothing shows it returned.
  That is where no later face of its group reads as returned, and no later merge lists it.
- A face skipped as `maybe_returned` that someone put back on purpose keeps the undo open while it is on the anchor.
- A loose face whose write went unanswered, and that Immich applies after the merge's re-read, stays on the anchor.
  The undo skips it as `not_merged`, since it cannot tell it from one that the user or recognition assigned later.
- One face in flight that was moved by hand can hold back its whole person.
  That happens where no face is known to have reached the recreated person, and Immich deleted it while it was empty.
  A later merge that lists that face has the same effect.
  So resume a cut-off undo first.
- Immich can move a person's faces and then fail to delete the person.
  Where that person gets a new face and is merged again, the later merge took it, and the first merge's faces stay on the anchor.
  Where the user moves one of its old faces back to it by hand before the undo, the rest stay on the anchor too.
- A person whose merges into two anchors both got no answer is recreated by neither undo, even where Immich finished the first one late.
  The newer merge counts as the one that took the person.
- A loose face that an earlier run of an undo released, and a later merge then listed, can read `not_merged` in place of `moved_since`.

### Quality Bar

- **States:** loading (a spinner with Cancel), empty (with a hint to raise the cap), and error (with retry).
  The other states are cancelled (with a way to start again) and startup indexing (a spinner with Cancel).
  All are designed, not left to defaults.
- **Unknown duration:** an operation of unknown duration shows the `Busy` spinner with a label and a Cancel button.
  It never shows an indeterminate progress bar or any infinite animation without a Cancel.
  The one exception is a short write that cannot be cancelled, such as storing a bulk accept, whose label says so.
  Under `prefers-reduced-motion` the spinner is a still icon and the label carries the state.
  A progress bar appears only where the progress is real, such as the merge.
- **No layout shift:** every image sits in a fixed-ratio box.
  A dialog opens centered and then holds its bottom edge, so content that arrives later moves up and the buttons stay in place.
  Resizing the window centers it again.
- **Accessibility:** visible focus rings, a roving tab index on the grid, and WCAG AA contrast.
  Distance and warnings are never conveyed by color alone, and reduced motion is respected.
- **Themes:** neutral dark by default for photo review, plus light.
- **Scale is the normal case.**
  An anchor with 10,000 or more candidates, nearly all of them single faces, must be as comfortable to work as one with 50.
  Band-level selection, range selection, and lightbox stepping exist for this.
- **Budgets:** smooth scrolling with 10,000 candidates, slider response under 50 ms, and inspector image under 300 ms from cache.

## 8. Testing

Three tiers, each answering a different question.
No test ever writes to a real library.

### Tier 1: Synthetic Corpus, in Git

A deterministic generator, seeded, committed as code in `tests/synthetic.py`, with the photos drawn by `tests/synthetic_images.py`.
Its output is generated at test time rather than committed.

- **Embeddings:** identities placed on the unit sphere with several appearance modes each, split into over-fragmented "people" at controlled distances.
  The corpus includes look-alike identities at confusing distances, co-occurrence photos, loose faces, and a named and unnamed mix.
  The generator takes a "minimum faces" parameter that turns small clusters into loose faces.
  A test asserts that each named identity is recovered whole, starting from its largest person, at 1, 2, and 10.
- **Images:** procedurally drawn faces whose features derive from the identity seed, with per-face variation, composed into photos of 1 to 5 faces at known boxes.
  A reviewer can see at a glance whether a grid holds one identity.
  A pixel test can check that each crop lands on its box.
- **Sizes:** small (about 30 identities, 600 faces) for unit and browser tests, and large (350,000 faces) for performance.
- **Stub Immich:** an in-process server implementing the endpoints used, including people, faces, merge semantics, image rendering, admin config read and write, and injectable failures.
  `tests/stub_server.py` serves it over real HTTP beside the app, for browser tests and manual review.
  Its `--host` option binds both servers, so a browser container on a Docker network can reach them.
  Its `--live` option starts the app with `dry_run` false.
  `--merge-delay` slows each merge call, each edit write, and each person an undo creates.
  `--merge-fail-positions` fails the people at the given 1-based positions of the candidate list of the first anchor in `/api/people`.
  That lets progress and partial-failure states be captured.
  It also seeds pairs of photos with chosen CLIP embeddings for the Duplicates page, one of them a crop on which the engines disagree.
  It passes those embeddings as `duplicate_reads`, so the CLIP scan stays unconfigured there.
- **Covers:** engine exactness against brute force, exemplar-path recall, and chunking and verification.
  It also covers partial failure, stale-response races, the settings write flow, and every browser test in section 9.
  Every answer a test gets from a supported route is checked against its model (section 5, Scripts).

### Tier 2: Real Immich, Public-Domain Photos

A disposable Compose project (Immich server, machine learning, Postgres, Redis at a pinned version) with its own project name and throwaway volumes.
It is torn down after the run.

- **Corpus:** a manifest in git listing each image's URL, SHA-256, license, and identity label, plus a fetch script and a local cache.
  NASA astronaut portraits and crew photos are the suggested source.
  They are United States government works, with many photos per person across years, and group shots.
  The implementer confirms each image's license and records it.
  Image files are committed only if link rot justifies downscaled copies.
- **Procedure:** upload through the API and wait for detection and recognition at a strict distance so people over-split.
  Then name one cluster per identity and run the tool against it.
  Repeat with minimum recognized faces at 1 and at 3.
  The run then covers both single-face people and loose faces, including the real loose-face assignment call.
- **Covers:** the schema check and SQL against a real Immich schema, and ranking quality against the labels.
  It also covers the CLIP detector's `/ping` and `/predict` calls and its `smart_search` read (section 14, CLIP Detector).
  It also covers a smart search with the creation-time filter the schedule sends (section 14, Suspects).
  It also covers real merges through the real API, key-permission handling, the journal, and the settings write flow.
  It also covers a merge of people and loose faces followed by its undo.
  A second merge has its undo cut off twice, by a lost answer to a create and by a stop.
  It is then resumed to the end.
  The check reads Immich's database for each recreated person's fields and faces and the anchor's faces.
  It also reads the deleted holding person, and the loose faces left unassigned and still present.
  That flow writes a real config and real user preferences.
  It also covers the Orientation tab's apply and undo, with the direction Immich draws each turn in and the stored size it leaves (section 14).
  It also covers one full pass over HTTP alone, with the tool as its own process.
  That pass turns a photo and merges a person, and undoes both.
  It checks the merge's decision records against the uploaded files, Immich's own face boxes, and the admin config.
- **Version matrix:** the same run against each supported Immich version, the ones `tests/tier2/versions.json` lists.
  Each run uses the database image that version's Compose file names, except the PostgreSQL 14 twin.
  This catches schema drift and removed endpoints, and it sets the tested range the version gate on writes enforces.

**Running the harness:**

- `uv run python scripts/tier2.py` runs every version in `tests/tier2/versions.json` at minimum recognized faces 1 and 3.
  `--version`, `--min-faces`, and the four `--*-timeout` options narrow or bound a run, and arguments after `--` go to pytest.
- `uv run python scripts/tier2_corpus.py fetch` downloads and verifies the corpus alone.
  Images live in `${XDG_CACHE_HOME:-$HOME/.cache}/immich-people-merge/tier2-corpus`, one file per SHA-256.
  Wikimedia answers a burst of requests with a 429, so the fetch waits out `Retry-After`, and a cold cache can take minutes.
  The workflow falls back to the images an earlier manifest cached, so a manifest edit downloads only what is missing.
  Wikimedia has served a hosted runner other bytes for a photo whose rendering was unchanged elsewhere, which fails its check.
  The manifest holds 50 images of 9 identities, 45 single-person portraits and 5 group shots.
  Each is a United States government work whose Commons file page carries a PD-USGov template.
  Most URLs name Wikimedia's 1280 pixel rendering of the original, since originals are throttled much harder than renderings.
- Each run gets a project named `ipm-tier2-<version>-m<minimum faces>-<random>`, with named volumes and ports published on 127.0.0.1 only.
  The replay proof's second library gets one named `ipm-tier2-<version>-replay-<random>`.
  Every Compose command names that project, so no other container, network, or volume is read or changed.
  `down -v` runs on success, on failure, and on SIGINT, SIGTERM, or SIGHUP.
  The driver then lists the project's containers, networks, and volumes to prove none remain.
- `tests/tier2/compose.yml` holds the four services, and `tests/tier2/versions.json` copies the images from each version's own `docker-compose.yml` at its tag.
  Adding a version means adding its entry and its matrix line in `.github/workflows/test-immich-tier2.yml`.
  Tier 2 keeps one PostgreSQL 14 twin, for the highest tested version, since 4.0 still runs on that image.
  Adding a newer version renames the twin to `<version>-pg14`, retags it, and updates its matrix line in `.github/workflows/test-immich-tier2.yml`.
- The driver waits for the server, the schema, and the machine-learning service's ping, and creates the admin.
  A face or smart search job that ran before the service answered can end recorded as completed, with no row.
  It sets recognition to a maximum distance of 0.3 with the minimum faces under test.
  It also turns off OCR and duplicate detection, and leaves CLIP on so `smart_search` holds a row for every asset (section 14, CLIP Detector).
  It then uploads the corpus.
  The manifest gives three portraits an `exif_orientation` of 3, 6, and 8.
  The driver uploads those with their pixels turned and the EXIF orientation that turns them back.
  It waits until every queue is idle and the face and embedding counts hold still.
  It names one person per identity, the one holding most faces from that identity's single-person portraits.
  At minimum faces 3, recognition can leave no identity split, so the driver always splits one itself.
  It moves half the portrait faces of the identity whose named person holds the most to a new person.
  The ranking and merge tests therefore always have a second person to find.
  Every wait is bounded and ends as met, timed out, or the check failing, and the driver logs which.
- **The replay proof** shows that an export brings a library that never saw the first one to its answers.
  It takes each version's run at minimum recognized faces 1, and is left out where `--min-faces` leaves that setting out.
  After that run's suite, `test_tier2_replay_answers.py` takes back every edit, name, and hiding.
  Through the tool it then names one person per identity and puts that identity's faces on it.
  It turns two photos, dismisses one turn, marks two people not the same, and confirms one face.
  It returns one face of a named person to unassigned, and saves the export.
  It also chooses three files to rewrite, one of them a turned photo, and one to leave out.
  The driver then starts one more project at minimum recognized faces 1, after the first is removed.
  It holds those three files with a comment tag added, which changes the SHA-1 and no pixel, and lacks the one left out.
  Nobody is named or split there, and the driver writes both key tables with each image's SHA-256 as its key.
  There `test_tier2_replay.py` first puts the returned face on its person's target, where recognition did not.
  It runs `scripts/replay.py`, as a dry run without tables and then with `--live` and both.
  It checks the result in Immich's database and API and in the tool's `state.db`, and that a second start sends nothing.
  Before the dry run, that file runs `scripts/replay_score.py` in its graded mode, at the cap of 1.
  It checks that the run changes nothing, that the counts add up, and that each turn of the file is `missed`.
  It also checks that every matched face off its person's target is in a candidate or `never_proposed`.
  A `right` or `wrong` grade has to agree with the corpus labels of the portraits.
  The accepted mode is not run there, since the replay needs that library untouched.
  Arguments after `--` do not reach these two files.
- The suite is `pytest -m tier2` over `tests/tier2`.
  It is skipped unless the driver's environment is set, so an ordinary `pytest` run never needs Docker.
  The `database_url` and `api_key` fixtures in `tests/tier2/conftest.py` carry `IMMICHMERGE_TEST_DATABASE_URL` and the tool's key.
  The suite builds `PostgresSource` with the admin's user id as the owner, and runs its real merge and loose-face assignment through `MergeManager` and `ImmichClient`.
  After the merge, a `Workbench` refresh shows the merged people gone and their faces on the anchor.
  The driver also runs the database-gated tests of the ordinary suite against the stack, since they read `IMMICHMERGE_TEST_DATABASE_URL`.
- The crop test asks the app for the face crop of each of those three portraits.
  The stored box has to lie where the face is in the upright photo.
  The crop has to match that part of the photo, the right way up.
- The ranking test searches from each named person at the default cap of 0.6 and measures how many of the identity's other people it finds.
  Over ten hosted runs up to 2026-12-17, the recall at minimum faces 1 was 0.607 to 0.778 over 7 to 9 identities.
  The runs covered 3.4.2, 3.4.3, `v4.0.0-rc.1`, and `v4.0.0-rc.3`.
  The recall moves as much between runs of one version as between versions, so one run inside that range does not show a regression.
  The precision was always 1.0, and no person of another identity ranked above one of the same identity.
  At minimum faces 3 the recall and the precision were always 1.0, over 1 to 3 identities.
  At minimum faces 3 few identities keep a second person holding only their own portraits, so the measurement covers few.
  It always covers the split the driver makes.
  The test asserts that no inversion occurs and that recall and precision exceed 0.5.
- With CLIP on, each version's job runs both settings and the replay proof in about seven and a half minutes on a hosted runner.
  That includes the image pulls and the server start.
  The replay proof takes under two of those minutes.
  The drain, which now waits for smart search too, took about 65 seconds per project.
- `.github/workflows/test-immich-tier2.yml` runs one job per version on `workflow_dispatch` and weekly.
  The weekly run finds a break that a changed image brings within a week.
  It does not notice a photo removed from Wikimedia while a cache still holds it.

### Tier 3: A Disposable Copy of a Real Library, Dry-Run

The tool runs against a disposable copy of a real library, for example a filesystem snapshot clone of the Immich database and media.
The copy runs its own Immich server, never the live one, and the tool uses a read-only database role.
The first run is a dry run, with an API key lacking `person.merge`, which forces dry-run.

- **What it proves:** the whole workflow on real unmerged faces at real scale, and real performance.
  A dry run changes nothing in Immich, so the same unmerged state returns after every run with no snapshot to take or store.
  The report is labeled "Simulated" and the selection stays in place.
- **Settings writes** are proven on the copy before they are ever enabled against a live Immich.
- **Data rule:** real faces never enter git, pull requests, or issues.
  Screenshots from this tier stay on the tester's own machine.
- **Optional benchmark export:** a command writes embeddings and assignments (no names, no images) to a local file for repeatable performance runs.
  Embeddings are biometric data and are never committed.
- **Only if dry-run proves insufficient:** real merges against the disposable copy, with media mounted read-only and jobs paused.

### Going Live

Merges are enabled by issuing a key with `person.merge` and turning `dry_run` off.
The first real merge is one candidate, checked in Immich.
Then ten.
Then normal use.

## 9. Visual Verification Environment

Implementation and visual verification run on a Linux Docker host.
No other operating system is required.

- **Browser:** Playwright's official container image (`mcr.microsoft.com/playwright`, pinned to the `@playwright/test` version), on a private Docker network with the app and the Tier 1 stub.
  No browser libraries are installed on the host.
- **Screenshots:** viewport-only PNGs at 1280x720, 1920x1080, and 2560x1440, device scale factor 1.
  Never capture an image wider or taller than 3,000 pixels, since the agent's image reader rejects it.
  The agent opens each screenshot with its image-capable file reader, critiques it against section 7, and iterates.
- **States to capture:** startup indexing, populated grid, slider at three positions, inspector, lightbox zoomed, and selection.
  Also capture the Duplicates page empty, with a pair, after an answer, on a revisit, and with its shortcut help.
  Also capture confirmation, progress, partial-failure report, empty, error, and the Pipeline, Settings, and Status pages, in both themes.
- **Assertions, not just pictures:**
  - Dragging the slider issues no candidate request, and the card count never reaches zero mid-drag.
  - A delayed first response cannot overwrite a newer anchor's results.
  - Keyboard navigation and range selection work without a pointer.
  - Merging 120 selected people produces three sequential chunk calls to the stub.
  - Moving the pointer from a card to the inspector leaves the inspector unchanged.
- **Merge specs:** each spec that starts a live run gets a stub of its own, because a live merge changes the library it runs against.
  `run.sh` starts two besides the default pair, both on the small corpus: `merge` with `--live --merge-delay 1`, and `mergefail` with `--live --merge-fail-positions 2,4`.
  The specs cover the confirmation, a live merge with a loose face, a dry run, and Stop.
  They also cover a reload during a run, a partial failure that keeps the failed person selected, and Esc returning to the browser.
  Cancel and Esc on the confirmation are checked by a route spy that counts the posts to `/api/merge`.
  The faces specs share the `merge` stub and undo every move they make, so the other specs find the library as it was.
  The progress, partial-report, and live-confirmation screenshots serve state documents built from real candidate ids, since a live run per screenshot would use up the library.
- **Repeatability:** `frontend/e2e/run.sh` runs the stubs and Playwright in containers on a private network that it creates and removes.
  The synthetic corpora hold at most about 5,000 candidates for one anchor.
  So the 10,000 candidate timing repeats a real response under new ids through route interception.
- **Flicker check:** record a Playwright trace or video of a slider drag and review it.
- **Maintainer review:** synthetic-corpus screenshots go to the maintainer for review.
  Final acceptance is the maintainer using the Tier 3 dry-run deployment from a desktop browser on a large display.

## 10. Future Features

Each entry links its issue.
Per-user support is planned, and the others are built.

- **Undo for merges** ([#294][issue-294]).
  Built in version 0.2, and described under Undo Flow in section 7.
- **Persistent "not this person"** ([#295][issue-295]).
  Built, and described under Behavior Rules and Workbench Behavior Decisions in section 7.
  The pairs are stored in `state.db` by Immich id and hold both ways between two people.
- **Unnamed duplicate groups** ([#296][issue-296]).
  A mode with no anchor that groups unnamed people resembling each other.
  A stranger split into many clusters is then merged, named, or hidden in one action.
  Built.
  The backend is described under Groups of Unnamed People in section 5, and the page under Groups Page in section 7.
- **Remove wrong faces** ([#297][issue-297]).
  Review a person's outlier faces and move them out.
  Built.
  The ranking, the stored confirmations, and the move with its undo are described in section 5.
  The page is described under Outlier Page Decisions in section 7.
- **"Also close to" warning** ([#298][issue-298]).
  Show when a candidate is nearly as close to another named person.
  Built.
  The rule is described under Candidate Engine in section 5, and what shows it in section 7.
- **Login through Immich** and multi-user support ([#299][issue-299]).
  A sign-in for Immich admins is built, and described under Security in section 5.
  Multi-user support and OAuth are not built.

## 11. Implementation Phases

| Phase | Work | Done when |
| --- | --- | --- |
| P0 | Skeleton: Status page, live settings, container image, and a disposable test Immich instance | Done. The status page shows version, key permissions, derived modes, schema check, and counts against the test instance. |
| P1 | Engine: synthetic generator, `face_store` with `FixtureSource`, candidate engine, unit tests | Done. The engine matches brute force in tests, and the large-corpus timings are in section 5. |
| P2 | Face Settings explorer, read-only first, then gated writes. The stub Immich starts here as an `httpx` transport covering the settings routes. | Done. The read-only page passes against the stub in `tests/test_face_settings.py`. On the test Immich, with the write toggle off, a preview is refused with 409. With it on, a `minScore` change shows its diff, applies, re-reads equal, and is journaled `verified` in `immich_config_changes`, and so is its revert. The toggle is then turned off again. |
| P3 | Stub Immich, `immich_client` growth, media endpoints, HTTP API | Done. The API tests pass against the stub, which serves people, faces, merge, and images and runs over HTTP through `tests/stub_server.py`. |
| P4 | Workbench frontend: anchor picker, grid, slider with histogram, inspector, lightbox, keyboard | Done. The section 9 screenshots are reviewed in both themes, and the Playwright assertions pass against the stub. The confirmation, progress, and partial-failure screenshots and the 120-person chunk assertion move to P5. |
| P5 | Merge flow: both executors, journal, confirmation, progress, verification, report | Done. The 120-person stub merge in three chunks (`tests/test_merge.py`) and the injected-failure tests pass. The browser specs for the confirmation, a live merge, a dry run, Stop, a reload during a run, and a partial failure also pass. The confirmation, progress, partial-report, and banner screenshots are reviewed. |
| P6 | `PostgresSource`, Tier 2 public-domain stack and corpus, and CI workflows. `PostgresSource` brings the refresh. A face the re-read no longer returns (trashed or deleted) is dropped from the store rather than treated as loose. A new face is loaded with its embedding before any assignment that names it is applied. Its load path reads the `COPY` output straight into the store's matrix. | Done. Tier 2 passes against every Immich version in its matrix (section 8) at minimum recognized faces 1 and 3. The tool runs on the test Immich reading its Postgres. 4.0.0 final replaced the release candidate in the matrix on 2026-12-18. |
| P7 | Beta and first public release, with develop prereleases and develop-tagged images | A beta build is published and its image runs |
| P8 | Trial on a real library in dry-run, using a disposable copy | The maintainer accepts the workflow on the real library |
| P9 | Enable merges, first release, README with synthetic screenshots | First real merges verified in Immich |
| P10 | Orientation foundations: migration 3, the schema columns, and the `immich_client` edit, asset job, and smart search calls with their stub routes | The client calls pass against the stub, and the schema check names the new columns, compared column by column at `v4.0.0-rc.1` |
| P11 | Orientation suspects: the `orientation` module and its four sources, the router's suspect routes, and the asset proxy's queue rule | Each source adds only owner-scoped image suspects, and the duplicate turn is right on a synthetic rotated pair. The CSV import it once covered was removed under #182 |
| P12 | Orientation apply and undo: `merge`'s run machinery and journal generalized to run kinds, and the apply and undo runs in `orientation`. The router gains its apply, undo, change, and unpair routes. Also readiness with its baseline and its expiry, the `pending redraw` refusal, and the asset proxy's `no-cache`. The workbench's run views attach only to merge runs | A stub apply journals before it sends, verifies by re-reading, skips a changed asset, and undoes exactly. A dry run sends nothing, and a merge run and an apply run exclude each other. `GET /api/merges` lists merges only unless asked for another kind. An asset whose current change is not ready is refused as `pending redraw`, and the proxy serves it with `no-cache`. `ready_at` is set once and never moves back |
| P13 | Orientation tab frontend: the page, the review grid, and the apply and undo dialogs | The browser specs pass against the stub, and the screenshots are reviewed in both themes |
| P14 | The workbench flag: "Photo is sideways" in the inspector and the lightbox | A flag adds the suspect and the tab shows it |
| P15 | The face phase: the detection request, its confirmation, and the link fallback. It reads the readiness P12 records | The request is gated and journaled against the stub, and refuses an asset that is not a ready fix |
| P16 | README: the Orientation tab, its permissions, and the jobs rule | The README covers section 13's Orientation items |
| P17 | CLIP spike: the classifier and the angle choice in `clip_detector`. The `smart_search` read and its optional schema entry in `immich_schema`, and the machine-learning client in `immich_client`. Also the read-only `scripts/clip_spike.py`, which uses them (section 14, CLIP Detector, The Spike) | The unit tests pass on synthetic embeddings, and the spike's report on a real library informs the floors and the threshold |
| P18 | CLIP build: the scan and its routes. Also the migration, the Tier 2 harness changes, the tab's controls, the Status page's `smart_search` line, and the README | A stub scan proposes the right turn on synthetic embeddings and writes each check with its proposal. Tier 2 calls `/ping` and `/predict` at each tested version, and the stub tests run training, both stages, and the writes (section 14, CLIP Detector) |

## 12. Verify Before Relying On

### Confirmed From Source

Read at the `v3.4.2` and `v4.0.0-rc.0` tags on 2026-12-06.
No `v4.0.0` tag existed yet.

- **`PUT /faces/{id}` takes the person in the path and the face in the body.**
  The service passes the path id as the person group and the body id to the face lookup, and the repository moves that face.
  Tier 2 confirms it on 4.0.0 before any real use.
- **The API's person id is `person."personGroupId"`,** and `asset_face` carries `"personGroupId"` with no person id column, at both tags.
- **`GET /api-keys/me` needs no permission.**
  Its permission list is a flat array of strings, `["all"]` for a full-access key, and it refuses a session that is not an API key.
- **Merging is `POST /people/merge` with `{ids}`,** the first id the target, and the permission is `person.merge`.
  Fewer than two ids answer 400 "At least two people are required for merging", and a duplicate id answers 400 "Cannot merge a person into themselves".
  The answer is an array of `{id, success, error?}` in input order and includes the target with `success: true`.
  An id that fails the access check, unknown or another user's, answers `{success: false, error: "no_permission"}`, and a failure while merging a source answers `error: "unknown"`.
  The access check drops such an id before the target is chosen, so the first id that passes becomes the target.
  A request whose anchor no longer exists therefore merges the candidates into each other rather than failing (section 7, Merge Flow).
  A merge moves every face of each source to the target and deletes the source.
  The deprecated `POST /people/{id}/merge` is not used.
  The API sets no maximum on the number of ids, so the chunk size is the tool's own choice.
  A merge never writes the target's `faceAssetId`, so merging into a named person keeps its feature photo.
  It copies a source's name and birth date only where the target has none.
- **Immich deletes a person with no faces by itself.**
  Read at `v4.0.0` on 2026-12-22 (`services/queue.service.ts`, `services/person.service.ts`, `repositories/person.repository.ts`).
  The nightly jobs queue `PersonCleanup` while the `nightlyTasks.databaseCleanup` setting is on, which is its default.
  That job deletes every person that no face points at, a named or hidden one included.
  So a person the undo created and no face reached is normally gone the next day (section 7, Undo Flow).
- **`GET /assets/{id}/thumbnail?size=thumbnail|preview|fullsize&edited=true|false`** needs `asset.view`.
  `edited` defaults to false and returns the unedited image, and true returns the image with the asset's edits applied.
  With `edited=true`, `fullsize` never redirects to the original: it gets the stored edited full-size file, or a redirect to `preview` where none is stored.
  An asset with no edits has none stored.
  Which of the two a face box maps onto by scaling depends on the asset's edit list (section 5 Images).
  `fullsize` may answer with a redirect to `/assets/{id}/original`, which needs `asset.download`.
  The original keeps its EXIF orientation, which a reader of its pixels has to apply.
  `thumbnail` and `preview` are already upright.
  An unknown asset answers 400.
- **The bulk asset update accepts `duplicateId`.**
  Read at `v4.0.0` on 2026-12-22, and `v4.0.1` has the same files.
  `PATCH /assets` takes `{ids, duplicateId}` and needs `asset.update`.
  One id the key's owner cannot update refuses the whole request with 400.
  `PUT /assets` does the same, but 4.0 leaves it undocumented and marks it for removal in v5.
  3.4.2 documents the `PUT` and hides the `PATCH`.
  The body takes any string or null, but the column is a `uuid` and resolve takes only a version 4 UUID.
  So the tool has to make one.
  The write replaces any group the asset was in.
- **`POST /duplicates/resolve` needs `duplicate.delete` alone,** and takes `{groups: [{duplicateId, keepAssetIds, trashAssetIds}]}` with no choice of which metadata moves.
  A group id that no untrashed asset of the key's owner carries refuses the whole request with 400, so one stale group stops every other.
  Otherwise it answers one `{id, success, error?, errorMessage?}` per group, with status 200 even where a group failed.
  It reads the group's assets afresh and refuses the group unless each one is listed to keep or to trash.
  An asset that is trashed, stacked, hidden, or locked is not in the group, so an id for one is ignored without an error.
  Metadata moves only where exactly one asset is kept.
  **With Immich's trash turned off, it marks the other copies for permanent deletion,** which no undo can restore.
  A `duplicateId` that was set stays in Immich's duplicates list until the group is resolved or dismissed.
  Immich's own detection skips an asset it already scanned, so only a forced run over all assets revisits it.
  A merge that sets one therefore has to put back what each asset had before, null included, where the resolve fails.
- **An asset's edit list is a crop, rotate edits, and mirror edits, ordered by `sequence`.**
  Read at `v3.4.2` and `v4.0.0-rc.3`, on 2026-12-17.
  An asset holds at most one crop, one rotate, and one mirror per axis, and Immich refuses a list whose crop is not first.
  A crop's `x`, `y`, `width`, and `height` are pixels of the original image after its EXIF orientation.
  That size is `getDimensions`: `exifImageWidth` by `exifImageHeight`.
  It is swapped for the EXIF orientations 5, 6, 7, 8, 90, and -90, and it is 0 by 0 where either is missing.
- **The edited image is the crop, then each rotate and mirror in sequence order.**
  A rotate is clockwise by its angle.
  A `horizontal` mirror flips left to right, and a `vertical` one flips top to bottom.
  `transformPoints` maps a point the same way.
  It takes off the crop's offset, then turns or flips around the current center.
  A turn of 90 or 270 swaps width and height.
  An asset's `width` and `height` are the output size, which is the crop's size with width and height swapped for each quarter turn.
- **`GET /faces?id=<assetId>` maps every stored box into the edited space.**
  `transformFaceBoundingBox` assumes each stored box is pre-edit.
  It scales the box from its `imageWidth` and `imageHeight` to the original size, runs `transformPoints`, truncates, and answers the output size as the image size.
  So it draws a box a 3.x detection stored after an edit off the face, and it does not clip a box the crop removed.
- **Where detection stores a box differs by version.**
  At 3.4.2 a face detected after an edit stores its box in the edited preview's pixels, with that preview's size.
  At 4.0.0-rc.3 detection maps the box back to the original with `inverseTransformFaceBoundingBox` and stores the original size.
  So a detection on 4.0 matches an existing face by overlap and keeps it, where one at 3.4.2 compares boxes from two spaces.
  A manual face is stored pre-edit at both versions.
  The 4.0 upgrade does not convert face boxes, so a face detected on 3.x after an edit stays in that edit's space.
- **`PUT /faces/{personId}` needs `face.update`** and returns the person's DTO.
  It checks the key for `face.update` alone, and a key holding only `person.update` is refused with 403.
  Immich's service also names `person.update` and `person.create`, but as the caller's role on the person and the face, which the owner's own key always has.
  A Tier 2 test calls it with a key of each permission alone, and the Tier 2 tool key holds no `person.update`.
  An unknown person or face answers 400 "Not found or no ... access".
- **`asset_face."isVisible"`** is false only for a face outside an edited photo's crop, and Immich's own face counts exclude it (section 5).
- **A detected face's box is stored in the pixels of the preview detection read**, with that preview's size as `imageWidth` and `imageHeight` (section 2).
  On 3.x a detection that ran after an edit read the edited preview and stored its box there without turning it back.
  An upgraded library's faces keep that space, so the crop picks its preview by the box's space (section 5, Images).
  On 4.0 a detection on an edited preview instead stores the box before the edits, with the original size.
- **Detection and recognition `force`.**
  Detection with `force` undefined queues every asset and keeps existing faces, which is the UI's Refresh, and "Reset" sends `true` and "Missing" `false`.
  `false` queues only assets never processed, and `true` deletes machine learning faces first.
  Recognition with `force` undefined or `false` queues only faces on no person, and `true` takes every machine learning face off its person.
- **`PUT /users/me/preferences` needs `userPreference.update`** at both tags, and `GET` needs `userPreference.read`.
  Every field of the body is optional.
- **The admin config routes and `GET /queues` need an admin's key** with `adminConfig.read`, `adminConfig.update`, or `queue.read`, at both tags.
  `PUT /admin/config` takes only the full object.
  `GET /queues` returns an array of `{name, isPaused, statistics}`, the face queues named `faceDetection` and `facialRecognition`.
- **`facialRecognition.enabled` gates detection as well as recognition.**
  `isFacialRecognitionEnabled` is `machineLearning.enabled && facialRecognition.enabled`, and all four detection and recognition handlers skip on it.
- **`people.minimumFaces` is applied by the server's People query**, which keeps a person with a name or with at least that many faces, defaulting to 3.
  `people.enabled` is read only by the web app.
- **Saving `modelName` starts nothing.** The model is passed at detect time only.
- **Settings with a config file in use.**
  The config is layered default, database, file, then environment, each later layer winning per field.
  A field set by the file or the environment is locked, and a write that changes a locked field is refused with 400.
- **`GET /admin/config/fields`** needs `adminConfig.read` and returns an array.
  Each element holds the field's key, environment variable name, effective value, its sources lowest priority first, and `isEditable`.
- **The `asset` read and the `asset_edit` and `system_metadata` tables** are identical at both tags (section 5).
- **`v4.0.0` final changes no API route or table the tool uses since the release candidates.**
  Compared with `v4.0.0-rc.3` on 2026-12-18.
  The table definitions, the person and face controllers, and the permission enum are unchanged, and `PUT /faces/{id}` is still served.
  Across the release candidates, the four schema files, the permission enum, and `docker/docker-compose.yml` did not change.
  The person and API-key routes swapped their documented update verb, and the tool calls neither.
  The admin config gained an `upload` section and a `removeStaleUploads` nightly task, which a settings write carries through.
  The final release adds one migration, which takes `asset.replace` off every API key, a permission the tool never asks for.
  The deprecated routes #33591 removed are on the asset media and partner controllers, and the tool calls none of those routes.
  A manual face on an edited photo is still mapped back to the unedited space before it is stored.
- **The `v4.0.0` database image is PostgreSQL 19 with VectorChord 1.5.0,** from 14 and 0.4.3 in the release candidates.
  The tool reads that database directly.
  Tier 2 runs on that image, and its `PostgresSource` load confirms the `vector` to `real[]` cast there (section 8).
- **`v4.0.1` changes no API route, table, or permission the tool uses.**
  Compared with `v4.0.0` on 2026-12-25.
  It adds no migration, and one route, on albums, which the tool does not call.
  It raises the lowest VectorChord version from 0.3 to 0.4, and the PostgreSQL 14 image Tier 2 runs carries 0.4.3.
  Its Compose file names the database image by tag, where `v4.0.0` pinned a digest.
- **From `v4.0.1` the machine-learning service applies an image's color profile.**
  It converts the pixels to sRGB before it encodes them (`models/transforms.py`), where `v4.0.0` ignored the profile.
  Immich writes the preview of a photo with colors beyond sRGB in Display P3 by default, so the service reads those previews differently than before.
  The Orientation tab therefore keeps the profile on the turned copies it sends, so the service reads them as it read the preview (section 14).
- **The readiness baseline's edited preview for an asset with no edits.**
  Checked on Immich v3.4.2 and recorded on #6.
  `GET /assets/{id}/thumbnail?size=preview&edited=true` for an asset with no edits answers the original preview, not a 404.
  The answer is a 200 with identical bytes.
  So a first apply is not skipped as `read failed`.
  The Tier 2 apply makes the same fetch, and it passes on `v4.0.0-rc.1` and `v4.0.0` too.
  #166 depended on it and was closed on 2026-12-13 as not needed.

### Still to Verify

- **The CLIP detector's accuracy** on a real library at the default models.
  The spike measured one model on one library (section 14, CLIP Detector, Spike Results).
  Public photos measured all three common models, and a classifier trained on them is untested on a library (section 14, Shipped Classifiers).
  Also whether a hardware-accelerated build of the service stays above the model check's 0.98 floor against rows another build wrote.
  Also whether rows of wide-color photos that `v4.0.0` or earlier wrote stay above that floor on `v4.0.1`, which reads their color profile.
  Where most fall below it, a scan ends as a model mismatch until smart search runs again.
  Also stage 1's recall and stage 2's angle choice on a library's own mis-rotated photos, since the spike stood in for them with turned copies.
- **Box scaling onto real images** in Tier 2, on `fullsize`, and on `preview` for edited assets.
  Tier 2 covers the crop from `preview` on photos with an EXIF orientation (section 8).
- **`fullsize` availability** for formats a browser cannot display from `original`.
- **Immich's known merge race reports** (issues #31871, #29587, #31507) before choosing the chunk size.
- **The Orientation tab's Immich behavior on a real asset**, in Tier 2.
  That covers `refresh-faces` on a rotate-edited asset at 4.0.
  Also that `POST /assets/jobs` needs no admin key, which the controller states and no test has confirmed.

## 13. README Requirements

The README is part of the deliverable.
It is generic: no host names, paths, or library details from any real installation.

### Configuring Immich for This Workflow

The README explains the settings below, what each does to the data, and the reasoning, so a reader can choose rather than copy.

- **Maximum recognition distance.**
  Recommend a strict value (0.3 is the example) and explain the trade.
  Strict means one real person is split into several people, which this tool makes cheap to fix.
  Loose means two real people are mixed into one, which is hard to untangle.
  Describe tuning it in small steps and looking at the result, and note that Immich's documentation suggests staying between 0.3 and 0.7.
- **Minimum recognized faces.**
  Explain that 1 turns every face into a person, and that 2 or more leaves a face with too few neighbors on no person.
  State plainly that the tool shows both as candidates, so this setting is a choice about Immich's own People pages, not about the tool.
- **The People page "minimum faces" preference.**
  Explain that it only hides small unnamed people in Immich, and that the tool ignores it.
- **Recognition jobs.**
  Explain what the "Missing" and "Reset" runs do.
  Warn that Reset un-assigns every detected face and removes people left empty, named ones included.
- **What changing a setting does not do.**
  Existing assignments are kept, so a library that has run at several values holds a mix, which the tool handles.

### Also in the README

- **Requirements:** supported Immich versions (the tested range), the read-only database role with its SQL, and the API key permissions with what each is for.
- **The Face Settings explorer.**
  Document what the page shows, that it deep-links its follow-up jobs rather than starting them, and how to run them in Immich.
- **The gated write toggle.**
  Document that settings writes need the `allow_immich_config_writes` setting on, an admin key with `adminConfig.update`, and a config that is not file-managed.
  Document that they also need an Immich version in the tested range.
  Document the diff, verify, and journal steps.
- **The two keys.**
  Document the main key and the optional admin key, their permissions, and that a key without `person.merge` forces dry-run.
- **Configuration:** the environment variables, `settings.json` fields, and the `/config` and `/cache` volumes.
- **Security:** sign-in is off by default, so the tool belongs on a trusted network behind a reverse proxy. With sign-in on, TLS belongs in front, and OAuth is not supported.
- **Safety:** dry-run mode, the merge journal, and that Immich cannot undo a merge, so the tool replays its journal (Undo Flow).
- **Upgrades:** stop the tool during an Immich major upgrade, and expect merges and settings changes to stay off on an untested version.
  Document copying `state.db` before an upgrade of the tool, and that going back to an older image needs that copy.
- **The Orientation tab:** what each suspect source finds, and that a fix is a rotate edit Immich can undo.
  Document the apply and undo gates, and the face phase.
  Document that a face detected on 3.x after an edit keeps its edited-space box after an upgrade.
  Document that the crop places such a face by its stored size.
  Document that a face a 3.x detection stored after a half-turn edit can be cropped wrong after a fix.
  Document the same for a face on a square or unsized photo.
  Document the key permissions it adds, and that the tool starts a face detection job only for assets it fixed.
- **The CLIP detector:** that it needs the admin key, the `smart_search` grant, and the tool's container on Immich's Docker network.
  Document `IMMICHMERGE_ML_URL`, an upgrade note giving the grant for a role created before the detector, and the known limits.
- **Scripts:** one full pass over the HTTP API with `curl`, each command run against the stub server before it is committed.
  Document `openapi.json` and its version, how to turn `dry_run` and the scheduled scan off, and what the API asks for with sign-in off and on.
- **Screenshots** from the synthetic corpus only.

## 14. Orientation Tab

The Orientation tab finds photos stored the wrong way up and fixes them with a rotate edit in Immich (#123).
It does so before their faces and people are worked on.
A face crop shows the wrong way up when its photo is stored that way, with no EXIF orientation and no rotate edit.
The crop rules in section 5 (Images) draw a face upright only when Immich knows the photo's orientation, so they cannot help such a photo.
The order that gives correct results is the photo's orientation first, then the face boxes on that photo, then the people those faces belong to.
Merging people before their photos are upright groups faces from bad crops.

### Immich Facts It Rests On

Read in the server source at v3.4.2 and `v4.0.0-rc.1`, the same at both unless stated.

- **Edits.**
  `GET /assets/{id}/edits` (`asset.edit.get`) returns `{assetId, edits}`, each edit `{id, action, parameters}` in its `sequence` order.
  `PUT /assets/{id}/edits` (`asset.edit.create`) takes `{edits}` and replaces the whole list in one transaction, returning the same shape.
  It refuses an empty list with 400, so clearing every edit is `DELETE /assets/{id}/edits` (`asset.edit.delete`), which answers 204.
  The actions are `crop` (`{x, y, width, height}`), `rotate` (`{angle}`, one of 0, 90, 180, 270), and `mirror` (`{axis}`, `horizontal` or `vertical`).
  A crop must come first, and an action may appear once, except two mirrors on different axes.
  The two writes are owner-only, so a partner's or a shared asset is refused.
  The GET checks read access, so it also answers for a partner's or an album-shared asset.
  A write is refused with 400 for a video, a live photo, a panorama, a GIF, an SVG, or an asset without recorded dimensions.
  A trashed asset is not refused, so the tool never offers one.
  The rotate angle is applied clockwise by the image library Immich uses, which no Immich document states.
  Tier 2 confirms it on real photos at each tested version.
- **What a write does.**
  The original file is never rewritten, and no API changes the EXIF orientation.
  A write queues only Immich's edited-thumbnail job.
  That job draws the edited preview and only then updates `asset.width` and `asset.height`, so both stay the pre-edit size until it runs.
  A rotate edit never touches faces.
  Boxes detected before it stay in the unedited preview's space, and faces the detector missed on the sideways image stay missing.
- **Detecting faces again** is `POST /assets/jobs` with `{assetIds, name: "refresh-faces"}`.
  It needs `job.create`, and Immich refuses the whole request unless the key's owner owns every asset.
  That check is ownership alone, never the key's `asset.update` permission, and the request answers 204.
  Detection runs on the edited preview where one exists, else on the unedited one.
  It keeps an existing face, and its person, only where a new box overlaps it with an IoU above 0.5.
  Every other machine-learning face on the asset is deleted with its person assignment.
  New faces then go through recognition.
  On `v4.0.0-rc.1` a new box is mapped back to the unedited space before it is compared and stored.
  So faces that still match keep their people (immich-app/immich#33778).
- **Person thumbnails** honor edits from v4.0.0 (immich-app/immich#33270).
- **Smart search** is `POST /search/smart` (`asset.read`), whose `size` is 1 to 1000.
  It answers 400 where smart search or machine learning is off.
  Only the non-deprecated body shape (`query`, `size`, `filter`) is used, in one request with no paging.
- **Duplicates.** `asset."duplicateId"` names an asset's Immich duplicate group at both versions.
- **Immich has no "probably mis-rotated" signal.**

### Suspects

A suspect is an asset in the tab's queue, with where it came from, an optional proposed turn, and an optional confidence.
A turn is the clockwise quarter turn, 90, 180, or 270, that makes the photo upright as it appears now, which is its edited preview.
The queue lives in `state.db` (`orientation_suspects` below), so it survives a restart.
It holds one row per asset, with a stored status of `pending` or `dismissed`.
A suspect whose asset has a fix (Apply below) shows as `fixed`, a status read from the asset's live edits rather than stored.
So a fix that landed shows as fixed whatever its outcome said, and an undone fix shows as pending again.
A status read wins over the stored one, `fixed` first and then `partner fixed`.
Dismiss and restore act only on a suspect showing `pending` or `dismissed`.
They take the same mark, and keep a row whose asset or pair partner has a change journaled since it or `sent` at it.
A source never changes a row that is `dismissed` or whose asset has a fix.
So a dismissed asset is not proposed again, and a stale proposal never lands on a fixed photo.
A source takes the change journal's mark before its first read: the newest change's id, and the assets with a change still `sent`.
It writes in one `state.db` transaction, which keeps any row whose asset has a change journaled since the mark or `sent` at it.
Such a change may land after the source read the asset's edits, so a proposal never lands on an asset fixed moments later either.
A source adding an asset already `pending` fills in a proposed turn and its confidence only where the row has none.
With them it sets its own source on the row, so a row's confidence always comes from the row's source.
So the grid's sort within a source compares confidences of one scale.
With a turn from the CLIP scan or the rotation scan the row also stores the fingerprint of the edits it was computed against.
Bulk accept checks it (Review below).
The scan reads those edits before it fetches the picture it judges, so an edit made after that read leaves the fingerprint behind.
Immich redraws an edited preview a moment after the edit, so a picture fetched in that moment can still be the older one.
The fingerprint cannot show that, and the confirmation's contact sheet is what does.
A row that takes no proposal keeps its source.
The duplicate scan sets the pair link on each row it may change.
An asset's pair partner is read from either row's link, so a link written on one side holds for both.
A live apply clears its suspect's proposed turn, confidence, and fingerprint when it journals the change at step 5, and a dry run clears nothing.
A turn is relative to the edits it was proposed against, which the apply changes.
So neither an undo nor an outcome left `unknown` leaves a stale proposal marked on its card.
A workbench flag is the one exception to the rules above, since the user asked for it.
It returns a `dismissed` row to `pending` and clears its proposal, keeping the row's source.
An asset with a fix stays fixed, and its card offers undo.
So the suspects route gives each suspect showing `fixed` its fix's change id.
Restore returns `dismissed` suspects to `pending`, from the grid's dismissed filter, which reaches a photo with no face to flag from the workbench.
Every source only adds suspects that an owner-scoped database read confirms.
That means the key owner's image, visible on the timeline, not trashed, and with recorded dimensions.
It is not a live photo, and its file name is not a GIF or an SVG.
A panorama passes that read, and its apply ends `refused` with Immich's reason.
Every source except the import and the workbench flag has its own action on the tab.
A schedule also runs the duplicate scan, the two smart search presets, and the rotation scan on its own, by these rules.

- **Interval.**
  `IMMICHMERGE_SCAN_INTERVAL` is a whole number of hours from 0 to 168, with a default of 6.
  0 turns the schedule off.
  A value outside the range, or not a whole number, stops the app at startup with an error naming the setting.
- **Timing.**
  One daemon thread waits on a stop event, so shutdown wakes it at once.
  Shutdown then waits up to 5 seconds for a tick in progress, whether the loop or a Scan now request started it.
  It abandons the tick after that.
  The first tick comes 5 minutes after startup, and each later tick comes one interval after the previous tick finished, whether scheduled or Scan now.
  A Scan now tick therefore moves the next scheduled tick, and the loop wakes to read the new time.
  With the interval at 0 there is no next tick, and a Scan now tick leaves it unset.
  A tick never takes the run slot, so a merge or an apply run goes on beside it.
  Its run state is held in memory only, so a restart forgets the last tick and starts the wait again.
- **Skipped ticks.**
  A tick is recorded as skipped where the database URL, the Immich URL, or the API key is missing.
  Its reason is the one the tab's routes give.
- **Busy check.**
  Before it runs anything, a tick reads Immich's queue status with the admin key.
  It is skipped, with the reason "Immich is busy" and the queue names, while any of `thumbnailGeneration`, `metadataExtraction`, `smartSearch`, `faceDetection`, or `duplicateDetection` has active or waiting work.
  Jobs held by a paused queue count as work, so a scan waits until the queue is resumed and drained.
  A skipped tick runs nothing and stores no watermark, and the next tick tries again.
  Its `busy_check` is `true` when the check found Immich busy and `false` when it found it idle.
  It is `null` when the queue status could not be read.
  Without the admin key, or after a failed read, the tick still runs.
- **Steps.**
  A tick runs a list of steps in order, so a later source joins by appending its own.
  The first step is the duplicate scan.
  It fetches thumbnails only for rows that can take a turn, so a rerun is cheap and needs no watermark.
  Where a manual duplicate scan holds the scan's lock, that step is recorded as skipped and the tick goes on.
  The next step is the two smart search presets, "a photo rotated sideways" and "an upside-down photo", each with a limit of 200.
  They apply the same admission and add rules as a manual search.
  The last step is one rotation scan, run to its end (Rotation Model below).
  A refused start is recorded as skipped with its reason, and so is a scan already running, or a model file that is not configured.
  A scan that ends, whether finished, stopped, or failed, is recorded as its state document.
  Its `started_by` is `schedule` for a scheduled tick and `person` for Scan now.
  Neither fails the tick, since the watermark covers only the search step's window.
  So a persistent failure never stalls the watermark.
  The watermark is stored once the tick ends, so a restart during a long scan leaves the searches their window again.
  The CLIP scan is no step of the schedule, and is started by hand.
- **Watermark.**
  A search step limits itself to assets newer than a watermark, by passing the smart search filter `{"createdAt": {"gte": <watermark>}}`.
  The watermark is the newest `asset."createdAt"` among the key owner's admitted images.
  It is read from Immich's database at the start of the tick, after the busy check passed.
  So it is on Immich's clock rather than this tool's.
  It is stored in `state.db` only when a tick ran and no step failed, so a skipped or failed tick covers its window again.
  With no watermark stored, the first run searches the whole library with no filter.
- **Known limit.**
  A smart search ranks every new asset and returns only its 200 best matches, so a lower-ranked new asset is not searched again.
  The watermark still moves to the newest asset, since paging through the whole ranking would defeat the limit.
  A new asset has no stored embedding until smart search reaches it.
  A scheduled search can therefore miss an asset whose embedding was not ready yet, and the watermark then moves past it.
  That happens without a readable queue status.
  It also happens where smart search jobs failed, for example while Immich's machine learning service was down, since they leave the queues idle.
  The tab's manual smart search action searches the whole library, so it finds such an asset once its embedding exists.

- **Duplicates with swapped dimensions.**
  A database read finds duplicate groups of exactly two images whose recorded sizes are swapped, neither square.
  The group is counted among the images the owner-scoped read admits, so a video or a trashed copy beside two images leaves an unambiguous pair.
  A larger group adds no suspects, since one pair link cannot say which copy each was compared with.
  Both copies are suspects, linked as a pair, since nothing says which one is wrong.
  Each copy's proposed turn is the one, 90 or 270, under which its edited thumbnail best matches the other copy's.
  Both thumbnails are reduced to small gray squares and compared by mean absolute difference.
  The confidence is the worse turn's difference minus the better turn's, divided by the worse turn's, so it runs from 0 to 1.
  Where both turns differ equally, both zero included as for two uniform images, neither is better, so neither copy takes a proposed turn.
  Turning both thumbnails together changes no difference, so the second copy's turn is the first's opposite, with the same confidence.
  A pair whose thumbnails cannot be fetched or decoded is still queued and linked, with no proposed turn, and the answer counts it as unscored.
  A pair where neither copy could take a proposed turn fetches no thumbnail.
  One scan runs at a time, and a second answers 409.
  While one copy has a fix, its partner shows as `partner fixed`, another status read rather than stored, and cannot be accepted.
  Undoing that fix returns the partner to `pending`, since nothing was written to its row.
  Where both copies are wrong, the partner's card offers Unpair, which clears the pair link on both rows.
  It also clears a turn the duplicate scan proposed, since that turn was the one that matched the partner before its fix.
  The partner then shows `pending` and can be accepted.
  A later scan links the two again only where their recorded sizes are still swapped.
- **Smart search.**
  The user enters a prompt, or picks one of the presets "a photo rotated sideways" and "an upside-down photo", with a result limit up to 1000.
  A result proposes no turn, since nothing says which image Immich's search embedding was computed from.
  This source is weak and noisy, but it needs nothing beyond the API.
- **Imported proposals.**
  Rows with the source `import` stay reviewable, and nothing adds new ones.
  Like the rows of every other source, they stay in the store after the user applies or dismisses them.
  They then show under the Fixed, Dismissed, or All status filter.
  The suspects route still accepts `source=import`, and counts and sorts those rows as before.
  The tab shows its Imported filter only while their count is above 0 or the import is the selected source.
  No migration deletes them.
  The CLIP detector (below) is built in rather than imported.
- **Flagged from the workbench.**
  The inspector and the lightbox offer "Photo is sideways" on the source photo.
  The asset joins the queue with no proposed turn, and the user picks one on the tab.
  An asset the owner-scoped read rejects, such as a video or a live photo, is not queued.
  The route answers 422 with a reason that lists what the read requires, and the workbench shows it.
- **Face count filter.**
  The grid filters suspects by how many faces their asset holds in `asset_face`: none, at most one, or any.
  A sideways photo often has no detected faces.

### CLIP Detector

The CLIP detector is a suspect source built into the tool (#125).
It finds mis-rotated photos that have no duplicate and match no search prompt, which the other sources miss.
It scores the CLIP embeddings Immich already stores for smart search, then confirms each candidate through Immich's own machine-learning service.
No machine-learning runtime goes into the image for it: the tool runs a linear classifier in numpy, and Immich's service does every encoding.
Using Immich's service avoids bundling an encoder, but it does not guarantee a match with every stored embedding.
The model check below verifies that the current encoder matches most stored embeddings before any scan.
The design comes first and an accuracy spike comes second (The Spike, below).
The spike's measurements inform the floors and the threshold below.
Spike Results says which part of each choice is measured and which is judgment.

**Immich facts it rests on.**
These were read in the server and machine-learning source at v3.4.2 and `v4.0.0-rc.1`, and are the same at both unless stated.

- **Stored embeddings.**
  `smart_search("assetId", embedding)` holds one row per asset.
  The column is `vector(n)` at 3.4.2 and `halfvec(n)` at 4.0, and 4.0 converts an existing table at startup.
  It is read as `embedding::real[]` like the face embeddings (Compatibility Rules item 2), and the dimension is taken from the data.
  Nothing records which model produced a row.
- **The model.**
  `machineLearning.clip.modelName` defaults to `ViT-B-32__openai` (512 dimensions) at 3.4.2.
  At 4.0 it defaults to `ViT-B-16-SigLIP2__webli` (768 dimensions) for a new install.
  A 4.0 migration pins `ViT-B-32__openai` on an existing install that never set a model.
  Changing the model deletes every row, retyping the column where the dimension changes, and queues no job.
  A change of the service's model files deletes no row, so stored rows can predate the files the service now runs.
  Immich's Compose file pins the `v2` model files at 3.4.2, and at 4.0 the service defaults to them.
- **Which image is encoded.**
  The smart search job encodes the preview, the edited one where it exists.
  An edit write queues only the edited-thumbnail job, never smart search.
  So a stored embedding can predate the asset's latest edit, and only a forced smart search run renews it.
- **The machine-learning service.**
  `POST {url}/predict` takes a multipart form.
  Its `entries` field is the JSON `{"clip": {"visual": {"modelName": "<model>"}}}`, and its `image` field is the image file's bytes.
  The answer is `{"clip": "<embedding>", "imageHeight", "imageWidth"}`, where the embedding is a string holding a JSON array literal, not a JSON array.
  The service applies no EXIF orientation, so the tool sends pixels already turned.
  It resizes and crops each image by the model's own preprocessing settings.
  So a preview sent as is encodes the same as Immich's own job did, where the service runs the same model files.
  It checks no credential and enforces no rate or size limit.
  It runs one worker and unloads an idle model after `MACHINE_LEARNING_MODEL_TTL` (300 seconds by default).
  So the first request after a pause loads the model, and on a first use downloads it.
  `GET {url}/ping` answers `pong`.
- **Where it is.**
  `machineLearning.urls` lists the service's URLs, `http://immich-machine-learning:3003` by default, and Immich tries the healthy ones first in order.
  Immich's Compose file publishes no port for the service.
  So only a container on Immich's Docker network reaches it.

**What it needs.**

- **The admin key with `adminConfig.read`.**
  A scan reads `machineLearning.enabled`, `machineLearning.clip.enabled`, `machineLearning.clip.modelName`, and `machineLearning.urls` through `GET /admin/config`, which the tool already calls.
  Without the admin key the source is unavailable, and the tab says why.
  A config read refused with 401 or 403 answers 503 naming `adminConfig.read`, and any other failed read answers 502 with Immich's reason.
  A scan refuses where machine learning or CLIP is off, naming the setting.
- **The service's URL.**
  The tool tries the `machineLearning.urls` entries in order, the first that answers `/ping` winning.
  `IMMICHMERGE_ML_URL`, where set, replaces that list with one URL.
  It is not named `IMMICH_MACHINE_LEARNING_URL`, because 4.0 maps that name onto its own config and locks the field.
  An environment file shared with Immich would then lock it by accident.
  The README tells the user to put the tool's container on Immich's network.
- **A database grant.**
  The read-only role gains `SELECT` on `smart_search` (section 5, Database Reads and Security).
  The schema check reports `smart_search` apart from the tables the workbench needs.
  So a role created before the detector existed still passes the check.
  `information_schema.columns` lists nothing both for a table the role cannot read and for one that is absent.
  So the check reads `to_regclass('smart_search')` for presence, then `has_table_privilege` for the grant, which errors on an absent table.
  So the Status page says whether the table is missing or not granted, and a scan refused for either answers 503 naming which.
  The README carries an upgrade note naming the grant, as it does for `asset_edit`.

**The classifier.**

- It is a four-class multinomial logistic regression over L2-normalized embeddings, trained with numpy.
  A class is the clockwise quarter turn, 0, 90, 180, or 270, that makes the encoded image upright.
- There is one per CLIP model name and Immich server version, kept in `state.db`.
  A scan with no classifier for its key trains one first, so the user never starts a training run.
  With it are kept the ids of 20 reference assets from its training sample, and the service's answers for their unturned PNGs.
  Each scan re-encodes those 20, and where their median cosine to the kept answers falls below the model check's floor, it trains a new classifier.
  So a change of the service's model files that falls below the floor retires a classifier trained on the old ones.
  That holds even where the stored embeddings were renewed to match.
  One measured change does, and two change nothing (Shipped Classifiers, below).
  A reference follows the one-asset rule below: one that fails on its own is left out of the median.
  A reference that now carries an edit is left out too, since its preview no longer matches the kept answer.
  Fewer than 12 answers retire the classifier, so deleted or broken references retire it too.
  The check stops once 12 are out of reach, which takes at most nine failures.
  So lost references retire the classifier before ten skips in a row would end the scan.
  A classifier stored by an earlier version has five references, so the next scan trains a new one.
  The scan does not add references to it, since the service's answers may already come from other model files.
  A connection failure or a timeout ends the scan, as anywhere else, and retires nothing.
  A classifier is replaced only when its successor is stored, so a failed retrain leaves the old one in place.
- **Training.**
  It samples up to 2,000 of the owner's assets that the owner-scoped read admits.
  Each sampled asset has a `smart_search` row, carries no edit, and is not in the queue.
  A stored row means Immich has drawn the asset's preview.
  It fetches each one's preview, `GET /assets/{id}/thumbnail` with `size=preview` and `edited=true`.
  It decodes the preview and sends it unturned and turned 90, 180, and 270 degrees clockwise, all four as lossless PNG.
  Each copy keeps the preview's color profile, which the service applies from 4.0.1 on (section 12).
  A profile over 1 MiB, or one for gray or CMYK, is dropped, since the service answers 500 to an RGB PNG that carries it.
  One format for every class keeps the image format from becoming a feature that predicts the label.
  Each answer is labeled with the turn that undoes the one applied.
  The labels assume the sampled photos are upright.
  The few that are not are label noise, which a linear classifier tolerates.
  The spike did not measure how much (Spike Results).
  Training runs after the model check, and only where no classifier is stored for the key or the reference check retired it.
  It needs at least 100 assets it can sample, and fewer ends the scan saying there are too few to train on.
  So the held-out fifth and the 20 references always exist.
  A fifth of the sample is held out by asset, before the four turns are generated.
  All four turns of an asset therefore stay in one split.
  The held-out accuracy is stored with the classifier and shown on the tab.
  A classifier below 40% held-out accuracy is not stored, and the scan ends naming its accuracy.
  So the next scan trains again on a new sample.
- **Nothing to score.**
  The scan first counts the owner's admitted assets with a `smart_search` row and no edit.
  Where there are none, it ends saying there is nothing to score, before the model check or any training.
  Where there are fewer than five, it ends saying there are too few to check the model against.
- **The model check.**
  Before it trains or scans, the scan re-encodes unturned previews, sent as fetched.
  It samples up to 20 admitted assets that have a `smart_search` row and no edit.
  It compares each answer to that asset's stored embedding.
  A median cosine below 0.98, the model check's floor, or a dimension that differs, ends the scan as a model mismatch.
  That catches a model or model-file change the config read alone cannot, where the change falls below the floor (Shipped Classifiers, below).
  The median is used so that one asset with a stale embedding cannot fail the check.
  A library whose rows mix two model-file revisions passes where most rows match.
  Its minority rows then do not match the encoder, and the scan cannot tell which rows they are.
  So a mis-rotated photo among them can be missed.
  The scan reports the share of the assets that answered whose cosine is below the floor.
  The tab names Immich's remedy: running smart search again on all assets.

**The scan.**

- **Stage 1, scoring.**
  It reads the stored embeddings of the owner's admitted assets with no edit, through a binary `COPY` in chunks.
  The read reuses the face load's binary reader, `postgres_source.BinaryCopyReader` and `float4_array_values`.
  It scores each chunk with the classifier.
  It never holds the whole table.
  An asset whose classifier output gives "upright" a probability below 0.25 is a candidate.
  An asset carrying any edit is skipped, since its stored embedding may predate the edit.
  Stage 1 is cheap, so every scan scores every such asset again.
  A candidate stage 2 already checked with the current classifier is skipped (State and routes, below), so a later scan confirms only new candidates.
  So is a candidate whose queue row is `dismissed` or shows `fixed`.
  A candidate with a `pending` row is confirmed, unless the current classifier already checked it.
  That holds where the row already has a proposed turn too, from any source, so the detector's opinion of the photo is kept (Opinions below).
  Where the row has none, the scan can fill in its turn.
  Where it judges that photo upright, the user picks the turn on the tab, as for a flag.
  A queued photo stage 1 scores as upright, at or above 0.25, takes an upright opinion (Opinions below).
- **Stage 2, confirming.**
  For each candidate it fetches the edited preview and encodes it turned 0, 90, 180, and 270 degrees clockwise, as PNG like the training images.
  The classifier gives, for the image turned by `r`, the probability `P_r(c)` that turn `c` makes it upright.
  If the photo needs turn `k`, the image turned by `r` needs `(k - r) mod 360`.
  So each `k` scores the sum over `r` of `log P_r((k - r) mod 360)`, and a softmax over the four scores gives `p(k)`.
  The best `k` other than 0 is proposed where it beats 0, with confidence `p(k) - p(0)`, from 0 to 1.
  A candidate whose best `k` is 0 is not queued.
  The turn is relative to the edited preview, as the queue requires, since stage 2 encoded that image.
  A scan confirms at most 500 candidates, and the next scan takes the rest.
  Those with a `pending` queue row come first, since the user may answer them soon, and within each group the most likely first.
  Requests go one at a time, so Immich's own jobs keep running.
- **Queuing.**
  A proposal joins the queue by the source rules above, with source `clip`, its turn, and its confidence.
  Each confirmed candidate's `clip_checks` row, its opinion, and its proposal where it has one, are written in one `state.db` transaction.
  So a stop or a restart never leaves a candidate marked checked whose proposal and opinion did not land.
  A `pending` row that already has a turn keeps its source, turn, and confidence.
  The check row and the opinion are written all the same, and the scan counts the candidate as `kept`.
  Otherwise, a proposal the source rules keep out gets neither.
  That is one for a dismissed or fixed row, or for an asset with a change journaled since the mark.
  So a later scan considers it again.
  An asset with such a change gets neither also where the candidate is upright.
  Stage 1's negatives get no `clip_checks` row.
  The source list, the grid's source filter, its sort, and the per-source counts gain `clip`, sorted after `duplicates` (State and Routes).
- **The client.**
  The machine-learning calls use a client of their own, in `immich_client`, bound to the service's URL and sending no API key.
  `/predict` is a multipart form, the one exception to the JSON rule (section 5, Compatibility Rules item 5).
  Its timeout is 120 seconds, sized for a model load, and `/ping` keeps the 10 second read timeout.
- **Validation.**
  The model check sends the scan's first `/predict` request.
  An answer of another dimension during the check ends the scan as a model mismatch, with the remedy above.
  An answer whose `clip` string does not parse to an array of numbers ends the scan as a failure of the service.
  That holds during the check and after it.
  It is not a model mismatch, since running smart search again would not mend it.
  After the check, an answer of another dimension also ends the scan as a failure of the service.
  The scan's error names what came back.
  That is the boundary check on the internal endpoint.
- **One asset failing.**
  A preview that answers 4xx or cannot be decoded skips the asset and counts it as `unscored`.
  So does a `/predict` answer of 4xx for that image.
  A preview fetch that answers 5xx skips the asset the same way, since one asset's file can fail while Immich is up.
  Ten skipped assets in a row end the scan, since that is Immich failing rather than one asset.
  The model check, the reference check, training, and stage 2 each count them from zero.
  A preview fetch that meets a connection failure or a timeout ends the scan, as a service failure does below.
  In training a skipped asset is replaced from the sample.
  In the model check and the reference check it is left out of the median.
  In stage 2 it gets no `clip_checks` row, so a later scan tries it again.
  The model check needs at least five answers, and fewer ends the scan saying the model could not be checked.
  A connection failure, a timeout, or a 5xx from the service ends the scan, since the next asset would meet it too.
  A scan writes nothing to Immich, so the untested-version gate on writes does not apply to it.
- **Tier 2** calls `/ping` and `/predict` at each tested version, as it checks the Postgres schema (section 8).
  Its Compose file publishes the machine-learning port on 127.0.0.1, and its driver leaves CLIP on so `smart_search` holds rows.
  So the `real[]` read and the model check run against real embeddings.
  No scan trains there, since the corpus has 50 photos and training needs 100.
  Tier 2 instead runs a scan's `smart_search` reads, and sends `/predict` a real preview as fetched and turned each way.
  Training, stage 1, stage 2, and the `clip_checks`, opinion, and queue writes run in the stub tests alone.

**Opinions.**

`turn_opinions` in `state.db` holds what each picture detector last said of a photo, beside the queue, whose row keeps only the first proposal.
So the detector can be compared with the user's answer, which the decision record stores with it (section 5, Decision Record).
The CLIP detector is named `clip`, and the rotation model `rotation`.

- An opinion is the turn that makes the photo upright, 0 where the detector says it already is, and a confidence, null for 0.
- It holds the fingerprint of the edits it was judged against, and it is current only while the photo's edits have that fingerprint.
  A current one is what a suspect's card shows (Review below) and what a decision records.
- A newer opinion of the same detector replaces the older.
- Stage 2 writes one for every candidate it confirms, upright ones included.
  Its `detector` is what a proposal names (section 5, Decision Record), with `stage` 2.
- Stage 1 writes an upright one, with `stage` 1, for each photo with a `pending` row that it scored as upright.
  A scan writes these in one transaction.
  It is against an empty edit list, since the stored embeddings scored are of photos with no edit.
  It writes none for a photo that shows fixed or has a change journaled since the mark it takes before reading the embeddings.
  A photo with no queue row gets none, since that would be a row for nearly every photo, and nobody answers on it.
  A photo the current classifier already checked gets none either, since stage 2 never judges it again to correct a stale "upright".
  A stored embedding older than the photo's current look can still give a wrong "upright" to a photo that classifier has not checked.
  It can replace an earlier classifier's opinion, and the stored `stage` tells it apart.
- The rotation scan writes one for every photo it judges, upright and below the threshold included (Rotation Model below).
  A turn below the threshold is listed on no card, so it counts there as no other turn.
  A decision records the opinion where it was stored by the time of the answer.
- A retrain deletes the old classifier's checks and leaves its opinions, each naming that classifier, until the photo is judged again.
- The migration that added the table took in each owner's newest check of each photo, as judged against no edits.
  Its `detector` lacks the stage 1 threshold.

**State and routes.**

- A new migration adds two tables to `state.db`.
  `clip_classifiers` holds `id`, `model_name`, `immich_version`, `dimension`, `weights`, `reference_json`, `sample_count`, `holdout_accuracy`, `trained_at`, and `owner_id`.
  `reference_json` holds the 20 reference asset ids and the service's answer for each.
  `clip_checks` holds `asset_id`, `classifier_id`, `best_turn`, `confidence`, and `checked_at`, one row per asset and classifier.
  A classifier has an owner, and its checks are read and written through it.
- `POST /api/orientation/clip` takes the body `{}`, starts the scan in the background, and answers 202.
  The empty body is the cross-site form guard every other body-less POST route carries (section 5, HTTP API).
  It answers 409 while a CLIP scan runs.
  It answers 503 naming what is missing: the admin key, or a missing or ungranted `smart_search`.
  So it does for machine learning or CLIP turned off, and for an unreachable service.
  A config read refused with 401 or 403 answers 503 naming `adminConfig.read`, and any other failed config read answers 502.
  The duplicate scan keeps `POST /api/orientation/scan` and its own lock, since each source writes in its own transaction under the source rules.
- `GET /api/orientation/clip` answers `{run, state, phase, done, total, added, updated, kept, unscored, error, note, started_at, ended_at, started_by, classifier, model_check}`.
  `run` is a random mark each scan gets as it starts, and `null` before any scan since the process started.
  Once a stop is accepted, the tab shows "Stopping" only while the running scan carries the mark the stop answered with.
  So a stop never carries over to a scan that starts before the tab reads that the stopped one ended.
  `model_check` is `null` before the check runs, and otherwise holds `answers`, `median_cosine`, and `below_floor_share`.
  `answers` counts the assets whose answer parsed to the stored dimension, and the share is taken over them.
  Skipped assets count in neither.
  `median_cosine` and `below_floor_share` are set only where the check reached a verdict on five answers or more.
  Otherwise both are `null`, and `error` names why.
  A scan stopped during the check also leaves both `null`, with `error` null, since a stop is not a failure.
  An answer of another dimension ends the check with `answers` holding the answers counted before it, 0 where it was the first.
  An answer that does not parse ends it the same way.
  One to four answers end it with `answers` holding that count.
  Where that share is above zero, the tab shows it with Immich's remedy, even on a scan that passed.
  `phase` is `checking` (the model check and the reference check), `training`, `scoring`, or `confirming`.
  `classifier` carries the model, version, and held-out accuracy of the classifier the scan used.
  `state` is `idle` before any scan since the process started, then `running`, `finished`, `stopped`, or `failed`.
  An `idle` document has no phase, zero counts, no error, no note, and no times or starter.
  Its `classifier` is the most recently trained one in `state.db`, or `null`, so the tab shows the stored accuracy after a restart.
  `started_at` and `ended_at` are ISO 8601 in UTC, and `started_by` is `person`.
  A scan that had nothing to do ends `finished`, with `note` naming why.
  That is nothing to score, or too few assets to check the model or to train.
  A scan that could not run ends `failed`, with `error` naming why.
  That covers a model mismatch, a model that could not be checked, accuracy below the floor, and a failure of Immich or the service.
- `POST /api/orientation/clip/stop` takes the body `{}` or `{run}` and stops the scan after the current request.
  A `run` names the scan to stop, and the route answers 409 where another one runs.
  It answers the state document, and 409 where no scan is running.
- The scan is a background thread with a stop flag and a state document of its own, not a `merge` `Run`.
  A `Run` is bound to a `merge_journal` row and runs in `RunManager`'s one slot.
  Training alone can take many minutes, and holding that slot would block every merge, apply, and undo for that long.
  The scan writes nothing to Immich, so it has nothing to journal, and its progress lives in memory.
  A restart loses a running scan, and the next one starts again.
  It skips every candidate `clip_checks` holds for the current classifier.
- The schedule (above) does not run it.

**Known limits.**

- An asset with no stored embedding is not scored, such as one smart search has not reached or a library with smart search off.
- An asset carrying an edit is not scored, since its stored embedding may predate the edit.
- A photo with no clear "up", such as a top-down shot, gets a low confidence or none.
- A mis-rotated photo stage 1 scores as upright is never confirmed.

**The spike.**

The first pull request measures the detector before the build.
It adds the classifier and the angle choice as a module, unit-tested on synthetic embeddings.
It also adds a script that reads the database read-only, fetches previews, and calls `/predict`.
The script writes nothing to Immich or `state.db`.
It reports:

- the held-out accuracy of the four-class classifier,
- the cosine between stored embeddings and re-encoded previews,
- stage 1's recall and false-positive rate across thresholds, with held-out photos encoded turned standing in for mis-rotated ones,
- stage 2's angle accuracy on the same photos,
- and the time per encode.

Those results inform the floors and the threshold above.
The spike needs a library with machine learning and smart search on, larger than the Tier 2 corpus.
That corpus has 50 photos, too few to train and measure on.

**Spike results.**

The spike ran on a real library with `immich-app/ViT-SO400M-16-SigLIP2-384__webli`, 1,152 dimensions.
It sampled 2,000 assets, held out 400, and skipped none.

- **Classifier accuracy.**
  The four-class classifier scored 70.3% on the 1,600 held-out images, the four turns of each held-out photo, where chance is 25%.
  The floor is 40%, well above chance and well below what was measured.
  It refuses a training run that failed.
  The floor is a judgment, since the spike measured no failed training run.
  The stage 1 and stage 2 figures below come from the one classifier measured.
  A classifier between 40% and 70% can put far more upright photos below 0.25, so the load figures hold only for that one.
  That load is accepted, since the 500 cap bounds each scan and the tab shows the classifier's accuracy.
- **Model check.**
  Each of the 2,000 sampled assets' stored embedding matched its re-encoded preview, with a minimum cosine of 1.0000.
  The floor is 0.98.
  The spike did not record whether its rows were `vector` or `halfvec`.
  `halfvec` keeps about three significant digits a value, which moves a cosine by far less than 0.02.
  Immich also ships hardware-accelerated builds of the service, whose numerics can differ from the build that wrote the rows.
  The margin is a judgment about that drift, which the spike did not measure.
  A build change that drifts past it ends every scan as a model mismatch until smart search runs again.
  The spike compared no mismatched pair, and Shipped Classifiers below measures one for each common model.
- **Stage 1.**
  At a threshold of 0.25, 95.1% of the turned images were candidates, along with 4.0% of the upright ones.
  Stored and re-encoded upright embeddings gave the same false-positive rates at every threshold measured, 0.05 to 0.95 in steps of 0.05.
  At 0.20 recall was 92.8% for 3.2% false positives, and at 0.30 it was 96.4% for 5.5%.
  Recall is a share of 1,200 turned images and the false-positive rate a share of 400 upright photos.
  So a point of recall is 12 images, and a point of false positives is 4 photos.
  0.25 is a judgment between recall and load, not a measured optimum.
  A library holds far more upright photos than mis-rotated ones, so stage 2's work is mostly upright candidates.
  At 4.0%, a library of 100,000 photos gives about 4,000 candidates, eight scans at the cap of 500.
  Each candidate is confirmed once per classifier.
  A new classifier, such as one trained after an Immich upgrade, can take over an hour to train and confirms that backlog again.
- **Stage 2.**
  It was measured over all 400 held-out photos, not only stage 1's candidates, which may be harder.
  It chose the turn that undoes the applied one for 98.5% of them.
  The share is the same at each of the four turns, since the four turns of one photo give stage 2 the same four images.
  So the misses are the same six photos at every turn.
  Some may not have been upright to begin with, so the share mixes classifier error with label noise.
  It left 98.5% of the upright photos out of the queue.
  Correct proposals had a median confidence of 0.999 and a 10th percentile of 0.939.
  Wrong proposals had a median of 0.457 and a maximum of 0.850.
  So every wrong proposal scored below nine in ten of the correct ones.
  No confidence floor is set, since every proposal is shown before it is applied.
- **Timing.**
  An encode took 0.161 seconds at the median and 0.192 seconds at the 95th percentile.
  The first took 3.10 seconds, which includes loading the model where it was not already loaded.
  The run took 6,371 seconds, about 3.2 seconds an asset, of which five encodes took about 0.8.
  So a scan that trains on 2,000 assets can take over an hour.
  Stage 2 fetches a preview and makes four encodes, about 3.0 seconds a candidate at the same pace.
  So confirming 500 candidates takes about 25 minutes.
  These times were measured with the turned PNGs at Pillow's default compression level, and the scan saves them at level 1.
  On 4 generated 1440x2160 JPEGs, one decode and four PNGs take 0.99 seconds of CPU a photo at level 1, against 6.69 at the default.
  Those JPEGs had noise added, which is hard to compress, so a real photo takes less time than this at the default level.
- **What it did not measure.**
  It ran one model on one library, so the floors and the threshold may need revisiting for the default models.
  On public photos both defaults scored above the 40% floor (Shipped Classifiers, below), and neither is measured on a library.
  `ViT-B-32__openai` is the default on 3.4.2 and on a migrated 4.0 install that never set a model.
  `ViT-B-16-SigLIP2__webli` is the default on a new 4.0 install.
  If either scores below the floor, every scan trains and then fails, which can take over an hour on a large library.
  It compared no stored row against a different model or model-file revision.
  It did not measure how many sampled photos were not upright to begin with.
  It measured turned copies of upright photos, not real mis-rotated ones.
  So stage 1's recall and stage 2's angle choice on a library's own mis-rotated photos are unverified.

#### Shipped Classifiers

**This plan was dropped on 2026-12-23**, and this part is kept as its record.
The reason is in [DOMAIN.md][domain-ready-made-models], and #227 holds the plan that replaced it.

Training on each user's own library is slow, and it fails on a library that is small or mostly sideways (#227).
A classifier fits one CLIP model, and nothing ties it to one library's photos.
So one trained on public photos might serve every library on that model, and could ship with the tool.
The match bar below tests whether it does.
No classifier ships, and every scan trains locally.
This part records the method, the match bar, and what public photos measured.

**Settled on #227.**

- **The match bar.**
  A shipped classifier is compared with one trained on a real library, on the same held-out photos of that library.
  It may choose the right turn for at most 2 points fewer photos.
  It may catch at most 5 points fewer turned photos at the 0.25 threshold.
  At most 8% of upright photos may be candidates, and the 40% accuracy floor still holds.
  Where only the threshold fails, one new threshold chosen on public photos gets one test on the library.
- **The trust check.**
  A shipped classifier comes with reference pictures and their encodes, and a scan compares the service's answers with them.
  It checks the model files only, at the model check's 0.98 floor.
  On a mismatch the scan trains locally, and the tab says why.
- **The training photos.**
  They are Open Images photos recorded as CC BY 2.0.
  The committed list names each photo's ID, author, license, and source link.
  The README names and links the dataset once a classifier ships.

**Method.**

- `scripts/turn_classifier.py` selects, encodes, trains, and compares, and `scripts/turn_classifier_photos.jsonl` is its photo list.
- The list comes from the `images-with-rotation` metadata of the test and validation sets.
  It holds 5,000 photos recorded upright, sampled with a fixed seed, and all 1,986 recorded as needing a turn.
- Open Images records the counterclockwise turn that makes a photo upright, so its 90 is 270 here.
- A photo carrying an EXIF orientation is skipped, since the recorded turn may or may not count it.
  That left out 11 photos, all of them recorded as needing a turn.
- Immich's own v3.4.2 service encoded the photos on a CPU, with the `v2` model files.
- The script keeps each revision's encodes apart, and the classifier file names the revision it was trained on.
- It trains on 4,000 upright photos with the app's own training code and settings, and holds out 1,000.
  No photo recorded as needing a turn is trained on.

**Results on public photos**, at the 0.25 threshold:

| measure | `ViT-B-32__openai` | `ViT-B-16-SigLIP2__webli` | `ViT-SO400M-16-SigLIP2-384__webli` |
| --- | --- | --- | --- |
| four-class accuracy | 56.8% | 60.0% | 62.1% |
| right turn chosen, held-out photos | 90.4% | 91.4% | 91.6% |
| turned copies made candidates | 83.4% | 86.2% | 86.8% |
| upright photos made candidates | 13.8% | 10.7% | 10.2% |
| photos needing a turn, made candidates | 74.7% | 66.0% | 64.1% |
| photos needing a turn, given the recorded turn | 66.9% | 56.6% | 55.7% |

- **These do not decide the match.**
  The bar is set on a library, and that test has not run.
- **Public photos look harder than the one library measured.**
  There the largest model, trained locally, scored 70.3% accuracy and made 4.0% of upright photos candidates.
  Two things differ between those runs, the training photos and the test photos, so neither is shown to be the cause.
- **The photos needing a turn understate the classifier.**
  Some recorded turns look wrong on inspection, such as a top-down shot recorded as needing 180.
  How many are wrong was not counted.
- **More public photos would not help much.**
  On the two smaller models, 4,000 training photos gained less than 1 point of accuracy over 1,000.
  They made at most 1.4 points fewer upright photos candidates.
  On the same two, five times the training iterations changed no measure by more than half a point.
  Both come from one-off runs of the script's functions, and no command repeats them.
- **A lower threshold trades recall for load.**
  Of the thresholds measured, 0.20 is the highest that keeps upright candidates under 8% on public photos for both SigLIP2 models.
  It makes 80.8% and 81.4% of turned copies candidates.
  For `ViT-B-32__openai` it is 0.15, which makes 66.5% of them candidates.

**Model-file revisions.**
The service runs the `main` files unless told otherwise at 3.4.2, and Immich's Compose file there pins `v2`.
The same 298 photos were encoded with each on a CPU, and the unturned encodes compared:

| model | lowest cosine | median cosine | below 0.98 |
| --- | --- | --- | --- |
| `ViT-B-32__openai` | 0.9086 | 0.9748 | 72.8% |
| `ViT-B-16-SigLIP2__webli` | 1.0000 | 1.0000 | 0.0% |
| `ViT-SO400M-16-SigLIP2-384__webli` | 1.0000 | 1.0000 | 0.0% |

- **For both SigLIP2 models one classifier serves both revisions.**
- **For `ViT-B-32__openai` it does not.**
  The classifier trained on `v2` encodes made a different candidate decision on 11.5% of the `main` images.
  It chose a different turn for 6.0% of the photos.
  These counts also come from a one-off run.
  The median falls below the 0.98 floor, so the model check and the trust check both catch the change.
  It falls only just below, so the median of a few of these photos drawn at random can land above it.
  A one-off simulation that drew photos at random put it there 12.9% of the time with five photos, and 1.0% with 20.
  So a locally trained classifier keeps 20 references.
  The trust check therefore needs reference pictures chosen for this model whose cosine between the revisions is well below the floor.
  Immich's issue 33286 reports the same difference.
- **No GPU build was compared.**

#### Rotation Model

The image holds RightWayUp Fast, a ready-made model that reads a picture and says which quarter turn makes it upright.
The maintainer decided on 2026-12-27, on #227, to try it as a second detector beside the CLIP one.
The maintainer decided on 2026-12-30, on #227, that it replaces the CLIP detector, which still runs by hand until it is removed.
The `rotation_model` module runs it, and the `rotation_scan` module is its one caller in the app.

- **The file.**
  The `rotation-model` stage of `Docker/Dockerfile` takes `fast-s224-int8.onnx`, `LICENSE`, and `NOTICE` from one revision of `ortusai/rightwayup`.
  Each is checked by SHA-256, and they are copied to `/app/models/rightwayup/`.
  `tests/test_image_build.py` holds the revision and the model's hash equal to its row in `scripts/rotation_bench_files.jsonl`, so the shipped file is the measured one.
  `IMMICHMERGE_ROTATION_MODEL` is its path.
- **The input.**
  The picture is read as it is stored, with no EXIF orientation applied.
  It is resized to fit a 224 pixel square, padded, and normalized, and OpenCV runs the model.
- **The answer.**
  The model gives one probability per degree the picture was turned, and each quarter turn takes the 90 degrees around it.
  The turn needed is the one that undoes it.
  The confidence is the probability of the turn minus that of upright, and a turn of 0 has none.
- **A proposal** is a turn whose confidence is above 0.357, which was chosen on public photos ([DOMAIN.md][domain-replacement-test]).
- **The detector's name** is what `detector()` returns: `rotation`, the model `rightwayup-fast-int8`, the revision, and the threshold.
- **One caller at a time** uses the network, behind a lock.
  OpenCV runs on one thread in the app, which `duplicate_engines` sets for the process.
- **A failure** raises and gives no turn.
  A file that cannot be loaded, and an answer that is not 360 probabilities, raise `RotationModelError`.
  Bytes that are not a picture raise `ImageDecodeError`, as in the CLIP detector.
- `scripts/rotation_bench.py` builds this model's input and reads its answer with the module's code.

**The scan.**

The rotation scan is the last step of each scheduled tick (Suspects above).
It is also started and stopped by hand on the Orientation tab.
One rotation scan runs at a time.
A Stop ends it, and the next tick starts it again.
It runs to the end of the library, however many proposals wait for an answer.
It may run beside a CLIP scan, and it shares that scan's lifecycle (`background_scan`).
It needs the database URL, the Immich URL, the API key, and the model file.
It needs neither the admin key, the machine-learning service, nor smart search.
Bulk accept does not take its turns.

- **What it judges.**
  Every photo of the owner that the tab may queue and that has no opinion of the model's revision.
  A dismissed, fixed, or edited photo is judged too, and so is a `pending` row with a turn from another source.
  It looks once at the unedited thumbnail (`edited=false`), which Immich keeps beside the edited one.
- **What it stores.**
  Every judged photo gets an opinion, against the fingerprint of an empty edit list.
  The opinion's `detector` also holds the photo's `position` and `above_threshold`, whether the confidence was above the threshold.
  It describes the unedited picture, so no edit, fix, dismissal, or journaled change keeps it out.
  A card lists it only while the photo has no edit.
  A turn above the threshold also joins the queue with source `rotation`, by the source rules above.
  No photo that is dismissed, fixed, edited, or changed since the mark gets a proposal, and a row with a turn keeps it.
  The scan takes that mark for each batch of 100.
  The opinion and the proposal are written in one transaction.
- **Stored opinions first.**
  Before it reads a picture, a scan proposes stored opinions of the model's revision.
  Each is above the threshold, and is for a photo with no queue row.
  The photo is admitted as a newly judged one is, so one that is edited or fixed gets none.
  The scan takes the mark and reads the edits and fixes for each batch of 100, so an answer given meanwhile is kept.
  A photo that has a row keeps it, answered or not.
- **Order.**
  A photo's position is the first 8 bytes of the SHA-256 of its id, read as a fraction from 0 to 1.
  The photos with a `pending` row and no fix come first, and then the rest by rising position.
  A queued photo the first phase left takes its place in the rest by its position.
- **The sample.**
  It is the admitted images whose position is at or below the mark, less those that could not be read.
  A position comes from the id alone, so the sample is random, however early the scan ends.
  CLIP does not look at all of it.
  It never looks at a photo with no `smart_search` row, and it confirms at most 500 candidates a scan.
  It stores an upright opinion only for a queued photo.
  So a photo the model alone queued can have no CLIP opinion.
  A missing opinion says nothing either way: it is unknown, neither "upright" nor "not looked at".
  An earlier CLIP scan may have scored the photo as upright and stored nothing, since it had no queue row yet.
  It stays unknown until a CLIP scan runs with the photo in the queue.
  A CLIP scan run after this one and before the answers looks at the queued photos, within those limits.
- **The mark.**
  `rotation_marks` holds, for each owner and model revision, the highest position up to which the scan judged all it could of the rest.
  A scan that runs to its end moves it to the highest position of all the admitted images, queued ones included.
  So a mark that a killed scan left behind is made good by the next one that runs to its end.
  It never moves down, and another revision replaces it.
  It says nothing about a photo added to the library since the scan passed its position, so a comparison also needs the photo's opinion.
- **One photo failing.**
  A thumbnail that answers 4xx or 5xx, or cannot be decoded, skips the photo and counts it as `unscored`.
  A skipped photo has no opinion, so a later scan tries it again.
  Ten skipped in a row among the queued photos end that phase, and the rest starts with a fresh count.
  Ten skipped in a row in the rest end the scan as failed.
  A connection failure or a timeout ends it at once.
  The mark passes a skipped photo once a later photo is judged, or the scan runs to its end.
  It also passes the ten skips in a row that end a scan.
  A skip at or below the mark the scan started with is a retry, and does not count toward the ten.
  So skipped photos the mark has passed do not end a later scan, and the next one goes on past them.

### Review

The tab is `#/orientation`, a top-level page beside the workbench.
From top to bottom it holds the **Find photos** panel, the review row, the photos, and the apply bar.
The panel chooses open or closed once, on arrival at the tab, when the first counts are read.
It opens while no pending suspect waits under any filter, and after that only a press on **Find photos** changes it.
So no read moves the cards under the pointer.
The address `#/orientation?find` opens it, and the Pipeline page links there while no source has queued a photo.
The review row holds the view, the layout, the status, **Filters**, the card size in the grid, the count, and Refresh.
**Filters** is a dialog with the source, the face count, the `compared` filter, and "Select visible".
A choice with no photo is disabled, unless it is the one in force.
The route counts only the chosen face count, so the dialog reads the other totals while it is open.
Turning `compared` on sets the status to pending, and choosing another status turns it off.
Under it the pending progress counts an accepted turn only where the card is listed, or was seen while pages are unread.
So until every page is read, the count left may be too high, and is never too low.
The grid's card size is small, medium, or large, kept in local storage, and a change keeps the focused card in view.
The apply bar lies over the bottom of the grid, whose end is padded by the tallest the bar and its messages have stood.
So no card moves, and the last card's buttons can be scrolled clear of them.
It shows once a card is selected or a turn is accepted.
In the one-at-a-time view the accepted turns stand in the answer bar, whose room is kept while there are none.
The question "Which way up should the photo be?" ends the panel's closed line, with a **Keys** button for the help.
The help holds the rules.
A failed scan stands first on that line, and the running scans and the notes are cut to make room for it.
The grid's note is a small box in its bottom corner, which takes its own presses, so none reaches a card under it.
It has a Close button, and goes by itself after six seconds, but not while the pointer or the focus is on it.
No error is told there alone.
An answer that was not stored is listed as a message until that photo's answer is saved, or the user closes it.
A read that lists the photo with another status adds that status to the message.
A retry leaves the message where it is, and it says that it is trying again.
A restore or an unpair that succeeds ends only its own failure.
The photos a bulk accept could not store share one message, which names them until each is saved or it is closed.
Dropped turns share one message, with their count and the first names.
It goes when closed, or once a read brings the turns back.
A photo also leaves it when the user picks, accepts, or dismisses on that photo.
The one-at-a-time view offers a dropped photo again only while a read lists it as pending.
Where no loaded page holds it and part of the list is unread, the view reads the pending queue to tell.
It reads for a photo passed without an answer too, while Next would go back to one from the photo on screen.
A photo such a read does not find is not looked up again until a read lists it or drops its turn.
A whole listing without it settles it.
When the bar or a message goes, the focus goes to the focused card where it is in sight, and otherwise to the grid.
Neither scrolls.
It shows the suspects as a virtualized grid, filtered by source, face count, and status.
The page's address holds those filters and `compared`, as `#/orientation?compared=true&source=rotation`, with a default left out.
`status=all` stands for every status, and `compared=true` wins over another status.
A change replaces the address and adds no history entry, and an address changed while the page is open is followed.
An address naming no filter, as the header's link does, keeps the filters that are on.
The source, the face count, and `compared` are named beside the count, each with a press that clears it.
Each card shows the asset's edited preview in the four quarter turns, drawn client-side with CSS transforms of one image, with the proposed turn marked.
Where a card has a proposed turn and a current opinion (Opinions above) names another turn, that turn is marked too.
The mark reads "CLIP says", or "Model says" for the rotation model.
The card's accessible description says it.
An upright opinion marks nothing, nor does any on a card with no proposed turn, since a flag or an unpair cleared that on purpose.
The mark changes no confidence, sort, filter, or bulk accept.
The keys 2 to 4 pick a turn (90, 180, 270), and 1 picks the current picture, which says the photo is already upright.
A card starts with nothing picked.
Accept, which is Enter or the card's button, does what the pick calls for.
With the current picture picked it keeps the photo as is.
That dismisses the suspect at once through the dismiss route, drops the pick, and adds no queue entry.
With a turn picked it queues that turn for an apply.
With nothing picked, the button is disabled, and Enter says to pick the upright option first.
A card has no separate Dismiss button.
D is a shortcut for keeping the photo as is, which dismisses the suspect.
Both say that the photo is already the right way up, and the dismissal is recorded as `upright`.
With a turn picked or accepted, D records nothing, and says how to answer.
Picture 1 carries a **Current** mark.
**Can't tell**, or X, dismisses a photo with no clear way up, and is recorded as `unclear`.
A queued card drops that button to make room for Apply, and X still works there.
In the grid, D or X on a dismissed suspect restores it, as X does in the workbench.
One at a time, D and X restore nothing, and a dismissed photo takes a new answer there.
A picture pick, D, or X that differs from the stored answer replaces it through the correct route.
One that equals it sends nothing, and D and X then say so.
A pick is recorded on going on or by Enter, and the stored answer stays on screen until then.
Going on with a pick that equals the stored answer sends nothing.
One at a time, the main button and Enter only save an answer or go on.
On a dismissed photo with no pick the button is off, and Enter says to pick a picture.
**Remove answer** withdraws a dismissal or an accepted turn, and it has no key.
It is hidden while a request for the photo runs, and for a moment after a save that stays on the photo.
It stands on the facts line, after the stored answer or queued turn, so it moves no button.
On a wide screen it shrinks no picture, since the edits and the note give way to it.
A pick on a dismissed photo lasts only while that photo is on screen, and goes once an answer is sent.
A correction on its way counts for the prompt that asks before the page is left, as a turn write does.
After a failed correction the page reads the queue again, and claims no stored answer until it has.
It takes over the photo as read, its edits included, so a pick is made again on the picture now shown.
The message then says that the new answer was not saved and the old one stands, unless the read shows it stored.
In the grid, a dismissed card offers Restore in place of Accept, and Enter restores it too.
A status line beside Accept says what it will do for the current pick, and the button's label follows the pick.
A queued card reads, for example, "Turn 180° queued".
A dismissed one reads "Kept as is" or "Can't tell", from its newest dismissal record.
It reads "Dismissed" where that record holds no answer.
The listing answers this as `dismiss_answer`, read in one query for the page.
The apply route takes only 90, 180, or 270.
Turns are accepted one card at a time, or in bulk as below, and the user sees each preview before its turn is sent.
A picked turn is held in the browser, in the tab's state, which the app keeps while the user visits another tab.
A reload of the page drops it.
An accepted turn is stored in `state.db`, so it survives a reload, and every browser sees it (Accepted Turns below).
Each holds the asset, the turn, and the edit fingerprint its card showed.
In the grid, Enter on an accepted card un-accepts it.
A turn taken back counts as no pick, until the user picks one again.
One at a time, Enter on a queued photo goes on and keeps the turn.
Picking another angle, the current picture included, drops the card's acceptance, so an accepted turn is always the one its card shows.
Dismissing a card drops its pick and its accepted turn.
So does a fresh read of the queue that shows the suspect no longer pending, or with another edit fingerprint.
So does the end of a live apply, for each of its photos except one where nothing was written and the card is still current.
Those photos, left as read failed, pending redraw, detection pending, not attempted, refused, or not applied, keep their turns.
A photo left as taken back keeps whatever turn is accepted on it now.
A dry run keeps every turn.
A turn is relative to the edits it was picked against.
The tab counts the accepted turns and offers to clear them.
An apply run starts only from the apply confirmation, which the controls below open.
"Apply N accepted" opens it (Apply below) with every accepted turn as its items, in the order they were accepted, from every filter.
An accepted turn the current filter hides is still among them.
"Apply N selected" opens the same confirmation over the accepted turns on the selected cards only, in acceptance order.
Selected cards with no accepted turn are left untouched, and the control is disabled while N is 0.
Each accepted card also offers "Apply" (apply this turn), which opens a compact form of the confirmation for that one asset.
The compact form shows the photo before and after the turn and the mode, which is live or a dry run, and why.
It gives the same warnings the full one gives for that asset.
Enter confirms it and Esc cancels it, and a cancel sends nothing and keeps the turn accepted.
Confirming starts an apply run of that one item through the same route and run machinery, so every refusal and the journaling are unchanged.
Bulk accept only queues, and opens no confirmation.

The **Layout** switch shows the suspects as the grid or one at a time, and the browser keeps the choice in its local storage.
The grid is the default.
One at a time shows one suspect in its four turns, two by two, or with F one turn alone.
Each turn is the preview turned with CSS, its box's sides swapped for a quarter turn, so no picture is cut.
The four turns share one zoom, held in the photo's own frame, so each shows the same place.
A zoomed turn loads the full-size picture of the same edits as its preview.
The view holds its photo by asset id, never by its place in the listing, since a read moves the cards.
The photo on screen changes only at the user's press, and an answer means what the screen shows.
A live apply or undo that changes the photo on screen leaves it there, in its new state, taking no answer.
It leaves the view at the next press of Next or Previous.
A pointer's press on the page's controls above the view hands the focus back to it, unless the control opens a dialog.
The rows of **Find photos** are the exception, and keep the focus.
While the focus is outside the view and its answer bar, or a control there has gone, no key answers the photo.
Right then stays on a photo with a pick not yet accepted, and says to click the picked picture first.
A dialog that closes hands the focus to the view rather than back to its button.
An accept that queues a turn, a dismiss, and Can't tell go on without waiting for the read.
Under the pending filter they go to the next photo with no answer, and under another to the next listed one.
A save that fails leaves the view where it is, names the failed photo, and offers it first after the next answer.
A failure that lands while the one-at-a-time view does not show that photo's walk is listed as a message, with its photo's name.
That is so after a filter change, in the grid, and while another tab is open.
A dismissal refused because the photo is dismissed already counts as stored only where the queue holds the same answer.
Otherwise the page says which answer is stored.
A photo answered again after a failure stays on screen, since it may hold another answer.
Once the answer is saved the facts row says so, and only the user's press leaves the photo.
A press meant for the save may still be on its way.
So for a moment after the reply each answer key is refused with the reason.
A double click on a picture picks it and goes on, as Next does.
A single click picks with no wait.
The event's click count tells them apart, so both clicks land on one picture of one photo.
A third click does nothing on the next photo.
It records nothing where the first click picked nothing, after a drag, or while zoomed.
The grid's cards take no double click.
With one turn alone on screen, D is taken only while it shows the unturned picture.
One turn alone shows the answer given on an answered photo, and the pick or the proposal otherwise.
A save's error goes once a later save of that card lands, or a read shows the turn stored.
A page read that failed is tried again only at the user's press.
No pick or answer is taken until the photo has loaded, since the answers serve as ground truth.
Removing an answer judges nothing, so it does not wait.
Previous walks the photos seen, which the view keeps as last read where the filter no longer lists them.
A live apply or undo drops the other photos it changed from those.
No new photo is taken after it until a read of the queue succeeds.
Under the pending filter the progress counts accepted turns, and dismissals made in this visit, against those left.
A dismissal counts from the moment it is sent.
Under another filter it shows the photo's place in the listing.
The layout leaves out the selection controls.
Once a later try saves a failed answer, Right goes to the first photo still unanswered.
Its answers stand under the photo, and the D key has a **1 is already upright** button there.
The pointer or the focus on that button outlines picture 1.
Next, or Right, first records a pick that is not accepted, as Enter does.
A turn that was taken back is no such pick.
While the photo shows the error, Right passes a pick whose save failed, unless the user picks on it again.
The grid sorts by confidence within a source, and a suspect with no confidence sorts last.

The selection follows the workbench's.
Space toggles the focused card, and Shift with the arrows extends a range from where the last toggle or move began.
A range's start follows its suspect, so a read that moves cards keeps it.
It falls back to the focused card after a filter change, or once that suspect has left the listing.
A click on a card's body, not on a tile or a button, toggles it, and a Shift click selects a range.
"Select visible" selects the cards the current filter shows that the grid has read so far, and the tab says how many remain unread.
Esc clears the selection, after a dialog or the shortcut help has taken its own Esc.
A selected card shows a ring and a check mark, and carries `aria-selected`.
The selection is held in the browser with the picks, so a reload drops it.
A dismiss or a restore drops the card from it.
A fresh read that drops a card's pick drops its selection too.
A live apply drops the cards it spent from it.
The bar always counts apart the selected cards that the loaded list does not hold.
Once the whole listing is read, it says that the filter hides them.

**Bulk accept** accepts the CLIP scan's proposed turns at or above a confidence the user sets, since a detector can propose thousands.
Its control reads "Accept all proposed turns at or above...", sits in the review area.
Its confirm button names the typed threshold, for example "Accept all proposed turns at or above 85%".

- **The CLIP source only.**
  Sources score confidence on different scales, so one threshold never spans two, and `clip` is the one source whose turns can be taken in bulk.
  A duplicate's turn depends on its partner, and nothing says which copy is wrong.
  No imported row has a record of the edits it was proposed against.
  Each of the rotation model's proposals waits for its own answer, and the other sources propose no turn.
  The action shows while the source filter is `clip` and the `compared` filter is off.
  It follows the face count filter too, and always takes `pending` suspects, whatever the status filter.
- **No default threshold.**
  The threshold is compared with the confidence as the card shows it, rounded to two decimals.
  The field starts empty, and the tab keeps what the user typed until a reload.
  The dialog quotes the confidences stage 2 measured (CLIP Detector above).
- **What it skips.**
  It takes no copy in a duplicate pair, which stays a choice for the user to make per card.
  Either row's link makes a pair, so the suspects route answers `paired` for both copies.
  It takes no proposal with no confidence.
  It takes no proposal whose stored edit fingerprint is missing or differs from the live edits, which the route answers as `proposal_current`.
  It leaves a card the user already picked an option on, the current picture included, accepted or not.
  The tab names how many it skipped for a pair, for changed edits, and for a pick.
- **Selection in the browser.**
  It pages the suspects route, 500 at a time, until a suspect falls below the threshold, which the route's sort makes the last one needed.
  It sends the turns to one route, which stores them in one transaction, and closes once that answers.
  That route passes over a turn another browser accepted meanwhile, and a photo whose suspect or edits moved on.
  Cancel and Esc end the read with nothing changed, and are off while the turns are being stored, since that cannot be taken back.
  A failure to store them keeps the dialog open with the reason.
  The tab shows it too, for a user who left the tab meanwhile.
  No route applies in bulk.
  It reports what it took and skipped in the tab's note.
  Nothing is sent until the user applies the accepted turns, all at once, by selection, or one card at a time.
  The confirmation's contact sheet then shows every photo the run will turn, and the apply checks each fingerprint again at its step 2.
- **Running it again.**
  It first drops the turns an earlier bulk accept took, so a higher threshold narrows what is accepted.
  The stored turn records that a bulk accept took it, so this holds after a reload and in another browser.
  A card the user accepted, un-accepted, or picked again since counts as the user's own, and stays.
  An un-accepted card is remembered only in the browser, so after a reload a bulk accept can take it again.
  A card on which the user picked the current picture with 1 holds that pick.
  So the next bulk accept leaves it, as it leaves a picked turn.
  Keeping the photo as is dismisses the suspect, which keeps it out for good.
- **Waiting.**
  It is off while a run is active, and while a dismiss, restore, or unpair is still settling.

**Accepted turns** are stored one to an asset, in the order they were accepted, which is the order an apply sends them in.

- **The card never waits.**
  An accept, an un-accept, or a new pick shows at once, and its write follows.
  A browser sends one write at a time, over every card, in the order the user made them.
  A dismiss, a restore, or an unpair, and the start of an apply or undo run, wait for the writes before them.
  The browser asks before the page is left while a write is unanswered, since leaving would lose it.
- **A failed write shows.**
  The card goes back to what the server last answered, the tab names the photo and the reason, and the turns are read again.
  A later write for the same card, already waiting, decides what the card shows instead.
  The message goes at the next save of the card, or at a later read that shows what the write sent.
- **The last write to reach the server wins.**
  An accept replaces the asset's stored turn, whichever browser stored it, and a removal deletes it.
  Every write is an act of the user, since a browser never sends the turns it holds on its own.
  So a browser that is behind never brings back a turn another removed.
  "Clear" removes only the turns this browser shows.
- **A read replaces what the browser shows.**
  The turns are read with every read of the queue, so another browser's changes show then.
  A read says nothing about a card the user changed after it started.
  A stored turn takes the place of a pick on the same card, since an apply would send it.
- **Out of date turns are deleted on a read.**
  That is a turn whose suspect no longer shows pending, whose photo the owner-scoped read no longer admits, or whose edits have another fingerprint.
  A turn once dropped stays dropped, even where the photo or its edits come back.
  A read of the database that fails deletes nothing.
  Nor does one that admits none of the stored turns' photos.
  Another API key or a restored database is likelier than every photo leaving at once.
  Those turns are then neither shown nor applied, and a bulk accept that finds nothing to store leaves them too.
  They show again once a photo of theirs is admitted, and only then is a turn whose photo is still missing deleted.
- **An accept is checked too.**
  It is refused with 409 where the suspect no longer shows pending or the photo's edits have another fingerprint.
  So a photo another browser's apply already turned takes no second turn.
- **An apply takes only stored turns.**
  The route refuses the whole request with 422 where a turn is not stored as sent.
  So a browser that is behind never applies a turn another removed or changed.
- **A turn can be taken back while its run is going.**
  The run looks for each photo's stored turn again just before it journals the change, the last step before the write.
  An un-accept, another turn, or a dismissal made by then in any browser skips the photo as `taken back` (Apply below).
  One made after that look comes too late, so the write stands and the photo's undo is the way back.
- **A landed change spends its turn.**
  The turn is deleted in the transaction that records a landed outcome (Apply below).
  The startup sweep deletes that of each change it marks `interrupted`.
  So a run that stops, fails, or loses its process clears only what landed, whether or not a browser follows it.
  Only the turn as applied is deleted, so another one accepted meanwhile is left for the next read to judge.

A card names the asset's other edits, which the suspects route reads from `asset_edit` in `sequence` order.
A turn is added to them rather than replacing them:

- With no rotate edit, a rotate edit of the turn is added last.
- With a rotate edit, count the mirror edits after it in the list, wherever any other mirror sits.
  With none or two, its angle becomes the current one plus the turn.
  With one, its angle becomes the current one minus the turn.
  A mirror reverses the direction of a turn applied after it, so the picture is then the one the user chose.

Every angle is taken modulo 360, so it is always 0, 90, 180, or 270.
A crop edit comes first and is in the unedited image's pixels, so it is unaffected.
An angle that comes out at 0 removes the rotate edit, and removing an asset's only edit is a `DELETE`.
Every other edit is sent back with Immich's own values, as the GET returned them.
The review also carries each asset's edit fingerprint.
It is the hash the settings write compares, which the `fingerprint` module holds for both features, over the edit list in `sequence` order.
Each edit enters it as `action` and `parameters` only, so the database read and Immich's answer give the same fingerprint.
The apply computes it again from Immich's answer.
Each card links to the photo in Immich, and the tab shows how many suspects each source and status holds.

### Apply

`merge`'s run machinery is generalized to run kinds: the manager's one-run-at-a-time rule, the background thread, Stop, progress, the state document, and the startup sweep.
Migration 3 adds `kind` to `merge_journal`, `merge` for the rows that exist.
An apply run and an undo run are rows of their own kinds.
So a merge run and an orientation run exclude each other, and either is refused with 409 while the other is active.
The startup sweep and the run reads then serve every kind.
A live apply is refused with 403 before anything is journaled where the Immich version is untested (section 5, Compatibility Rules item 6).
The refusal carries the same reason and override, and the version is read at the start of each run.
A dry run is still allowed on any version.
An apply is a dry run where `dry_run` is true, or the key lacks `asset.edit.get`, `asset.edit.create`, or `asset.edit.delete`.
The confirmation names which.
Without `asset.edit.delete`, a fix to an asset with no edits could never be undone, so it is not made live.
A key whose permissions Immich does not report forces nothing.
A live apply or undo is then refused until that is resolved, as a live merge is (section 5, Security).
The confirmation shows the number of photos, the mode, and a contact sheet, and it warns about assets with other edits.
It opens from the apply action over every accepted turn.
It opens from "Apply N selected" over the selected cards' accepted turns.
It opens in its compact form from a card's "Apply" (apply this turn).
Each asset is applied in order:

1. Refuse it as `pending redraw` where its current change is not yet ready (Then Faces below).
   Refuse it as `not a suspect` where it is not in the queue, or the owner-scoped read that admits a suspect no longer confirms it.
   Refuse it as `partner fixed` where its pair partner has a fix, read live, so a run holding both copies turns only the first.
   An undo is never refused as `partner fixed`, since it removes the asset's own fix rather than adding a second.
   An undo refuses an asset with no fix as `no fix`.
   Refuse it as `detection pending` where a request for it, journaled after its current change, is `pending`, `sent`, or `unknown`.
   That holds while the queue status shows face detection running, or for an hour after the request where the admin key cannot read queues.
   A detection started from Immich's own menu is not journaled, so the confirmation warns while the queue status shows face detection running.
   It also says when the queue status could not be read, where the admin key holds `queue.read` or its permissions are unknown.
   On an asset with no current change, any such request counts.
2. GET its edits, and skip it as `changed` where their fingerprint differs from the one the review showed.
3. Fetch its edited preview, `size=preview` with `edited=true`, and keep its SHA-256, the readiness baseline.
4. Read the ids of its faces that are not deleted from `asset_face`, owner-scoped, rather than from the store, which can lag.
   Then skip an apply as `taken back` where its turn is no longer stored as accepted.
   It is looked for last, so a photo that moved on is named for that rather than for a turn a read dropped.
   It is no failure, so a run whose other photos all landed still ends `completed`.
5. Journal the before and after edit lists, the baseline, and those face ids in `asset_edit_changes`, with outcome `sent`, and clear the suspect's proposal.
6. PUT the after list, or DELETE where it is empty.
7. GET the edits again and compare their fingerprint with the after list's.
8. Record the outcome with the vocabulary of a settings write (section 6, Write Flow): `verified`, `refused` with Immich's reason, `not applied`, `unknown`, or `mismatch`.
   An apply that landed deletes its accepted turn with it.

A call that fails in steps 1 to 4 skips the asset as `read failed`, with the error.
That covers an error Immich answered, a timeout, and a missing edited preview.
Nothing was sent, so nothing is journaled, and the run goes on with the next asset.
In step 8 a 4xx answer is `refused`.
A write with no answer or a 5xx is judged by the re-read, as a settings write is.
It is `verified`, `not applied` where the edits are still the before list, or `mismatch`.
A failure the run did not expect, after step 5, records that asset's change as `unknown`, and the run ends `failed`.
A dry run takes steps 1 to 4, reading the edits from `asset_edit` where the key cannot GET them.
It journals each change as `simulated` and sends nothing.
At startup, a change still `sent` from a run the process did not finish becomes `interrupted`, as a merge journal row does.
A run saves its results to its journal row every few seconds rather than per asset, since each save rewrites the row whole.
The startup sweep rebuilds an unfinished run's items from the changes it journaled, so a save it missed loses no change.

A change has **landed** where its outcome is `verified`, `unknown`, or `interrupted`, since each may have reached Immich.
**A fixed asset** is one whose edits, read from `asset_edit`, equal the after list of one of its landed applies.
The newest such apply is the asset's fix.
So a write whose read-back failed is still recognized where it landed, and an earlier fix stays a fix after a later one is undone.
An edit made later in Immich's own editor ends the fix, and the suspect shows as pending again.
**The asset's current change** is found the same way over its applies and undos together.
It is the newest of them whose after list equals the asset's edits.
Readiness, the `pending redraw` refusal, and the proxy's `no-cache` follow it.
So a landed fix whose outcome is `unknown` is tracked as a verified one is.
An asset whose edits match no change has none, so nothing waits on a redraw for it.

**Undo** is exact, and it is offered for an asset's fix.
It takes steps 1 to 8 as an apply does.
The fix's after list is the edits it expects, and the fix's before list is the edits it writes.
So it journals its own baseline and face ids, as its own row naming the change it undoes.
Where the edits differ from the fix's after list, it refuses that asset as `changed` rather than overwriting them.

**Faces in an edited space.**
Immich 4.0 stores a detected face before the edits, so an apply or undo never refuses over a face.
A face a 3.x detection stored after an edit stays in that edit's space.
The 4.0 upgrade does not convert face boxes.
So undoing a fix, or applying another turn, can leave such a face's box in a space that fits neither edit list.
That holds for a face detected while the fix left the photo with an edit.
Its crop is then cut wrong.
A face detected after a fix that left no edit is placed correctly.
So is a face where the undo restores the exact edits it was detected under.
Section 5 (Images) places each face by its stored size, and where the size cannot tell, its crop is cut wrong.
Only that case and an edit changed in Immich's own editor go unwarned.
That is after a half-turn edit, or on a square or unsized photo.
It is also after any edit list that leaves the photo's aspect unchanged within ln 0.005.
Such a list is a mirror alone, a half turn with or without mirrors, or a crop that keeps the photo's shape.
So is a crop to the turned shape followed by a quarter turn.
The README states that gap.
The confirmation warns, without refusing, about assets that hold an edit and faces.
The tool's own detection requests journal the version in `immich_job_requests`, but no rule reads it.

### Then Faces

After a fix, the tab lists the fixed assets and their faces a page at a time.
That is for face detection to run again on the upright preview.
Each asset shows its faces, how many sit on named people, and how many the fix journaled, which predate it.
Those faces and counts, and the detection confirmation's count below, are read from `asset_face`, owner-scoped, since the store can lag.
The face crops need the store, so the list answers 503 until it is ready, as the workbench routes do.
An asset is ready once Immich has drawn its new edited preview, since detection on the old preview finds the same faces again.
Ready means the edited preview Immich serves now differs from the readiness baseline the change journaled.
Every check fetches the preview at the baseline's own size, `preview`, so no check compares two sizes.
The proxy never compares the bytes it relays.
That signal holds for any turn, a half turn and a square photo included.
Readiness only moves from not ready to ready, so the time it is first seen is recorded in the change's `ready_at`.
No later check fetches that preview again.
A change still not ready 24 hours after it was journaled is recorded as expired.
Its `ready_at` is set, and its detail says the redraw was not seen.
That lifts `pending redraw` for an apply and an undo, and ends the proxy's `no-cache`, so a thumbnail job that never completes holds nothing forever.
The detection request still refuses an expired change, since detection on the old preview finds the same faces again.
A failed fetch is not a redraw, so it leaves the change not ready until it expires.
Every reader of an asset's readiness checks it itself while its current change, an apply or an undo, has no `ready_at`.
Those readers are the fixed list, step 1 of an apply or undo, the detection request's gate, and the asset proxy.
So a change nobody lists still turns ready the first time the asset is shown or worked on.
A thumbnail job Immich still held from an earlier edit can also change it, so the signal can come early.
So the confirmation shows each asset's current preview, the edited one while any edit remains.
The user confirms they are upright before anything is sent.
"Detect faces again" sends `POST /assets/jobs` with `refresh-faces` for the selected assets, in chunks of 100.
The server sends it only for fixed assets whose current change is ready, and refuses the request with 409 otherwise.
It also refuses with 409 while a merge or orientation run is active, since the detection deletes faces a merge may be moving.
A live request is refused with 403 on an untested Immich version, read at each request, and a dry run is still allowed.
It is a dry run where `dry_run` is true.
A live request is refused with 403 where the key lacks `job.create`, and each asset offers its link to Immich instead.
The asset's menu in Immich holds the same action.
Where Immich does not report the key's permissions, a live request is refused with 403 until that is resolved, as a live merge is.
The request takes the run manager's slot while it sends its chunks, so no run starts until every chunk has an outcome.
It checks the 403 gates before it takes the slot and its assets inside it, so no run changes them before the send.
A 409 for assets that are not a ready fix names at most 20 of them, each with its reason, and counts the rest.
The reasons are `not a fix`, `pending redraw`, and `redraw expired`.
A start meanwhile is refused with 409, as "A face detection request is active".
Each request is journaled in `immich_job_requests` as `pending`, with the Immich version, before it is sent.
Its outcome is then `sent`, `refused`, `unknown`, or `simulated` for a dry run.
A chunk Immich answers with an error from 400 to 499 is `refused`.
A chunk with no answer, or an answer other than 204 and 400 to 499, is `unknown`, since Immich may have queued it.
A refused chunk leaves the chunks after it to be sent with their own outcomes.
An `unknown` chunk ends the request, so the chunks after it are neither journaled nor sent.
So a slow Immich holds the slot for one timeout rather than one for each chunk.
At startup a request still `pending` becomes `unknown`, since Immich may have accepted it.
The tool does not wait for the job itself.
An apply or undo run, and the list's Refresh, end with the store's assignments read, as a merge chunk does, where the store is ready.
Otherwise the store's next load reads the new state, and the run's outcome does not depend on it.
So the crops take the new edits at once, and a Refresh brings the newly detected faces in.
Immich may still be running it when a merge starts.
So the merge confirmation warns while the queue status (section 6) shows face detection running.
Where the admin key cannot read queues, it warns for an hour after the tool's last detection request instead.
That request is the newest live one that may have reached Immich, so a `simulated` or `refused` one does not count.
`GET /api/orientation/detection` answers the warning, which the merge confirmation reads.
A failed read says so in the confirmation rather than looking like an idle queue, and does not hold the merge back.
That is a request with no answer, or an answer with no queue status although the admin key holds `queue.read` or its permissions are unknown.
Without such a key an answer never holds a queue status, so only a request with no answer counts as failed.
That one is still said, since it may hide the warning about the tool's last request.
The detection confirmation says that machine-learning faces the new detection does not overlap are deleted with their person assignment.
It counts the faces on named people that are at risk, manual faces included, so the count is an upper bound and reads "Up to".
A request whose version read fails journals no version.

After this phase, the workbench works on correct crops.
The exception is a face a 3.x detection stored in an edited space.
The size test places it and can place it wrong (see Faces in an edited space).

The asset proxy serves an asset whose current change is not yet ready with `Cache-Control: no-cache`.
It does so for a day after that change's `ready_at` too, the proxy's own cache lifetime.
So a preview served while an early signal set `ready_at` is not kept past the real redraw.
An expired change ends it.
A change still `sent` is served with `no-cache` too, since its write may already be in Immich before the run hears back.
The proxy reads the change journal first, and only for an asset with a landed change reads its edits from `asset_edit`, owner-scoped.
It never reads the store for this, so the rule holds while the store loads or lags.
A read that fails answers `no-cache`, the side that never keeps a stale preview.
That covers an undo as well as an apply.
So the browser revalidates the preview under the new angle until Immich has drawn it, rather than keeping the old one for a day.

### State and Routes

Migration 3 adds `kind` to `merge_journal` and three tables to `state.db`, and migration 4 adds a fourth.
Migration 5 adds the CLIP detector's two tables.
Migration 6 adds `proposal_fingerprint` to `orientation_suspects`.
It gives each `clip` row with a proposed turn the fingerprint of an empty edit list, since the scan scores only assets with no edits.
Every other row keeps none.
Migration 9 adds `accepted_turns`, and migration 10 adds its `acceptances`, which each acceptance of the same turn raises.
An id is never given twice.
A read deletes an out-of-date turn only where its `id` and `acceptances` still match, so a later acceptance stays.
One turn to an asset is a rule of its index rather than its table.
So a later migration can add a column to the key.
Migration 15 adds `owner_id` to each of the tables before it but `clip_checks` (section 5, Owners).
It puts the owner into the key of each rebuilt table.
The ids of `asset_edit_changes`, `immich_job_requests`, and `clip_classifiers` stay their keys.
Migration 16 adds `turn_opinions` (Opinions above).
Migration 17 adds `rotation_marks` (Rotation Model above).

| Table | Columns |
| --- | --- |
| `orientation_suspects` | `owner_id` and `asset_id` (primary key), `source`, `pair_asset_id`, `proposed_turn`, `confidence`, `status` (`pending` or `dismissed`, with `fixed` and `partner fixed` read rather than stored), `created_at`, `updated_at`, `proposal_fingerprint`, `detector_json` |
| `accepted_turns` | `owner_id`, `id` (the order of acceptance), `asset_id`, `turn`, `edits_fingerprint`, `bulk` (whether a bulk accept took it), `accepted_at`, `acceptances`. An owner holds one row per asset. `acceptances` counts how often its turn was accepted |
| `asset_edit_changes` | `id`, `run_id` (a `merge_journal` row), `created_at`, `asset_id`, `mode`, `before_json`, `after_json`, `baseline_sha256`, `ready_at`, `face_ids_json`, `outcome`, `detail`, `undo_of`, `owner_id` |
| `immich_job_requests` | `id`, `created_at`, `name`, `asset_ids_json`, `mode`, `immich_version`, `outcome`, `detail`, `owner_id` |
| `orientation_schedule` | `owner_id` (primary key), `watermark` (the newest asset creation time covered, in UTC, stored only after a tick that ran with no step failed), `updated_at` |
| `clip_classifiers` | `id`, `model_name`, `immich_version`, `dimension`, `weights`, `reference_json`, `sample_count`, `holdout_accuracy`, `trained_at`, `owner_id` |
| `clip_checks` | `asset_id`, `classifier_id`, `best_turn`, `confidence`, `checked_at`, one row per asset and classifier |
| `turn_opinions` | `owner_id`, `asset_id`, and `detector` (primary key), `turn` (0, 90, 180, or 270), `confidence`, `edits_fingerprint`, `detector_json`, `judged_at` |
| `rotation_marks` | `owner_id` (primary key), `revision`, `position`, `updated_at` |

The routes follow the HTTP API rules in section 5, with JSON bodies only.

| Route | Answer |
| --- | --- |
| `POST /api/orientation/clip`, `GET /api/orientation/clip`, `POST /api/orientation/clip/stop` | Start, read, and stop the CLIP scan, as section 14, CLIP Detector, State and routes, states |
| `POST /api/orientation/rotation`, `GET /api/orientation/rotation`, `POST /api/orientation/rotation/stop` | Start (202), read, and stop the rotation scan, each with a `{}` body where it posts. Each answers `{run, state, phase, done, total, added, updated, kept, unscored, error, note, started_at, ended_at, started_by, unavailable}`, with `run`, `state`, and the times as the CLIP scan's. `phase` is `queued`, `library`, or `null`, and `started_by` is `schedule`, `person`, or `null`. A read asks Immich's database nothing. A stop also takes `{run}`, the run to stop. `unavailable` says why the model file cannot be used, else `null`. A start answers 503 for a missing or unreadable model file, and 409 while a rotation scan runs. A stop answers 409 where none runs, or where another run than the named one does |
| `GET /api/orientation/suspects?source=&status=&faces=&compared=&limit=&offset=` | `{total, counts, suspects}`, each suspect with its asset's size, edits in order, edit fingerprint, face count from `asset_face`, source, pair, proposed turn, confidence, status, and `opinions`. Each opinion is `{detector, turn, confidence}`, and only those judged against the live edits are listed. `paired` says whether either copy's row links a pair, and `proposal_current` whether the live edits are those the proposed turn was computed against. The status includes `fixed` and `partner fixed`. A suspect showing `fixed` also has `undo`: its fix's change id. Any other suspect has `undo` `null`. `dismiss_answer` is `upright` or `unclear` on a dismissed suspect whose record holds an answer, and `null` otherwise. `source` is `duplicates`, `clip`, `rotation`, `import`, `search`, or `flag`, `status` is one of the four statuses, and `faces` is `any` (the default), `at-most-one`, or `none`. `limit` is 1 to 500 with a default of 100. Suspects sort by source in the order `rotation`, `duplicates`, `clip`, `import`, `search`, `flag`, then by confidence descending with none last. The `rotation` source's 180 degree proposals come after its others. `counts` holds each source's and each status's count over the whole queue. `compared=true` keeps only the pending cards the rotation comparison takes (Scoring the Rotation Model), and it is `false` by default. With a `status` other than `pending` it lists none. `counts.compared` is how many of those cards match `source`, `status`, and `faces`, whether or not `compared` is set. Only rows whose asset the owner-scoped read still admits are listed or counted, so a trashed photo leaves the grid until it is restored |
| `POST /api/orientation/scan` | `{source: "duplicates"}` runs the duplicate scan and answers `{pairs, added, updated, kept, unscored, error}`. 409 while a scan runs |
| `POST /api/orientation/search` | `{prompt, limit}` runs a smart search and answers `{results, rejected, added, updated, kept}`. A 400 from Immich answers 502 with its reason |
| `GET /api/orientation/schedule` | `{interval_hours, next_run_at, running, last}`. `next_run_at` is `null` when the interval is 0, and `last` is `null` before any tick. Otherwise `last` is `{started_at, finished_at, outcome, reason, busy_check, steps}`, with `outcome` one of `ran`, `skipped`, or `failed`. `steps` is `{duplicates, search, rotation}` for a tick that ran. It is `{}` for a skipped tick. A tick failed by a duplicate scan, search, database read, or Immich error holds each step and search preset that finished. The `rotation` step never fails a tick. Any other failure holds `{}`. `duplicates` is the scan's answer or `{skipped: reason}`. `search` lists `{prompt, results, rejected, added, updated, kept}` for each preset. `rotation` is the rotation scan's state document or `{skipped: reason}`. Times are ISO 8601 in UTC. It answers while the tab is unconfigured |
| `POST /api/orientation/schedule/run` | `{}` starts one tick in the background, with the same busy check, and answers the schedule document. It works while the interval is 0, and answers 409 while a tick runs |
| `POST /api/orientation/flags` | `{asset_id}` adds a workbench flag and answers `{asset_id, added}`. 422 for an id that is not a UUID or an asset the owner-scoped read rejects |
| `GET /api/orientation/turns` | `{turns}`, the accepted turns in the order they were accepted, each `{turn, bulk, suspect}` with the suspect as the listing answers it. It deletes each turn that is out of date rather than answering it |
| `POST /api/orientation/turns` | `{asset_id, turn, edits_fingerprint}` accepts a turn and answers `{asset_id, turn}`. It replaces the asset's earlier turn. The same turn again keeps its place, and one a bulk accept took becomes the user's own. 409 where the suspect no longer shows pending or the photo's edits have another fingerprint |
| `POST /api/orientation/turns/bulk` | `{items}`, each an accept's body, replaces the turns an earlier bulk accept took and answers as `GET /api/orientation/turns` does. `items` may be empty. It passes over an asset the user accepted a turn on, and one an accept would refuse |
| `POST /api/orientation/turns/remove` | `{asset_ids}` deletes each asset's accepted turn and answers `{removed}`, their number |
| `POST /api/orientation/dismiss` | `{asset_ids, answer}` dismisses suspects and deletes their accepted turns. `answer` is `upright` (the default) or `unclear`. It answers `{changed, skipped}`, each skipped id with the status it shows, `null` where it is not queued |
| `POST /api/orientation/restore` | `{asset_ids}` returns dismissed suspects to pending, with the same answer as dismiss |
| `POST /api/orientation/correct` | `{asset_id, answer, edits_fingerprint}` replaces a dismissed suspect's answer and answers `{asset_id, answer}`. `answer` is `upright`, `unclear`, or a turn of 90, 180, or 270. One transaction writes what a restore and then a dismiss or an accept would write. The answer the photo already holds changes nothing and records nothing. 409, with nothing changed, where the suspect shows another status, or a turn's fingerprint is not that of the photo's edits |
| `POST /api/orientation/unpair` | `{asset_ids}` clears the pair link on both rows of each asset's pair, with any turn the duplicate scan proposed, and answers `{changed, skipped}`. A skipped id had no link |
| `POST /api/orientation/apply` | `{items: [{asset_id, turn, edits_fingerprint}]}` starts an apply run and answers 202 with its state document. 422 where a turn is not stored as accepted. 403 for a live run on an untested version, 409 while any run is active |
| `POST /api/orientation/undo` | `{asset_ids}` starts an undo run of each asset's fix, with the same answers as apply |
| `GET /api/orientation/changes?asset_id=&limit=` | Journal rows newest first, with their ids, outcomes, and whether each is an asset's fix. Each also carries its before and after lists, its face ids, `undo_of`, `ready_at`, and whether its redraw expired. `limit` is 1 to 500 with a default of 50 |
| `GET /api/orientation/fixed?limit=&offset=` | `{total, assets}`, the fixed assets newest fix first, each with its size, edit fingerprint, fix's `change_id`, and `current_change_id`. `edited` says whether any edit remains, which decides whether its preview is the edited one. Each also has its current change's `ready_at` and `redraw_expired`, and `ready`, which says whether the detection request would take it. `faces` lists each face with `named` and `journaled`, beside `face_count`, `named_face_count`, and `journaled_face_count`. `limit` is 1 to 500 with a default of 100. Only assets the owner-scoped read still admits are listed. 503 until the store is ready |
| `POST /api/orientation/refresh-faces` | `{asset_ids}` sends the detection request, gated as above, and answers a journal row for each chunk it reached. An asset in no row was not sent, since an `unknown` chunk ended the request. That is a chunk with no answer or an answer other than 204 and 400 to 499. 403 for a live request on an untested version, or where the key's permissions are unread or lack `job.create`. 409 for an asset that is not a ready fix, or while any run is active. 422 for a repeated id or one that is not a UUID |
| `GET /api/orientation/detection` | `{running, last_request_at, warn}`, the merge confirmation's warning. `running` is the queue status's face detection, `null` where the admin key cannot read queues. `last_request_at` is the newest live request that may have reached Immich |

An apply or undo run is read through the merge run routes, `GET /api/merge/current`, `GET /api/merge/{run_id}`, its stop route, and `GET /api/merges`, which gains a `kind` filter.
Each state document carries its run's `kind`.
An apply or undo run's document carries `totals`, `done`, `dry_run_reason`, `error`, and `items`.
Each item names its asset, its outcome, `null` until it has one, the outcome's detail, and its journaled change.
`GET /api/merges` lists merge runs only unless `kind` names another, so the workbench's recent merges never show an orientation run.
`GET /api/merge/current` answers any active run.
While the face detection request holds the slot, it answers a held document, since no journal row backs that request.
The held document is `{run_id: null, journal_id: null, held_id, kind: "detection", state: "running", mode, outcome: null, work, started_at, finished_at: null}`.
`work` names it in the words its 409 uses, and a 404 means the slot is free.
`held_id` is new for each request, and each row the request answers carries it.
So the tab that sent a request knows it by that id, and does not name it again from a late answer.
The workbench attaches its merge views only to a run of kind `merge`.
For any other kind it shows that an orientation run is active and offers no merge until it ends, as the 409 would refuse one.
It learns of the run from the watch on `GET /api/merge/current` (Merge Flow), so a run started later holds the actions off too.

The tab reads the active run from the same watch.
An apply or undo run that is active when the tab opens gets its progress panel, unless the tab still shows an earlier run's report.
Any run that starts elsewhere later is only named, in a line under the actions.
For an apply or undo run, a "Show progress" button on that line opens the panel.
While a run of any kind is active, every apply and undo is off, and so is "Detect faces again" on the fixed list.
A bulk accept sends nothing to Immich, so only an apply or undo run turns it off.
The queue is read again when a named apply or undo run ends, since that run changed it.
The tab does not name the run or the detection request that its own open confirmation may have started.
The 409 stays as the backstop for a run that starts between two reads of the watch.

`GET /img/asset/{assetId}` also serves an asset in the orientation queue, read owner-scoped, and an asset in a duplicate pair (section 15).
It answers 404 for any other asset.
Its queue rule reads `state.db` and the database rather than the store, so it answers while the store loads.
While the store is not ready, an asset outside the queue and outside every duplicate pair answers 503, as every workbench route does.
The tab's routes other than the fixed list need no store either, since the tab comes before faces are worked on.
They need the database URL, the Immich URL, and the API key, and answer 503 naming the first one missing, in that order.
A database or owner read that fails answers 502 with its reason.
The routes live in their own router module, so `api` only includes it.

## 15. Duplicates

The tool proposes pairs of photos that may be copies of one another, and records what the user says of each.
It also stores small features of every photo, for duplicate detection to come (Analysis below).
It deletes and merges nothing, and it writes nothing to Immich, so it takes no merge gate and no dry run.
The answers label pairs for the benchmark in `scripts/duplicate_bench.py`.

### Analysis

The analysis looks once at each photo's edited preview and stores small features of it in `state.db`.
The Duplicates page starts and stops it, and the pipeline's Analyze step counts what it has left to do.
Nothing reads the features yet, and duplicate detection (#331) will.
It reads every image of the key's owner that is on the timeline, is not trashed, and has recorded dimensions.
Live photos and GIFs are included, since the analysis edits nothing.

Each photo's row holds two features, taken from the decoded preview.

- `gray` is the 32 pixel gray square that the signature engine compares, as 1,024 bytes.
- `color` is the mean of each channel of the 32 pixel color square in OpenCV's 8 bit Lab, then the standard deviation of each.
  They are 6 little-endian float32.
  Turning the picture moves them by rounding at most.

A row also holds the version of the features and the version of the preview they were taken from.
A change to the features raises their version, and the next run analyzes every photo again.
The preview version is the asset's `updatedAt`.
At Immich `v4.0.0`, read on 2026-12-29, a trigger (`updated_at` in `server/src/schema/functions.ts`) sets it before every update of the row.
`handleAssetEditThumbnailGeneration` updates the row after it writes an edited preview, and `handleGenerateThumbnails` updates it where the thumbhash changes.
So the edit job always gives a newer value, and any other redraw does where the picture's thumbhash changes.
A redraw that keeps the value keeps the features, which is fine, since the picture is the same.
Any other change to the row, such as a favorite, gives one too, which costs one extra analysis of that photo.
Immich's own CLIP vector stays stale after an edit until smart search is run again on all assets.
These features do not depend on it.

A run reads every photo's preview version once and drops the rows of photos that are no longer among them.
It then analyzes those whose row is not current, and tries again those whose failure is stored.
A photo that changes during the run is stored under its older version, so the next run analyzes it again.
Photos with no row, or a row of other versions, come first, in id order.
Photos whose failure is stored for the same two versions come last.
`not_current` in `photo_analysis.py` sorts the two groups, and the pipeline counts the first alone with it.
So a stored failure for the current versions is not left to do.

A preview Immich refuses, or one that cannot be decoded, is stored as a row with the reason and no features, and counted as skipped.
10 in a row end the run as failed.
A photo that failed before does not count among them, so a few broken photos never end every later run.
A failure of Immich with no HTTP status ends the run at once.
The rows are stored in one transaction for each batch of 100, and what a batch holds is stored however the run ends.

Before it reads the versions, and before each batch, the run looks at Immich's queue status.
It waits while thumbnail generation, metadata extraction, smart search, face detection, or duplicate detection has work, and looks again every 30 s.
Work is active, waiting, or held by a pause, so a paused queue with no jobs does not hold the run.
It does not wait where the admin key cannot read queues.

A run is in the background, one at a time.
A stop lands between requests or ends a wait, and a shutdown joins the run.
It takes no run slot, so merges and the other scans go on beside it.
`state.db` holds the features, since they are costly to take again and are the tool's own, and they take about 1.6 KB a photo.

### Candidates

A search compares at most 2000 new pairs from two sources, and queues at most 300 of them (The Run below).

- **Immich's duplicate groups** give up to half.
  One group gives at most 6 pairs, so a large group cannot fill the search.
- **CLIP neighbors** give the rest.
  A seeded sample of up to 10,000 assets are the queries.
  The stored vectors are streamed in chunks, and each query keeps its 3 nearest other assets at a cosine of 0.85 or more.
  Neither an all-pairs matrix nor the whole library's vectors are held.
  The cosine bands 0.85 to 0.90, 0.90 to 0.93, and 0.93 to 0.96 give at most 50 pairs each.
  The band from 0.96 to 1.0 gives the rest.
  Where that band has too few pairs, its share is spread evenly over the others.
  The chosen pairs are shuffled across the bands.

Edited copies are expected mostly in duplicate groups and among the closest neighbors.
So likely identical pairs and the lower bands are held to a few, and most of the comparisons go elsewhere.

A pair of equal recorded sizes and a cosine of 0.999 or more is likely an identical one.
A search takes at most 30 of those from the two sources together, the groups' first.
The CLIP neighbors give what the groups left of the 30, chosen by the seed.
For that, sizes are read for every neighbor pair at that cosine before the bands are filled.

Both assets of a pair are ones the CLIP detector's reads admit.
Each is the key owner's image on the timeline, with a stored vector and no Immich edit.
A pair already queued or answered, a skipped one included, is not proposed again.
Each search takes the next seed, so it samples other assets and shuffles the pairs another way.

### Engines

`duplicate_engines` holds two engines behind one protocol, and nothing outside it names a concrete one.
Each answers `same`, `different`, or `unsure`, a score from 0 to 1, the quarter turn that matches, and its measures.
The pair is always compared in the order of its asset ids.
No cutoff is validated on pairs labeled independently of the engine.

| Engine | How it judges | `same` | `different` |
| --- | --- | --- | --- |
| `signature` | The correlation of two 32 pixel gray squares at their best quarter turn | 0.98 or more | Below 0.90 |
| `alignment` | SIFT details matched, one picture laid over the other, and the two compared tile by tile | 30 or more inliers, 5th percentile tile above 0.9, and median above 0.97 | Fewer than 30 inliers, or 5th percentile tile below 0.5 |

The alignment engine shrinks each preview to 1000 pixels on its longer side.
It matches details on gray equalized by CLAHE, clip 3 and an 8 by 8 grid, which is used for matching only.
It fits a similarity transform with RANSAC from a fixed seed, and refuses a scale outside 0.2 to 5.
It lays one picture over the other in the frame of the coarser one, so neither is upscaled to be judged.
That is the first picture's frame, or the second's where the fitted scale is above 1, with the transform inverted.
It warps the picture with linear interpolation, and the coverage mask with nearest.
It compares plain gray, blurred with sigma 1.5, in tiles a sixteenth of the longer side.
Only fully covered tiles with texture in both pictures count.
The coverage of the frame's picture is the mean of the mask over it.
The area of the other is the covered pixels over its own pixel count times the warp's scale squared.
`cover` is that share of the first picture and `area` that of the second, whichever the frame.
The turn is always the second picture's.
It runs on one thread.

### Category

An answered pair's benchmark category is derived from the alignment engine's measures and never asked.
A pair answered different is `control`.
A pair answered same takes the first of these that fits.
The Lab difference is taken on both color pictures blurred with sigma 3, in 8 bit OpenCV Lab.
It is the mean over the overlap of each pixel's Euclidean distance over the three channels.

| Category | Rule |
| --- | --- |
| `unaligned` | Fewer than 30 inliers, or no usable tile |
| `cropped` | 97% or less of either picture is covered by the other |
| `graded` | The Lab difference is 4 or more |
| `rotated` | The matching turn is not zero |
| `resized` | The recorded sizes differ, or the Lab difference is 0.3 or more |
| `identical` | Anything else |

### Keeper Rules

`keeper_rules` chooses the copy of a duplicate group to keep, from a plain record of facts per copy.
No page or run uses it yet ([#333][issue-333], [#334][issue-334]).

A `KeeperRule` is an ordered list of criteria, and each criterion breaks only the ties the one before it left.
There are no weights, so the first criterion that tells two copies apart decides between them.
A criterion gives each copy a sort key, and the lowest wins.
Where a criterion compares a value, a copy whose value Immich does not hold loses to any other.

| Preset | Criteria, in order |
| --- | --- |
| `best_quality`, the default | Full size, format, most pixels, largest file, most EXIF fields |
| `keep_edited` | An edited copy, then as `best_quality` |
| `keep_oldest` | Earliest capture date, then as `best_quality` |

Every rule ends with the same tie-breakers, which the engine adds itself.
They are favorite, highest rating, most albums, most tags, most faces, earliest capture date, shortest path, and lowest asset id.
So a group always has one keeper, and the order its copies come in does not matter.

**Full size.**
A full-size copy has at least 95% of the pixels of the largest copy still competing.
An original is not smaller than its copy, so a format counts only among the full-size copies.

**Format.**
The file's extension ranks a copy by how likely it is the original.
A group is a camera's photo where any copy's EXIF names a camera.

| Group | Rank, best first |
| --- | --- |
| A camera's photo | Raw, then HEIF, then JPEG and TIFF alike, then anything else |
| Anything else, such as a screenshot | Raw, then the lossless PNG, TIFF, and BMP, then HEIF, then anything else |

So an HEIC original beats the JPEG made from it, even where the JPEG is the larger file.

**Edited copy.**
An edited copy wins only with at least half the pixels of the group's largest.
The caller says which copies are edited, and detection ([#331][issue-331]) is to supply it.

**Sizes that cannot be compared.**
The size recorded for a raw file can be that of its embedded preview.
So a raw file passes both shares, and most pixels never tells two raw files apart.
A copy with no recorded size passes both shares too, and then loses on most pixels.

**Capture date.**
`capture_date` is the local time where the photo was taken, as Immich's `asset."localDateTime"` holds it.
`asset_exif."dateTimeOriginal"` does not serve, since Immich stores a time with no UTC offset there as though it were UTC.
A copy that lost its offset would then look hours older or newer than its original.
Dates are compared to the second, since a copy often loses the fraction.

Immich fills both columns from the file's own dates where the EXIF holds none (`getDates` in `metadata.service.ts` at `v4.0.0`).
So neither column tells a missing date, and a re-exported copy without EXIF can carry a file date there.
The code that reads the facts has to deal with that before it fills `capture_date`.

`choose_keeper` answers the keeper's id, a reason in one line, and a decision for each criterion consulted.
A reason reads "Kept for its full size, then its format", naming each criterion that ruled a copy out.
A decision holds the value of each copy still competing and the ids it left.
A criterion after the one that left a single copy is not consulted.

### Queue and Answers

The queue mixes four strata: the engines disagree, any is unsure, all say same, and all say different.
Each round takes one pair from each stratum that still has one.
The order within a stratum follows a hash of the pair, and the order within a round a hash with another seed.
No search uses either seed, since a search picks its pairs by the same hash and would leave its pattern in the queue.
So a pair's place in a round does not tell its stratum, though the verdicts shown for a round narrow what is left in it.
One at a time shows a pair's verdicts after its answer, so a round's last pair can be told from the three before it.
The grid shows several pairs of a round at once, so it holds their verdicts back, as under Page.
The queue answers ids and recorded sizes only.
An engine's verdict, score, source, and stratum reach the browser only after the answer, so the answer is the user's own.
An answer keeps its own copy of the pair's sizes and verdicts, so it outlives an engine change.
Answering again replaces it, and the decision record keeps the earlier answer (section 5).
A skip answers no verdicts and no category, so a pair skipped and answered later is still blind.
Changing a stored same or different to another answer marks it revised, and it stays revised.
A revised answer was not given blind, so the export leaves it out and the progress document counts it.
A search first drops every pair judged by another engine version, and the queue never shows one.

### The Run

A search runs in the background, one at a time, with a stop that lands between requests and a shutdown that joins it.
It compares a group pair and a CLIP pair in turn, so a search that ends early has compared both sources.
For each pair it fetches both edited previews and runs every engine.
A queued pair is stored at once, so it can be answered while the search goes on.
It ends when every chosen pair is compared or failed, or once it has queued 300.

A search queues only so many of the pairs that every engine agrees on.
The category is the one a pair answered `same` would take (Category above).

| Every engine answers | Category | Queued in one search, at most |
| --- | --- | --- |
| `same` | `identical` | 30 |
| `different` | Any but `unaligned` | 70 |
| `different` | `unaligned` | 30 |

Every other compared pair is queued.
The caps add up to less than 300, so these kinds cannot fill the queue alone.
A pair past its cap is not stored, so a later search can compare it again.
**Known limit:** the engines can reject an edited copy, so the two `different` caps can drop one.

The document's `total` counts the pairs chosen to compare.
`done` counts the pairs finished with, failed ones included, and the page shows it less the failed ones.
A pair that a stop or a failed run cuts short is not among them.
`queued` counts the pairs this search added to the queue.
So a search that ends at 300 queued is `finished` with `done` under `total`.
A pair whose preview is refused or cannot be decoded is counted by reason, and 10 in a row end the search.
A failure of Immich with no HTTP status ends it at once.
A missing setting, database, table, or grant is the run's error.

### Page

The page lives at `#/duplicates`, and `DuplicatesPage.tsx` draws it.
Its first line is Photo analysis, which `PhotoAnalysis.tsx` draws from the analysis routes as a scan row (section 7).
Its counts are the photos already analyzed and skipped.
The **Layout** switch stands before it, and the page shows one pair at a time, the default, or a grid (Grid below).
The browser keeps the choice, and the grid's card size, in its local storage.
The state starts with a capital, and while `waiting_for` names a queue it reads as waiting for Immich and names the queues.
It shows no counts while `unchanged` is null, as during a run's first wait.
The label's title says what the analysis does, and that nothing uses the result yet.
Its top strip holds the search's scan row, the counts of the answers, and Export.
The answer bar under the pair counts the answers, a skip included, of the answered and waiting pairs, with a bar.
While a search runs it also says that more are being found, since the total grows.
Export is disabled with its reason while `exportable` is 0.

One at a time, the two photos sit in two frames of equal size, stacked on a narrow window.
They are the unedited previews, which are what the engines judged, since a proposed pair has no edits.
A zoom past a preview's own pixels draws the full-size picture over it, also unedited.
So a pair keeps the pictures it was judged on where one photo is edited later.
The answers wait for the previews only.
Stacked frames keep their height and the page scrolls, so they never cover the answers.
Side by side, the frames shrink with the window down to their least height, and below that the page scrolls too.
Each frame shows the recorded size and, where an external URL is set, a link to the photo in Immich.
Nothing on the page tells an engine's opinion, a score, a source, or a stratum before the answer.

One view, a scale and a relative middle point, places both pictures, so zooming or panning one moves the other to the same relative place.
The wheel zooms at the pointer up to 12 times, and `Z` toggles between fit and 3 times.
A drag pans, and so do the arrow keys while zoomed.
The next pair starts fitted, and its pictures are loaded ahead.

Both layouts show the line "Same shot, even if edited?", and the keys help says how to answer.

`S` answers same, `D` different, `K` skips, and `B` goes back.
An arrow button at each side of the pair steps to the previous or the next pair.
Left and Right do the same while the photos are fitted.
A key is ignored with a modifier, on auto-repeat, in an input, and under a dialog.
The grid takes a held arrow, and no other held key.
Answers are saved one at a time, in the order of the presses.
A save with no answer in 15 seconds is named as not known to be saved, and the next one goes.
The server may still have stored it, so the same answer is then sent even where the pair already shows it.
The page listens for its reply for 60 seconds more.
A save whose connection is lost, or that a gateway answers with 502, 503 or 504, is treated the same.
No reply can come for it, so it does not hold the reload prompt.
A refusal is an error the app itself answers with its reason.
Where a lost save and another save of the pair held different answers, the pair says that it may be left out.
An answer that comes late completes its pair, unless a newer answer of that pair is already confirmed.
The server can handle such a request after a newer one, and it stores whichever it handles last.
So a late reply to an older request has the newest confirmed answer sent again, also after a newer press failed.
Where that resend fails, a press of the same answer is sent, and the failure stays until one is confirmed.
**Last answer** follows the order of the presses, so a late reply or a resend for an older pair does not replace it.
Until the older request replies, a different answer says that the stored one is not known.
After it, the pair says that it may be left out of the export.
Sending the stored answer again never marks a pair revised (`answer_duplicate_pair`).
One at a time takes no press while an answer is being saved.
The browser asks before a reload while an answer is waiting, or a request given up on is still open.
Same and different wait until both pictures have loaded, so no pair is answered unseen, while skip does not.
A press that repeats the stored answer does not wait, in either layout.
A refused save keeps the pair on screen with the error, except a 404, which says the pair is no longer proposed.
Then the page drops the pair, says that nothing was saved, and reads the queue afresh.
A failure the screen does not show is told by a notice that names the pair's two photos, until it is retried or dismissed.
A save's outcome is held with the page's place, so a page returned to during a save refreshes and shows a failure on its pair.
After a save the strip under the pair shows the answer, the category, and each engine's outcome and score, in a live region.
A result the grid holds back is left out of that strip too.
On a reopened pair that pair's own line comes first, its answer or that it has none.
The latest answer stands on a line under it, where it is another pair's.

Previous reopens an earlier pair with its answer marked, and says first what a change does to the export.
Answering it the same way again sends nothing, unless the stored answer is in question as above.
Next on a reopened pair steps toward the newest, and keeps the stored answer.
Next on an unanswered pair passes it, sending nothing, so it stays waiting on the server and joins the trail unanswered.
A passed pair reopened shows no verdicts of its own, and answering it is a first answer.
Passed pairs come up again, oldest first, once a read of the queue lists no other waiting pair.
A read asks for 20 pairs more than are passed over, up to the server's 200, so it reaches past them.
At 199 passed pairs Next is disabled on an unanswered one, so a read of 200 still reaches any other waiting pair.
Next is also disabled on an unanswered pair that was not reopened, where no other pair waits.
The app holds the queue and the trail, so the place outlives a visit to another page, and a reload drops it.
The pair on screen stays first when the queue is read again.

#### Grid

`DuplicateCard.tsx` draws one card for each waiting pair, its photos fitted whole in boxes of a fixed shape.
A card holds nothing of an engine's opinion before its answer, and every card has the same parts before and after.
No card shows a verdict or a kind while any card of the grid waits for an answer.
An answered card then says its answer, and that the result shows once all the pairs there are answered.
A skipped pair counts as answered, and so does one no longer proposed.
A result once shown stays, and a pair that joins later holds back only answers not yet shown.
Results show only after the grid has read the queue, since until then its cards may be only some of those waiting.
A skip showed no result, so what it is changed to is held like a new answer.
A pair answered on a card, or opened from one, holds its result back one at a time too.
A pair answered in One at a time itself shows its result there as before, and the grid holds it like any other.
A round can end past the grid's last card, so shown verdicts can narrow a pair the grid has not loaded.
The area under its buttons is three small lines of a fixed height, so an answer moves no card.
Those lines are the answer and kind, the two verdicts, and a warning, and an error may take all three.
A shortened line keeps its full text for a hover and a screen reader.
The least card width is 400, 600, or 760 pixels, so large cards stand one across at 1280 and two at 1920.
A photo's height is also limited by the window's, so a large card's answers stay on screen.
Where the rows above the grid change height, the grid scrolls by the change, so no card moves.
Where no scroll can make up for it, a pointer's press on a card is ignored for 600 ms.
The grid holds up to 20 cards, in the order they were added.
A read of the queue adds pairs at the end, and never moves or removes a card.
An answered card stays with its answer, can be changed, and leaves at **Show more pairs** or a reload.
The bar under the grid has one height, so nothing in it moves a card.
Its one line holds a message, and counts the answers not saved, which **Show that pair** goes through.
A message from a refused press lasts four seconds, or until a press is taken.
Where the bar is narrow, the progress meter is left out and its count stays.
There is no selection and no bulk answer.

`S`, `D`, and `K` answer the card the focus is in, and the focus goes to the next unanswered card.
A press by pointer leaves the focus on its card.
A key does nothing where no card has the focus, or where a scroll took the focused card's photos out of view.
The page says so then.
Same and different wait for the card's two pictures, as one at a time does.
A failed save marks its card, leaves the answer unset, and keeps the card.

`Z` or a press on a photo opens that pair one at a time without changing the stored layout.
**Back to the grid**, `Esc`, or the Grid option returns to the same card.
A change of layout keeps the pair in focus, and both layouts read the same answers and passed pairs.
A pair answered one at a time before the grid showed it waits no longer, so it has no card.
An answer that lands for a press made elsewhere leaves the pair on screen.
A second click within 600 ms of a move between the views is ignored, so a double click answers nothing.

### State and Routes

Migration 8 adds three tables to `state.db`.
Each pair is stored with its ids in order.
Migration 15 puts `owner_id` into each table's primary key (section 5, Owners).

| Table | Columns |
| --- | --- |
| `duplicate_pairs` | `owner_id`, `first`, and `second` (primary key), `source` (`immich` or `clip`), `clip_score`, both recorded sizes, `verdicts_json`, `engine_key`, `scored_at` |
| `duplicate_answers` | `owner_id`, `first`, and `second` (primary key), `answer` (`same`, `different`, or `skip`), `answered_at`, a copy of the pair's columns, and `revised` |
| `duplicate_seed` | `owner_id` (primary key), `next_seed` |
| `photo_features` | `owner_id` and `asset_id` (primary key), `preview_version`, `features_version`, `failure`, `analyzed_at`, `color`, `gray` |

Migration 19 adds `photo_features`, with an index over its key, its versions, and `failure`, so reading what is current reads no blob.

The routes follow the HTTP API rules in section 5, with JSON bodies only, and all answer while the face store loads.

| Route | Answer |
| --- | --- |
| `GET /api/duplicates` | `{run, state, done, total, queued, skipped, error, started_at, ended_at, limit, same, different, skip, revised, exportable, waiting}`. `state` is `idle`, `running`, `finished`, `stopped`, or `failed`. `done`, `total`, and `queued` are as under The Run, and `limit` is the most it queues. `skipped` counts failed pairs by reason, and `exportable` counts the answers the export would hold |
| `POST /api/duplicates/find` | `{}` starts a search and answers 202 with that document. 409 while one runs |
| `POST /api/duplicates/stop` | `{}` or `{run}` asks the search to stop and answers the document. 409 where none runs, or where another run than `run` does |
| `GET /api/duplicates/queue?limit=` | `{pairs}`, each `{first, second, first_size, second_size}`, `limit` 1 to 200 with a default of 20 |
| `POST /api/duplicates/answers` | `{first, second, answer}` stores the answer, records it (section 5, Decision Record), and answers `{first, second, answer, category, verdicts}`, `category` and `verdicts` `null` for a skip. It takes the `ImmichMerge-Client` header. 404 for a pair the tool did not propose. Storing nothing, 503 while the database, Immich, or the key is not set, and 502 where the photos cannot be read |
| `GET /api/duplicates/export` | A JSON Lines attachment of `{first, second, category}` for every answered pair but a skipped or revised one |
| `GET /api/analysis` | `{run, state, done, total, unchanged, skipped, waiting_for, error, started_at, ended_at}`. `run` and `state` are as a search's. `total` counts the photos this run has to do, `unchanged` those already current, and `skipped` those that failed. `unchanged` is null until the run has read the library. `waiting_for` names the busy queues the run waits for, else it is empty. 503 while the database, Immich, or the key is not set |
| `POST /api/analysis` | `{}` starts an analysis and answers 202 with that document. 409 while one runs, 503 while unconfigured |
| `POST /api/analysis/stop` | `{}` or `{run}` asks the analysis to stop and answers the document. 409 where none runs, or where another run than `run` does |

## 16. Pipeline

The landing page, drawn by `PipelinePage.tsx` from `GET /api/pipeline`, shows six numbered steps in the order section 4 gives.
Each step has a state in words, its outstanding work, and a link.
The page starts no queue and writes nothing.

| Step | State | Link |
| --- | --- | --- |
| 1. Check setup | Needs attention while a required item fails | The Status page |
| 2. Wait for Immich's jobs | Busy while a queue has work, unknown where the queues cannot be read | Immich's job queues page, none without `IMMICH_EXTERNAL_URL` |
| 3. Analyze the library | Busy while a photo analysis runs, else needs attention while a failed item is required by it | The Duplicates page, which starts it |
| 4. Fix orientation | Needs attention while a failed item is required by it | The Orientation tab |
| 5. Merge duplicate photos | Not built yet ([#334][issue-334]) | The Duplicates page, which records answers only |
| 6. Merge people | Needs attention while a failed item is required by it | The workbench |

The analyze step counts the photos the analysis has left to do, by the run's own rule (section 15, Analysis).
It reads every photo's preview version and every stored row's versions, so it costs with the library.
While a run goes on, the step's detail says so ahead of its setup sentences.
The detail ends by saying that finding duplicates does not use the result yet.
The orientation step counts the queued photos still to review, as the Orientation tab counts them.
The people step counts the people with no name in the face store who are not hidden, once the store is ready.
The route never loads or re-reads the store.

### Setup Items

Each item has a state of `pass`, `fail`, `unknown` (it could not be read), or `later` (only a step not built yet needs it).
`needed_by` names the steps that use it, and `required_by` the steps among them whose page cannot do its job without it.
A failed item that some step requires is a required one, and any other failed item is optional.
The setup step counts the two apart.
The analyze, orientation, and people steps need attention only while a failed item names them in `required_by`.
A failed item such a step only uses leaves the step ready, and its sentence names it after `Limited without:`.
The Status page's Setup card lists every item, and the setup step lists only the failed and unread ones.
One component, `SetupList.tsx`, draws both from this document, and marks an optional item Optional rather than Fail.
Each permission item names in `missing` the permissions the key lacks, and every other item's list is empty.
Each also gives in `use` what its group of permissions is for, and every other item's is empty.
The `permissions_duplicates` item is the exception.
Its detail names permissions and its list stays empty, since nothing uses them yet.
The Status page's API key card counts those names and lists them, required ones first, apart from the granted ones.
Under them its **Grant missing permissions** button opens a dialog of those names, each group with its `use` (Security).
The People preferences item names no step, since the Settings page is none.
A failed or unread item carries a fix link.
A permission item links to the API keys page in Immich, or to the Status page without `IMMICH_EXTERNAL_URL`.
A setting read as off links to Immich's machine learning settings, or to the Status page without that URL.
An unread setting links to the Status page.
Its detail names the admin key only where that key is missing, or Immich refused it with 401 or 403.
Otherwise it gives the read error, says Immich is not reachable, or says the config does not report the setting.
The Status page leaves out a link to itself.
So a failed item's detail says what to set or change where no link leads there and a fix is known.
Failing items are listed first.
The items are built from the `/api/status` reads plus the admin config.

| Item | Needed by | Required by |
| --- | --- | --- |
| Immich is reachable | Jobs, analyze, orientation, duplicates, people | Analyze, orientation, duplicates, people |
| Immich version in the tested range, or the override set | Orientation, people | Orientation, people |
| API key present, with its permissions reported | Analyze, orientation, duplicates, people | Analyze, orientation, duplicates, people |
| `user.read`, `asset.view` | Analyze, orientation, duplicates, people | Analyze, orientation, duplicates, people |
| `asset.download` (full resolution on zoom) | Duplicates, people | None |
| `asset.read` (smart search) | Orientation | None |
| `person.merge` | People | People |
| `face.update` (loose faces, face moves, and undo) | People | None, since a merge of people works without it |
| `person.create`, `person.update`, `face.update`, `person.delete` (undo, and unassigning faces) | People | None |
| `asset.edit.get`, `asset.edit.create`, `asset.edit.delete` | Orientation | Orientation |
| `job.create` | Orientation | None |
| `userPreference.read`, `userPreference.update` (People preferences) | None | None |
| Database reachable and the schema check passing | Analyze, orientation, duplicates, people | Analyze, orientation, duplicates, people |
| `smart_search` readable | Orientation, duplicates | Duplicates |
| Machine learning, CLIP, and face recognition enabled | Orientation | None |

The last row reads the admin config with the admin key, and is unknown without it.
The photo permissions (`duplicate.read`, `duplicate.delete`, `asset.delete`, `albumAsset.create`, `tag.asset`, and `asset.share`) are `later` whether held or not.

A failed item blocks only the writes that need it.
The write gates on the version, the permissions, and the face store do that, and the page adds none.

### Job Queues

The page shows `thumbnailGeneration`, `metadataExtraction`, `smartSearch`, `faceDetection`, `facialRecognition`, and `duplicateDetection`.
A queue is busy while it has work active, waiting, or held by a pause.
The Orientation tab's scheduled scan uses the same rule over a shorter list, which leaves out `facialRecognition`.

### Banner

The workbench, Groups, Orientation, and Duplicates pages show one line when an earlier step is not ready, linking to the pipeline.
Only two things raise it: a failed setup item required by that page's step, and then a busy queue.
An unread item, a `later` item, a step not built yet, and outstanding work never raise it.
No banner shows while the document has not loaded or its read failed.
The banner reads `GET /api/pipeline?work=false`, which leaves out the orientation and analyze counts, since their cost grows with the queue and the library.

<!-- Repo -->

[domain-ready-made-models]: ./DOMAIN.md#ready-made-rotation-models
[domain-replacement-test]: ./DOMAIN.md#the-test-that-decided-to-replace-local-training
[issue-294]: https://github.com/ptr727/ImmichMerge/issues/294
[issue-295]: https://github.com/ptr727/ImmichMerge/issues/295
[issue-296]: https://github.com/ptr727/ImmichMerge/issues/296
[issue-297]: https://github.com/ptr727/ImmichMerge/issues/297
[issue-298]: https://github.com/ptr727/ImmichMerge/issues/298
[issue-299]: https://github.com/ptr727/ImmichMerge/issues/299
[issue-331]: https://github.com/ptr727/ImmichMerge/issues/331
[issue-333]: https://github.com/ptr727/ImmichMerge/issues/333
[issue-334]: https://github.com/ptr727/ImmichMerge/issues/334
[issue-439]: https://github.com/ptr727/ImmichMerge/issues/439
[issue-571]: https://github.com/ptr727/ImmichMerge/issues/571
[issue-578]: https://github.com/ptr727/ImmichMerge/issues/578
[issue-581]: https://github.com/ptr727/ImmichMerge/issues/581
