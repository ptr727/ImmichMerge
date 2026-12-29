# Operations

How this repository is run.

## Local Verification

Run the Python checks, the frontend checks, and the browser specs below before every push, not only the checks for the files a change touches.
CI runs all of them on every pull request.
It runs all of them again before every publish.

In the repository root, the Python checks:

```shell
uv run ruff format --check
uv run ruff check
uv run mypy
uv run pytest
```

mypy is the type checker CI runs, configured by `[tool.mypy]` in `pyproject.toml`.
pyright runs only in the editor, through Pylance, so CI does not catch its errors.
`uv run --no-project --isolated --with pyright pyright --pythonpath .venv/bin/python` checks the whole project from the command line, and should report none.
`pytest` skips the Tier 2 suite unless `scripts/tier2.py` set its environment.
It skips the database-gated tests unless `IMMICHMERGE_TEST_DATABASE_URL` is set, so a plain run needs neither Docker nor a database.

In `frontend/`, the frontend checks:

```shell
npm ci
npm run lint
npm run typecheck
npm test -- --run
npm run build
```

From the repository root, the browser specs, which need Docker:

```shell
frontend/e2e/run.sh --no-large
```

`frontend/e2e/run.sh` runs a stub Immich and Playwright in containers on a network it creates for the run and removes after it.
`--no-large` skips the large corpus and the specs that need it, as CI does.
Run without it before pushing a change those specs cover.
`frontend/e2e/run.sh --help` lists the other options.

The Tier 2 suite runs the tool against a real, disposable Immich, and also needs Docker:

```shell
uv run python scripts/tier2.py
```

`scripts/tier2.py` starts a Compose project of its own for each Immich version in `tests/tier2/versions.json` and each minimum-faces setting, runs `pytest -m tier2` against it, and removes it.
With minimum faces 1 it also runs the replay proof, which takes a second project per version and two test files of its own.
It covers the SQL and the schema check against a real Immich schema, and the settings write flow.
It also covers real merges, loose-face assignment, and the Orientation tab's apply and undo through the real API.
No pull request job runs it, since `.github/workflows/test-immich-tier2.yml` runs it weekly and on dispatch only.
So run it before pushing a change to what it covers.
`--version` and `--min-faces` narrow a run, and `uv run python scripts/tier2.py --help` lists the other options.

CI also runs markdownlint, cspell over `README.md` and `HISTORY.md`, actionlint, editorconfig-checker, shellcheck, shfmt, and the fleet prose gate, from the hub's reusable validate workflow.
`uv run --no-project python hub_fetch_run.py scripts/docker_lint.py` runs the Docker-hosted linters among them from this checkout.
The hooks in `.pre-commit-config.yaml` run ruff, mypy, the prose gate, and the line-ending gate on each commit.
Install the runner with `uv tool install pre-commit` once per host.
Enable the hooks once per clone with `python3 hub_fetch_run.py scripts/enable_hooks.py`.

## Runbooks

### Install or Upgrade a Deployment

