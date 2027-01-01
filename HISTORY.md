# ImmichMerge

Find and merge similar people in Immich using face-embedding distance.

## Release History

- Version 0.3:
  - Says a change is not known to be made when its answer is lost, or a proxy answers for the app.
  - Follows a run that did start although its answer was lost.
  - Keeps the Orientation filters in the page's address over a reload, and names each one that is on.
  - Lets you correct a dismissed photo's answer in One at a time, with a click or a key, and remove one with **Remove answer**.
  - Picks a picture and goes to the next photo on a double click, in One at a time.
  - Renames ImmichPeopleMerge to ImmichMerge. The Docker image is now `ptr727/immichmerge`, and the old image has been removed from Docker Hub.
  - Renames the `PEOPLEMERGE_` environment variables to `IMMICHMERGE_`. The old names no longer work.
  - Keeps your `settings.json` and the history in `state.db`. The first start updates the layout of `state.db` by itself.
  - Adds a Groups page that finds unnamed people who resemble each other, with no person chosen first.
  - Can name or hide the person a merge from the Groups page keeps, and undo reverses it.
  - Resumes an undo that was stopped, failed, or was cut off by a restart, where before it could not be run again.
  - Undoing a merge leaves a face, name, birth date, or hidden flag that a later merge put on the same person. Before, it reversed those too.
  - Undoing a merge returns what that merge took. A later merge holds a face only until it is undone. A person that a later merge took, or that Immich refused and you then merged by hand, is not created again. A person that Immich emptied but failed to delete gets its faces back.
  - Shows each scan as one row, with one Start or Stop button, a spinner, the time left, and how the last run ended.
  - Lays out the Orientation tab in order: finding photos, choosing what to review, the photos, and applying. One **Find photos** panel holds every scan, and **Filters** holds the rest.
  - Adds small, medium, and large cards to the Orientation grid.
  - Says on the Orientation tab when an accepted turn is dropped, and keeps a failed answer's message until it is saved or closed.
  - Stops D and X from restoring a dismissed photo in One at a time.
  - Marks the current picture on the Orientation tab. In One at a time, going on records a picked picture.
  - Adds a Duplicates page that records which proposed photo pairs are copies, and exports the answers. It changes nothing in Immich, and needs the `smart_search` grant.
  - A search on that page favors likely edited copies, and queues up to 300 pairs. The page counts the pairs answered and left, and arrows go to the previous and next pair.
  - Adds a grid layout to the Duplicates page, with several pairs on a screen, and says how to answer in its keys help.
  - Keeps the answers on that page in the order you pressed them, where a slow save could store an older one last.
  - Adds a photo analysis to the Duplicates page that stores small measurements of every photo in the background. Nothing uses them yet, and finding duplicates will.
  - Adds a rotation scan to the Orientation tab. A model in the image judges each photo without the admin key, smart search, or machine learning. `scripts/rotation_score.py` scores it against your answers.
  - Runs the rotation scan in the automatic scans in place of the CLIP scan, to the end of the library, and lists its proposals first.
  - Removes the CLIP scan, bulk accept, the compared filter, and `IMMICHMERGE_ML_URL`.
    The update removes the CLIP scan's cards that still wait for an answer, and keeps every answer you gave.
  - No longer reports a write as refused when Immich answers it with a server error, since the change may still have been applied.
  - Keeps the Orientation tab's accepted turns on the server, so a reload no longer drops them and another browser shows them.
  - Fixes the Orientation tab's automatic scans. Before, Immich refused their smart search on every run after the first one that finished it, and the CLIP scan that followed did not run.
  - Says in the header of an open page when the server was updated, with a **Reload** button.
  - Records each decision about turning a photo, merging people, dismissing a candidate, or a duplicate pair with what was proposed, and `GET /api/decisions` answers the record.
  - Adds `GET /api/export`, one JSON file of your stored answers and decision record with the photos, people, and faces they are about. `POST /api/replay/plan` answers the requests that repeat those answers in another library, and `scripts/replay.py` sends them. `scripts/replay_score.py` grades the tool's own proposals in another library against that export.
  - Adds a one-photo-at-a-time layout to the Orientation tab, which shows a photo large in its four turns.
    Under **Pending**, the list ends only when no photo waits, so a passed photo or a dropped turn comes up again.
  - Adds a **Can't tell** button, key X, to the Orientation tab for a photo with no clear way up.
  - Opens on a Pipeline page with a setup check, Immich's job queues, and each step's outstanding work. The workbench is at `#/workbench`. The Status page lists every setup item, and names the permissions the API key lacks.
  - Documents the HTTP API for scripts in `openapi.json`, with one full pass in the README. `GET /api/status` answers `api_version`, which rises when the API changes.
  - Adds a **This person's faces** view to the workbench. It ranks a person's faces by how unlike the rest each is, and stores the ones you confirm.
  - Moves wrong faces from that view to another person or to a new one, or returns them to unassigned, with undo. Undoing a merge leaves a face that a later move put on the same person.
  - Warns when a merge candidate is nearly as close to another named person, or closer. The card, the inspector, and the confirmation say so, and a filter chip shows only those candidates.
  - Refuses to start on a `state.db` that a newer version has changed, and names both versions. Before, it started and could lose changes without an error.
  - Adds **Grant missing permissions** to the Status page, which adds them to the API key with the key owner's Immich sign-in.
  - Adds an optional sign-in, `IMMICHMERGE_SIGN_IN`, that lets only an Immich admin use the tool. It is off by default.
  - Shows Pipeline, Status, and Settings in one centered column, with each value beside its label.
  - Makes no text smaller than 13 px, and fits the header on a phone.
  - Adds a **System** theme that follows the browser's light or dark preference, and an app icon and favicon.
  - Refuses to dismiss a photo on the Orientation tab that changed since its card showed it, and reads it again. A script's dismissal now names each photo's `edits_fingerprint`, in API version 24.
  - Tested against Immich 4.0.0 and 4.0.1, on the PostgreSQL 19 and 14 images.
  - Shows screenshots in the README, which a script makes from NASA photos on a disposable Immich.
  - Adds a **Getting started** guide under a button in the header, which opens by itself once on a tool nobody has used yet.

