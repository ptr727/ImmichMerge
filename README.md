# ImmichMerge <!-- omit from toc -->

Find and merge similar people in Immich using face-embedding distance.

ImmichMerge is a self-hosted web app for Immich users.
It finds every person and unassigned face similar to a chosen person and lets you visually verify the candidates and merge them in bulk.
It warns where a candidate shares a photo with that person, or is nearly as close to another named person.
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

**Version 0.3**:

**Summary**:

- Renames ImmichPeopleMerge to ImmichMerge. The Docker image is now `ptr727/immichmerge`, and the old image has been removed from Docker Hub.
- Renames the `PEOPLEMERGE_` environment variables to `IMMICHMERGE_`. The old names no longer work.
- Keeps your `settings.json` and the history in `state.db`. The first start updates the layout of `state.db` by itself.
- Adds a Groups page that finds unnamed people who resemble each other, with no person chosen first.
- Adds a Duplicates page that records which proposed photo pairs are copies, and exports the answers. It changes nothing in Immich.
- Replaces the CLIP scan with a rotation model that finds sideways photos for the Orientation tab, and runs it in the automatic scans. It needs no admin key, smart search, or machine learning.
- Adds a view that ranks one person's faces by how unlike the rest each is. You can move the wrong ones to another person or to unassigned, with undo.
- Can name or hide the person a merge from the Groups page keeps, and undo reverses it.
- Resumes an undo that was stopped, failed, or was cut off by a restart, where before it could not be run again.
- No longer reports a write as refused when Immich answers it with a server error, since the change may still have been applied.
- Warns when a merge candidate is nearly as close to another named person, or closer.
- Documents the HTTP API for scripts, with a version number that rises when the API changes.
- Refuses to start on a `state.db` that a newer version has changed. [Upgrading][upgrading-steps] shows how to copy the file and go back to it.
- Adds an optional [sign-in][sign-in] that lets only an Immich admin use the tool. It is off by default.
- Adds a **Getting started** guide in the app, under a button in the header.
- Tested against Immich 4.0.0 and 4.0.1, on the PostgreSQL 19 and 14 images.

See [Upgrading from ImmichPeopleMerge][upgrading] for the steps.

See [Release History][history] for more detail and older versions.

## Getting Started <!-- omit from toc -->

ImmichMerge finds people and loose faces that look like a chosen person, and merges those you select.
It starts in dry run: merges, face moves, photo turns, and detection requests are simulated until you [turn dry run off][turn-off-dry-run].
Two things change Immich even in dry run.
**Grant missing permissions** changes your API key, and the Settings page can change Immich's settings and your People preferences.
The app gives the same steps under the **Getting started** button in its header, which shows **?** in a narrow window.

Immich cannot undo a merge, but the tool can undo its own live merges: it recreates each deleted person and moves its faces back.
That person gets a new id, so old links and shares do not follow, and faces you since moved or deleted are not put back.

**Install and start**, once you meet the [requirements][requirements], with each step in full under [Setup][setup]:

1. [Create the read-only database role][create-database-role].
2. [Create the API key][create-api-key].
3. [Prepare the files][prepare-files].
4. [Start it][start-it].

The example publishes the port on loopback only, with [sign-in][sign-in] off.

**First run**: the **Pipeline** page opens first.
Under **Check setup**, fix each item marked **Fail**.
The **Status** page lists every item, with a fix where one is known.

![The Pipeline page: the first four steps, from the setup check to fixing orientation, each marked Ready.][screenshot-pipeline]

The photos in these screenshots are from NASA, and the people in them are NASA and ESA astronauts and a NASA mathematician.
Neither agency is affiliated with this project.

**First merge**, in dry run:

1. Open the **Workbench** and press a person's card.
2. Check the candidates, and press each one that is the same person to select it.
3. Press the **Merge** button, or M, then **Simulate merge**, and read the **Merge report**.

