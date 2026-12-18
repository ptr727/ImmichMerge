# ImmichPeopleMerge <!-- omit from toc -->

Find and merge similar people in Immich using face-embedding distance.

ImmichPeopleMerge is a self-hosted web app for Immich users.
It finds every person and unassigned face similar to a chosen person and lets you visually verify the candidates and merge them in bulk.
It also finds photos stored the wrong way up and fixes them with a rotate edit Immich can undo.
It also explains Immich's face recognition settings.
It runs as a container beside Immich, and the [Setup][setup] section below gives every step.

## Build and Distribution <!-- omit from toc -->

- **Source Code**: [GitHub][github-link] for source, issues, and the CI/CD pipelines.
- **Versioned Releases**: [GitHub Releases][releases-link] for tagged releases.
- **Docker Images**: [Docker Hub][docker-hub-link] for container images.

### Build Status <!-- omit from toc -->

[![Release Status][release-status-shield]][actions-link]\
[![Docker Status][docker-status-shield]][actions-link]\
[![Last Commit][last-commit-shield]][commits-link]\
[![Codecov][codecov-shield]][codecov-link]

### Releases <!-- omit from toc -->

A release is published weekly on Monday, or on demand.

[![GitHub Release][release-version-shield]][releases-link]\
[![GitHub Pre-Release][pre-release-version-shield]][releases-link]\
[![Docker Latest][docker-latest-version-shield]][docker-hub-link]\
[![Docker Develop][docker-develop-version-shield]][docker-hub-link]

### Release Notes <!-- omit from toc -->

**Version 0.1**:

**Summary**:

- First release.
- Finds every person and loose face within a chosen distance of one person, using Immich's face embeddings.
- Lets you check the candidates visually and merge them into the person in bulk, with dry run on by default.
- Keeps a journal of every merge run.
- Explains Immich's face recognition settings, and changes them only once you allow it.
- Adds an Orientation tab that finds sideways and upside-down photos from duplicates, smart search, the CLIP detector, and the workbench.
  It runs the first three on a schedule.
- Turns them with a rotate edit through Immich's edit API, with dry run on by default, and can undo a fix.
- Asks Immich to detect faces again on the photos it fixed, and only those.
- Cuts face crops to follow the fix, with the known exceptions listed under The Orientation Tab.
- Tested against Immich 3.4.2, 3.4.3, and the release candidate 4.0.0-rc.3.

See [Release History][history] for complete release notes and older versions.

## Table of Contents <!-- omit from toc -->