The [README](./README.md#setup) Setup section gives every step, from the read-only database role to turning off dry run.
An upgrade stops the tool, copies `state.db`, pulls the new image, and starts the service again, and `/config` and `/cache` carry over.
The README's [Upgrading](./README.md#upgrading) section gives the commands, and those to go back to an older version with the copy.
A new version can need a table the read-only role was not granted.
The Status page then names that table, and README Setup step 1 gives each grant the tool needs.
Stop the tool while Immich is upgraded across a major version, and check the Status page once it is back.

### Review the UI Against the Stub

Install and build the frontend in `frontend/` with `npm ci` and `npm run build`.
Then serve the stub Immich and the app wired to it from the repository root:

```shell
uv run python tests/stub_server.py --corpus small
```

The stub holds a synthetic library, and the app starts in dry run, so a merge changes nothing.
`--live` starts the app with dry run off, and a merge made through the stub then shows in the next search.
`uv run python tests/stub_server.py --help` lists the other options.
Never point a test or a review at a live Immich library, since the tool can merge people.

### Add a Tested Immich Version

The "Running the harness" list in `ARCHITECTURE.md` section 8 names the files a new version's entry touches.
An entry in `tests/tier2/versions.json` is keyed by the version name without the `v`, the PostgreSQL 14 twin below excepted.
It also carries its `tag` and the `reported` version its server reports.
A release candidate reports the version it leads to, so `4.0.0-rc.3` reports `4.0.0`.
`TESTED_LOWEST` and `TESTED_HIGHEST` in `src/immich_merge/tested_versions.py` mirror the lowest and highest `reported` value in `tests/tier2/versions.json`.
The version gate on writes reads them, and a test keeps them equal to the file.
Tier 2 keeps one PostgreSQL 14 twin, for the highest tested version.
Adding a newer version renames the twin to `<version>-pg14`, retags it, and updates its matrix line in `.github/workflows/test-immich-tier2.yml`.
Then run the whole Local Verification set, since tests pin the tested range, and run `scripts/tier2.py` against the new version.
Update the tested versions in the README's Release Notes and Requirements sections and in `HISTORY.md`, and the range Requirements states.

### Change the Read-Only Role's Grants

The role's `GRANT SELECT` line names every table the tool reads.
README Setup step 1 and the Security part of `ARCHITECTURE.md` section 5 each hold a copy.
A long-lived test Immich creates its role from a copy of its own, maintained outside this repository, and nothing compares the lists.
So a change that reads a new table takes these steps, in order:

1. Add the table to the `GRANT SELECT` line in each of those files.
2. Add to README Setup step 1 the grant a role created for an earlier version needs.
3. File an issue in the repository that maintains the test instance's setup, naming the new table.
4. Wait until that setup grants the table, then run the tool against the test instance.

A grant made by hand on the test instance is lost when the instance is rebuilt, so it does not replace step 3.
The Status page names a table the role cannot read where `REQUIRED` in `src/immich_merge/immich_schema.py` lists it.
It reports `smart_search` through a check of its own, and the CLIP scan and the duplicate search are refused without that grant.
Any other ungranted table shows up only when a read of it fails.

## Backup and Recovery

The tool keeps its state in two directories, and never writes to Immich's database.

- `/config` holds `settings.json` and `state.db`, and is the one directory to back up.
- `/cache` holds face crops only.
  Deleting its contents while the tool is stopped is safe, since a missing crop is cut again from Immich's preview.
  Keep the directory itself, since the example Compose file refuses to start without it.

`settings.json` is recreated with its defaults, dry run on, when it is missing.
While it cannot be read, the tool keeps the last good settings and the Status page says why.

`state.db` holds the merge journal, the log of Immich settings changes, and the log of the tool's own settings changes.
It is created, and migrated to the current schema, when the tool starts.
The tool refuses to start on one that a newer version migrated.

A merge in Immich cannot be undone, and the journal is the record of what a run sent.
At startup, every run the journal holds with no outcome is marked interrupted.
Such a run keeps its in-flight chunk, which may have reached Immich, and lists the people and faces it never sent.
Check those in Immich before merging them again.

## Logs and Debugging

- **The container log** is uvicorn's log at info level, with a line per request, on the container's standard output and standard error.
- **The Status page** shows whether the tool reached Immich and the database, which permissions each key carries, and whether merges are live.
  It also names any table the database role cannot read, and why `settings.json` could not be read.
- **`/healthz`** is the endpoint the container health check probes.
- **A failed browser spec** reports its error in the run's output.
  CI uploads `frontend/test-results` as the `playwright-test-results-<branch>` artifact when the frontend job fails.
  `<branch>` is the target branch on a pull request and the run's own branch otherwise, with each `/` written as `-`.
- **A Tier 2 run** logs every wait as met, timed out, or the check itself failing, so a stalled run names its wait.

## Tool Usage

- **uv** manages the Python project.
  `uv run` syncs the environment from `uv.lock` before it runs a command.
- **npm** manages the frontend in `frontend/`.
  `npm ci` installs from `frontend/package-lock.json`.
- **Docker** builds the image from the repository root with `docker build -f Docker/Dockerfile -t immichmerge:dev .`, and runs the browser specs and the Tier 2 stacks.
- **`scripts/tier2.py`** runs the Tier 2 suite, as Local Verification describes.
- **`scripts/replay.py`** repeats one library's exported answers in another, as the README's "Move Your Answers to Another Library" describes.
  It is a dry run unless given `--live`, and `uv run python scripts/replay.py --help` lists the options.
- **`scripts/replay_score.py`** grades the tool's proposals against an export, as the README's "Score the Tool Against Your Answers" describes.
  It writes nothing unless given `--live` with `--seeds`, which is for a fresh test library only.
- **`scripts/rotation_score.py`** scores the rotation model against CLIP from an export, as the README's "Score the Rotation Model" describes.
  It reads only that file, and needs no running tool.
- **`scripts/tier2_corpus.py`** downloads and verifies the Tier 2 photo corpus alone, run as `uv run python scripts/tier2_corpus.py fetch`.
- **`scripts/bench_candidates.py`** times the candidate engine on the large synthetic corpus, run as `uv run python scripts/bench_candidates.py`.
  It is a measurement, not a test, so pytest does not collect it.
  It imports the corpus generator from `tests/` itself, so it needs no `PYTHONPATH`.
- **`scripts/outlier_bench.py`** measures the outlier face ranking on synthetic faces, run as `uv run python scripts/outlier_bench.py`.
  It compares the neighbor counts, and `--faces-left` keeps only that many faces of each other person.
  `--time` times the ranking on the large synthetic corpus instead.
  It calls no Immich server.
- **`scripts/clip_spike.py`** measures the CLIP orientation detector on a real library, run as `uv run python scripts/clip_spike.py`.
  It writes nothing to Immich, but it sends about five `/predict` requests per sampled asset.
  So run it against a non-production copy.
  It needs `IMMICH_URL`, an API key, `IMMICH_ADMIN_API_KEY`, and `DATABASE_URL`, and it reads `IMMICHMERGE_ML_URL` where set.
  The database role needs `SELECT` on `smart_search`, beside the grants the README lists, `asset_edit` among them.
  `--classifier` also scores a classifier file from `scripts/turn_classifier.py` on the same held-out photos, and reports whether it meets the match bar.
  It then needs `--revision`, the model files the service runs, and the report says where the classifier was trained on others.
- **`scripts/duplicate_bench.py`** scores how well each method finds copies of one photo on a real library, run as `uv run python scripts/duplicate_bench.py --pairs "<file>"`.
  It writes nothing to Immich.
  It needs `IMMICH_URL`, an API key, and `DATABASE_URL`, with no admin key and no machine-learning service.
  The database role needs `SELECT` on `smart_search`, beside the grants the README lists, `asset_edit` among them.
  `--pairs` is a JSON Lines file of labeled pairs, each line `{"first": "<asset id>", "second": "<asset id>", "category": "<category>"}`.
  The category is `identical`, `resized`, `graded`, `cropped`, `rotated`, `unaligned`, or `control`, where a control is two different photos.
  `GET /api/duplicates/export` writes this format from the answers given in the tool, and the Export link on the Duplicates page downloads it.
  The alignment engine is scored in a second pass over each pair's previews.
  The highest control score is each method's cutoff, so one mislabeled control sets it.
  A stored CLIP vector is read only for the key owner's image on the timeline that has one and has no Immich edit.
  An archived, hidden, locked, or trashed asset is left out, and so is a video, a live photo, a GIF, or an SVG.
  An image with no recorded dimensions is left out too.
  A pair holding a left out asset is not scored.
  The report holds rates and cutoffs only, and the counts go to standard error.
  `--scores` writes every pair's scores with its asset ids, so keep that file outside the repository.
  `--model sscd=<path>` or `--model dinov2=<path>` also scores a model file, OpenVINO IR `.xml` or `.onnx`, on the CPU.
  The project does not depend on OpenVINO, so add it for the run with `uv run --with openvino`.
  The model's first output must be one vector per image.
- **`scripts/turn_classifier.py`** trains a turn classifier on public Open Images photos and scores it, run as `uv run python scripts/turn_classifier.py`.
  Its commands are `select`, `encode`, `train`, and `compare`, in the order a run uses them.
  `select` reads the `images-with-rotation` metadata files, which are downloaded by hand from the Open Images site.
  Its result is committed as `scripts/turn_classifier_photos.jsonl`, with each photo's ID, author, license, and source link.
  The list comes from [Open Images](https://storage.googleapis.com/openimages/web/index.html), whose annotations are licensed CC BY 4.0.
  The photos themselves are not in the repository.
  `encode` sends four `/predict` requests per photo, so point it at a machine-learning service that serves no live Immich.
  It keeps the photos and their encodes in a cache outside the repository, and a stopped run resumes from it.
  `--revision` names the model files the service runs, and the cache keeps each revision's encodes apart.
  The service does not report its revision, so a resumed run encodes one finished photo again and ends where the answer differs.
  It reads no Immich library and no database.
- **`scripts/rotation_bench.py`** compares ready-made rotation models with that classifier on the same photos, run as `uv run --with onnxruntime python scripts/rotation_bench.py`.
  `predict` downloads the held-out upright photos and the ones recorded as needing a turn, and keeps a model's answers for each.
  It names the model's way of taking a picture with `--kind`, the file with `--model`, and the folder of answers with `--run`.
  A run refuses a second model file, runtime, or picture size, and a stopped one resumes.
  Download each model file by hand, as an ONNX file.
  `scripts/rotation_bench_files.jsonl` lists the known downloads by SHA-256, so add a row with its source for a new one.
  `--runtime` picks ONNX Runtime, OpenVINO, or OpenCV, and only the last is a dependency of the project.
  As of 2026-12-28, ONNX Runtime has no wheel for the project's Python 3.15, so `uv run --with onnxruntime` fails.
  Until it has one, pass `--runtime openvino` and run the script with `--with openvino` instead.
  OpenCV uses one network for every photo, so it answers one photo at a time.
  `clip` turns the encodes `scripts/turn_classifier.py encode` kept into the same answers, with no service.
  `report` scores the runs, `--pair` compares two of them, and `--first` names the one that picks the candidates.
  `seen` reads the training manifests a model publishes and lists the tested photos they name or replaced, for `report --exclude`.
  `time` times a model on the CPU at each thread count, so run it on an idle machine.
  It calls no Immich server, and its photos and answers stay in a cache outside the repository.
- **`tests/stub_server.py`** serves the stub Immich and the app, for the browser specs and manual review.

Each script and `frontend/e2e/run.sh` lists its options with `--help`.

## Configuration Layout

- `src/immich_merge/` holds the backend, and `frontend/` holds the frontend the backend serves once built.
- `tests/` holds the pytest suite, the stub Immich, and the synthetic corpus generator, none of which the image holds.
- `tests/tier2/` holds the Tier 2 suite, its Compose files, its version list, and its corpus manifest.
- `frontend/e2e/` holds the Playwright specs and `run.sh`.
- `scripts/` holds the Tier 2 driver and the corpus fetch.
  It also holds the candidate and outlier ranking benchmarks, the CLIP spike, the duplicate photo benchmark, and the turn classifier training.
- `Docker/` holds the Dockerfile, the example `compose.yml`, and the Docker Hub README.
- `DOMAIN.md` holds the research, its methods, and its results, and a new experiment's result goes there.
- `ARCHITECTURE.md` holds the design and its decisions, and the README's Configuration section documents the tool's configuration.

### Trusted and Untrusted Inputs

Each untrusted input below names the check it gets where it enters, or says it gets none.

- **Every HTTP request to the app is untrusted.** Sign-in is off by default, and then whoever reaches its port controls each request's path, query, headers, and body.
  With sign-in on, the same is true of the session routes and of everything an admin sends.
  Any other request under `/api/` or `/img/` needs a session cookie or an admin's API key first.
  The README's Sign-In section says what that covers.
  A sign-in body and a key grant's body are each checked without being repeated in the refusal.
  An API key that is not printable ASCII is refused without being sent to Immich.
  Nothing limits how often a password or a key can be tried.
  FastAPI and Pydantic check each parameter and body against its declared type and bounds.
  A person, face, or asset id in a request is looked up in the face store before it is used.
  An unknown one answers 404, or is skipped as gone in a merge, and is never sent to Immich.
  A request's person or face id passes `check_uuid()` before it reaches an Immich route path or a query against Immich's database.
  An asset id in an `/api/orientation` request passes `check_uuid()` before it is queued or read.
  The queue admits only the key owner's images on the timeline with recorded dimensions, and no live photo, GIF, or SVG.
  An owner-scoped database read confirms each one.
  The ids a smart search returns pass the same two checks before they are queued.
  A merge run id is read only as a decimal number.
  `/img/asset` proxies only assets the face store holds, assets in a duplicate pair, and images in the orientation queue.
  A queued image is proxied only while the owner-scoped database read still admits it.
  The frontend route serves only files inside the static directory.
  A settings change is validated by the `Settings` model before it is written.
  An Immich setting change is checked against that setting's type and bounds.
- **Text Immich users enter is untrusted display data**, such as person names, file names, and descriptions.
  Immich can be multi-user, so such a string can come from another account.
  Such text is rendered only as text, and never used as markup, a URL, or a path.
  The face store reads person names, and the Settings page shows Immich's own setting values, such as the recognition model name.
  The frontend renders such text only as React text and attribute values, with no raw HTML.
  Its links and image URLs are built from ids and the configured Immich URL, never from a name.
- **Image content Immich serves is untrusted**, since a photo can come from anyone.
  Pillow decodes previews to cut face crops, and a preview it cannot decode answers 502.
  Pillow also decodes the duplicate scan's thumbnails, and a pair whose thumbnail it cannot decode is queued unscored.
  `/img/asset` passes on an image only when its content type is one `DISPLAYABLE_TYPES` lists.
- **Upstream images and packages** that the build and the test harnesses pull are untrusted downloads.
  A package installed from `uv.lock` or `frontend/package-lock.json` is checked against the lockfile's hash.
  An image is pulled by its tag or digest, with no check of its own.
  `frontend/e2e/run.sh` installs uv by version from PyPI, with no hash check.
- **The Tier 2 corpus images are untrusted downloads.** `scripts/tier2_corpus.py` checks each against the SHA-256 in `tests/tier2/corpus.json`, on download and on every cache read.
- **The Open Images photos and metadata files are untrusted downloads.**
  `scripts/turn_classifier.py` skips a photo that Pillow cannot decode, and Immich's service decodes only the PNG it makes.
  It takes a metadata row only with the expected license and a quarter turn, and reads a photo list only with plain ids.
- **A model file given to `scripts/duplicate_bench.py --model` is an untrusted download.**
  OpenVINO parses it, with no hash or other check of its own.
- **A model file and a training manifest given to `scripts/rotation_bench.py` are untrusted downloads.**
  A file whose SHA-256 is not in `scripts/rotation_bench_files.jsonl` is refused before anything parses it.
  An OpenVINO `.xml` is refused too, since its weights are in a second file that no hash would cover.
  An answer that is not the expected numbers, or not probabilities where the model states them, ends the run.
  A manifest line that is not a JSON row stops the command, and only photo ids on the list are taken from it.

The rest is trusted, so it is guarded only against a realistic mistake that would fail silently or destructively.

- **Environment variables and the secret files they name** are set by whoever deploys the tool.
  A secret file wins over the plain variable, and an invalid `IMMICHMERGE_PORT` stops startup with an error naming it.
- **`settings.json`** is written by the tool and by hand.
  A hand edit is checked by the `Settings` model when read, and an unreadable file keeps the last good settings.
- **Immich's API responses and database rows are trusted for their shape and integrity**, other than the user-entered text and the image content above.
  They come from the Immich the deployment points the tool at.
  Their shape can change between Immich versions, so the client refuses invalid JSON and a body that is not the object or list it expects.
  The binary `COPY` reader refuses a row it cannot decode.
  The Status page's schema check names a missing table or column.
  Ids read from the database are cast from `uuid` columns.
- **`state.db` and the face crop cache** are written only by the tool, from values checked where they entered.
  The person names the merge journal keeps stay untrusted display data, as above.
  A cache key is built from a face store id, its crop plan, and a crop size the route accepts only from `FACE_SIZES`.
- **The pair file of `scripts/duplicate_bench.py`** is written by whoever runs it.
  A line that is not a labeled pair of two asset ids stops the run.
- **Repository content**, including `tests/tier2/versions.json`, `tests/tier2/corpus.json`, and the arguments a developer passes to the scripts.

### Consolidated Primitives

Search these before writing a helper that does the same job.

- `check_uuid()` in `src/immich_merge/immich_client.py` returns a UUID's canonical form or refuses the value.
  It checks the owner id, and each request's person or face id before it reaches an Immich route path or database query.
- `has_permission()` in `src/immich_merge/immich_client.py` reads a key's permission list, where `all` grants every permission.
- `ImmichClient` in `src/immich_merge/immich_client.py` is the app's one REST client for Immich, and its `_object()` refuses a response body that is not a JSON object.
- `src/immich_merge/immich_schema.py` holds every query the app runs against Immich's tables, and `src/immich_merge/state.py` the only one holding SQL against `state.db`.
- `read_secret()` in `src/immich_merge/config.py` reads a secret from `NAME_FILE` or `NAME`.
- `SettingsStore` in `src/immich_merge/config.py` is the app's one reader and writer of `settings.json`, and reloads it when its mtime changes.
- `ImageCache` in `src/immich_merge/media.py` is the size-bounded disk cache, evicting the oldest entries first.
- `write_refusal()` in `src/immich_merge/tested_versions.py` is the version gate that merges and settings writes both check.
- `run_interruptible()` in `src/immich_merge/interrupt.py` handles SIGINT and SIGTERM for the entry point, the scripts, and the stub server.
- `grants()` in `frontend/src/merge.ts` is the frontend's reading of a key's permission list, with the same `all` rule as `has_permission()`.
- `faceUrl()`, `assetUrl()`, and `immichLink()` in `frontend/src/api.ts` build the face and asset image URLs and the workbench's Immich links, from ids and the configured Immich URL.
- `tests/stub_immich.py` is the stub Immich, and `tests/support.py` builds the app against it for tests.
- `tests/synthetic.py` generates the synthetic corpus, and `tests/synthetic_images.py` draws its photos.

Atomic file replacement is not consolidated yet.
`write_settings()` in `src/immich_merge/config.py`, `ImageCache.put()` in `src/immich_merge/media.py`, and `replace_file()` in `scripts/tier2_corpus.py` each write a temporary file and replace the target.
The last serves the scripts.
