# ImmichPeopleMerge

Find and merge similar people in Immich using face-embedding distance.

## Release History

- Version 0.2:
  - Supports Immich 4.0.0 only, and drops support for Immich 3.x.
  - Adds undo for a live merge: recreates each merged person with its fields and faces, and returns the merge's loose faces to unassigned.
    It needs the `person.create`, `person.update`, `face.update`, and `person.delete` permissions.
  - Reworks the Settings page into one searchable column with the write switch at the top, and applies edits as one previewed batch.
  - Edits the tool's own settings on the Settings page, and caps `merge_chunk_size` at 500.
  - Records every person field an undo needs in the merge journal. A merge run by an earlier release can be undone only in part.
  - Tested against Immich 4.0.0, on the PostgreSQL 19 and 14 images.
  - A later Immich version is refused for live changes until it is tested, or until you set `PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true`.
  - A deployment on Immich 3.x stays on the last 0.1 release.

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