![The Workbench: a chosen person's candidates, some of them selected, with the Merge button active.][screenshot-workbench]

**Before you merge for real:**

1. Open the [Orientation tab][orientation-tab], since faces from a sideways photo can be grouped with the wrong person. Under **Find photos**, press **Start rotation scan** unless it is running. A large library takes hours, and you can answer photos meanwhile.
2. Accept a turn only where it makes the photo upright, and keep other photos as they are ([Turning Photos][turning-photos]). **Apply N accepted** can simulate first. With nothing to turn, go on.
3. Once the simulated merges look right, [turn dry run off][turn-off-dry-run].
4. Apply the accepted turns, then have Immich [detect faces again][detecting-faces-again] on those photos. Once Immich is done, press **Refresh** in the **Fixed photos** view. With no accepted turn, skip this step.
5. Merge again, which now changes Immich.

**The other pages:**

- **Groups** finds unnamed people who look alike, merges them, and can name or hide the result.
- **Orientation** turns sideways or upside-down photos, and can detect their faces again.
- **Duplicates** records which photos are copies and changes nothing in Immich ([How to Answer][how-to-answer]).

## Table of Contents <!-- omit from toc -->

- [Setup](#setup)
  - [Requirements](#requirements)
  - [1. Create the Read-Only Database Role](#1-create-the-read-only-database-role)
  - [2. Create the API Key](#2-create-the-api-key)
  - [3. Prepare the Files](#3-prepare-the-files)
  - [4. Start It](#4-start-it)
  - [5. Turn Off Dry Run](#5-turn-off-dry-run)
  - [Sign-In](#sign-in)
  - [Configuration](#configuration)
  - [Upgrading](#upgrading)
  - [Upgrading from ImmichPeopleMerge](#upgrading-from-immichpeoplemerge)
- [Checking a Person's Faces](#checking-a-persons-faces)
- [The Orientation Tab](#the-orientation-tab)
  - [Automatic Scans](#automatic-scans)
  - [What Each Source Finds](#what-each-source-finds)
  - [One Photo at a Time](#one-photo-at-a-time)
  - [Turning Photos](#turning-photos)
  - [Undo](#undo)
  - [Detecting Faces Again](#detecting-faces-again)
  - [Where Face Crops Can Still Be Wrong](#where-face-crops-can-still-be-wrong)
- [The Duplicates Page](#the-duplicates-page)
  - [How to Answer](#how-to-answer)
  - [One Pair at a Time](#one-pair-at-a-time)
  - [The Grid](#the-grid)
- [The Decision Record](#the-decision-record)
  - [Export Your Answers](#export-your-answers)
- [Using It From a Script](#using-it-from-a-script)
  - [Set Up the Script](#set-up-the-script)
  - [Turn Photos](#turn-photos)
  - [Merge People](#merge-people)
  - [Go Live](#go-live)
  - [Undo a Run](#undo-a-run)
  - [Turn Dry Run Back On](#turn-dry-run-back-on)
  - [Move Your Answers to Another Library](#move-your-answers-to-another-library)
  - [Score the Tool Against Your Answers](#score-the-tool-against-your-answers)
  - [Score the Rotation Model](#score-the-rotation-model)
- [How This Project Is Built](#how-this-project-is-built)
- [Questions or Issues](#questions-or-issues)
- [Contributing](#contributing)
- [3rd Party Tools](#3rd-party-tools)
- [License](#license)

## Setup

ImmichMerge's own [sign-in][sign-in] is off by default, and then anyone who can reach its port can browse your people and merge them.
Run it only on a trusted network, behind a reverse proxy that does its own authentication or with sign-in turned on.
The example below publishes the port on loopback only for that reason.

It reads face embeddings straight from Immich's database through a read-only role, and it sends every change through the Immich API with your key.
It never writes to the database.

### Requirements

- Immich 4.0.0 to 4.0.1, which is the range the tool writes to Immich on.
  It was tested on 4.0.0 and 4.0.1, on the PostgreSQL 19 and 14 images.
  On another version you can browse and dry-run.
  A live merge, orientation change, face detection request, or settings change is refused until you set `IMMICHMERGE_ALLOW_UNTESTED_VERSION=true`.
- Docker with Compose, on the host that runs Immich's own compose project.
- Room for the image download, about 168 MB on amd64 and 144 MB on arm64.
  The OpenCV library is 55 to 61 MB of it on amd64, and 34 to 38 MB on arm64.
  The rotation model file is 19 MB of it, compressed.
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
It also needs `GRANT SELECT ON smart_search TO peoplemerge_ro;`, since the Duplicates page reads the stored search embeddings.
A role without that grant still passes the Database card's schema check.
The setup list on the Status page shows Access to search embeddings as failed.
Only the duplicate search is refused, naming the missing grant.
The Status page names any table the role cannot read, and says where `smart_search` is missing or not granted.

### 2. Create the API Key

In Immich, open Account Settings, then API Keys, and create a key with these permissions.
The key belongs to your account, and the tool reads and merges that account's people and faces, and with the Orientation tab turns its photos.

| Permission | What it is for |
| --- | --- |
| `user.read` | Finds the account the key belongs to |
| `asset.view` | Show the face crops and photos |
| `asset.download` | Zoom a photo up to its original resolution. Without it a zoomed photo stays at preview resolution |
| `asset.read` | Smart search on the Orientation tab |
| `person.merge` | Merges people. Without it every merge is a dry run |
| `face.update` | Puts a face on a person. Without it loose faces are view-only, and an undo and a face move are refused |
| `person.create`, `person.update`, `person.delete` | Undo a merge, together with `face.update`. Undo recreates each deleted person, sets its fields, and deletes a temporary person that returns loose faces to unassigned. A key lacking any of the four is refused before anything changes. A face move to a new person needs `person.create` too, and one that returns faces to unassigned needs `person.create` and `person.delete`. Undoing a face move needs `person.update` only to put a cover photo back |
| `asset.edit.get`, `asset.edit.create`, `asset.edit.delete` | Read, add, and remove the rotate edit of the Orientation tab. Without all three every fix and undo is a dry run |
| `job.create` | Asks Immich to detect faces again on a photo the tool fixed. Without it that request is off |
| `userPreference.read`, `userPreference.update` | Show and change your People preferences on the Settings page |

The key can start with fewer of these, and you can add the rest from the tool's Status page.
"Grant missing permissions", in the API key card, takes the email and password of the account that owns the key, and uses them once.
It changes the key in Immich at once, even in dry run, and removes no permission.
Put TLS in front of the tool first, since the password crosses the network to it.
Without sign-in, anyone who can reach the tool can try an Immich password there, as often as they like.
Where password login is turned off in Immich, edit the key in Immich instead.

An optional second key, from an admin account, lets the Settings page show Immich's face recognition settings and job queues.
Give it `adminConfig.read` and `queue.read`.
Add `adminConfig.update` only if you want the tool to change those settings.

The tool changes no Immich setting, your People preferences included, until you tick "Allow this tool to change Immich settings" on its Settings page.
A server setting that Immich's own config file manages stays read-only.
The Settings page is one searchable column of sections you can fold: Immich server, your account, this tool, and recent changes.
The write switch sits at the top, with what still blocks edits listed beside it.
An edit is held as pending until you press Apply.
Apply previews every pending change as `path: before -> after`, asks you to confirm, and then writes them together.

### 3. Prepare the Files

Work in the directory holding Immich's `docker-compose.yml`, and save the example [`compose.yml`][compose] there as `immich-merge.yml`.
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
Then uncomment the `IMMICH_ADMIN_API_KEY_FILE` line and both `immich_admin_api_key` entries in `immich-merge.yml`.

### 4. Start It

Start it as part of Immich's project, so the service names `immich-server` and `database` resolve.

```shell
docker compose -f docker-compose.yml -f immich-merge.yml up -d
```

Open `http://127.0.0.1:8080`, or the address your reverse proxy gives it.
The Pipeline page opens first.
It checks the setup, shows Immich's job queues, and lists each step with its outstanding work.
Its Analyze the library step says how many photos the photo analysis has left to do, and links to [the Duplicates page][duplicates-page], which runs it.
The workbench is at `#/workbench`.
The Status page lists every setup item, with a fix where one is known.
It shows whether the tool reached Immich and the database, which permissions the key carries and lacks, and whether merges are live.

### 5. Turn Off Dry Run

The tool starts in dry run, so a merge only simulates and sends nothing to Immich.
Try a few merges that way first.
Then turn dry run off in the Settings page, under This tool.
You can instead set `"dry_run": false` in `config/settings.json`, which the tool creates the first time the page loads and applies without a restart.
The file belongs to uid 1000, so edit it with `sudo` if that is not your user.
Immich has no call that undoes a merge.
The tool keeps a journal of every run, listed under Recent merges and moves on the Status page.
It can replay that journal to undo a live merge: open the merge's report and choose Undo this merge.
Undo recreates each deleted person with its name, birth date, favorite flag, color, and feature face, and moves its faces back.
Immich can move a person's faces and fail to delete the person.
One that still exists when the undo runs keeps its id and gets its faces back.
Undo also returns the merge's loose faces to unassigned.
Each recreated person gets a new id.
Anything outside the tool that pointed at the old id, such as a link or a person shared with another user, does not follow.
A face that was moved or deleted since the merge is left where it is, and the report says why.
A merge run by an earlier release did not record the birth date, favorite flag, or color of each person.
It did not record the anchor's own birth date either, so an undo of it cannot restore those.
It also cannot restore each person's feature face.
An undo that is stopped, fails, or is cut off by a restart can be resumed: open the merge's report again and choose Resume undo.
It restores what is left, and what you changed in Immich in between stays as you left it.
Undo needs `person.create`, `person.update`, `face.update`, and `person.delete`, and is refused on an Immich version outside the tested range, like a merge.

### Sign-In

Set `IMMICHMERGE_SIGN_IN=true`, and only an Immich admin can use the tool, after signing in with their Immich email and password.
It is off by default.

Sign-in decides who gets in, and changes nothing else.
Everyone who signs in works on the library of the one configured API key, with the same settings and the same history.

Put TLS in front of the tool, such as a reverse proxy that serves HTTPS, since the password crosses the network to the tool.
The reverse proxy has to pass the browser's `Host` header on unchanged.
The tool sends the password to Immich at `IMMICH_URL` and ends the Immich session that opens at once.
If ending it fails, the tool logs a warning, and the session stays until Immich ends it.
It stores neither the password nor Immich's token.
It does not limit how often a password can be tried.
OAuth is not supported yet, so an Immich with password login turned off cannot be used to sign in.

A sign-in lasts 7 days, and a restart of the tool signs everyone out.
A user who stops being an admin in Immich keeps access until their sign-in ends, so restart the tool to end it at once.

A script sends an Immich API key of an admin in the `x-api-key` header instead of signing in.
That key needs `user.read`, and an accepted key is trusted for 60 seconds before the tool asks Immich again.

The health check, the API document at `/openapi.json`, and the files of the pages answer without a sign-in.

### Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `IMMICH_URL` | Immich's base URL as the container reaches it, without `/api` | unset |
| `IMMICH_EXTERNAL_URL` | Immich's address in your browser, for the links the tool opens | unset |
| `IMMICH_API_KEY_FILE` | File holding the API key | unset |
| `IMMICH_ADMIN_API_KEY_FILE` | File holding the optional admin key | unset |
| `DATABASE_URL_FILE` | File holding the read-only `postgresql://` URL | unset |
| `IMMICHMERGE_PORT` | Listen port inside the container | `8080` |
| `IMMICHMERGE_SIGN_IN` | `true` lets only an Immich admin use the tool, after signing in ([Sign-In][sign-in]) | unset |
| `IMMICHMERGE_CONFIG_DIR` | Directory for `settings.json` and `state.db` | `/config` |
| `IMMICHMERGE_CACHE_DIR` | Face crop cache directory | `/cache` |
| `IMMICHMERGE_STATIC_DIR` | Directory the app serves the built frontend from | `/app/static` |
| `IMMICHMERGE_SCAN_INTERVAL` | Hours between the Orientation tab's automatic scans, a whole number from 0 to 168, where 0 turns them off | `6` |
| `IMMICHMERGE_ROTATION_MODEL` | Path of the rotation model file the image holds, which the image sets | unset |
| `IMMICHMERGE_ALLOW_UNTESTED_VERSION` | `true` allows live merges, orientation changes, face detection requests, and settings changes on an Immich version outside the tested range | unset |

`/config` holds `settings.json` and the `state.db` journal, and `/cache` holds the face crop cache.
Stop the tool while you upgrade Immich across a major version, and check the Status page once it is back.

`settings.json` holds the tool's own settings.
The Settings page's This tool section edits every field below, and the tool also applies a hand edit without a restart.
It keeps the last good settings while the file cannot be read.
A run that is already going keeps the dry run and chunk size it started with.

| Field | Meaning | Default |
| --- | --- | --- |
| `dry_run` | Simulates merges, photo turns, and detection requests instead of sending them | `true` |
| `default_distance_cap` | Initial distance cap for a candidate search, above 0 and at most 1 | `0.6` |
| `merge_chunk_size` | People per merge call, 1 or more | `50` |
| `theme` | `dark`, `light`, or `system`, which follows the browser | `dark` |
| `allow_immich_config_writes` | Lets the tool change Immich settings, set by the Settings page checkbox | `false` |

### Upgrading

A new version can change the layout of `state.db`, and does so by itself when it first starts.
An older version cannot use the changed file, so copy `state.db` before each upgrade.
After an upgrade, an open page says in its header that ImmichMerge was updated.
With sign-in on, it says so once you are signed in.
Select **Reload** there to use the new version.
Run this in the directory that holds `immich-merge.yml`.
The first command prints the version you run now, which you need to go back to it.

```shell
docker compose -f docker-compose.yml -f immich-merge.yml exec immich-merge python -m immich_merge --version
docker compose -f docker-compose.yml -f immich-merge.yml stop immich-merge
sudo cp -p config/state.db config/state.db.bak
docker compose -f docker-compose.yml -f immich-merge.yml pull immich-merge
docker compose -f docker-compose.yml -f immich-merge.yml up -d immich-merge
```

To go back, set the image in `immich-merge.yml` to the version you ran before, such as `ptr727/immichmerge:0.3.33` in place of `ptr727/immichmerge:latest`.
Where the theme is `system`, choose `dark` or `light` before you go back.
An earlier version rejects `system`, so it runs on default settings and saves none until `settings.json` is corrected.
Then put the copy back and start that image:

```shell
docker compose -f docker-compose.yml -f immich-merge.yml stop immich-merge
sudo cp -p config/state.db.bak config/state.db
docker compose -f docker-compose.yml -f immich-merge.yml up -d immich-merge
```

What the tool recorded after the copy is then gone, so a merge made since cannot be undone from the tool.
Without the copy, the tool refuses to start on a `state.db` from a newer version, and its log says so.
Version 0.3.33 and others released before this check start anyway, and can lose what you do without an error.

### Upgrading from ImmichPeopleMerge

ImmichMerge is the new name of ImmichPeopleMerge, from version 0.3.
The old image has been removed from Docker Hub, so a deployment that still names it cannot pull it again.

1. Change the image in your compose file from `ptr727/immichpeoplemerge` to `ptr727/immichmerge`.
   The new image starts at version 0.3, so change a pinned tag from an earlier version too.
2. Rename each `PEOPLEMERGE_` variable you set to `IMMICHMERGE_`, such as `PEOPLEMERGE_PORT` to `IMMICHMERGE_PORT`.
   The old names are ignored, with no warning.
3. Start it again with the same `docker compose` command.

Everything else stays as it is: the `config` and `cache` directories, the secret files, and the `peoplemerge_ro` database role.
The compose file and the service can keep their old names too.
If you do rename the service, remove the old container first, since both publish the same port.

## Checking a Person's Faces

In the workbench, **This person's faces** lists the open person's own faces, the ones least like the rest first.
The order **Closer to someone else** lists first the faces that are nearer to another named person.
Select the faces that are right and press `C`, **This is them**, to hide them from the list, which writes nothing to Immich.
Select the faces that are wrong and press `M`, **Move to...**, then choose a suggested person, search for one, or create a new one.
Choose **No person** for a face of a stranger, or for something that is no face, which returns it to unassigned.
Immich's face recognition can put such a face on a person again, the same one included, the next time it runs.
Starting a live move to no person also hides each chosen face from its person's candidates, until you restore it there or undo the move.
A face you had already dismissed there yourself stays dismissed after the undo.
With dry run on, the move is only simulated.
A live move needs `face.update`, and `person.create` for a new person.
A live move to no person needs `face.update`, `person.create`, and `person.delete`.
Its report offers the undo, and so does Recent merges and moves on the Status page later.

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
The duplicate scan, the two smart search presets, and the rotation scan also run on their own, as described under Automatic Scans below.
The workbench flag runs only when you use it.

The tab reads from top to bottom: **Find photos**, the review row, the photos, and the apply bar.
**Find photos** holds every way of finding photos, one row each.
When you arrive on the tab, it is open if no photo waits for an answer, and after that only your press changes it.
Closed, it still shows what runs, with its progress, and any scan that failed.
The review row chooses what is shown, and **Filters** holds the source and the faces.
In the grid, **S**, **M**, and **L** set the card size, and the browser keeps the choice.

### Automatic Scans

`IMMICHMERGE_SCAN_INTERVAL` sets how many hours pass between automatic scans, and 0 turns every automatic scan off.
The first one runs 5 minutes after the app starts.
Each later one runs an interval after the previous one finished, whether scheduled or Scan now.
Each scan runs the duplicate scan, then the two smart search presets with up to 200 results each, then the rotation scan.
The rotation scan is the last step, and it runs to the end of your library.
The first one of a large library takes hours, and the next automatic scan waits for it to end.
The **Stop rotation scan** button stops it only until the next automatic scan.
A rotation scan that cannot start, or that fails, is shown in its own line and never fails the scan.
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
The **Automatic scans** row shows the interval, the next run, and what the last scan did.
Scan now runs one at once, also while the schedule is off.

Each scan's row shows a spinner while it runs, with a progress bar where the total is known.
It estimates the time left once the run has moved for long enough.
Afterwards it says how the run ended and how long ago, until the tool restarts.

### What Each Source Finds

- **Duplicates with swapped dimensions.**
  A scan of Immich's duplicate groups finds groups of exactly two images whose recorded sizes are swapped, neither square.
  Both copies are queued as a pair, since nothing says which one is wrong.
  Each gets a proposed turn and a confidence, from comparing its thumbnail with the other copy's.
  Where both turns score the same, or a thumbnail cannot be fetched, a copy gets no proposed turn.
  A copy whose pair partner has a fix shows as "Partner fixed" until you undo that fix.
  Where both copies are wrong, clearing the pair link on the partner's card lets you turn it too, once restored if you dismissed it.
- **Smart search.**
  Type a prompt, or pick "a photo rotated sideways" or "an upside-down photo", with up to 1000 results.
  It proposes no turn, so you pick one on each card.
  It is weak and noisy, and it needs Immich's smart search and machine learning to be on.
- **Rotation model.**
  A ready-made model in the image looks at each photo's unedited thumbnail, without the admin key, smart search, or machine learning.
  Automatic scans run it, and its row's button, Start rotation scan or Stop rotation scan, runs it by hand.
  The row says Started automatically where an automatic scan started it.
  It first queues the turns it is confident of that it stored earlier, for photos that are not queued.
  Then it looks at the photos already queued, then at the rest of your photos in a fixed random order.
  A turn it is confident of joins the queue, unless the photo is edited, fixed, or dismissed.
  Its proposals come before those of the other sources, surest first, and its 180 degree proposals come after its others.
  Where it disagrees with a card's proposed turn, the card marks its turn as "Model says".
  On an arm64 processor it takes about 112 ms to decode and judge a photo on one thread.
  That is about 3.1 hours for 100,000 photos, not counting the time to read them.
- **Imported proposals.**
  Proposals imported by an earlier version stay in the grid under the Imported filter.
  Like the rows of every other source, they leave the default Pending view once you apply or dismiss them.
  They then show under the Fixed, Dismissed, or All status filter.
  Nothing adds new ones.
- **CLIP scan (removed).**
  A card that an earlier version's CLIP scan queued keeps that source, where you dismissed it or accepted its turn.
  **Filters** lists the source last, and only while a card has it.
- **Flagged from the workbench.**
  "Photo is sideways" in the inspector queues that photo with no proposed turn.

**Filters** narrows the photos by source and by face count, and the status filter stands in the review row.
The page's address holds the filters and the status, so a reload keeps them, and a link can open them.
Each filter that is on is named by the count in the grid, and under the photo one at a time.
A press on its name clears it.
A sideways photo often has no detected faces, so the face count filter helps find them.
Keeping a photo as is, or dismissing it as **Can't tell**, hides its suspect. Restore brings it back, or **Remove answer** one at a time.

### One Photo at a Time

The **Layout** switch shows the suspects as a **Grid** of cards, or **One at a time**, and the browser keeps the choice.
The grid is for the easy cards, where many fit on a screen.
One at a time shows one photo large, in its four turns, with its answers under it.

![A sideways landscape photo in its four turns, with the turn that the rotation scan proposed marked Proposed.][screenshot-orientation]

- 1 to 4 pick, as on a card, and a press on a turn picks it too.
- A double click on a turn picks it and goes on, as **Next photo** does. It records nothing while zoomed.
- Picture 1 is the photo as it is, and is marked **Current**.
- Enter accepts the pick, D says **1 is already upright**, and X says **Can't tell**.
- With a turn picked or accepted, D records nothing, and says how to answer.
- Each of those answers goes on.
- Under **Pending**, going on shows the photos you have not seen first. Then it shows the ones that still wait, in the order you saw them.
- A photo added while you go over those comes up after them.
- Under another status it goes to the next listed photo.
An answer waits for the photo to load, and one that fails to load is passed with Right.
- F shows one turn alone at full size, and 1 to 4 then change it in place.
- With a turned picture alone on screen, D does nothing until 1 shows the photo as it is.
- Z zooms, and so does the wheel. A drag or the arrow keys then move all the turns together.
- Right or **Next photo** records a pick you have not accepted yet, as Enter does, and goes on.
- With no such pick, Right goes on and records nothing. Under **Pending**, the photo you passed comes up again before the list ends.
- While a photo shows that a pick failed to save, Right passes it the same way. A pick you make then is recorded.
- Left or B goes to the photo before, and records nothing. Right then comes back the same way.

A photo you dismissed is still reached with Previous, and shows its answer.
To correct that answer, pick a picture, then press Right, **Next photo**, or Enter.
D and X replace it at once, and where it already matches they say so and change nothing.
A pick that matches the stored answer changes nothing either, and going on keeps the answer.
A pick you leave without recording is dropped.
With no pick, Enter changes nothing and says to pick a picture, and Right goes on.
**Remove answer**, beside the stored answer or queued turn, leaves the photo unanswered. It takes back a queued turn too, and has no key.
On a queued photo, Enter goes on and keeps the turn.
With the focus in **Find photos** or in a menu, no key answers the photo.
Right then stays on a photo with a pick you have not accepted, and says to click the picked picture first.
Where an answer cannot be saved, the view stays on its photo and names the failed one, with **Show that photo**.
The failed photo is also the first one offered after your next answer.
When you answer that photo again, accepting a turn goes on as usual.
Any other answer stays on screen until you press Right, and so does a turn that corrects a stored answer.
Right then goes to a photo that still waits, if there is one.
Where the photo was dismissed already with another answer, the page says which, and you can correct it from there.
Where a correction fails, the page names the photo and reads the list again.
Where the correction was refused, it then says that the new answer was not saved and the old one stands.
Where its answer was lost, it says only that it is not known to be saved.
Where the list shows it stored after all, the page shows it as saved.
When an apply or undo run changes the photo on screen, it stays there with its answers off until you press Right or Left.
Under **Pending**, the list ends only when no photo waits for an answer.
A photo whose accepted turn was dropped waits again, so it comes up as a passed one does.
Cards cannot be selected in this layout, and **Apply N accepted** stands in the answer bar.

### Turning Photos

The page asks which way up the photo should be, and **Keys** beside that question lists the shortcuts.
A slightly tilted photo is upright, so keep it as it is.
Pick the upright option on a card with the keys 2, 3, and 4 for a turn of 90, 180, and 270 degrees.
Key 1 picks the current picture.
A second mark, "Model says", shows the turn that the rotation model would make where it differs from the proposed one.
Accept then acts on the pick.
With a turn picked, Accept queues the turn for apply.
With the current picture picked, Keep as is dismisses the suspect at once, and D does the same.
Both say that the photo is already the right way up, and [The Decision Record][decision-record] keeps that answer.
With a turn picked or accepted, D records nothing.
**Can't tell**, or X, is for a photo with no clear way up, such as a floor or the sky.
The record keeps it as unclear, so it counts neither for nor against a detector.
X also works on a card with a queued turn, which shows no button for it, and takes the turn out of the queue.
Enter is Accept.
Queued turns are sent only when you apply.
The apply bar shows at the bottom once a card is selected or a turn is accepted.
**Apply N accepted** opens a confirmation over every accepted turn, with the number of photos, the mode, and a contact sheet.
It warns about photos that have other edits and about face detection running in Immich.
An accepted card also has **Apply** (apply this turn), which opens a compact confirmation for that one photo.
It shows the photo before and after the turn, the mode, and the same warnings.
Enter confirms it, and Esc cancels it and keeps the turn accepted.
Accepted turns are stored on the server, so they survive a reload, and another browser shows them once it reads the suspects.
A turn you picked but did not accept stays in the browser, so a reload drops it.
The tool drops an accepted turn once its photo is fixed, dismissed, or edited in Immich.
Where you did not do that yourself, the page says which photo lost its turn.
It does not say so where a run that the page named has turned the photo.
Where the page shows a run's progress, the results there tell of each photo instead.
An answer that was not stored, or is not known to be, stays listed until a later try saves it, or you close its message.

Space toggles the focused card's selection, so a second press deselects it.
Shift with the arrows or a click selects a range, and a click on a card's body toggles it.
**Select visible**, in the apply bar or under **Filters**, selects the shown cards that the grid has read.
Esc clears the selection.
**Apply N selected** opens the confirmation over the accepted turns on the selected cards only, and leaves selected cards with no accepted turn alone.

An apply or undo is a dry run, which sends nothing to Immich, in either of these cases:

- `dry_run` is true.
- The key lacks `asset.edit.get`, `asset.edit.create`, or `asset.edit.delete`.

A live apply or undo is refused on an Immich version outside the tested range, until you set `IMMICHMERGE_ALLOW_UNTESTED_VERSION=true`.
It is also refused where Immich does not report the key's permissions.
The confirmation names whichever applies.
An apply or undo also refuses a photo, with its reason shown, in these cases:

- `pending redraw`, while Immich has not yet drawn the photo's new preview.
- `detection pending`, while a detection request for it may still run, for up to an hour where the admin key cannot read queues.
- `partner fixed`, for an apply to a duplicate whose partner already has a fix.
- `not a suspect`, where the photo is no longer queued.
- `taken back`, where you un-accepted its turn, changed it, or dismissed the photo while the run was going.

The tool turns a photo only if its edits are still what the review showed, and it re-reads them afterwards to check the write.
Each change is recorded in the journal, and only one merge or orientation run is active at a time.

### Undo

A fixed photo's card offers Undo fix, which restores the edits it had before the fix.
It refuses a photo whose edits changed since, rather than overwriting them.
An edit you make later in Immich's own editor ends the fix, and the suspect shows as pending again.
On a library upgraded from Immich 3.x, undoing a fix or turning the photo again can crop a face wrong.
That is a face 3.x detected while the fix left the photo with an edit.
A face detected after a fix that left no edit is placed correctly.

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
The merge confirmation warns while Immich's queue status shows face detection running.
Where the admin key cannot read queues, it warns for an hour after the tool's last request instead.

### Where Face Crops Can Still Be Wrong

Immich 4.0 stores a detected face before the edits, so a crop follows the fix.
A face detected on Immich 3.x after a crop, rotate, or mirror edit keeps its edited-space box after an upgrade.
The crop places such a face by its stored image size, which is nearer the edited shape or the unedited shape.
The confirmation warns about a photo that holds an edit and faces.
Only an edit changed in Immich's own editor, and the cases below that the sizes cannot tell apart, go unwarned.
These cases still crop wrong:

- A face of that kind can be cropped wrong after the fix is undone, or the photo is turned again.
  That is one detected while the fix left the photo with an edit.
  Any face of that kind can also be cropped wrong after a fix.
  So can one detected on a square photo, or one with no stored image size.
  So can one detected after any edit list that leaves the photo's shape unchanged.
  That is a mirror alone, a half turn with or without mirrors, or a crop that keeps the shape.
  It is also a crop to the turned shape followed by a quarter turn.
  The tool cannot tell its space from the sizes alone.

## The Duplicates Page

The Duplicates page proposes pairs of photos that may be copies of one another, and records what you say of each.
It deletes and merges nothing, and it changes nothing in Immich, so dry run does not apply.
The answers are for measuring how well a computer can find copies.
They label pairs for `scripts/duplicate_bench.py`, which [OPERATIONS.md][operations] describes.

Press Find pairs to start a search.
It takes pairs from Immich's duplicate groups and from photos whose CLIP embeddings are close.
A search compares up to 2000 new pairs and queues up to 300 of them, and ends at whichever comes first.
It queues only some of the pairs that every engine plainly agrees on, so more of the queue is worth looking at.
So a search can leave out an edited copy that both its methods take for two different photos.
It needs the database, with the `smart_search` grant from step 1, and it needs no admin key or machine-learning service.
The search runs in the background, and each pair can be answered as soon as it is queued.
A full search can take about half an hour, and Stop search keeps what it has found.

The **Layout** switch shows **One at a time**, which is the default, or a **Grid** of cards, and the browser keeps the choice.
One at a time shows the two photos side by side with their sizes.
It does not show what the tool made of the pair until you have answered, so your answer is your own.
Under the pair the page counts the pairs you have answered and those left, a skip being an answer.
While a search runs, the total grows as pairs are queued.
[The Decision Record][decision-record] keeps each answer, a changed one beside the earlier one.

### How to Answer

- **Same** is one press of the shutter, whatever was done to the file later.
  That covers a change of color, brightness, or contrast, a filter, black and white, a crop, a resize, and a turn.
- **Different** is two presses of the shutter, however alike the photos look.
  Burst shots and exposure brackets are the usual cases.
- To tell them apart, zoom and compare small details, such as hands, eyes, hair, leaves, water, and people in the background.
  If all of them line up, it is the same shot.
  If one moved, or the angle shifted, it is not.
- **Skip** when you cannot tell.
  A still scene may show no movement between two shots, and a wrong answer does more harm than a skip.

### One Pair at a Time

| Key | Action |
| --- | --- |
| S | The same photo |
| D | Different photos |
| K | Skip the pair |
| B or Left | Go to the previous pair |
| Right | Go to the next pair without answering |
| Z | Zoom both photos, or fit them again |

![Two copies of a photo of deer on a track, side by side, one of them darker and cropped, waiting for an answer.][screenshot-duplicates]

The arrows at each side of the pair do the same as Left and Right.
A pair you pass this way stays waiting, and comes up again once no other pair waits.
The page lets you pass up to 199 pairs, and then asks for an answer or a skip.
The mouse wheel zooms and a drag moves both photos together.
While zoomed, the arrow keys move the photos instead.
Same and Different wait until both pictures have loaded.

After an answer the page shows the kind of pair and what each of the two comparison methods said.
A pair answered on a grid card shows them only once the grid's pairs are all answered.
You can go to an earlier pair and change its answer.
A changed Same or Different is kept, but the export leaves it out, since you had seen those results.

### The Grid

The grid is for the easy pairs, several on a screen.
Each card holds the two photos of a waiting pair, with **Same**, **Different**, and **Skip** under them.
**Card size** sets small, medium, or large cards, and large ones show one pair across on a 1280-pixel window.
No answer covers more than one pair.

| Key | Action |
| --- | --- |
| Arrows | Move to another card |
| S, D, K | Answer the focused card, then go to the next unanswered one |
| Z | Open the focused pair in One at a time |

A press on a photo opens its pair too, and **Back to the grid** or Esc returns to the card.
An answered card stays in its place with your answer.
Only in a full grid can another pair take its place.
That is the pair you were looking at in One at a time, or one that **Show that pair** brings back.
What the two methods said shows once all the pairs in the grid are answered, so that no result hints at another pair.
The same holds for a pair you open from a card.
You can change its answer there, with the same effect on the export.
**Show more pairs** takes the answered cards away and shows the next ones.
An answer that could not be saved, or is not known to be saved, is named, and its card stays unanswered.
A save that gets no reply in 15 seconds is named as not known to be saved, and the next answers go on.
So is one that a proxy between the page and the tool answers itself, and the HTTP status of its reply is named.
Press an answer again then, and note that a different one, a skip included, may leave the pair out of the export.

Export downloads the answered pairs as JSON Lines, one line per pair with the two asset ids and the kind.
Skipped and changed answers are not in it.

The Photo analysis row at the top of the page looks once at every photo's preview and stores small measurements of it.
Press Start photo analysis to run it in the background.
It changes nothing in Immich, and a later run does only new or changed photos, and tries again those that failed.
Nothing uses the measurements yet, and finding duplicates will.
It needs the database and the API key, and no admin key or machine-learning service.
With an admin key that has `queue.read`, it waits while Immich works on thumbnails, metadata, smart search, face detection, or duplicate detection.

## The Decision Record

The tool keeps a record of each decision about turning a photo, merging people, moving faces, or a duplicate pair.
A later detector or setting can then be measured against your answers.
It records each turn you accept or take back, each photo you dismiss, restore, or flag, and what each apply and undo came to.
It also records each person and face you merge, and each merge you undo, dry runs included.
A candidate you say is not the same person is recorded too, and so is taking that back.
So is each face you confirm as a person, each face you move, and each move you undo.
So is each answer on the Duplicates page, and each change of it.
Each record of a turn holds what was proposed at the time and the photo's edits.
It identifies the photo by its Immich id, its file's SHA-1, and its EXIF orientation and size.
Each record of a merge or a "not the same person" holds the two closest faces, how far apart they are, and their photos in the same way.
It also holds the nearest other named person's id, that person's nearest face with its photo in the same way, and the distance.
Those are stored whether or not a warning showed.
It also holds the face model where an admin key is set, and the distance cap the page had found them at.
Each record of a duplicate answer holds both photos' ids, SHA-1s, and sizes, and what the tool made of the pair.
It also says whether you had been shown that before you answered.
The record holds no names, no search text of your own, no file paths, and no pictures.
A photo of an external library has no SHA-1 in it.
The record stays in `state.db` in the config directory, is never changed, and is sent nowhere.
Decisions made before this record existed are taken in once, with what is known of them.

The record has limits for whoever measures a method against it.

- It covers only what the tool showed. A new detector's extra finds still need one answer each.
- You see the proposal before you decide about a turn or a merge, so accepting it is not a blind answer.
- A turn or merge made in Immich itself is not in it.
- Answers used to train or tune a method cannot also measure it, so keep the two apart.

A script reads it with `GET /api/decisions?after=0`, oldest first and up to 1,000 at a time with `limit`.
Ask again with `after` set to the last `id` you read until the list is empty.
The list and `newest` cover only the decisions of the user whose API key the tool holds.
Keep a separate `id` for each user whose key you give the tool, starting at 0.
Start again from 0 whenever `newest` is below the `id` you keep for that user.
That happens when `state.db` was replaced, and with a new key before Immich first answers.
After a new key you read the same records again under the same ids, so do not count an `id` twice.
A script's own decisions are recorded as `script`, unless it sends the header `ImmichMerge-Client: replay` when it repeats old ones.
Treat an export as private, since it says which photos your library holds.

### Export Your Answers

`GET /api/export` answers your stored answers and the whole decision record as one JSON file.
It also holds the photos, people, and faces that they are about.
Every named person with their faces is in it, and every edited photo outside the trash.
This command saves it to `immichmerge-export.json`, once the faces are loaded.

```shell
curl -fsS -o immichmerge-export.json http://127.0.0.1:8080/api/export
```

With [sign-in][sign-in] on, add `-H "x-api-key: $(cat admin_script_key)"`, where the file holds an admin's API key with `user.read`.
**The file holds the names of people and where their faces are, so keep it private.**
[Move Your Answers to Another Library][move-answers] repeats them there.

## Using It From a Script

A script can do what the pages do, over the same HTTP API.
**With [sign-in][sign-in] off, the API asks for nothing, so whoever can reach the tool's port can use it to change your library.**
Keep the port on loopback or behind your reverse proxy, as [Setup][setup] says, and run the script where it can reach it.
With sign-in on, every `/api` call of the script needs the `x-api-key` header of an admin's key, which the next section sets.

[`openapi.json`][openapi] describes every route a script may rely on, and a running tool serves the same document at `/openapi.json`.
`GET /api/status` answers its version as `api_version`, one whole number.
The number rises whenever a route, a field, or an accepted value of that document changes, so a script can check it and stop.
Every route that is not in the document belongs to the pages and can change at any time.
The image routes and the Duplicates page's routes are among those.

The commands below make one full pass: they turn sideways photos, then merge people into one person.
They need `bash`, `curl`, and `jq`.
Run them in one shell, in order.
The pass starts as a rehearsal, which changes nothing in Immich, and [Go Live][go-live] says how to run it for real.

### Set Up the Script

Turn off the tool's own scheduled scan first, so that only the script starts one.
Add `IMMICHMERGE_SCAN_INTERVAL=0` to the container's environment and start it again.

Then define what the later commands use.
Where sign-in is on, replace the `AUTH=()` line with `AUTH=(-H "x-api-key: $(cat admin_script_key)")`, where the file holds an admin's API key with `user.read`.
`start` starts a run, waits for its end, and leaves its id in `RUN`.
Where the tool refuses a run, `start` prints the reason and leaves `RUN` empty.

```shell
API="http://127.0.0.1:8080"
AUTH=()
get() { curl -sS --fail-with-body "${AUTH[@]}" "$API$1" "${@:2}"; }
send() { curl -sS --fail-with-body "${AUTH[@]}" -X "$1" -H "Content-Type: application/json" -d @- "$API$2" <<<"$3"; }
reason() { jq -c .detail <<<"$1" 2>/dev/null || echo "$1"; }
wait_until() {
  local answer met
  while true; do
    answer="$(get "$1")" || { echo "Reading $1 failed: $(reason "$answer")"; return 1; }
    met="$(jq "$2" <<<"$answer")" || return 1
    [ "$met" != "true" ] || return 0
    sleep 1
  done
}
start() {
  local answer
  RUN=""
  answer="$(send POST "$1" "$2")" || { echo "Not started: $(reason "$answer")"; return 1; }
  RUN="$(jq -r .run_id <<<"$answer")"
  wait_until "/api/merge/$RUN" '.state != "running"' || return 1
  get "/api/merge/$RUN" | jq '{run_id, kind, mode, outcome, error}'
}
```

Check the version the script was written for, then wait until the faces are loaded.
The first command also waits for a tool that is still starting.
The state ends as `ready`, and any other state has its reason in `error`.

```shell
get /api/status --retry 60 --retry-delay 1 --retry-all-errors | jq .api_version
wait_until /api/store '.state != "loading"' && get /api/store | jq '{state, error, faces, people}'
```

The scheduled scan is off when `interval_hours` is 0 and there is no next run.

```shell
get /api/orientation/schedule | jq '{interval_hours, next_run_at}'
```

Turn dry run on for the rehearsal.
The pages use the same setting, so this changes it for them too.
It also clears the run ids of an earlier pass, so that an undo never reaches back to it.
**Go on only if this prints `true`.**

```shell
apply="" merge=""
send PUT /api/settings '{"dry_run": true}' | jq '.dry_run // .detail'
```

A run whose `mode` is `dry_run` sent nothing to Immich, whatever its `outcome` is.

### Turn Photos

Run the automatic scan steps once and wait for them.
It takes the same steps as [Automatic Scans][automatic-scans], so it is skipped while Immich is busy, and `reason` then says so.

```shell
send POST /api/orientation/schedule/run '{}' | jq '.running // .detail'
wait_until /api/orientation/schedule '.running | not' &&
  get /api/orientation/schedule | jq '.last | {outcome, reason, steps}'
```

Read every page of the rotation model's proposals into a file.
A page that cannot be read leaves the file empty, so a part of the list never passes for all of it.

```shell
read_proposals() {
  local offset=0 page count
  : > proposals.jsonl
  while true; do
    page="$(get "/api/orientation/suspects?source=rotation&status=pending&limit=500&offset=$offset")" &&
      count="$(jq -e '.suspects | arrays | length' <<<"$page")" ||
      { echo "Reading the proposals failed: $(reason "$page")"; : > proposals.jsonl; return 1; }
    [ "$count" -gt 0 ] || break
    jq -c '.suspects[]' <<<"$page" >> proposals.jsonl
    offset=$((offset + count))
  done
  wc -l proposals.jsonl
}
read_proposals
```

Choose the turns to accept.
This takes the ones the model is at least 0.99 sure of, and leaves out every 180 degree turn.
On [one library][domain-rotation-test], about 95% of the proposals at 0.99 or above were right, and the 180 degree ones were mostly wrong.
It also leaves out a photo in a duplicate pair, and a proposal that may not match the photo's current edits.

```shell
jq -c 'select(.proposed_turn != null and .proposed_turn != 180 and .proposal_current and (.paired | not) and .confidence >= 0.99)
  | {asset_id, turn: .proposed_turn, edits_fingerprint}' proposals.jsonl > turns.jsonl
wc -l turns.jsonl
```

Look at the photos in `turns.jsonl` before you accept them, since some of the turns are wrong.
An undo reverses an apply.

Accept each turn.
A photo that already holds a turn accepted on the Orientation page is left out, so your own choice stays.
`accepted.jsonl` records the turns the script accepted, which tells them from yours, so keep it between passes.
A turn is refused when the photo's edits changed after they were read.

```shell
stored_turns() {
  get /api/orientation/turns > stored.json ||
    { echo "Reading the accepted turns failed: $(reason "$(cat stored.json)")"; return 1; }
  jq -c '.turns[] | {asset_id: .suspect.asset_id, turn, edits_fingerprint: .suspect.edits_fingerprint}' \
    stored.json > stored.jsonl
}
accept_turns() {
  local turn answer
  stored_turns || return 1
  touch accepted.jsonl
  jq -c --slurpfile stored stored.jsonl --slurpfile accepted accepted.jsonl '. as $turn
    | select(any($stored[]; .asset_id == $turn.asset_id and (IN($accepted[]) | not)) | not)' turns.jsonl > open.jsonl
  while read -r turn; do
    if answer="$(send POST /api/orientation/turns "$turn")"; then
      echo "$turn" >> accepted.jsonl
    else
      echo "Refused: $turn $(reason "$answer")"
    fi
  done < open.jsonl
}
accept_turns
```

Apply the turns that the script accepted and the tool still holds.
`apply` keeps the run's id for an undo.

```shell
apply_turns() {
  stored_turns || return 1
  jq -c --slurpfile stored stored.jsonl --slurpfile accepted accepted.jsonl \
    'select(IN($stored[]) and IN($accepted[]))' turns.jsonl > apply.jsonl
  start /api/orientation/apply "$(jq -cs '{items: .}' apply.jsonl)"
  [ -n "$RUN" ] || return 1
  apply="$RUN"
  get "/api/merge/$apply" | jq -c '.items[]? | {asset_id, turn, outcome, detail}'
}
apply_turns
```

### Merge People

Read the assignments again, so that the search sees what changed in Immich, and find the person to merge into by name.

```shell
send POST /api/refresh '{}' | jq -c '.state // .detail'
get /api/people -G --data-urlencode "q=<name>" -d limit=5 | jq -c '.people[]? | {id, name, face_count}'
```

List the people near that person, closest first.
Set `ANCHOR` to the id from the previous command.
The tool still lists a person you dismissed for the anchor, and names it under `dismissed`.

```shell
ANCHOR="<person id>"
if get "/api/candidates?anchor=$ANCHOR&cap=0.4" > candidates.json; then
  jq -c '[.dismissed[] | select(.kind == "person") | .id] as $dismissed | .candidates[] | select(.kind == "person")
    | {id, name, best_distance, co_occurrence, also_close_to: .also_close_to.name, dismissed: IN(.id; $dismissed[])}' candidates.json
else
  cat candidates.json
fi
```

Choose the people to merge, and look at the list this prints.
It takes the unnamed people within 0.3 that are never in one photo with the anchor, and leaves out the ones you dismissed.
It also leaves out the ones nearly as close to another named person, which `also_close_to` names.
A distance alone does not prove two people are the same, so check a new choice of numbers on the Workbench page first.

```shell
people="$(jq -c '[.dismissed[] | select(.kind == "person") | .id] as $dismissed | [.candidates[]
  | select(.kind == "person" and .name == null and .best_distance <= 0.3 and .co_occurrence == 0 and .also_close_to == null)
  | .id | select(IN($dismissed[]) | not)]' candidates.json)"
echo "$people"
```

Merge them.
`merge` keeps the run's id for an undo.

```shell
merge_people() {
  start /api/merge "$(jq -n --arg anchor "$ANCHOR" --argjson people "$people" \
    '{anchor_id: $anchor, person_ids: $people}')"
  [ -n "$RUN" ] && merge="$RUN"
}
merge_people
```

A run that ends as `partial`, `stopped`, or `failed` names what it did not do in `GET /api/merge/<run id>`.
Only one run is active at a time, and a second one is refused.

### Go Live

**From here on the commands change your library.**
Go on only after you have looked at what the rehearsal's runs would have done.
The next command turns dry run off, for the pages too.

```shell
send PUT /api/settings '{"dry_run": false}' | jq 'if has("dry_run") then .dry_run else .detail end'
```

It prints `false`.
Now apply the turns and merge the people of the rehearsal, and nothing else.
A turn you changed or took back on the Orientation page since is left out.
A person you dismissed since is still merged, so choose and rehearse again first.
The last command empties `people` once the merge has started, so a second paste starts no other merge.

```shell
apply_turns
send POST /api/refresh '{}' | jq -c '.state // .detail'
merge_people && people="[]"
```

Each run ends with the mode `live`.
A new scan or another choice is a new pass, and begins with a rehearsal.
Begin every new pass at the block in [Set Up the Script][set-up-script] that turns dry run on, even where it is on already.
That block also clears the run ids, so an undo in the new pass never takes back a run of this one.

### Undo a Run

An undo is a run of its own, and only a live run can be undone.
This undoes the last merge.

```shell
start "/api/merge/$merge/undo" '{}'
```

This undoes the turns of the last apply.
The tool always takes back a photo's latest turn, so a photo turned again since is left out.

```shell
get "/api/merge/$apply" | jq -r '.items[]? | .asset_id' |
  while read -r photo; do
    get "/api/orientation/changes?asset_id=$photo" |
      jq --argjson run "$apply" '.[] | select(.is_fix and .run_id == $run) | .asset_id'
  done | jq -cs '{asset_ids: .}' > undo.json
start /api/orientation/undo "$(cat undo.json)"
```

A photo is refused as `pending redraw` until Immich has drawn its new preview, so wait a moment after an apply before you undo it.

### Turn Dry Run Back On

The setting stays off for the pages and for every later script until you turn it on again.

```shell
send PUT /api/settings '{"dry_run": true}' | jq '.dry_run // .detail'
```

### Move Your Answers to Another Library

`scripts/replay.py` repeats the answers of one library in another, such as a new import of the same photos.
It needs [uv][uv-link] and a checkout of this repository at the release that the other library's tool runs.
Run it where it can reach that tool.

[Export your answers][export-answers] from the first library.
**The file holds the names of people and where their faces are, so keep it private.**
Then run a dry run against the tool of the other library.
It changes nothing, and prints the requests it would send and what has no match there.

```shell
uv run python scripts/replay.py --url http://127.0.0.1:8080 --export immichmerge-export.json
```

[Turn dry run off][turn-off-dry-run] in that tool, and add `--live` to send the requests.
It sends them through the same routes as the pages, so the merge reports and their undo work as for your own.
It goes on until nothing is left to send, and a second start picks up where the library is.
Stopping it does not stop a run that the tool has started.

```shell
uv run python scripts/replay.py --url http://127.0.0.1:8080 --export immichmerge-export.json --live --report unmatched.json
```

With [sign-in][sign-in] on, add `--api-key-file admin_script_key`, a file that holds an admin's API key with `user.read`.

Photos match by the SHA-1 of the original file, with the same orientation.
Where the files of the two libraries differ, such as after their tags were rewritten, give a key of your own to each file.
A key table is a CSV file of two columns with no header, the SHA-1 and the key.
`--export-keys` takes the table of the first library, and `--import-keys` the table of the other.
Give one key only to files that show the same picture, the same way up and uncropped.
Another size alone is fine.
A table replaces the SHA-1 for its whole library, so list every photo to match, the unchanged ones too.
A photo that a table does not list, or lists with an empty key, is listed as unmatched.
This table of two photos has made-up values.

```text
3f786850e387550fdab836ed7e6dc881de23001b,beach-001
89e6c98d92887913cadf06b2adb97f26cde4849b,beach-002
```

Some answers are not replayed, and `--report` lists them with the reason.

- Answers of the Duplicates page.
- Crops and mirrors, since only a turn can be asked for.
- A face that Immich has not detected in the other library.
- A person that has another name there.
- A person whose faces there all belong to nobody.
- One of two photos linked as a pair that were both turned. Clear the pair link in the Orientation tab and start the script again.

### Score the Tool Against Your Answers

`scripts/replay_score.py` grades what the tool proposes in one library against the answers you exported from another.
Run it as [Move Your Answers to Another Library][move-answers] runs `scripts/replay.py`.

```shell
uv run python scripts/replay_score.py --url http://127.0.0.1:8080 --export immichmerge-export.json --report score.json
```

It changes nothing.
It grades the candidates of each person that has a place there, and the turns that the Orientation tab's queue proposes.
It starts no scan, so scan first where you want the turns graded.
It prints counts, and the report lists each graded candidate by ids from your export, so keep it private too.

**`--live` is only for a fresh test library that you can throw away, since it names, merges, and dismisses there.**
It stops before any write where a person in that library has a name already.
So a run that was stopped halfway starts again on a fresh library.
It takes `--seeds`, a file with one face id of your export on each line, such as one face of each person.
It names a person for each of those faces, then accepts what your export confirms, round after round.
Turn dry run off in that tool first, and give the address of that tool, not of the one you use.

```shell
uv run python scripts/replay_score.py --url http://test-library.example:8080 --export immichmerge-export.json --live --seeds seeds.txt --report score.json
```

### Score the Rotation Model

`scripts/rotation_score.py` shows how the rotation model did against your answers.
Do these steps in order.

1. Start the rotation scan on the Orientation tab.
2. Answer the cards under the **Rotation model** source, one by one.
3. Press the source filter's name to clear it, and answer the remaining pending cards that show a turn.
   A photo that another source queued with a turn keeps that source, even where the model proposes a turn for it too.
4. [Export your answers][export-answers].
5. Run the script on that file.

The command needs [uv][uv-link] and a checkout of this repository, at the release of the tool that wrote the file.
Run it from that checkout, and give `--export` the path of your file.

```shell
uv run python scripts/rotation_score.py --export immichmerge-export.json
```

It reads only that file, and it prints totals only, with no id, name, or path of a photo.
The totals count the photos of your library, so put only their rates in a public place.
A turn that an earlier version accepted in bulk counts only once it is applied.

- **The sample** counts the photos the model judged, and those above its threshold.
  It says how many of its proposals have an answer to score, and why the others have none.
- **The rotation model** shows how many of its proposals were right, and the answered sideways photos it did not propose.
- **By proposed turn and confidence** shows the proposals and how many were right, for turns of 90, 180, and 270 degrees.
  Its rows start at the app's threshold, and go on at higher confidence cutoffs.

An answer exists mostly where something was proposed, so a sideways photo that nothing proposed is not counted as missed.
The totals are not final while a card still waits for an answer, or for its accepted turn to be applied.
The count of photos with no answer also holds photos that never got a card, so it need not reach 0.
The grid shows the surest cards first, so shares read before every card is answered can look better than the final ones.
[ARCHITECTURE.md][architecture-rotation-score] gives the rules for which answer counts.

## How This Project Is Built

ImmichMerge is built mostly by an AI coding agent, [Claude Code][claude-code-link], working under a human maintainer.
It is the maintainer's first project built this way, and this section says so plainly rather than leaving it to be guessed.

- **The maintainer writes the specification.** The problem, the requirements, the design decisions, and the [architecture document][architecture] come from the maintainer.
- **The agent writes most of the code, tests, and documentation.** It works from that specification and the rules in [AGENTS.md][agents].
- **The maintainer validates the result.** Each feature is tested by hand against a disposable copy of a real Immich library before it is trusted.
- **Automated gates check every change.** Linters, strict mypy, pyright, and TypeScript type checks, and tests run on every change, and an independent agent review runs before each pull request.
  GitHub Copilot also reviews the pull request that promotes `develop` to `main`.

The [domain knowledge][domain] document records what was researched, tested, and rejected, and why the tool works the way it does.

A change is not merged because an agent wrote it or because the gates pass.
It is merged once the maintainer has tested it and accepts it.

## Questions or Issues

Report a bug in [GitHub Issues][issues-link].
This repository takes bug reports only.
See [`CONTRIBUTING.md`][contributing] for what a report needs.
For this project, a report also needs:

- **Both versions.** The ImmichMerge version or image tag, and the Immich server version.
- **A source for any claim about Immich.** Name the Immich version and the source file or document it comes from.
- **Nothing from a real photo library.** Leave out people's names, photos, face crops, file paths, and album names.

## Contributing

Only a collaborator, or one of the repository's own bots, opens a pull request.
[CONTRIBUTING.md][contributing] says what a report and a pull request need, from a person or an AI agent.
[OPERATIONS.md][operations] "Local Verification" holds the checks to run before opening one.
Never test against a live Immich library, since the tool can merge people.

## 3rd Party Tools

The third-party tools, libraries, and actions this project depends on.

- [@vitejs/plugin-react][vitejs-plugin-react-link]: React plugin for Vite.
- [actionlint][actionlint-link]: GitHub Actions workflow linter.
- [Claude Code][claude-code-link]: AI coding agent that writes most of this project.
- [Codecov][codecov-link]: Coverage reporting service.
- [CodeRabbit][coderabbit-link]: AI code review service.
- [cspell][cspell-link]: Spell checker.
- [DefinitelyTyped][definitelytyped-link]: TypeScript type definitions for packages that ship none.
- [Docker][docker-link]: Container build and runtime platform.
- [editorconfig-checker][editorconfig-checker-link]: Line-ending and whitespace linter.
- [ESLint][eslint-link]: JavaScript and TypeScript linter, with [typescript-eslint][typescript-eslint-link] and the React Hooks plugin.
- [FastAPI][fastapi-link]: Web framework for the backend.
- [GitHub Actions][github-actions-link]: CI and automation runner.
- [GitHub Copilot][github-copilot-link]: AI coding assistant and code reviewer.
- [GitHub Dependabot][dependabot-link]: Dependency update bot.
- [globals][globals-link]: Lists of the global identifiers of JavaScript environments.
- [HTTPX][httpx-link]: HTTP client for the Immich API.
- [HTTPX2][httpx2-link]: HTTP client under the test client of the backend tests.
- [Immich][immich-link]: Self-hosted photo and video management platform.
- [jsdom][jsdom-link]: Browser environment for the frontend unit tests.
- [markdownlint-cli2][markdownlint-link]: Markdown linter.
- [mypy][mypy-link]: Static type checker for Python.
- [Nerdbank.GitVersioning][nbgv-link]: Version computation from git height.
- [NumPy][numpy-link]: Numerical computing library for Python.
- [ONNX Runtime][onnxruntime-link]: Inference engine for ONNX models.
- [OpenCV][opencv-link]: Computer vision library that matches details between two photos.
- [OpenVINO][openvino-link]: Inference toolkit for machine learning models.
- [Paths Filter][paths-filter-link]: GitHub action that filters jobs by changed paths.
- [Pillow][pillow-link]: Imaging library for Python.
- [Playwright][playwright-link]: Browser automation framework.
- [PostgreSQL][postgresql-link]: Immich's database, which the tool reads through a read-only role.
- [pre-commit][pre-commit-link]: Git hook manager.
- [psycopg][psycopg-link]: PostgreSQL driver.
- [Pydantic][pydantic-link]: Data validation library for Python.
- [pyright][pyright-link]: Static type checker for Python.
- [pytest][pytest-link]: Test framework for Python.
- [pytest-cov][pytest-cov-link]: Coverage plugin for pytest.
- [Qodo][qodo-link]: AI code review service.
- [React][react-link]: UI library for the frontend.
- [RightWayUp][rightwayup-link]: Ready-made rotation model by ORTUS AI, whose Fast file the image holds under the Apache 2.0 license.
- [ruff][ruff-link]: Python linter and formatter.
- [ShellCheck][shellcheck-link]: Shell script linter.
- [shfmt][shfmt-link]: Shell script formatter.
- [SQLite][sqlite-link]: Embedded relational database engine.
- [Tailwind CSS][tailwindcss-link]: Utility-first CSS framework for the frontend.
- [TanStack Virtual][tanstack-virtual-link]: Virtualized rendering for the long grids and lists.
- [Testing Library][testing-library-link]: Component test helpers for React.
- [TypeScript][typescript-link]: Typed language of the frontend.
- [uv][uv-link]: Python package and project manager.
- [Uvicorn][uvicorn-link]: ASGI server that runs the backend.
- [Valkey][valkey-link]: In-memory key-value data store.
- [Vite][vite-link]: Frontend build tool and development server.
- [Vitest][vitest-link]: Frontend unit test runner.

## License

Licensed under the [MIT License][license]\
![GitHub License][license-shield]

The Docker image also holds [OpenCV][opencv-link] as `opencv-python-headless`, under the Apache 2.0 license.
That package bundles FFmpeg libraries under the LGPL, and carries the license texts of what it bundles.

The image also holds the [RightWayUp][rightwayup-link] Fast rotation model, Copyright ORTUS AI SOFTWARE LIMITED, under the Apache 2.0 license.
Its `LICENSE` and `NOTICE` files sit beside it in `/app/models/rightwayup/`.

<!-- Sections -->

[automatic-scans]: #automatic-scans
[create-api-key]: #2-create-the-api-key
[create-database-role]: #1-create-the-read-only-database-role
[decision-record]: #the-decision-record
[detecting-faces-again]: #detecting-faces-again
[duplicates-page]: #the-duplicates-page
[export-answers]: #export-your-answers
[go-live]: #go-live
[how-to-answer]: #how-to-answer
[move-answers]: #move-your-answers-to-another-library
[orientation-tab]: #the-orientation-tab
[prepare-files]: #3-prepare-the-files
[requirements]: #requirements
[set-up-script]: #set-up-the-script
[setup]: #setup
[sign-in]: #sign-in
[start-it]: #4-start-it
[turn-off-dry-run]: #5-turn-off-dry-run
[turning-photos]: #turning-photos
[upgrading]: #upgrading-from-immichpeoplemerge
[upgrading-steps]: #upgrading

<!-- Images -->

[screenshot-duplicates]: ./docs/images/duplicates.webp
[screenshot-orientation]: ./docs/images/orientation.webp
[screenshot-pipeline]: ./docs/images/pipeline.webp
[screenshot-workbench]: ./docs/images/workbench.webp

<!-- Shields -->

[codecov-shield]: https://img.shields.io/codecov/c/github/ptr727/ImmichMerge?logo=codecov&label=Coverage
[docker-develop-version-shield]: https://img.shields.io/docker/v/ptr727/immichmerge/develop?label=Docker%20Develop&logo=docker&color=orange
[docker-latest-version-shield]: https://img.shields.io/docker/v/ptr727/immichmerge/latest?label=Docker%20Latest&logo=docker
[docker-status-shield]: https://img.shields.io/github/actions/workflow/status/ptr727/ImmichMerge/publish-release.yml?event=schedule&logo=github&label=Docker%20Build
[last-commit-shield]: https://img.shields.io/github/last-commit/ptr727/ImmichMerge?logo=github&label=Last%20Commit
[license-shield]: https://img.shields.io/github/license/ptr727/ImmichMerge?label=License
[pre-release-version-shield]: https://img.shields.io/github/v/release/ptr727/ImmichMerge?include_prereleases&filter=*-g*&label=GitHub%20Pre-Release&logo=github
[release-status-shield]: https://img.shields.io/github/actions/workflow/status/ptr727/ImmichMerge/publish-release.yml?event=schedule&logo=github&label=Releases%20Build
[release-version-shield]: https://img.shields.io/github/v/release/ptr727/ImmichMerge?logo=github&label=GitHub%20Release

<!-- Distribution -->

[actions-link]: https://github.com/ptr727/ImmichMerge/actions
[commits-link]: https://github.com/ptr727/ImmichMerge/commits/main
[docker-hub-link]: https://hub.docker.com/r/ptr727/immichmerge
[github-link]: https://github.com/ptr727/ImmichMerge
[issues-link]: https://github.com/ptr727/ImmichMerge/issues
[releases-link]: https://github.com/ptr727/ImmichMerge/releases

<!-- Repo -->

[agents]: ./AGENTS.md
[architecture]: ./ARCHITECTURE.md
[architecture-rotation-score]: ./ARCHITECTURE.md#scoring-the-rotation-model
[compose]: ./Docker/compose.yml
[contributing]: ./CONTRIBUTING.md
[domain]: ./DOMAIN.md
[domain-rotation-test]: ./DOMAIN.md#the-test-that-decided-to-replace-local-training
[history]: ./HISTORY.md
[license]: ./LICENSE
[openapi]: ./openapi.json
[operations]: ./OPERATIONS.md

<!-- External -->

[actionlint-link]: https://github.com/rhysd/actionlint
[claude-code-link]: https://claude.com/claude-code
[codecov-link]: https://about.codecov.io/
[coderabbit-link]: https://www.coderabbit.ai/
[cspell-link]: https://cspell.org
[definitelytyped-link]: https://github.com/DefinitelyTyped/DefinitelyTyped
[dependabot-link]: https://github.com/dependabot
[docker-link]: https://www.docker.com/
[editorconfig-checker-link]: https://github.com/editorconfig-checker/editorconfig-checker
[eslint-link]: https://eslint.org/
[fastapi-link]: https://fastapi.tiangolo.com/
[github-actions-link]: https://github.com/actions
[github-copilot-link]: https://github.com/features/copilot
[globals-link]: https://github.com/sindresorhus/globals
[httpx-link]: https://www.python-httpx.org/
[httpx2-link]: https://github.com/pydantic/httpx2
[immich-link]: https://immich.app
[jsdom-link]: https://github.com/jsdom/jsdom
[markdownlint-link]: https://github.com/DavidAnson/markdownlint-cli2
[mypy-link]: https://mypy-lang.org/
[nbgv-link]: https://github.com/dotnet/Nerdbank.GitVersioning
[numpy-link]: https://numpy.org/
[onnxruntime-link]: https://onnxruntime.ai/
[opencv-link]: https://github.com/opencv/opencv-python
[openvino-link]: https://github.com/openvinotoolkit/openvino
[paths-filter-link]: https://github.com/dorny/paths-filter
[pillow-link]: https://python-pillow.org/
[playwright-link]: https://playwright.dev/
[postgresql-link]: https://www.postgresql.org/
[pre-commit-link]: https://pre-commit.com/
[psycopg-link]: https://www.psycopg.org/
[pydantic-link]: https://docs.pydantic.dev/
[pyright-link]: https://github.com/microsoft/pyright
[pytest-cov-link]: https://github.com/pytest-dev/pytest-cov
[pytest-link]: https://docs.pytest.org/
[qodo-link]: https://www.qodo.ai/
[react-link]: https://react.dev/
[rightwayup-link]: https://huggingface.co/ortusai/rightwayup
[ruff-link]: https://docs.astral.sh/ruff/
[shellcheck-link]: https://www.shellcheck.net/
[shfmt-link]: https://github.com/mvdan/sh
[sqlite-link]: https://www.sqlite.org/
[tailwindcss-link]: https://tailwindcss.com/
[tanstack-virtual-link]: https://tanstack.com/virtual
[testing-library-link]: https://testing-library.com/
[typescript-eslint-link]: https://typescript-eslint.io/
[typescript-link]: https://www.typescriptlang.org/
[uv-link]: https://docs.astral.sh/uv/
[uvicorn-link]: https://www.uvicorn.org/
[valkey-link]: https://valkey.io/
[vite-link]: https://vite.dev/
[vitejs-plugin-react-link]: https://github.com/vitejs/vite-plugin-react
[vitest-link]: https://vitest.dev/