- [Setup](#setup)
  - [Requirements](#requirements)
  - [1. Create the Read-Only Database Role](#1-create-the-read-only-database-role)
  - [2. Create the API Key](#2-create-the-api-key)
  - [3. Prepare the Files](#3-prepare-the-files)
  - [4. Start It](#4-start-it)
  - [5. Turn Off Dry Run](#5-turn-off-dry-run)
  - [Configuration](#configuration)
- [The Orientation Tab](#the-orientation-tab)
  - [What Each Source Finds](#what-each-source-finds)
  - [Turning Photos](#turning-photos)
  - [Undo](#undo)
  - [Detecting Faces Again](#detecting-faces-again)
  - [Where Face Crops Can Still Be Wrong](#where-face-crops-can-still-be-wrong)
- [How This Project Is Built](#how-this-project-is-built)
- [Questions or Issues](#questions-or-issues)
- [Contributing](#contributing)
- [3rd Party Tools](#3rd-party-tools)
- [License](#license)

## Setup

ImmichPeopleMerge has no login of its own.
Anyone who can reach its port can browse your people and merge them.
Run it only on a trusted network, behind a reverse proxy that does its own authentication.
The example below publishes the port on loopback only for that reason.

It reads face embeddings straight from Immich's database through a read-only role, and it sends every change through the Immich API with your key.
It never writes to the database.

### Requirements

- Immich 3.4.2 to 4.0.0, the range the tool writes to Immich on.
  It was tested on 3.4.2, 3.4.3, and the release candidate 4.0.0-rc.3.
  On another version you can browse and dry-run.
  A live merge, orientation change, face detection request, or settings change is refused until you set `PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true`.
- Docker with Compose, on the host that runs Immich's own compose project.
- An Immich API key, and access to Immich's Postgres to create a read-only role.

### 1. Create the Read-Only Database Role

Open `psql` in Immich's database container, from the directory holding Immich's `docker-compose.yml`.
The user and database names below are Immich's defaults, `DB_USERNAME` and `DB_DATABASE_NAME` in its `.env`.

```shell
docker compose exec database psql -U postgres -d immich
```

Create the role with `SELECT` on the tables the tool reads, and nothing else.
Choose your own password.

```sql
CREATE ROLE peoplemerge_ro LOGIN PASSWORD '<password>';
GRANT CONNECT ON DATABASE immich TO peoplemerge_ro;
GRANT USAGE ON SCHEMA public TO peoplemerge_ro;
GRANT SELECT ON face_search, asset_face, person, asset, asset_edit, asset_exif, smart_search TO peoplemerge_ro;
```

A role created for an earlier version of the tool also needs `GRANT SELECT ON asset_edit TO peoplemerge_ro;`, since the tool reads rotate edits to show faces upright.
It also needs `GRANT SELECT ON asset_exif TO peoplemerge_ro;`, since the tool reads the original size of an asset with a crop, rotate, or mirror edit to place its faces.
It also needs `GRANT SELECT ON smart_search TO peoplemerge_ro;`, since the CLIP detector reads the stored search embeddings.
A role without that grant still passes the Status page's check, and only the CLIP scan is refused, naming the missing grant.
The Status page names any table the role cannot read, and says where `smart_search` is missing or not granted.

### 2. Create the API Key

In Immich, open Account Settings, then API Keys, and create a key with these permissions.
The key belongs to your account, and the tool reads and merges that account's people and faces, and with the Orientation tab turns its photos.

| Permission | What it is for |
| --- | --- |
| `user.read` | Finds the account the key belongs to |
| `person.read`, `face.read` | Read people and faces |
| `asset.read`, `asset.view` | Show the face crops and photos |
| `person.merge` | Merges people. Without it every merge is a dry run |
| `face.update` | Puts a loose face on a person. Without it loose faces are view-only |
| `asset.download` | Zooms to the original resolution |
| `asset.edit.get`, `asset.edit.create`, `asset.edit.delete` | Read, add, and remove the rotate edit of the Orientation tab. Without all three every fix and undo is a dry run |
| `job.create` | Asks Immich to detect faces again on a photo the tool fixed. Without it that request is off |
| `userPreference.read`, `userPreference.update` | Show and change your People preferences on the Settings page |

An optional second key, from an admin account, lets the Settings page show Immich's face recognition settings and job queues.
The CLIP detector also needs it, since `adminConfig.read` is how a scan reads Immich's CLIP model and service URLs.
Without it every CLIP scan is refused.
Give it `adminConfig.read` and `queue.read`.
Add `adminConfig.update` only if you want the tool to change those settings.

The tool changes no Immich setting, your People preferences included, until you tick "Allow this tool to change Immich settings" on its Settings page.
A server setting that Immich's own config file manages stays read-only.

### 3. Prepare the Files

Work in the directory holding Immich's `docker-compose.yml`, and save the example [`compose.yml`][compose] there as `immich-people-merge.yml`.
Do not keep the name `compose.yml`, since Compose would then load it in place of Immich's own file for every plain `docker compose` command.
The container runs as uid 1000 on a read-only root filesystem, so create its directories owned by uid 1000.
The example compose file refuses to start while either directory is missing, rather than letting Docker create it owned by root.

```shell
mkdir -p config cache .secrets
sudo chown 1000:1000 config cache
```

Write each secret to its own file, one value per file.
A password with characters such as `@`, `:`, or `/` must be percent-encoded in the URL.

```shell
printf '%s\n' '<api key>' > .secrets/immich_api_key
printf '%s\n' 'postgresql://peoplemerge_ro:<password>@database:5432/immich' > .secrets/immich_database_url
chmod 600 .secrets/*
sudo chown 1000:1000 .secrets/*
```

For the optional admin key, write `.secrets/immich_admin_api_key` the same way.
Then uncomment the `IMMICH_ADMIN_API_KEY_FILE` line and both `immich_admin_api_key` entries in `immich-people-merge.yml`.

### 4. Start It

Start it as part of Immich's project, so the service names `immich-server` and `database` resolve.

```shell
docker compose -f docker-compose.yml -f immich-people-merge.yml up -d
```

Open `http://127.0.0.1:8080`, or the address your reverse proxy gives it.
The Status page shows whether the tool reached Immich and the database, which permissions the key carries, and whether merges are live.

### 5. Turn Off Dry Run

The tool starts in dry run, so a merge only simulates and sends nothing to Immich.
Try a few merges that way first.
Then set `"dry_run": false` in `config/settings.json`, which the tool creates the first time the page loads and applies without a restart.
The file belongs to uid 1000, so edit it with `sudo` if that is not your user.
A merge in Immich cannot be undone.
The tool keeps a journal of every run, listed under Recent merges on the Status page.

### Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `IMMICH_URL` | Immich's base URL as the container reaches it, without `/api` | unset |
| `IMMICH_EXTERNAL_URL` | Immich's address in your browser, for the links the tool opens | unset |
| `IMMICH_API_KEY_FILE` | File holding the API key | unset |
| `IMMICH_ADMIN_API_KEY_FILE` | File holding the optional admin key | unset |
| `DATABASE_URL_FILE` | File holding the read-only `postgresql://` URL | unset |
| `PEOPLEMERGE_PORT` | Listen port inside the container | `8080` |
| `PEOPLEMERGE_CONFIG_DIR` | Directory for `settings.json` and `state.db` | `/config` |
| `PEOPLEMERGE_CACHE_DIR` | Face crop cache directory | `/cache` |
| `PEOPLEMERGE_STATIC_DIR` | Directory the app serves the built frontend from | `/app/static` |
| `PEOPLEMERGE_SCAN_INTERVAL` | Hours between the Orientation tab's automatic scans, a whole number from 0 to 168, where 0 turns them off | `6` |
| `PEOPLEMERGE_ML_URL` | URL of Immich's machine-learning service, which replaces the URLs in Immich's config for the CLIP detector, such as `http://immich-machine-learning:3003` | unset |
| `PEOPLEMERGE_ALLOW_UNTESTED_VERSION` | `true` allows live merges, orientation changes, face detection requests, and settings changes on an Immich version outside the tested range | unset |

`/config` holds `settings.json` and the `state.db` journal, and `/cache` holds the face crop cache.
The CLIP detector needs the tool's container on Immich's Docker network, since Immich publishes no port for its machine-learning service.
It also needs the admin API key, and machine learning and CLIP turned on in Immich.
Stop the tool while you upgrade Immich across a major version, and check the Status page once it is back.

`settings.json` holds the tool's own settings.
The tool applies a hand edit without a restart, and keeps the last good settings while the file cannot be read.

| Field | Meaning | Default |
| --- | --- | --- |
| `dry_run` | Simulates merges, photo turns, and detection requests instead of sending them | `true` |
| `default_distance_cap` | Initial distance cap for a candidate search, above 0 and at most 1 | `0.6` |
| `merge_chunk_size` | People per merge call | `50` |
| `theme` | `dark` or `light` | `dark` |
| `allow_immich_config_writes` | Lets the tool change Immich settings, set by the Settings page checkbox | `false` |

## The Orientation Tab

Some photos are stored the wrong way up, with no orientation metadata and no rotate edit.
Their face crops show sideways or upside down, and merging people from bad crops groups the wrong faces.
The Orientation tab finds such photos, fixes them, and then asks Immich to detect their faces again.
Do this before you merge people.

A fix is a rotate edit in Immich, added to the photo's other edits or turning its existing rotate edit.
A turn that brings that angle back to 0 removes the rotate edit instead.
Immich can undo it, and so can the tool, as described under Undo below.
The tab only works on your own photos that are on the timeline, not trashed, and have recorded dimensions.
A video, a live photo, a GIF, and an SVG are never queued.
The duplicate scan, the two smart search presets, and the CLIP scan also run on their own, as described under Automatic Scans below.
The workbench flag runs only when you use it.

### Automatic Scans

`PEOPLEMERGE_SCAN_INTERVAL` sets how many hours pass between automatic scans, and 0 turns them off.
The first one runs 5 minutes after the app starts.
Each later one runs an interval after the previous one finished, whether scheduled or Scan now.
Each scan runs the duplicate scan, then the two smart search presets with up to 200 results each, then the CLIP scan.
The CLIP scan is the last step, and it calls Immich's machine-learning service.
Training a classifier can take over an hour on a large library.
It repeats after each Immich upgrade or model change.
It also repeats whenever a check at the start of a scan finds the machine-learning service's model files changed.
A CLIP scan that cannot start, or that fails, is shown in its own line and never fails the scan.
The searches only look at photos Immich added since the last scan that ran with no failed step.
Each search keeps its 200 best matches among them.
A lower-ranked new photo is not searched again by a later scan.
A scan is skipped while Immich's thumbnail generation, metadata extraction, smart search, face detection, or duplicate detection queue has work.
The next one tries again.
That check needs the optional admin key.
Without it, or where the queue status cannot be read, the scan runs anyway.
A search can then miss a photo whose smart search data is not ready yet.
It can also miss one whose smart search job failed, for example while Immich's machine learning service was down.
The Smart search action on the tab searches the whole library, so use it to find such photos.
The Orientation tab shows the interval, the next run, and what the last scan did.
Scan now runs one at once, also while the schedule is off.

### What Each Source Finds

- **Duplicates with swapped dimensions.**
  A scan of Immich's duplicate groups finds groups of exactly two images whose recorded sizes are swapped, neither square.
  Both copies are queued as a pair, since nothing says which one is wrong.
  Each gets a proposed turn and a confidence, from comparing its thumbnail with the other copy's.
  Where both turns score the same, or a thumbnail cannot be fetched, a copy gets no proposed turn.
  A copy whose pair partner has a fix shows as "Partner fixed" until you undo that fix.
  Where both copies are wrong, clearing the pair link on the partner's card lets you turn it too.
- **Smart search.**
  Type a prompt, or pick "a photo rotated sideways" or "an upside-down photo", with up to 1000 results.
  It proposes no turn, so you pick one on each card.
  It is weak and noisy, and it needs Immich's smart search and machine learning to be on.
- **CLIP detector.**
  It finds mis-rotated photos that have no duplicate and match no search prompt.
  It scores the CLIP embeddings Immich stored for smart search, then confirms each candidate through Immich's machine-learning service.
  A scan confirms up to 500 candidates.
  A confirmed candidate that needs a turn joins the queue with its proposed turn and a confidence.
  One that is already upright is left out.
  An asset with no stored embedding, or with an edit, is not scored.
  A photo with no clear up gets a low confidence or none.
  A mis-rotated photo whose stored embedding already looks upright is never checked further.
  It needs the admin key, the `smart_search` grant, and the tool's container on Immich's Docker network.
  The Start CLIP scan and Stop CLIP scan buttons sit beside the duplicate scan and Smart search actions.
  While a scan runs, the tab shows its phase, which is checking, training, scoring, or confirming, and how far it has got.
  It also shows how many photos the scan added, updated, and kept, and how many it could not score.
  The grid refreshes about every 30 seconds while a scan runs, and once more when it ends.
  The tab shows the held-out accuracy of the classifier the scan used, and keeps showing the latest one after a restart.
  A scan that cannot start says what is missing.
  That can be the admin key, `adminConfig.read`, the `smart_search` grant, or a setting that is off in Immich.
  A scan first compares a sample of Immich's stored embeddings with the machine-learning service's answers.
  Where the latest model check found some of them differ, the tab shows that share.
  It also shows Immich's remedy, which is running smart search again on all assets.
  It keeps showing them until the app restarts or a new scan starts.
  A scan that fails on a model mismatch shows that remedy in its error too.
- **Imported proposals.**
  Proposals imported by an earlier version stay in the grid under the Imported filter.
  Like the rows of every other source, they leave the default Pending view once you apply or dismiss them.
  They then show under the Fixed, Dismissed, or All status filter.
  Nothing adds new ones.
- **Flagged from the workbench.**
  "Photo is sideways" in the inspector queues that photo with no proposed turn.

The grid filters by source, by face count, and by status.
A sideways photo often has no detected faces, so the face count filter helps find them.
Dismiss hides a suspect, and Restore brings it back.

### Turning Photos

Pick a turn on a card with the keys 2, 3, and 4 for 90, 180, and 270 degrees, and 1 for the current picture.
Enter accepts the picked turn, and D dismisses the photo.
Nothing is sent until you apply.
The apply action opens a confirmation with the number of photos, the mode, and a contact sheet.
It warns about photos that have other edits and about face detection running in Immich.
Accepted turns live in the browser, so a reload drops them.

To accept many of the CLIP detector's turns at once, filter by the CLIP source and choose **Accept in bulk**.
Set the lowest confidence to accept, and the confirmation then shows every photo before anything is sent.
There is no default, so start high, and look over the contact sheet before you confirm.
Running it again replaces the turns it accepted before, so a higher confidence narrows them.
Dismiss a photo to keep it out of every later run.
Bulk accept skips these, which stay on the grid for you to review one by one:

- A photo in a duplicate pair.
- A proposal with no confidence.
- A proposal not known to match the photo's current edits.
- A card whose turn you already picked.

An apply or undo is a dry run, which sends nothing to Immich, in either of these cases:

- `dry_run` is true.
- The key lacks `asset.edit.get`, `asset.edit.create`, or `asset.edit.delete`.

A live apply or undo is refused on an Immich version outside the tested range, until you set `PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true`.
It is also refused where Immich does not report the key's permissions.
The confirmation names whichever applies.
An apply or undo also refuses a photo, with its reason shown, in these cases:

- `pending redraw`, while Immich has not yet drawn the photo's new preview.
- `detection pending`, while a detection request for it may still run, for up to an hour where the admin key cannot read queues.
- `partner fixed`, for an apply to a duplicate whose partner already has a fix.
- `not a suspect`, where the photo is no longer queued.

The tool turns a photo only if its edits are still what the review showed, and it re-reads them afterwards to check the write.
Each change is recorded in the journal, and only one merge or orientation run is active at a time.

### Undo

A fixed photo's card offers Undo fix, which restores the edits it had before the fix.
It refuses a photo whose edits changed since, rather than overwriting them.
An edit you make later in Immich's own editor ends the fix, and the suspect shows as pending again.

Below Immich 4.0.0, or where the version cannot be read, Immich stores a face detected on an edited photo in the edited space.
So a fix on a photo that keeps a crop, rotate, or mirror edit cannot be undone once such a face exists.
The card says so.
Undo then lasts only while Immich stores no face detected after the fix.
Deleting every such face in Immich allows the undo again.
A face you drew by hand is stored before the edits, so it does not block the undo.
Where the kept edits cancel to no change, such as both mirrors with a half turn, the undo goes ahead.
A detection that finds no face leaves the undo allowed.
A fix that leaves the photo with no edit can still be undone.
On 4.0.0 and later Immich stores a detected face in the unedited space, and the undo goes ahead, with a warning on the confirmation.

### Detecting Faces Again

After a fix, the tab lists the fixed photos with their faces.
A photo is ready once Immich has drawn its new preview, since detection on the old preview finds the same faces again.
A preview not seen within 24 hours is recorded as expired, and detection then refuses the photo as `redraw expired`.
"Detect faces again" asks Immich to run face detection on the photos you pick, and only photos this tool fixed are ever sent.
It sends `POST /api/assets/jobs` with `refresh-faces`, one request for each chunk of 100 photos, and does not wait for the job.
A chunk is refused only where Immich answers 400 to 499. A chunk Immich does not answer, or answers with anything but 204 or 400 to 499, ends the request.
The later chunks are not sent.
It is refused while a merge or orientation run is active, and a dry run only simulates it.
A live request is also refused on an untested Immich version, and where Immich does not report the key's permissions.
Refresh then brings the newly detected faces into the tool.

Detection needs only the `job.create` permission.
It does not need `asset.update`.
Without `job.create`, a live request is off, though a dry run still works.
Each photo then links to Immich, whose own menu holds the same action.

The confirmation shows each photo's upright preview, and you confirm they are upright before it sends.
It warns that machine-learning faces the new detection does not overlap are deleted, with their person assignment.
It gives an upper bound on the faces on named people at risk, since manual faces are counted too.
Below Immich 4.0.0, or where the version cannot be read, it also warns about the photos that still have an edit.
Most or all existing machine-learning faces on them are deleted.
That is because the new boxes are stored in the edited space and rarely overlap the old ones.
Immich's own views draw those boxes off their faces.
A photo whose fix left no edit is not counted, and a mixed selection says how many photos the warning holds for.
It adds that the fix can then no longer be undone while a crop, rotate, or mirror edit remains that does not cancel out.
That note shows on such a version even where no photo has an edit, and then it opens with the version.
The merge confirmation warns while Immich's queue status shows face detection running.
Where the admin key cannot read queues, it warns for an hour after the tool's last request instead.

### Where Face Crops Can Still Be Wrong

Below 4.0.0 the tool decides each face's space from its own journal, for a photo it fixed.
These cases still crop wrong, with no warning:

- A face detected after a half-turn rotate edit in Immich can be cropped wrong after a fix.
  So can one detected on a square photo, or one with no stored image size.
  So can one detected after any edit list that leaves the photo's shape unchanged.
  That is a mirror alone, a half turn with or without mirrors, or a crop that keeps the shape.
  It is also a crop to the turned shape followed by a quarter turn.
  The tool cannot tell its space from the sizes alone.
- A face detected after a fix but before an upgrade from Immich below 4.0.0 is read at the newer version.
  Immich stores no detection version, so the tool cannot tell, and that face's crop can be wrong.
- A round trip in Immich's own editor removes the rotate, detects faces, and puts the same rotate back.
  The tool then takes those faces as detected on the edited photo, although they were detected unedited.
  Their crops are cut wrong, and they refuse an apply or undo as `edited-space faces`.

Below 4.0.0, or where the version cannot be read, a photo with a crop, rotate, or mirror edit and such a face refuses.
It refuses an undo, and any apply, as `edited-space faces`.
On a photo with no current fix, the face's stored size must show it is in the edited space.
Where the edits keep the photo's shape, such as a mirror alone or a half turn, the size cannot tell.
The apply then goes ahead, and the face's crop is cut wrong.
The refusal names the faces and links the photo in Immich, whose own editor can still make the change.
A face drawn by hand in Immich is stored before the edits with the original size, so it is taken as unedited and never refuses.
On 4.0.0 and later the tool treats a detected face like that too, and the undo goes ahead.
Where Immich 4.0.0 and later stores a hand-drawn face is not yet verified.

## How This Project Is Built

ImmichPeopleMerge is built mostly by an AI coding agent, [Claude Code][claude-code-link], working under a human maintainer.
It is the maintainer's first project built this way, and this section says so plainly rather than leaving it to be guessed.

- **The maintainer writes the specification.** The problem, the requirements, the design decisions, and the [design document][design] come from the maintainer.
- **The agent writes most of the code, tests, and documentation.** It works from that specification and the rules in [AGENTS.md][agents].
- **The maintainer validates the result.** Each feature is tested by hand against a disposable copy of a real Immich library before it is trusted.
- **Automated gates check every change.** Linters, strict mypy and TypeScript type checks, and tests run on every change, and an independent agent review runs before each pull request.

A change is not merged because an agent wrote it or because the gates pass.
It is merged once the maintainer has tested it and accepts it.

## Questions or Issues

Report bugs and ask questions in [GitHub Issues][issues-link].

## Contributing

Contributions from people and from AI agents are welcome, and both are held to the same bar.
[CONTRIBUTING.md][contributing] explains how to write an issue and a pull request, with guidance for agents doing either.

## 3rd Party Tools

The third-party tools, libraries, and actions this project depends on.

- [actionlint][actionlint-link]: GitHub Actions workflow linter.
- [Claude Code][claude-code-link]: AI coding agent that writes most of this project.
- [Codecov][codecov-link]: Coverage reporting service.
- [cspell][cspell-link]: Spell checker.
- [Docker][docker-link]: Container build and runtime platform.
- [editorconfig-checker][editorconfig-checker-link]: Line-ending and whitespace linter.
- [ESLint][eslint-link]: JavaScript and TypeScript linter, with [typescript-eslint][typescript-eslint-link] and the React Hooks plugin.
- [FastAPI][fastapi-link]: Web framework for the backend.
- [GitHub Actions][github-actions-link]: CI and automation runner.
- [GitHub Dependabot][dependabot-link]: Dependency update bot.
- [Hatchling][hatchling-link]: Python build backend.
- [HTTPX][httpx-link]: HTTP client for the Immich API.
- [Immich][immich-link]: Self-hosted photo and video management platform.
- [jsdom][jsdom-link]: Browser environment for the frontend unit tests.
- [markdownlint-cli2][markdownlint-link]: Markdown linter.
- [mypy][mypy-link]: Static type checker for Python, the one CI runs.
- [Nerdbank.GitVersioning][nbgv-link]: Version computation from git height.
- [Node.js][nodejs-link]: JavaScript runtime and npm, which build and test the frontend.
- [NumPy][numpy-link]: Array math for the face embeddings.
- [Paths Filter][paths-filter-link]: GitHub action that filters jobs by changed paths.
- [Pillow][pillow-link]: Image library that cuts the face crops.
- [Playwright][playwright-link]: Browser test runner for the end-to-end tests.
- [PostgreSQL][postgresql-link]: Immich's database, which the tool reads through a read-only role.
- [pre-commit][pre-commit-link]: Git hook manager.
- [psycopg][psycopg-link]: PostgreSQL driver.
- [Pydantic][pydantic-link]: Data validation for settings and requests.
- [pyright][pyright-link]: Static type checker for Python, run in the editor through Pylance.
- [pytest][pytest-link]: Python test runner, with [pytest-cov][pytest-cov-link] for coverage.
- [Python][python-link]: Backend language and runtime.
- [React][react-link]: UI library for the frontend.
- [ruff][ruff-link]: Python linter and formatter.
- [ShellCheck][shellcheck-link]: Shell script linter.
- [shfmt][shfmt-link]: Shell script formatter.
- [SQLite][sqlite-link]: Embedded database that holds the tool's state.
- [Tailwind CSS][tailwindcss-link]: Utility-first CSS framework for the frontend.
- [TanStack Virtual][tanstack-virtual-link]: Virtualized rendering for the long grids and lists.
- [Testing Library][testing-library-link]: Component test helpers for React.
- [TypeScript][typescript-link]: Typed language of the frontend.
- [uv][uv-link]: Python package and project manager.
- [Uvicorn][uvicorn-link]: ASGI server that runs the backend.
- [Vite][vite-link]: Frontend build tool and development server.
- [Vitest][vitest-link]: Frontend unit test runner.

## License

Licensed under the [MIT License][license]\
![GitHub License][license-shield]

<!-- Sections -->

[setup]: #setup

<!-- Shields -->

[codecov-shield]: https://img.shields.io/codecov/c/github/ptr727/ImmichPeopleMerge?logo=codecov&label=Coverage
[docker-develop-version-shield]: https://img.shields.io/docker/v/ptr727/immichpeoplemerge/develop?label=Docker%20Develop&logo=docker&color=orange
[docker-latest-version-shield]: https://img.shields.io/docker/v/ptr727/immichpeoplemerge/latest?label=Docker%20Latest&logo=docker
[docker-status-shield]: https://img.shields.io/github/actions/workflow/status/ptr727/ImmichPeopleMerge/publish-release.yml?event=schedule&logo=github&label=Docker%20Build
[last-commit-shield]: https://img.shields.io/github/last-commit/ptr727/ImmichPeopleMerge?logo=github&label=Last%20Commit
[license-shield]: https://img.shields.io/github/license/ptr727/ImmichPeopleMerge?label=License
[pre-release-version-shield]: https://img.shields.io/github/v/release/ptr727/ImmichPeopleMerge?include_prereleases&filter=*-g*&label=GitHub%20Pre-Release&logo=github
[release-status-shield]: https://img.shields.io/github/actions/workflow/status/ptr727/ImmichPeopleMerge/publish-release.yml?event=schedule&logo=github&label=Releases%20Build
[release-version-shield]: https://img.shields.io/github/v/release/ptr727/ImmichPeopleMerge?logo=github&label=GitHub%20Release

<!-- Distribution -->

[actions-link]: https://github.com/ptr727/ImmichPeopleMerge/actions
[commits-link]: https://github.com/ptr727/ImmichPeopleMerge/commits/main
[docker-hub-link]: https://hub.docker.com/r/ptr727/immichpeoplemerge
[github-link]: https://github.com/ptr727/ImmichPeopleMerge
[issues-link]: https://github.com/ptr727/ImmichPeopleMerge/issues
[releases-link]: https://github.com/ptr727/ImmichPeopleMerge/releases

<!-- Repo -->

[agents]: ./AGENTS.md
[compose]: ./Docker/compose.yml
[contributing]: ./CONTRIBUTING.md
[design]: ./docs/DESIGN.md
[history]: ./HISTORY.md
[license]: ./LICENSE

<!-- External -->

[actionlint-link]: https://github.com/rhysd/actionlint
[claude-code-link]: https://claude.com/claude-code
[codecov-link]: https://about.codecov.io/
[cspell-link]: https://cspell.org
[dependabot-link]: https://github.com/dependabot
[docker-link]: https://www.docker.com/
[editorconfig-checker-link]: https://github.com/editorconfig-checker/editorconfig-checker
[eslint-link]: https://eslint.org/
[fastapi-link]: https://fastapi.tiangolo.com/
[github-actions-link]: https://github.com/actions
[hatchling-link]: https://hatch.pypa.io/
[httpx-link]: https://www.python-httpx.org/
[immich-link]: https://immich.app
[jsdom-link]: https://github.com/jsdom/jsdom
[markdownlint-link]: https://github.com/DavidAnson/markdownlint-cli2
[mypy-link]: https://mypy-lang.org/
[nbgv-link]: https://github.com/dotnet/Nerdbank.GitVersioning
[nodejs-link]: https://nodejs.org/
[numpy-link]: https://numpy.org/
[paths-filter-link]: https://github.com/dorny/paths-filter
[pillow-link]: https://python-pillow.github.io/
[playwright-link]: https://playwright.dev/
[postgresql-link]: https://www.postgresql.org/
[pre-commit-link]: https://pre-commit.com/
[psycopg-link]: https://www.psycopg.org/
[pydantic-link]: https://docs.pydantic.dev/
[pyright-link]: https://github.com/microsoft/pyright
[pytest-cov-link]: https://github.com/pytest-dev/pytest-cov
[pytest-link]: https://docs.pytest.org/
[python-link]: https://www.python.org/
[react-link]: https://react.dev/
[ruff-link]: https://docs.astral.sh/ruff/
[shellcheck-link]: https://www.shellcheck.net/
[shfmt-link]: https://github.com/mvdan/sh
[sqlite-link]: https://sqlite.org/
[tailwindcss-link]: https://tailwindcss.com/
[tanstack-virtual-link]: https://tanstack.com/virtual
[testing-library-link]: https://testing-library.com/
[typescript-eslint-link]: https://typescript-eslint.io/
[typescript-link]: https://www.typescriptlang.org/
[uv-link]: https://docs.astral.sh/uv/
[uvicorn-link]: https://www.uvicorn.org/
[vite-link]: https://vite.dev/
[vitest-link]: https://vitest.dev/