- Version 0.2:
  - Supports Immich 4.0.0 only, and drops support for Immich 3.x.
  - Adds undo for a live merge: recreates each merged person with its fields and faces, and returns the merge's loose faces to unassigned.
    It needs the `person.create`, `person.update`, `face.update`, and `person.delete` permissions.
  - Reworks the Settings page into one searchable column with the write switch at the top, and applies edits as one previewed batch.
  - Edits the tool's own settings on the Settings page.
  - Records every person field an undo needs in the merge journal. A merge run by an earlier release can be undone only in part.
  - Tested against Immich 4.0.0, on the PostgreSQL 19 and 14 images.
  - A later Immich version is refused for live changes until it is tested, or until you set `PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true`.

- Version 0.1:
  - First release.
  - Finds every person and loose face within a chosen distance of one person, using Immich's face embeddings.
  - Lets you check the candidates visually and merge them into the person in bulk, with dry run on by default.
  - Keeps a journal of every merge run.
  - Explains Immich's face recognition settings, and changes them only once you allow it.
  - Adds an Orientation tab that finds sideways and upside-down photos from duplicates, smart search, the CLIP detector, and the workbench.
    It runs the first three on a schedule.
  - Turns them with a rotate edit through Immich's edit API, with dry run on by default, and can undo a fix.
    It accepts the CLIP detector's proposed turns in bulk, down to a confidence you set.
  - Asks Immich to detect faces again on the photos it fixed, and only those.
  - Cuts face crops to follow the fix, with the known exceptions listed under The Orientation Tab in the README.
  - Tested against Immich 3.4.2, 3.4.3, and the release candidate 4.0.0-rc.3.
