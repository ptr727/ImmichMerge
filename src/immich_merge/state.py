"""SQLite state kept in the config directory."""

import json
import sqlite3
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from immich_merge import get_version
from immich_merge.fingerprint import edits_fingerprint

MIGRATIONS: list[str] = [
    """
    CREATE TABLE merge_journal (
        id INTEGER PRIMARY KEY,
        created_at TEXT,
        anchor_person_id TEXT,
        payload_json TEXT,
        outcome TEXT
    );
    CREATE TABLE immich_config_changes (
        id INTEGER PRIMARY KEY,
        created_at TEXT,
        path TEXT,
        before_json TEXT,
        after_json TEXT,
        outcome TEXT
    );
    CREATE TABLE settings_audit (
        id INTEGER PRIMARY KEY,
        created_at TEXT,
        before_json TEXT,
        after_json TEXT
    );
    """,
    """
    ALTER TABLE merge_journal ADD COLUMN mode TEXT;
    ALTER TABLE merge_journal ADD COLUMN finished_at TEXT;
    ALTER TABLE merge_journal ADD COLUMN results_json TEXT;
    """,
    # The Orientation tab's suspect queue, its edit change journal, and its face detection requests.
    # A run of any kind is a merge_journal row, and every row written before this migration is a merge.
    """
    ALTER TABLE merge_journal ADD COLUMN kind TEXT NOT NULL DEFAULT 'merge';
    CREATE TABLE orientation_suspects (
        asset_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        pair_asset_id TEXT,
        proposed_turn INTEGER CHECK (proposed_turn IN (90, 180, 270)),
        confidence REAL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'dismissed')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE asset_edit_changes (
        id INTEGER PRIMARY KEY,
        run_id INTEGER REFERENCES merge_journal (id),
        created_at TEXT,
        asset_id TEXT NOT NULL,
        mode TEXT,
        before_json TEXT,
        after_json TEXT,
        baseline_sha256 TEXT,
        ready_at TEXT,
        face_ids_json TEXT,
        outcome TEXT,
        detail TEXT,
        undo_of INTEGER REFERENCES asset_edit_changes (id)
    );
    CREATE INDEX asset_edit_changes_asset_id ON asset_edit_changes (asset_id, id);
    CREATE TABLE immich_job_requests (
        id INTEGER PRIMARY KEY,
        created_at TEXT,
        name TEXT,
        asset_ids_json TEXT,
        mode TEXT,
        immich_version TEXT,
        outcome TEXT,
        detail TEXT
    );
    """,
    """
    CREATE TABLE orientation_schedule (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        watermark TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE clip_classifiers (
        id INTEGER PRIMARY KEY,
        model_name TEXT NOT NULL,
        immich_version TEXT NOT NULL,
        dimension INTEGER NOT NULL,
        weights BLOB NOT NULL,
        reference_json TEXT NOT NULL,
        sample_count INTEGER NOT NULL,
        holdout_accuracy REAL NOT NULL,
        trained_at TEXT NOT NULL
    );
    CREATE INDEX clip_classifiers_key ON clip_classifiers (model_name, immich_version, id);
    CREATE TABLE clip_checks (
        asset_id TEXT NOT NULL,
        classifier_id INTEGER NOT NULL REFERENCES clip_classifiers (id),
        best_turn INTEGER NOT NULL CHECK (best_turn IN (0, 90, 180, 270)),
        confidence REAL,
        checked_at TEXT NOT NULL,
        PRIMARY KEY (asset_id, classifier_id)
    );
    """,
    # The edit fingerprint each proposed turn was computed against, which bulk accept compares with the live edits.
    # The CLIP scan scored only assets with no edits, so a turn it proposed earlier takes an empty list's fingerprint.
    """
    ALTER TABLE orientation_suspects ADD COLUMN proposal_fingerprint TEXT;
    UPDATE orientation_suspects
    SET proposal_fingerprint = '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945'
    WHERE source = 'clip' AND proposed_turn IS NOT NULL;
    """,
    """
    CREATE TABLE dismissals (
        id INTEGER PRIMARY KEY,
        created_at TEXT NOT NULL,
        anchor_person_id TEXT NOT NULL,
        candidate_kind TEXT NOT NULL CHECK (candidate_kind IN ('person', 'face')),
        candidate_id TEXT NOT NULL,
        UNIQUE (anchor_person_id, candidate_kind, candidate_id)
    );
    """,
    """
    CREATE TABLE duplicate_pairs (
        first TEXT NOT NULL,
        second TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('immich', 'clip')),
        clip_score REAL NOT NULL,
        first_width INTEGER NOT NULL,
        first_height INTEGER NOT NULL,
        second_width INTEGER NOT NULL,
        second_height INTEGER NOT NULL,
        verdicts_json TEXT NOT NULL,
        engine_key TEXT NOT NULL,
        scored_at TEXT NOT NULL,
        PRIMARY KEY (first, second),
        CHECK (first < second)
    );
    CREATE TABLE duplicate_answers (
        first TEXT NOT NULL,
        second TEXT NOT NULL,
        answer TEXT NOT NULL CHECK (answer IN ('same', 'different', 'skip')),
        answered_at TEXT NOT NULL,
        source TEXT NOT NULL,
        clip_score REAL NOT NULL,
        first_width INTEGER NOT NULL,
        first_height INTEGER NOT NULL,
        second_width INTEGER NOT NULL,
        second_height INTEGER NOT NULL,
        verdicts_json TEXT NOT NULL,
        engine_key TEXT NOT NULL,
        revised INTEGER NOT NULL DEFAULT 0 CHECK (revised IN (0, 1)),
        PRIMARY KEY (first, second),
        CHECK (first < second)
    );
    CREATE TABLE duplicate_seed (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        next_seed INTEGER NOT NULL
    );
    """,
    # An id is never given twice, so a later row is never taken for one that a read found stale.
    # The asset's uniqueness is an index of its own, since SQLite can replace an index but not a table's constraint.
    """
    CREATE TABLE accepted_turns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        asset_id TEXT NOT NULL,
        turn INTEGER NOT NULL CHECK (turn IN (90, 180, 270)),
        edits_fingerprint TEXT NOT NULL,
        bulk INTEGER NOT NULL CHECK (bulk IN (0, 1)),
        accepted_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX accepted_turns_asset ON accepted_turns (asset_id);
    CREATE INDEX dismissals_candidate ON dismissals (candidate_kind, candidate_id);
    """,
    """
    ALTER TABLE accepted_turns ADD COLUMN acceptances INTEGER NOT NULL DEFAULT 1;
    """,
    # The record of review decisions, which nothing updates or deletes (section 5, Decision Record).
    # `kind` and `action` have no CHECK, since SQLite cannot change one later, and Python's types limit them.
    # The turn decisions and turn outcomes made before this migration are taken in once, with null for what they lack.
    """
    CREATE TABLE decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        decided_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        action TEXT NOT NULL,
        client TEXT CHECK (client IN ('page', 'script', 'replay', 'journal')),
        bulk INTEGER CHECK (bulk IN (0, 1)),
        mode TEXT CHECK (mode IN ('live', 'dry_run')),
        run_id INTEGER REFERENCES merge_journal (id),
        app_version TEXT,
        detail_json TEXT NOT NULL CHECK (json_valid(detail_json))
    );
    ALTER TABLE orientation_suspects ADD COLUMN detector_json TEXT;
    UPDATE orientation_suspects SET detector_json = (
        SELECT json_object(
            'name', 'clip', 'classifier_id', c.id, 'model', c.model_name, 'version', c.immich_version,
            'holdout_accuracy', c.holdout_accuracy
        )
        FROM clip_checks k JOIN clip_classifiers c ON c.id = k.classifier_id
        WHERE k.asset_id = orientation_suspects.asset_id AND k.best_turn = orientation_suspects.proposed_turn
        ORDER BY k.checked_at DESC LIMIT 1
    ) WHERE source = 'clip' AND proposed_turn IS NOT NULL;
    -- Each run's payload is read once, since reading it for each of its changes grows with the square of its size.
    CREATE TEMP TABLE applied_items (run_id INTEGER, asset_id TEXT, turn INTEGER, PRIMARY KEY (run_id, asset_id));
    INSERT OR IGNORE INTO applied_items
    SELECT j.id, json_extract(i.value, '$.asset_id'), json_extract(i.value, '$.turn')
    FROM merge_journal j, json_each(j.payload_json, '$.items') i WHERE j.kind = 'apply';
    INSERT INTO decisions (decided_at, kind, action, client, bulk, mode, run_id, detail_json)
    SELECT decided_at, 'turn', action, 'journal', bulk, mode, run_id, detail FROM (
        SELECT c.created_at AS decided_at, 0 AS step, c.id AS place, 'accept' AS action, NULL AS bulk,
            NULL AS mode, NULL AS run_id,
            json_object(
                'asset_id', c.asset_id, 'sha1', NULL, 'exif_orientation', NULL, 'original_width', NULL,
                'original_height', NULL, 'turn', i.turn, 'edits', json(c.before_json),
                'proposed', json((
                    SELECT json_object(
                        'source', 'clip', 'turn', k.best_turn, 'confidence', k.confidence, 'edits_fingerprint', NULL,
                        'detector', json_object(
                            'name', 'clip', 'classifier_id', f.id, 'model', f.model_name, 'version', f.immich_version,
                            'holdout_accuracy', f.holdout_accuracy
                        )
                    )
                    FROM clip_checks k JOIN clip_classifiers f ON f.id = k.classifier_id
                    WHERE k.asset_id = c.asset_id AND k.best_turn <> 0 AND k.checked_at <= c.created_at
                        -- A change landed since the check had cleared its proposal.
                        AND NOT EXISTS (
                            SELECT 1 FROM asset_edit_changes p
                            WHERE p.asset_id = c.asset_id AND p.id < c.id AND p.mode = 'live'
                                AND p.outcome IN ('verified', 'unknown', 'interrupted') AND p.created_at >= k.checked_at
                        )
                    ORDER BY k.checked_at DESC LIMIT 1
                ))
            ) AS detail
        FROM asset_edit_changes c JOIN applied_items i ON i.run_id = c.run_id AND i.asset_id = c.asset_id
        WHERE c.mode = 'live' AND c.outcome IN ('verified', 'unknown', 'interrupted')
        UNION ALL
        SELECT c.created_at, 1, c.id, CASE WHEN c.undo_of IS NULL THEN 'applied' ELSE 'undone' END, NULL, c.mode,
            c.run_id,
            json_object(
                'asset_id', c.asset_id, 'change_id', c.id, 'undoes_change_id', c.undo_of,
                'before', json(c.before_json), 'after', json(c.after_json), 'outcome', c.outcome
            )
        FROM asset_edit_changes c WHERE c.outcome <> 'sent'
        UNION ALL
        SELECT a.accepted_at, 2, a.id, 'accept', a.bulk, NULL, NULL,
            json_object(
                'asset_id', a.asset_id, 'sha1', NULL, 'exif_orientation', NULL, 'original_width', NULL,
                'original_height', NULL, 'turn', a.turn, 'edits', NULL,
                'edits_fingerprint', a.edits_fingerprint, 'proposed',
                CASE WHEN s.proposed_turn IS NOT NULL THEN json_object(
                    'source', s.source, 'turn', s.proposed_turn, 'confidence', s.confidence,
                    'edits_fingerprint', s.proposal_fingerprint, 'detector', json(s.detector_json)
                ) END
            )
        FROM accepted_turns a JOIN orientation_suspects s ON s.asset_id = a.asset_id
        UNION ALL
        SELECT s.updated_at, 3, s.rowid, 'dismiss', NULL, NULL, NULL,
            json_object(
                'asset_id', s.asset_id, 'sha1', NULL, 'exif_orientation', NULL, 'original_width', NULL,
                'original_height', NULL, 'answer', NULL, 'edits', NULL, 'proposed',
                CASE WHEN s.proposed_turn IS NOT NULL THEN json_object(
                    'source', s.source, 'turn', s.proposed_turn, 'confidence', s.confidence,
                    'edits_fingerprint', s.proposal_fingerprint, 'detector', json(s.detector_json)
                ) END
            )
        FROM orientation_suspects s WHERE s.status = 'dismissed'
    ) ORDER BY decided_at, step, place;
    DROP TABLE applied_items;
    CREATE INDEX decisions_asset ON decisions (json_extract(detail_json, '$.asset_id'), id);
    """,
    # The people decisions made before this migration are taken in once, with null for what they lack.
    # Each payload is read into the temporary tables, since reading it for each item grows with the square of its size.
    """
    CREATE TEMP TABLE merge_runs AS
    SELECT id AS run_id,
        coalesce(json_array_length(payload_json, '$.people'), 0)
        + coalesce(json_array_length(payload_json, '$.faces'), 0)
        + coalesce(json_array_length(payload_json, '$.not_attempted'), 0) > 1 AS bulk
    FROM merge_journal WHERE kind = 'merge';
    CREATE TEMP TABLE merge_items (
        place INTEGER PRIMARY KEY, run_id INTEGER, candidate_kind TEXT, candidate_id TEXT, asset_id TEXT
    );
    INSERT INTO merge_items (run_id, candidate_kind, candidate_id, asset_id)
    SELECT j.id, 'person', json_extract(i.value, '$.id'), NULL
    FROM merge_journal j, json_each(j.payload_json, '$.people') i WHERE j.kind = 'merge';
    INSERT INTO merge_items (run_id, candidate_kind, candidate_id, asset_id)
    SELECT j.id, 'face', json_extract(i.value, '$.id'), json_extract(i.value, '$.asset_id')
    FROM merge_journal j, json_each(j.payload_json, '$.faces') i WHERE j.kind = 'merge';
    CREATE TEMP TABLE recreated_people (run_id INTEGER, new_id TEXT, old_id TEXT, PRIMARY KEY (run_id, new_id));
    INSERT OR IGNORE INTO recreated_people
    SELECT j.id, json_extract(i.value, '$.new_id'), json_extract(i.value, '$.old_id')
    FROM merge_journal j, json_each(j.results_json, '$.restored') i WHERE j.kind = 'merge_undo';
    CREATE TEMP TABLE not_landed (
        place INTEGER PRIMARY KEY, run_id INTEGER, id TEXT, kind TEXT, why TEXT, reason TEXT,
        UNIQUE (run_id, kind, id)
    );
    -- The rule of `_not_landed`: the first entry of an item stands, in this order.
    INSERT OR IGNORE INTO not_landed (run_id, id, kind, why, reason)
    SELECT b.run_id, coalesce(r.old_id, b.id), b.kind, b.why, b.reason FROM (
        SELECT j.id AS run_id, w.step AS step, i.key AS place, json_extract(i.value, '$.id') AS id,
            json_extract(i.value, '$.kind') AS kind,
            CASE WHEN w.why = 'failed' AND json_extract(i.value, '$.error') GLOB 'unverified*' THEN 'unverified'
                ELSE w.why END AS why,
            json_extract(i.value, '$.reason') AS reason
        FROM merge_journal j
        JOIN (
            SELECT 0 AS step, 'failed' AS why UNION ALL SELECT 1, 'not_attempted' UNION ALL SELECT 2, 'skipped'
            UNION ALL SELECT 3, 'in_flight' UNION ALL SELECT 4, 'unsent'
        ) w
        JOIN json_each(j.results_json, '$.' || w.why) i
        WHERE j.kind IN ('merge', 'merge_undo') AND j.outcome IS NOT NULL
            AND NOT (
                w.why = 'skipped'
                AND coalesce(json_extract(i.value, '$.reason'), '') IN ('not_merged', 'already_restored')
            )
        UNION ALL
        SELECT j.id, 5, i.key, i.value, 'face', 'held', NULL
        FROM merge_journal j, json_each(j.results_json, '$.holding.face_ids') i
        WHERE j.kind = 'merge_undo' AND j.outcome IS NOT NULL
            AND NOT coalesce(json_extract(j.results_json, '$.holding.deleted'), 0)
    ) b LEFT JOIN recreated_people r ON b.kind = 'person' AND r.run_id = b.run_id AND r.new_id = b.id
    WHERE b.kind IN ('person', 'face') ORDER BY b.run_id, b.step, b.place;
    INSERT INTO decisions (decided_at, kind, action, client, bulk, mode, run_id, detail_json)
    SELECT decided_at, 'person', action, client, bulk, mode, run_id, detail FROM (
        SELECT j.created_at AS decided_at, 0 AS step, i.place AS place, 'merge' AS action, 'journal' AS client,
            r.bulk AS bulk, j.mode AS mode, j.id AS run_id,
            CASE i.candidate_kind
                WHEN 'person' THEN json_object(
                    'anchor_id', j.anchor_person_id, 'candidate_kind', 'person', 'candidate_id', i.candidate_id,
                    'proposed', NULL
                )
                ELSE json_object(
                    'anchor_id', j.anchor_person_id, 'candidate_kind', 'face', 'candidate_id', i.candidate_id,
                    'candidate_asset_id', i.asset_id, 'proposed', NULL
                )
            END AS detail
        FROM merge_items i JOIN merge_runs r ON r.run_id = i.run_id JOIN merge_journal j ON j.id = i.run_id
        UNION ALL
        SELECT j.created_at, 1, j.id, 'undo_merge', 'journal', 0, j.mode, j.id,
            json_object('anchor_id', j.anchor_person_id, 'merge_id', json_extract(j.payload_json, '$.merge_id'))
        FROM merge_journal j WHERE j.kind = 'merge_undo'
        UNION ALL
        SELECT coalesce(j.finished_at, j.created_at), 2, j.id, 'ended', 'journal', NULL, j.mode, j.id,
            json_object(
                'run_kind', j.kind, 'outcome', j.outcome, 'not_landed', json((
                    SELECT json_group_array(
                        json_object('id', n.id, 'kind', n.kind, 'why', n.why, 'reason', n.reason)
                    )
                    FROM (SELECT id, kind, why, reason FROM not_landed WHERE run_id = j.id ORDER BY place) n
                ))
            )
        FROM merge_journal j WHERE j.kind IN ('merge', 'merge_undo') AND j.outcome IS NOT NULL
        UNION ALL
        SELECT d.created_at, 3, d.id, 'not_same', 'journal', 0, NULL, NULL,
            json_object(
                'anchor_id', d.anchor_person_id, 'candidate_kind', d.candidate_kind, 'candidate_id', d.candidate_id,
                'proposed', NULL
            )
        FROM dismissals d WHERE d.candidate_kind != 'person' OR NOT EXISTS (
            SELECT 1 FROM dismissals e
            WHERE e.anchor_person_id = d.candidate_id AND e.candidate_kind = 'person'
                AND e.candidate_id = d.anchor_person_id AND (e.created_at, e.id) < (d.created_at, d.id)
        )
    ) WHERE decided_at IS NOT NULL ORDER BY decided_at, step, place;
    DROP TABLE not_landed;
    DROP TABLE recreated_people;
    DROP TABLE merge_items;
    DROP TABLE merge_runs;
    CREATE INDEX decisions_candidate ON decisions (json_extract(detail_json, '$.candidate_id'), id)
    WHERE kind = 'person';
    """,
    # The duplicate answers made before this migration are taken in once, with no SHA-1.
    # Verdicts that are not JSON are kept as text, since a migration that fails keeps the tool from starting.
    """
    INSERT INTO decisions (decided_at, kind, action, client, bulk, detail_json)
    SELECT answered_at, 'duplicate', answer, 'journal', 0,
        json_object(
            'first', json_object('asset_id', first, 'sha1', NULL, 'width', first_width, 'height', first_height),
            'second', json_object('asset_id', second, 'sha1', NULL, 'width', second_width, 'height', second_height),
            'blind', json(CASE revised WHEN 0 THEN 'true' ELSE 'false' END),
            'proposed', json_object(
                'source', source, 'clip_score', clip_score, 'engine_key', engine_key,
                'verdicts', CASE WHEN json_valid(verdicts_json) THEN json(verdicts_json) ELSE verdicts_json END
            )
        )
    FROM duplicate_answers ORDER BY answered_at, first, second;
    """,
    """
    CREATE TABLE confirmations (
        person_id TEXT NOT NULL,
        face_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (person_id, face_id)
    );
    """,
    """
    -- Every user row takes an owner, and the rows made before this migration have none yet.
    -- A table whose key two users could share is rebuilt with the owner in that key.
    ALTER TABLE merge_journal ADD COLUMN owner_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE asset_edit_changes ADD COLUMN owner_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE immich_job_requests ADD COLUMN owner_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE decisions ADD COLUMN owner_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE clip_classifiers ADD COLUMN owner_id TEXT NOT NULL DEFAULT '';
    CREATE INDEX decisions_owner ON decisions (owner_id, id);

    CREATE TABLE new_orientation_suspects (
        owner_id TEXT NOT NULL,
        asset_id TEXT,
        source TEXT NOT NULL,
        pair_asset_id TEXT,
        proposed_turn INTEGER CHECK (proposed_turn IN (90, 180, 270)),
        confidence REAL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'dismissed')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        proposal_fingerprint TEXT,
        detector_json TEXT,
        PRIMARY KEY (owner_id, asset_id)
    );
    INSERT INTO new_orientation_suspects SELECT '', * FROM orientation_suspects;
    DROP TABLE orientation_suspects;
    ALTER TABLE new_orientation_suspects RENAME TO orientation_suspects;

    CREATE TABLE new_dismissals (
        owner_id TEXT NOT NULL,
        id INTEGER PRIMARY KEY,
        created_at TEXT NOT NULL,
        anchor_person_id TEXT NOT NULL,
        candidate_kind TEXT NOT NULL CHECK (candidate_kind IN ('person', 'face')),
        candidate_id TEXT NOT NULL,
        UNIQUE (owner_id, anchor_person_id, candidate_kind, candidate_id)
    );
    INSERT INTO new_dismissals SELECT '', * FROM dismissals;
    DROP TABLE dismissals;
    ALTER TABLE new_dismissals RENAME TO dismissals;
    CREATE INDEX dismissals_candidate ON dismissals (candidate_kind, candidate_id);

    CREATE TABLE new_confirmations (
        owner_id TEXT NOT NULL,
        person_id TEXT NOT NULL,
        face_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, person_id, face_id)
    );
    INSERT INTO new_confirmations SELECT '', * FROM confirmations;
    DROP TABLE confirmations;
    ALTER TABLE new_confirmations RENAME TO confirmations;

    CREATE TABLE new_duplicate_pairs (
        owner_id TEXT NOT NULL,
        first TEXT NOT NULL,
        second TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('immich', 'clip')),
        clip_score REAL NOT NULL,
        first_width INTEGER NOT NULL,
        first_height INTEGER NOT NULL,
        second_width INTEGER NOT NULL,
        second_height INTEGER NOT NULL,
        verdicts_json TEXT NOT NULL,
        engine_key TEXT NOT NULL,
        scored_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, first, second),
        CHECK (first < second)
    );
    INSERT INTO new_duplicate_pairs SELECT '', * FROM duplicate_pairs;
    DROP TABLE duplicate_pairs;
    ALTER TABLE new_duplicate_pairs RENAME TO duplicate_pairs;

    CREATE TABLE new_duplicate_answers (
        owner_id TEXT NOT NULL,
        first TEXT NOT NULL,
        second TEXT NOT NULL,
        answer TEXT NOT NULL CHECK (answer IN ('same', 'different', 'skip')),
        answered_at TEXT NOT NULL,
        source TEXT NOT NULL,
        clip_score REAL NOT NULL,
        first_width INTEGER NOT NULL,
        first_height INTEGER NOT NULL,
        second_width INTEGER NOT NULL,
        second_height INTEGER NOT NULL,
        verdicts_json TEXT NOT NULL,
        engine_key TEXT NOT NULL,
        revised INTEGER NOT NULL DEFAULT 0 CHECK (revised IN (0, 1)),
        PRIMARY KEY (owner_id, first, second),
        CHECK (first < second)
    );
    INSERT INTO new_duplicate_answers SELECT '', * FROM duplicate_answers;
    DROP TABLE duplicate_answers;
    ALTER TABLE new_duplicate_answers RENAME TO duplicate_answers;

    CREATE TABLE new_accepted_turns (
        owner_id TEXT NOT NULL,
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        asset_id TEXT NOT NULL,
        turn INTEGER NOT NULL CHECK (turn IN (90, 180, 270)),
        edits_fingerprint TEXT NOT NULL,
        bulk INTEGER NOT NULL CHECK (bulk IN (0, 1)),
        accepted_at TEXT NOT NULL,
        acceptances INTEGER NOT NULL DEFAULT 1
    );
    INSERT INTO new_accepted_turns SELECT '', * FROM accepted_turns;
    -- The counter moves with the table, since it can be past every id still stored.
    DELETE FROM sqlite_sequence WHERE name = 'new_accepted_turns';
    UPDATE sqlite_sequence SET name = 'new_accepted_turns' WHERE name = 'accepted_turns';
    DROP TABLE accepted_turns;
    ALTER TABLE new_accepted_turns RENAME TO accepted_turns;
    CREATE UNIQUE INDEX accepted_turns_asset ON accepted_turns (owner_id, asset_id);

    CREATE TABLE new_orientation_schedule (
        owner_id TEXT NOT NULL PRIMARY KEY,
        watermark TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    INSERT INTO new_orientation_schedule SELECT '', watermark, updated_at FROM orientation_schedule;
    DROP TABLE orientation_schedule;
    ALTER TABLE new_orientation_schedule RENAME TO orientation_schedule;

    CREATE TABLE new_duplicate_seed (
        owner_id TEXT NOT NULL PRIMARY KEY,
        next_seed INTEGER NOT NULL
    );
    INSERT INTO new_duplicate_seed SELECT '', next_seed FROM duplicate_seed;
    DROP TABLE duplicate_seed;
    ALTER TABLE new_duplicate_seed RENAME TO duplicate_seed;

    CREATE TABLE key_owners (
        key_sha256 TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        resolved_at TEXT NOT NULL
    );
    """,
    # A scan never confirms a checked photo again under the same classifier, so the newest check is taken in.
    # Each was made against no edits, as in migration 6.
    """
    CREATE TABLE turn_opinions (
        owner_id TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        detector TEXT NOT NULL,
        turn INTEGER NOT NULL CHECK (turn IN (0, 90, 180, 270)),
        confidence REAL,
        edits_fingerprint TEXT NOT NULL,
        detector_json TEXT NOT NULL,
        judged_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, asset_id, detector)
    );
    INSERT INTO turn_opinions
    SELECT owner_id, asset_id, 'clip', best_turn, confidence,
        '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945', detail, checked_at
    FROM (
        SELECT c.owner_id, k.asset_id, k.best_turn, k.confidence, k.checked_at,
            json_object(
                'name', 'clip', 'classifier_id', c.id, 'model', c.model_name, 'version', c.immich_version,
                'holdout_accuracy', c.holdout_accuracy, 'stage', 2
            ) AS detail,
            row_number() OVER (
                PARTITION BY c.owner_id, k.asset_id ORDER BY k.checked_at DESC, k.classifier_id DESC
            ) AS place
        FROM clip_checks k JOIN clip_classifiers c ON c.id = k.classifier_id
    )
    WHERE place = 1;
    """,
    """
    CREATE TABLE rotation_marks (
        owner_id TEXT NOT NULL PRIMARY KEY,
        revision TEXT NOT NULL,
        position REAL NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    """
    ALTER TABLE dismissals ADD COLUMN run_id INTEGER;
    """,
    """
    CREATE TABLE photo_features (
        owner_id TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        preview_version TEXT NOT NULL,
        features_version INTEGER NOT NULL,
        failure TEXT,
        analyzed_at TEXT NOT NULL,
        color BLOB,
        gray BLOB,
        PRIMARY KEY (owner_id, asset_id)
    );
    CREATE INDEX photo_features_versions
        ON photo_features (owner_id, asset_id, preview_version, features_version, failure);
    """,
    # The CLIP scan is removed, so a card it raised that still waits for an answer goes to the rotation scan.
    # A pair keeps its row under the duplicate scan, without the turn.
    # A row with an accepted turn, or with a change that may have landed, holds an answer or offers an undo.
    """
    CREATE TEMP TABLE unanswered_clip AS
    SELECT owner_id, asset_id FROM orientation_suspects
    WHERE source = 'clip' AND status = 'pending' AND proposed_turn IS NOT NULL;
    DELETE FROM unanswered_clip WHERE (owner_id, asset_id) IN (SELECT owner_id, asset_id FROM accepted_turns);
    DELETE FROM unanswered_clip WHERE (owner_id, asset_id) IN (
        SELECT owner_id, asset_id FROM asset_edit_changes
        WHERE mode = 'live' AND outcome IN ('sent', 'verified', 'unknown', 'interrupted')
    );
    UPDATE orientation_suspects SET source = 'duplicates', proposed_turn = NULL, confidence = NULL,
        proposal_fingerprint = NULL, detector_json = NULL
    WHERE (owner_id, asset_id) IN (SELECT owner_id, asset_id FROM unanswered_clip)
        AND (
            pair_asset_id IS NOT NULL OR (owner_id, asset_id) IN (
                SELECT owner_id, pair_asset_id FROM orientation_suspects WHERE pair_asset_id IS NOT NULL
            )
        );
    DELETE FROM orientation_suspects
    WHERE source = 'clip' AND (owner_id, asset_id) IN (SELECT owner_id, asset_id FROM unanswered_clip);
    DROP TABLE unanswered_clip;
    DELETE FROM turn_opinions WHERE detector = 'clip';
    DROP TABLE clip_checks;
    DROP TABLE clip_classifiers;
    """,
]

_OWNED_TABLES = (
    "merge_journal",
    "asset_edit_changes",
    "immich_job_requests",
    "decisions",
    "orientation_suspects",
    "dismissals",
    "confirmations",
    "duplicate_pairs",
    "duplicate_answers",
    "accepted_turns",
    "orientation_schedule",
    "duplicate_seed",
    "turn_opinions",
    "rotation_marks",
    "photo_features",
)
"""Every table whose rows belong to a user."""


UNCLAIMED = ""
"""The owner of the rows of the configured key whose user is not known yet."""


class UserState:
    """One user's rows of state.db: the config directory that holds them, and who the user is."""

    def __init__(self, config_dir: Path, owner: str | Callable[[], str]) -> None:
        self.config_dir = config_dir
        self._owner: Callable[[], str] = (lambda: owner) if isinstance(owner, str) else owner

    @property
    def owner_id(self) -> str:
        return self._owner()

    def fixed(self) -> UserState:
        """This user's handle for work of several reads and writes, which keeps the owner it has now.

        An unclaimed handle is answered as it is.
        Its rows move to their user at the first lookup, so work begun before that has to follow them.
        """
        owner = self.owner_id
        return self if owner == UNCLAIMED else UserState(self.config_dir, owner)


class NewerStateError(Exception):
    """A state.db that a newer version of the tool has migrated past the migrations this one knows."""


def _schema_version(conn: sqlite3.Connection) -> int:
    """The newest migration applied, 0 for a new file. It takes no write lock."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'schema_version'").fetchone() is None:
        return 0
    return int(conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0)


def open_state(config_dir: Path) -> sqlite3.Connection:
    """Open state.db and apply any migrations not yet recorded.

    Each migration and its version row are one transaction, which takes the write lock and then reads the version.
    Another process may have migrated while this one waited. Autocommit is on until the schema is current,
    since `executescript` then leaves an open transaction open. Closing on a failure rolls it back.
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config_dir / "state.db", autocommit=True)
    try:
        while _schema_version(conn) < len(MIGRATIONS):
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            current = _schema_version(conn)
            if current < len(MIGRATIONS):
                conn.executescript(MIGRATIONS[current])
                conn.execute("INSERT INTO schema_version (version) VALUES (?)", (current + 1,))
            conn.execute("COMMIT")
        conn.autocommit = sqlite3.LEGACY_TRANSACTION_CONTROL
    except BaseException:
        conn.close()
        raise
    return conn


def prepare_state(config_dir: Path) -> None:
    """Migrate state.db for this run, or raise NewerStateError and leave the file as it is.

    A newer schema can drop what this version writes without an error, so the server does not start on one.
    """
    with closing(open_state(config_dir)) as conn:
        found = _schema_version(conn)
    if found > len(MIGRATIONS):
        raise NewerStateError(
            f"{config_dir / 'state.db'} is at schema version {found}, written by a newer version of the tool, and "
            f"version {get_version()} reads up to {len(MIGRATIONS)}. Use a newer image, or restore the copy of "
            "state.db made before the upgrade."
        )


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def remembered_owner(config_dir: Path, key_sha256: str) -> str | None:
    """The user a key was last looked up as, or None. A missing state.db is left uncreated."""
    if not (config_dir / "state.db").exists():
        return None
    with closing(open_state(config_dir)) as conn:
        row = conn.execute("SELECT owner_id FROM key_owners WHERE key_sha256 = ?", (key_sha256,)).fetchone()
    return None if row is None else str(row[0])


def claim_rows(config_dir: Path, key_sha256: str, owner_id: str) -> None:
    """Remember the key's user and give every unclaimed row to that user, in one transaction.

    An unclaimed row replaces one the user already holds under the same key, since it is the newer one.
    """
    with _writing(config_dir) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO key_owners (key_sha256, owner_id, resolved_at) VALUES (?, ?, ?)",
            (key_sha256, owner_id, now()),
        )
        for table in _OWNED_TABLES:
            conn.execute(f"UPDATE OR REPLACE {table} SET owner_id = ? WHERE owner_id = ?", (owner_id, UNCLAIMED))


def record_settings_change(config_dir: Path, before: dict[str, Any], after: dict[str, Any]) -> None:
    """Append one tool settings change to settings_audit."""
    with closing(open_state(config_dir)) as conn, conn:
        conn.execute(
            "INSERT INTO settings_audit (created_at, before_json, after_json) VALUES (?, ?, ?)",
            (now(), json.dumps(before, sort_keys=True), json.dumps(after, sort_keys=True)),
        )


def record_config_change(config_dir: Path, path: str, before: object, after: object, outcome: str) -> int:
    """Append one Immich settings change to immich_config_changes and return its id."""
    with closing(open_state(config_dir)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO immich_config_changes (created_at, path, before_json, after_json, outcome) "
            "VALUES (?, ?, ?, ?, ?)",
            (now(), path, json.dumps(before), json.dumps(after), outcome),
        )
        return int(cursor.lastrowid or 0)


def config_changes(config_dir: Path, limit: int = 50) -> list[dict[str, Any]]:
    """Return the newest Immich settings changes, newest first."""
    with closing(open_state(config_dir)) as conn:
        rows = conn.execute(
            "SELECT id, created_at, path, before_json, after_json, outcome FROM immich_config_changes "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "id": row[0],
            "created_at": row[1],
            "path": row[2],
            "before": json.loads(row[3]),
            "after": json.loads(row[4]),
            "outcome": row[5],
        }
        for row in rows
    ]


def set_config_change_outcome(config_dir: Path, change_id: int, outcome: str) -> None:
    """Replace the outcome of a recorded Immich settings change."""
    with closing(open_state(config_dir)) as conn, conn:
        conn.execute("UPDATE immich_config_changes SET outcome = ? WHERE id = ?", (outcome, change_id))


MERGE_KIND = "merge"
"""The kind of a merge run, which migration 3 gives every row written before it."""
MERGE_UNDO_KIND = "merge_undo"
"""The kind of a run that undoes a merge. The kind `undo` is the Orientation tab's own."""
FACE_MOVE_KIND = "face_move"
"""The kind of a run that moves faces from one person to another."""
FACE_MOVE_UNDO_KIND = "face_move_undo"
"""The kind of a run that undoes a face move."""
PEOPLE_KINDS = (MERGE_KIND, MERGE_UNDO_KIND, FACE_MOVE_KIND, FACE_MOVE_UNDO_KIND)
"""The kinds of run whose end the decision record holds as a people outcome."""
NOT_MERGED = "not_merged"
"""The reason an undo skips a person or a face that the merge did not take."""
ALREADY_RESTORED = "already_restored"
"""The reason a resumed undo skips a person whom an earlier undo restored."""
NOT_MOVED = "not_moved"
"""The reason the undo of a move skips a face that the move did not take."""
MAYBE_RETURNED = "maybe_returned"
"""The reason an undo of a merge skips a face on the anchor that an earlier undo may have returned."""
NOTHING_LEFT_TO_UNDO = (NOT_MERGED, NOT_MOVED, ALREADY_RESTORED)
"""The reasons of a skip that leaves no decision undone, which the end of an undo does not list."""


def start_merge(
    user: UserState,
    anchor_id: str | None,
    payload: dict[str, Any],
    mode: str,
    results: dict[str, Any],
    kind: str = MERGE_KIND,
    decisions: Sequence[Decision] = (),
    unconfirmed: Sequence[str] = (),
    dismissed: Sequence[str] = (),
    released_run: int | None = None,
) -> tuple[int, str]:
    """Insert a journal row of a run of the kind with no outcome and return its id and creation time.

    A run of a kind with no anchor gives None.
    `decisions` are what the user decided by starting it, recorded in the same transaction with its mode and id.
    `unconfirmed` names faces whose stored confirmation as the anchor the same transaction deletes.
    `dismissed` names faces it dismisses for the anchor in this run's name, leaving a dismissal of the user's own.
    `released_run` is the run whose dismissals it deletes.
    """
    owner = user.owner_id
    created = now()
    with closing(open_state(user.config_dir)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO merge_journal "
            "(owner_id, created_at, anchor_person_id, payload_json, outcome, mode, results_json, kind) "
            "VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
            (owner, created, anchor_id, json.dumps(payload), mode, json.dumps(results), kind),
        )
        journal_id = int(cursor.lastrowid or 0)
        conn.executemany(
            f"DELETE FROM confirmations WHERE {_CONFIRMATION}", [(owner, anchor_id, face) for face in unconfirmed]
        )
        conn.executemany(
            "INSERT INTO dismissals (owner_id, created_at, anchor_person_id, candidate_kind, candidate_id, run_id) "
            "VALUES (?, ?, ?, 'face', ?, ?) "
            "ON CONFLICT (owner_id, anchor_person_id, candidate_kind, candidate_id) "
            "DO UPDATE SET created_at = excluded.created_at, run_id = excluded.run_id "
            "WHERE dismissals.run_id IS NOT NULL",
            [(owner, created, anchor_id, face, journal_id) for face in dismissed],
        )
        if released_run is not None:
            conn.execute("DELETE FROM dismissals WHERE owner_id = ? AND run_id = ?", (owner, released_run))
        record_decisions(
            conn, owner, [replace(decision, mode=mode, run_id=journal_id) for decision in decisions], created
        )
        return journal_id, created


def save_merge_results(user: UserState, journal_id: int, results: dict[str, Any]) -> None:
    """Replace a journal row's results, which record what has been sent so far."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.execute(
            "UPDATE merge_journal SET results_json = ? WHERE owner_id = ? AND id = ?",
            (json.dumps(results), owner, journal_id),
        )


def finish_merge(user: UserState, journal_id: int, outcome: str, results: dict[str, Any]) -> str:
    """Set a journal row's outcome and final results and return its finish time.

    The end of a merge or of its undo is recorded with it.
    """
    owner = user.owner_id
    finished = now()
    with _writing(user.config_dir) as conn:
        conn.execute(
            "UPDATE merge_journal SET outcome = ?, finished_at = ?, results_json = ? WHERE owner_id = ? AND id = ?",
            (outcome, finished, json.dumps(results), owner, journal_id),
        )
        row = conn.execute(
            "SELECT kind, mode FROM merge_journal WHERE owner_id = ? AND id = ?", (owner, journal_id)
        ).fetchone()
        if row is not None and row[0] in PEOPLE_KINDS:
            record_decisions(conn, owner, [_ended(journal_id, row[0], row[1], outcome, results)], finished)
    return finished


def _not_landed(results: dict[str, Any]) -> list[dict[str, str | None]]:
    """Each person and face that a finished run left undone or cannot tell about, once, with why.

    `reason` is the code the entry holds, or None, and never its error, whose text can hold a name.
    An item with nothing left to undo is not listed.
    A person an undo recreated is listed as the merged one.
    A face still on a run's holding person is `held`, unless the run knows that person is gone.
    Any other kind of entry is a step that decides nothing about who is who, and is left out.
    Migration 12 holds the same rule in SQL.
    """
    merged_as = {entry["new_id"]: entry["old_id"] for entry in results.get("restored", [])}
    holding: dict[str, Any] = results.get("holding") or {}
    held = [] if holding.get("deleted") else [{"id": face, "kind": "face"} for face in holding.get("face_ids", [])]
    buckets = {why: results.get(why, []) for why in ("failed", "not_attempted", "skipped", "in_flight", "unsent")}
    missed: dict[tuple[str, str], dict[str, str | None]] = {}
    for bucket, entries in {**buckets, "held": held}.items():
        for entry in entries:
            kind, reason = entry["kind"], entry.get("reason")
            if kind not in ("person", "face") or (bucket == "skipped" and reason in NOTHING_LEFT_TO_UNDO):
                continue
            item = merged_as.get(entry["id"], entry["id"]) if kind == "person" else entry["id"]
            why = "unverified" if bucket == "failed" and is_unverified(entry) else bucket
            missed.setdefault((kind, item), {"id": item, "kind": kind, "why": why, "reason": reason})
    return list(missed.values())


def _ended(journal_id: int, kind: str, mode: str | None, outcome: str, results: dict[str, Any]) -> Decision:
    """The record of what a merge or its undo came to, with each item it does not know to have landed, and why."""
    detail = {"run_kind": kind, "outcome": outcome, "not_landed": _not_landed(results)}
    return Decision("person", "ended", detail, mode=mode, run_id=journal_id)


def unsent_ids(
    payload: dict[str, Any],
    results: dict[str, Any],
    buckets: Sequence[str],
    extra: Collection[str] = (),
    *,
    person_faces: str | None = None,
    faces_key: str = "faces",
) -> list[dict[str, str]]:
    """The people and faces a journal payload lists that no results bucket and no extra id accounts for, in order.

    `person_faces` names the key of each person's own face ids, where the payload nests them.
    `faces_key` names the list of loose faces.
    """
    accounted = {entry["id"] for bucket in buckets for entry in results.get(bucket, [])} | set(extra)
    people: list[dict[str, Any]] = payload.get("people", [])
    items = [(person["id"], "person") for person in people]
    if person_faces is not None:
        items += [(face, "face") for person in people for face in person.get(person_faces, [])]
    items += [(face["id"], "face") for face in payload.get(faces_key, [])]
    return [{"id": item, "kind": kind} for item, kind in items if item not in accounted]


SweepHook = Callable[[sqlite3.Connection, str, int, dict[str, Any], dict[str, Any]], dict[str, Any]]
"""How the startup sweep closes an open row of one kind.

It is given the sweep's connection, the row's owner, id, payload, and results, and answers the results to store.
It runs in the sweep's transaction, so it may close rows of its own kind's tables there too.
"""


def sweep_move(
    _conn: sqlite3.Connection, _owner_id: str, _journal_id: int, payload: dict[str, Any], results: dict[str, Any]
) -> dict[str, Any]:
    """A row of a face move or of its undo keeps its `in_flight` ids and gains the faces never sent."""
    buckets = ("moved", "returned", "skipped", "failed", "not_attempted", "in_flight")
    return {**results, "unsent": unsent_ids(payload, results, buckets)}


def sweep_merge(
    _conn: sqlite3.Connection, _owner_id: str, _journal_id: int, payload: dict[str, Any], results: dict[str, Any]
) -> dict[str, Any]:
    """A merge row keeps its `in_flight` chunk, which may have reached Immich.

    It gains an `unsent` list of the payload's people and faces that were neither sent nor settled.
    A `pending` anchor update is settled too.
    It is `unverified` where the update was in flight, which may have reached Immich, and `not_attempted` otherwise.
    A dry run sends nothing, so its in-flight update settles as `would_send` instead.
    """
    buckets = ("merged", "failed", "not_attempted", "in_flight")
    swept = {**results, "unsent": unsent_ids(payload, results, buckets)}
    update: dict[str, Any] | None = results.get("anchor_update")
    if update is not None and update.get("status") == "pending":
        flying = any(item.get("kind") == "anchor" for item in results.get("in_flight", []))
        if flying and payload.get("mode") == "dry_run":
            status = "would_send"
        else:
            status = "unverified" if flying else "not_attempted"
        swept["anchor_update"] = {**update, "status": status}
    return swept


def interrupt_open_merges(config_dir: Path, sweeps: Mapping[str, SweepHook] | None = None) -> int:
    """Mark every journal row of any kind that never got an outcome as interrupted; return how many there were.

    `sweeps` maps a kind to the hook that amends its rows' results, and None maps merge alone to `sweep_merge`.
    A row of a kind with no hook keeps its results as they are.
    The end of a merge or of its undo is recorded with it.
    A missing state.db has nothing to sweep and is left uncreated.
    """
    if not (config_dir / "state.db").exists():
        return 0
    hooks: Mapping[str, SweepHook] = {MERGE_KIND: sweep_merge} if sweeps is None else sweeps
    with closing(open_state(config_dir)) as conn, conn:
        open_rows = conn.execute(
            "SELECT id, kind, mode, payload_json, results_json, owner_id FROM merge_journal WHERE outcome IS NULL"
        ).fetchall()
        finished = now()
        for journal_id, kind, mode, payload_json, results_json, owner in open_rows:
            results: dict[str, Any] = json.loads(results_json)
            hook = hooks.get(kind)
            if hook is not None:
                results = hook(conn, owner, journal_id, json.loads(payload_json), results)
            conn.execute(
                "UPDATE merge_journal SET outcome = 'interrupted', finished_at = ?, results_json = ? WHERE id = ?",
                (finished, json.dumps(results), journal_id),
            )
            if kind in PEOPLE_KINDS:
                record_decisions(conn, owner, [_ended(journal_id, kind, mode, "interrupted", results)], finished)
        return len(open_rows)


_MERGE_COLUMNS = "id, created_at, finished_at, anchor_person_id, mode, outcome, results_json, kind"


def _merge_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "journal_id": row[0],
        "created_at": row[1],
        "finished_at": row[2],
        "anchor_id": row[3],
        "mode": row[4],
        "outcome": row[5],
        "results": json.loads(row[6]),
        "kind": row[7],
    }


def list_merges(user: UserState, limit: int = 50, kind: str = MERGE_KIND) -> list[dict[str, Any]]:
    """Return the newest journal rows of one kind without their payload, newest first."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            f"SELECT {_MERGE_COLUMNS} FROM merge_journal WHERE owner_id = ? AND kind = ? ORDER BY id DESC LIMIT ?",
            (owner, kind, limit),
        ).fetchall()
    return [_merge_row(row) for row in rows]


def get_merge(user: UserState, journal_id: int) -> dict[str, Any] | None:
    """Return one journal row of any kind without its payload, or None."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            f"SELECT {_MERGE_COLUMNS} FROM merge_journal WHERE owner_id = ? AND id = ?", (owner, journal_id)
        ).fetchone()
    return None if row is None else _merge_row(row)


def get_merge_payload(user: UserState, journal_id: int) -> dict[str, Any] | None:
    """Return a journal row's payload, which holds what the run was confirmed with, or None for an absent row."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            "SELECT payload_json FROM merge_journal WHERE owner_id = ? AND id = ?", (owner, journal_id)
        ).fetchone()
    return None if row is None else cast("dict[str, Any]", json.loads(row[0]))


def payload_version(payload: dict[str, Any] | None) -> int:
    """The version of a journal payload, which one from before versions were recorded lacks as 1."""
    return 1 if payload is None else int(payload.get("payload_version", 1))


def is_unverified(entry: dict[str, Any]) -> bool:
    """Whether a failed entry's write may still have reached Immich, which its error says by starting `unverified`."""
    return str(entry.get("error", "")).startswith("unverified")


def undo_wrote(results: dict[str, Any]) -> bool:
    """Whether an undo run's results record a write that may have reached Immich.

    That is a restored person, a holding person, a face moved, anything in flight, or a write that failed unverified.
    It is also an anchor field that was restored, which an undo of a merge that moved nothing can still write.
    A run that wrote nothing, such as one stopped before its first write, left the merge as it was.
    """
    holding: dict[str, Any] = results.get("holding", {})
    done: dict[str, int] = results.get("done", {})
    unverified = any(is_unverified(entry) for entry in results.get("failed", []))
    anchor_restored = any(status == "restored" for status in results.get("anchor", {}).values())
    return bool(
        results.get("restored")
        or results.get("in_flight")
        or holding.get("id")
        or any(done.values())
        or unverified
        or anchor_restored
    )


REPEATABLE_KINDS = ("holding", "anchor", "feature_face")
"""The failed writes of an undo that a resume makes again: a holding person's delete, an anchor field, and a cover."""


def undo_ended(outcome: str | None, results: dict[str, Any]) -> bool:
    """Whether an undo run took every step and left no failed write that a resume makes again.

    A `partial` run took every step, so only what failed in it decides, and whether it left a face it cannot place.
    That is one skipped as `maybe_returned`, which may never have moved back.
    A stopped, failed, interrupted, or running one did not.
    """
    repeatable = any(entry.get("kind") in REPEATABLE_KINDS for entry in results.get("failed", []))
    doubted = any(entry.get("reason") == MAYBE_RETURNED for entry in results.get("skipped", []))
    return outcome in ("completed", "partial") and not repeatable and not doubted


@dataclass(frozen=True)
class UndoRow:
    """One live undo run of a merge, as its journal row holds it."""

    journal_id: int
    outcome: str | None
    payload: dict[str, Any]
    results: dict[str, Any]


def _live_undos(user: UserState, kind: str, key: str, run_id: int | None = None) -> list[UndoRow]:
    """Each live undo row of a kind whose payload names the run under `key`, oldest first.

    Every row of the kind is listed where no run is given.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT id, outcome, payload_json, results_json FROM merge_journal "
            "WHERE owner_id = ?4 AND kind = ?1 AND mode = 'live' "
            "AND (?2 IS NULL OR json_extract(payload_json, ?3) = ?2) ORDER BY id",
            (kind, run_id, f"$.{key}", owner),
        ).fetchall()
    return [UndoRow(row[0], row[1], json.loads(row[2]), json.loads(row[3])) for row in rows]


def undos_of_older_runs(user: UserState, run_id: int) -> tuple[list[UndoRow], list[UndoRow]]:
    """The live undo runs begun after a run, of runs before it: those of merges, then those of face moves."""
    merges, moves = (
        [row for row in _live_undos(user, kind, key) if row.journal_id > run_id and row.payload[key] < run_id]
        for kind, key in ((MERGE_UNDO_KIND, "merge_id"), (FACE_MOVE_UNDO_KIND, "move_id"))
    )
    return merges, moves


def _live_undos_by_merge(user: UserState) -> dict[int, list[UndoRow]]:
    """Every live undo row by the merge it names, each merge's oldest first, in one read of the journal."""
    found: dict[int, list[UndoRow]] = {}
    for row in _live_undos(user, MERGE_UNDO_KIND, "merge_id"):
        found.setdefault(row.payload["merge_id"], []).append(row)
    return found


def live_undo_rows(user: UserState, merge_id: int) -> list[UndoRow]:
    """The live undo runs of a merge that wrote something, oldest first.

    A dry run moved nothing, and a live run that wrote nothing left the merge as it was, so neither is listed.
    """
    return [row for row in _live_undos(user, MERGE_UNDO_KIND, "merge_id", merge_id) if undo_wrote(row.results)]


@dataclass(frozen=True)
class UndoState:
    """How far a merge is undone.

    `finished` is the live undo run that ended the undo, and `unfinished` the newest one that left it to resume.
    At most one of them is set, and neither is where no live undo wrote anything.
    """

    finished: int | None
    unfinished: int | None

    def as_json(self) -> dict[str, int | None]:
        """The fields a merge's state document carries."""
        return {"undo_run_id": self.finished, "unfinished_undo_id": self.unfinished}


def _undo_state_of(rows: Sequence[UndoRow]) -> UndoState:
    """How far a merge is undone, from its live undo runs in order.

    A run that ends the undo may itself write nothing, where an earlier one already did it all.
    """
    unfinished: int | None = None
    for row in rows:
        if undo_wrote(row.results):
            unfinished = row.journal_id
        if unfinished is not None and undo_ended(row.outcome, row.results):
            return UndoState(row.journal_id, None)
    return UndoState(None, unfinished)


def undo_state(user: UserState, merge_id: int) -> UndoState:
    """How far a merge is undone."""
    return _undo_state_of(_live_undos(user, MERGE_UNDO_KIND, "merge_id", merge_id))


def undo_created(user: UserState) -> frozenset[str]:
    """The id of every person that a live undo run of any merge restored, its holding persons included."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT results_json FROM merge_journal WHERE owner_id = ? AND kind = ? AND mode = 'live'",
            (owner, MERGE_UNDO_KIND),
        ).fetchall()
    created: set[str] = set()
    for (results_json,) in rows:
        results: dict[str, Any] = json.loads(results_json)
        created.update(entry["new_id"] for entry in results.get("restored", []))
        holding_id = results.get("holding", {}).get("id")
        if holding_id is not None:
            created.add(holding_id)
    return frozenset(created)


@dataclass(frozen=True)
class LaterMerge:
    """A live merge that ran after another one, into whichever person, and whether it has been undone since.

    `returned` holds the merged people that its own undo runs have restored so far.
    """

    journal_id: int
    anchor_id: str
    payload: dict[str, Any]
    results: dict[str, Any]
    undone: bool = False
    returned: frozenset[str] = frozenset()


def later_merges(user: UserState, merge_id: int, anchor_id: str) -> list[LaterMerge]:
    """Each live merge that ran after the given one, into any person, oldest first.

    `undone` and `returned` are read only for a merge into the same anchor, since no other can hold a claim there.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT id, anchor_person_id, payload_json, results_json FROM merge_journal "
            "WHERE owner_id = ? AND kind = ? AND mode = 'live' AND id > ? ORDER BY id",
            (owner, MERGE_KIND, merge_id),
        ).fetchall()
    undos = _live_undos_by_merge(user) if rows else {}
    later: list[LaterMerge] = []
    for journal_id, anchor, payload, results in rows:
        runs = undos.get(journal_id, []) if anchor == anchor_id else []
        returned = frozenset(entry["old_id"] for run in runs for entry in run.results.get("restored", []))
        undone = _undo_state_of(runs).finished is not None
        later.append(LaterMerge(journal_id, anchor, json.loads(payload), json.loads(results), undone, returned))
    return later


def move_undo_rows(user: UserState, move_id: int) -> list[UndoRow]:
    """The live undo runs of a face move, oldest first."""
    return _live_undos(user, FACE_MOVE_UNDO_KIND, "move_id", move_id)


def _live_move_results(user: UserState) -> list[tuple[int, dict[str, Any]]]:
    """The id and results of every live face move, oldest first."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT id, results_json FROM merge_journal WHERE owner_id = ? AND kind = ? AND mode = 'live' ORDER BY id",
            (owner, FACE_MOVE_KIND),
        ).fetchall()
    return [(row[0], json.loads(row[1])) for row in rows]


def holding_sources(user: UserState) -> dict[str, str]:
    """Every holding person that a live face move or merge undo recorded creating, with the person its faces left.

    Only another undo of the same merge takes one over, so each has one such person.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT json_extract(results_json, '$.holding.id'), anchor_person_id FROM merge_journal "
            "WHERE owner_id = ? AND kind IN (?, ?) AND mode = 'live'",
            (owner, FACE_MOVE_KIND, MERGE_UNDO_KIND),
        ).fetchall()
    return {str(holding_id): str(person_id) for holding_id, person_id in rows if holding_id is not None}


def holding_ids(user: UserState) -> frozenset[str]:
    """The id of every holding person that a live face move or merge undo recorded creating."""
    return frozenset(holding_sources(user))


def returned_faces(rows: Sequence[UndoRow]) -> frozenset[str]:
    """The faces that the undo runs of a move returned, or found back where the move took them from."""
    found: set[str] = set()
    for row in rows:
        found.update(entry["id"] for entry in row.results.get("returned", []))
        found.update(row.results.get("returned_before", []))
    return frozenset(found)


def move_undo_wrote(results: dict[str, Any]) -> bool:
    """Whether an undo of a move records a write that may have reached Immich."""
    return bool(
        results.get("returned")
        or results.get("in_flight")
        or results.get("cover") == "restored"
        or any(is_unverified(entry) for entry in results.get("failed", []))
    )


def move_undo_state(user: UserState, move_id: int) -> UndoState:
    """How far a face move is undone.

    A run ends the undo where it took every step, left no face the move took unreturned, and failed on no cover.
    A face it skipped may be free again once a later run is undone, so such a run does not end it.
    """
    unfinished: int | None = None
    for row in move_undo_rows(user, move_id):
        done = row.outcome in ("completed", "partial") and row.results.get("cover") != "failed"
        if done and row.results.get("remaining") == 0:
            return UndoState(row.journal_id, None)
        if move_undo_wrote(row.results):
            unfinished = row.journal_id
    return UndoState(None, unfinished)


def move_faces(results: dict[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    """The faces a move's results record as moved, and those a write of it may have moved."""
    moved = frozenset(entry["id"] for entry in results.get("moved", []))
    uncertain = [*results.get("in_flight", []), *filter(is_unverified, results.get("failed", []))]
    return moved, frozenset(entry["id"] for entry in uncertain if entry["kind"] == "face")


@dataclass(frozen=True)
class LaterMove:
    """A live face move that ran after some run.

    `returned` holds the faces its own undo runs have returned, which it claims no longer.
    """

    journal_id: int
    target_id: str | None
    results: dict[str, Any]
    returned: frozenset[str] = frozenset()


def later_moves(user: UserState, run_id: int) -> list[LaterMove]:
    """Each live face move that ran after the given run, oldest first."""
    later: list[LaterMove] = []
    for journal_id, results in _live_move_results(user):
        if journal_id > run_id:
            returned = returned_faces(move_undo_rows(user, journal_id))
            later.append(LaterMove(journal_id, results.get("target_id"), results, returned))
    return later


def move_created(user: UserState) -> frozenset[str]:
    """The id of every person that a live face move created."""
    moves = _live_move_results(user)
    return frozenset(results["target_id"] for _, results in moves if results.get("target_created"))


def person_summary(person_id: str, name: str | None, feature_face_id: str | None) -> dict[str, Any]:
    """The name and feature face of one person in a run; a blank name is None."""
    return {"id": person_id, "name": name or None, "feature_face_id": feature_face_id}


def payload_people(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The name and feature face id each person had when the run was confirmed, from a journal payload.

    An absent payload, or one with no people list, answers an empty list.
    """
    people: list[dict[str, Any]] = [] if payload is None else payload.get("people", [])
    return [person_summary(person["id"], person["name"], person["feature_face_id"]) for person in people]


Client = Literal["page", "script", "replay"]
"""Who sends a deciding request. The record also holds `journal`, for what a migration took in."""

DismissAnswer = Literal["upright", "unclear"]
"""What a dismissal says of the photo: that it is already the right way up, or that it has no clear way up."""

DuplicateChoice = Literal["same", "different", "skip"]
"""The user's answer on a pair of photos."""

DecisionKind = Literal["turn", "person", "duplicate"]
DecisionAction = Literal[
    "accept",
    "take_back",
    "dismiss",
    "restore",
    "flag",
    "applied",
    "undone",
    "merge",
    "not_same",
    "undo_merge",
    "move",
    "undo_move",
    "unassign",
    "ended",
    "same",
    "different",
    "skip",
    "confirm",
    "unconfirm",
]


@dataclass(frozen=True)
class Photo:
    """What identifies a photo's original file in the record of a decision, each None where Immich has no value.

    `sha1` is the file's SHA-1 in lowercase hex. The size is the original's, before its EXIF orientation.
    """

    sha1: str | None = None
    exif_orientation: int | None = None
    original_width: int | None = None
    original_height: int | None = None


@dataclass(frozen=True)
class Seen:
    """A photo as it was read just before a decision about it: its identity, and the edits it had."""

    photo: Photo = Photo()
    edits: list[dict[str, Any]] | None = None
    edits_fingerprint: str | None = None


@dataclass(frozen=True)
class Decision:
    """One record to add: a user's decision, or with no client its outcome for one photo or one run."""

    kind: DecisionKind
    action: DecisionAction
    detail: Mapping[str, Any]
    client: Client | None = None
    bulk: bool | None = None
    mode: str | None = None
    run_id: int | None = None


def record_decisions(
    conn: sqlite3.Connection, owner_id: str, decisions: Sequence[Decision], at: str | None = None
) -> None:
    """Add each decision to the record, in the caller's write transaction, so neither exists without the other.

    `at` is the time the caller stored for the same event, so that both hold one time. None reads the clock.
    """
    stamp = now() if at is None else at
    version = get_version()
    conn.executemany(
        "INSERT INTO decisions "
        "(owner_id, decided_at, kind, action, client, bulk, mode, run_id, app_version, detail_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (owner_id, stamp, d.kind, d.action, d.client, d.bulk, d.mode, d.run_id, version, json.dumps(d.detail))
            for d in decisions
        ],
    )


def list_decisions(user: UserState, after: int, limit: int) -> tuple[list[dict[str, Any]], int]:
    """Up to `limit` records with an id above `after`, oldest first, and the newest id of all, 0 for an empty record.

    A negative `limit` gives every one of them.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT id, decided_at, kind, action, client, bulk, mode, run_id, app_version, detail_json "
            "FROM decisions WHERE owner_id = ? AND id > ? ORDER BY id LIMIT ?",
            (owner, after, limit),
        ).fetchall()
        newest = conn.execute("SELECT coalesce(max(id), 0) FROM decisions WHERE owner_id = ?", (owner,)).fetchone()
        conn.execute("COMMIT")
    found = [
        {
            "id": row[0],
            "decided_at": row[1],
            "kind": row[2],
            "action": row[3],
            "client": row[4],
            "bulk": None if row[5] is None else bool(row[5]),
            "mode": row[6],
            "run_id": row[7],
            "app_version": row[8],
            "detail": json.loads(row[9]),
        }
        for row in rows
    ]
    return found, int(newest[0])


@contextmanager
def _writing(config_dir: Path) -> Generator[sqlite3.Connection]:
    """A connection in one write transaction from its first read, so a record holds what the write replaced."""
    with closing(open_state(config_dir)) as conn:
        _begin(conn)
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


LANDED_OUTCOMES = ("verified", "unknown", "interrupted")


@dataclass(frozen=True)
class Suspect:
    """One stored row of the Orientation tab's queue.

    `proposal_fingerprint` is the fingerprint of the edits its proposed turn was computed against.
    It is None where the row has no proposed turn, or one whose source does not record the edits.
    `detector_json` says which detector the row's source and turn came from, None where that was not recorded.
    """

    asset_id: str
    source: str
    pair_asset_id: str | None
    proposed_turn: int | None
    confidence: float | None
    status: str
    created_at: str
    updated_at: str
    proposal_fingerprint: str | None = None
    detector_json: str | None = None


@dataclass(frozen=True)
class Proposal:
    """What a source would add for one asset: its source, and an optional pair link, turn, and confidence.

    `edits_fingerprint` is that of the asset's edits, as they were for the picture a picture detector judged.
    The CLIP and rotation scans give one, and bulk accept takes only the CLIP scan's proposals.
    So an edit made after that read leaves the fingerprint behind rather than matching a turn it does not fit.
    `detector` names what proposed it, stored with the row, since retraining deletes a classifier.
    """

    asset_id: str
    source: str
    pair_asset_id: str | None = None
    proposed_turn: int | None = None
    confidence: float | None = None
    edits_fingerprint: str | None = None
    detector: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Opinion:
    """What one picture detector says of one photo: the turn that makes it upright, 0 where it already is.

    `detector` is its name, and `edits_fingerprint` that of the edits the photo had in the picture it judged.
    `detail` names what judged it, as a proposal's `detector` does.
    The CLIP scan adds the `stage` that did.
    The rotation scan adds the photo's `position` in its order and whether the turn was `above_threshold`.
    """

    asset_id: str
    detector: str
    turn: int
    confidence: float | None
    edits_fingerprint: str
    detail: Mapping[str, Any]


@dataclass(frozen=True)
class ChangeMark:
    """The edit change journal as a source saw it before its first read.

    `last_id` is the newest change's id, 0 for none.
    `in_flight` holds each asset with a change still `sent`, whose write may land at any moment.
    """

    last_id: int
    in_flight: frozenset[str]


@dataclass
class AddCounts:
    """What a source did to the queue: rows added, rows changed, and rows it left as they were."""

    added: int = 0
    updated: int = 0
    kept: int = 0


_SUSPECT_COLUMNS = (
    "asset_id, source, pair_asset_id, proposed_turn, confidence, status, created_at, updated_at, "
    "proposal_fingerprint, detector_json"
)


def suspects(user: UserState) -> list[Suspect]:
    """Every row of the queue, oldest first."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            f"SELECT {_SUSPECT_COLUMNS} FROM orientation_suspects WHERE owner_id = ? ORDER BY created_at, asset_id",
            (owner,),
        ).fetchall()
    return [Suspect(*row) for row in rows]


def pair_rows(user: UserState, asset_id: str) -> list[Suspect]:
    """The asset's queue row, if any, and each row that names it as its pair, which `pair_partners` reads."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            f"SELECT {_SUSPECT_COLUMNS} FROM orientation_suspects "
            "WHERE owner_id = ? AND (asset_id = ? OR pair_asset_id = ?)",
            (owner, asset_id, asset_id),
        ).fetchall()
    return [Suspect(*row) for row in rows]


def is_queued(user: UserState, asset_id: str) -> bool:
    """Whether the queue holds a row for the asset, whatever its status."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            "SELECT 1 FROM orientation_suspects WHERE owner_id = ? AND asset_id = ?", (owner, asset_id)
        ).fetchone()
    return row is not None


def schedule_watermark(user: UserState) -> str | None:
    """The newest asset creation time the scheduled scans have covered, or None before the first finished tick."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute("SELECT watermark FROM orientation_schedule WHERE owner_id = ?", (owner,)).fetchone()
    return None if row is None else str(row[0])


def set_schedule_watermark(user: UserState, watermark: str) -> None:
    """Store the scheduled scans' watermark, replacing the one before it."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.execute(
            "INSERT INTO orientation_schedule (owner_id, watermark, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (owner_id) DO UPDATE SET watermark = excluded.watermark, updated_at = excluded.updated_at",
            (owner, watermark, now()),
        )


def change_mark(user: UserState) -> ChangeMark:
    """The edit change journal's mark, taken before a source or a status change reads anything.

    Both reads run in one read transaction, so a change that finishes between them cannot slip past the mark.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN")
        last = conn.execute(
            "SELECT coalesce(max(id), 0) FROM asset_edit_changes WHERE owner_id = ?", (owner,)
        ).fetchone()
        sent = conn.execute(
            "SELECT DISTINCT asset_id FROM asset_edit_changes WHERE owner_id = ? AND outcome = 'sent'", (owner,)
        ).fetchall()
        conn.execute("COMMIT")
    return ChangeMark(int(last[0]), frozenset(str(row[0]) for row in sent))


def _changed_since(conn: sqlite3.Connection, owner_id: str, mark: ChangeMark) -> set[str]:
    """The assets a change journaled after the mark is for, or one in flight at the mark, a dry run's aside."""
    rows = conn.execute(
        "SELECT DISTINCT asset_id FROM asset_edit_changes "
        "WHERE owner_id = ? AND id > ? AND coalesce(outcome, '') <> 'simulated'",
        (owner_id, mark.last_id),
    ).fetchall()
    return {str(row[0]) for row in rows} | mark.in_flight


def _begin(conn: sqlite3.Connection) -> None:
    """Start a write transaction at once, so no apply can journal a change between its reads and its writes."""
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")


def add_suspects(user: UserState, proposals: list[Proposal], fixed: set[str], mark: ChangeMark) -> AddCounts:
    """Add a source's proposals to the queue, in one transaction, by the queue's rules (section 14, Suspects).

    A row that is `dismissed` is kept as it is, and so is one whose asset is in `fixed`.
    So is one whose asset a change journaled since `mark` is for.
    That closes the gap between the source's read of the asset's edits and this write.
    A `pending` row takes a proposed turn, its confidence, and its edit fingerprint only where it has no turn, and with
    them the proposal's source.
    So a row's confidence always comes from its own source.
    A proposal's pair link replaces the row's.
    """
    owner = user.owner_id
    counts = AddCounts()
    stamp = now()
    with closing(open_state(user.config_dir)) as conn:
        _begin(conn)
        try:
            blocked = fixed | _changed_since(conn, owner, mark)
            for proposal in proposals:
                outcome = _add_one(conn, owner, proposal, blocked, stamp)
                if outcome == "added":
                    counts.added += 1
                elif outcome == "updated":
                    counts.updated += 1
                else:
                    counts.kept += 1
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return counts


def _add_one(conn: sqlite3.Connection, owner_id: str, proposal: Proposal, blocked: set[str], stamp: str) -> str:
    """Apply one proposal and say whether its row was added, updated, or kept."""
    if proposal.asset_id in blocked:
        return "kept"
    found = None if proposal.detector is None else json.dumps(proposal.detector)
    row = conn.execute(
        f"SELECT {_SUSPECT_COLUMNS} FROM orientation_suspects WHERE owner_id = ? AND asset_id = ?",
        (owner_id, proposal.asset_id),
    ).fetchone()
    if row is None:
        conn.execute(
            f"INSERT INTO orientation_suspects (owner_id, {_SUSPECT_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (
                owner_id,
                proposal.asset_id,
                proposal.source,
                proposal.pair_asset_id,
                proposal.proposed_turn,
                proposal.confidence,
                stamp,
                stamp,
                None if proposal.proposed_turn is None else proposal.edits_fingerprint,
                found,
            ),
        )
        return "added"
    current = Suspect(*row)
    if current.status != "pending":
        return "kept"
    source, turn, confidence = current.source, current.proposed_turn, current.confidence
    against = current.proposal_fingerprint
    detector = current.detector_json
    if turn is None and proposal.proposed_turn is not None:
        source, turn, confidence = proposal.source, proposal.proposed_turn, proposal.confidence
        against = proposal.edits_fingerprint
        detector = found
    pair = current.pair_asset_id if proposal.pair_asset_id is None else proposal.pair_asset_id
    if (source, turn, confidence, pair) == (
        current.source,
        current.proposed_turn,
        current.confidence,
        current.pair_asset_id,
    ):
        return "kept"
    conn.execute(
        "UPDATE orientation_suspects SET source = ?, proposed_turn = ?, confidence = ?, pair_asset_id = ?, "
        "proposal_fingerprint = ?, detector_json = ?, updated_at = ? "
        "WHERE owner_id = ? AND asset_id = ?",
        (source, turn, confidence, pair, against, detector, stamp, owner_id, proposal.asset_id),
    )
    return "updated"


def _suspect(conn: sqlite3.Connection, owner_id: str, asset_id: str) -> Suspect | None:
    row = conn.execute(
        f"SELECT {_SUSPECT_COLUMNS} FROM orientation_suspects WHERE owner_id = ? AND asset_id = ?", (owner_id, asset_id)
    )
    found = row.fetchone()
    return None if found is None else Suspect(*found)


def _proposed(row: Suspect | None) -> dict[str, Any] | None:
    """What the row proposes, as a record holds it, None where nothing proposed it."""
    if row is None or (row.proposed_turn is None and row.detector_json is None):
        return None
    return {
        "source": row.source,
        "turn": row.proposed_turn,
        "confidence": row.confidence,
        "edits_fingerprint": row.proposal_fingerprint,
        "detector": None if row.detector_json is None else json.loads(row.detector_json),
    }


def _shown_detail(
    conn: sqlite3.Connection, owner_id: str, asset_id: str, seen: Seen, answered: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The record of a decision about a shown photo: the photo, what the user answered, and what was proposed.

    `opinions` holds each detector's opinion that was judged against the edits the photo has.
    """
    current = [
        {
            "turn": opinion.turn,
            "confidence": opinion.confidence,
            "edits_fingerprint": opinion.edits_fingerprint,
            "detector": opinion.detail,
        }
        for opinion in _opinions(conn, owner_id, [asset_id]).get(asset_id, [])
        if opinion.edits_fingerprint == seen.edits_fingerprint
    ]
    return {
        "asset_id": asset_id,
        **asdict(seen.photo),
        **(answered or {}),
        "edits": seen.edits,
        "edits_fingerprint": seen.edits_fingerprint,
        "proposed": _proposed(_suspect(conn, owner_id, asset_id)),
        "opinions": current,
    }


def dismiss_answers(user: UserState, asset_ids: Collection[str]) -> dict[str, DismissAnswer]:
    """What each photo's newest dismissal record says of it, for those whose record holds an answer.

    The `+` keeps the owner's index off, which would walk every record the owner has.
    """
    if not asset_ids:
        return {}
    with closing(open_state(user.config_dir)) as conn:
        return _dismiss_answers_on(conn, user.owner_id, asset_ids)


def _dismiss_answers_on(conn: sqlite3.Connection, owner: str, asset_ids: Collection[str]) -> dict[str, DismissAnswer]:
    rows = conn.execute(
        "SELECT json_extract(detail_json, '$.asset_id'), json_extract(detail_json, '$.answer'), MAX(id) "
        "FROM decisions WHERE +owner_id = ? "
        "AND json_extract(detail_json, '$.asset_id') IN (SELECT value FROM json_each(?)) "
        "AND kind = 'turn' AND action = 'dismiss' GROUP BY 1",
        (owner, json.dumps(sorted(set(asset_ids)))),
    ).fetchall()
    return {asset_id: answer for asset_id, answer, _ in rows if answer is not None}


def _last_answer(
    conn: sqlite3.Connection, owner_id: str, asset_id: str
) -> tuple[str, int | None, int | None, str | None] | None:
    """The newest answer recorded of the photo, as its action, bulk, turn, and edit fingerprint, outcomes aside."""
    row = conn.execute(
        "SELECT action, bulk, json_extract(detail_json, '$.turn'), json_extract(detail_json, '$.edits_fingerprint') "
        "FROM decisions WHERE owner_id = ? AND json_extract(detail_json, '$.asset_id') = ? AND kind = 'turn' "
        "AND action NOT IN ('applied', 'undone') ORDER BY id DESC LIMIT 1",
        (owner_id, asset_id),
    ).fetchone()
    return None if row is None else tuple(row)


def _flag_stands(conn: sqlite3.Connection, owner_id: str, row: Suspect, seen: Seen) -> bool:
    """Whether the row is as a flag left it and that flag is still the photo's last answer."""
    if row.status != "pending" or _proposed(row) is not None:
        return False
    last = _last_answer(conn, owner_id, row.asset_id)
    return last is not None and (last[0], last[3]) == ("flag", seen.edits_fingerprint)


def flag_suspect(
    user: UserState, asset_id: str, source: str, client: Client = "script", seen: Seen | None = None
) -> bool:
    """Put a workbench flag on the queue and return whether it added the row.

    A new row has no proposal. An existing row returns to `pending` and loses its proposal, keeping its source.
    A flag is the user's own request, so it changes a dismissed row too, and a fix is read live, so it stays one.
    The flag is recorded, with the proposal it replaces, unless the same flag still stands.
    """
    owner = user.owner_id
    stamp = now()
    seen = seen or Seen()
    with _writing(user.config_dir) as conn:
        row = _suspect(conn, owner, asset_id)
        if row is None or not _flag_stands(conn, owner, row, seen):
            detail = _shown_detail(conn, owner, asset_id, seen)
            record_decisions(conn, owner, [Decision("turn", "flag", detail, client, bulk=False)], stamp)
        if row is not None:
            conn.execute(
                "UPDATE orientation_suspects SET status = 'pending', proposed_turn = NULL, confidence = NULL, "
                "proposal_fingerprint = NULL, detector_json = NULL, updated_at = ? "
                "WHERE owner_id = ? AND asset_id = ?",
                (stamp, owner, asset_id),
            )
            return False
        conn.execute(
            f"INSERT INTO orientation_suspects (owner_id, {_SUSPECT_COLUMNS}) "
            "VALUES (?, ?, ?, NULL, NULL, NULL, 'pending', ?, ?, NULL, NULL)",
            (owner, asset_id, source, stamp, stamp),
        )
        return True


def set_suspect_status(
    user: UserState,
    asset_ids: list[str],
    status: str,
    blocked: set[str],
    partners: Mapping[str, Collection[str]],
    mark: ChangeMark,
    client: Client = "script",
    seen: Mapping[str, Seen] | None = None,
    answer: DismissAnswer = "upright",
    bulk: bool | None = None,
) -> list[str]:
    """Set the stored status of each queued asset, in one transaction, and return those it changed, in order.

    An asset it changes loses its accepted turn, and is recorded as dismissed, with the answer, or restored.
    `bulk` says whether the request named more than one photo, where None takes that from `asset_ids`.
    An asset in `blocked` is left as it is.
    So is one that a change journaled since `mark` is for, or one of its `partners`, since its status may be read
    before that change.
    """
    bulk = len(set(asset_ids)) > 1 if bulk is None else bulk
    with _writing(user.config_dir) as conn:
        moved = _changed_since(conn, user.owner_id, mark)
        held = {
            asset_id
            for asset_id in asset_ids
            if asset_id in blocked or asset_id in moved or not moved.isdisjoint(partners.get(asset_id, ()))
        }
        wanted = [asset_id for asset_id in asset_ids if asset_id not in held]
        return _set_status_on(conn, user.owner_id, wanted, status, client, seen or {}, answer, bulk, now())


def _set_status_on(
    conn: sqlite3.Connection,
    owner: str,
    asset_ids: Sequence[str],
    status: str,
    client: Client,
    seen: Mapping[str, Seen],
    answer: DismissAnswer,
    bulk: bool,
    stamp: str,
) -> list[str]:
    """Set and record the status of each asset not already in it, in the caller's write transaction."""
    changed: list[str] = []
    for asset_id in asset_ids:
        cursor = conn.execute(
            "UPDATE orientation_suspects SET status = ?, updated_at = ? "
            "WHERE owner_id = ? AND asset_id = ? AND status <> ?",
            (status, stamp, owner, asset_id, status),
        )
        if cursor.rowcount:
            changed.append(asset_id)
            conn.execute("DELETE FROM accepted_turns WHERE owner_id = ? AND asset_id = ?", (owner, asset_id))
    if status == "dismissed":
        records = [
            Decision(
                "turn",
                "dismiss",
                _shown_detail(conn, owner, asset_id, seen.get(asset_id, Seen()), {"answer": answer}),
                client,
                bulk,
            )
            for asset_id in changed
        ]
    else:
        records = [Decision("turn", "restore", {"asset_id": asset_id}, client, bulk) for asset_id in changed]
    record_decisions(conn, owner, records, stamp)
    return changed


@dataclass(frozen=True)
class TurnItem:
    """A turn of one asset, with the fingerprint of the edits its card showed."""

    asset_id: str
    turn: int
    edits_fingerprint: str


@dataclass(frozen=True)
class AcceptedTurn(TurnItem):
    """One stored accepted turn. Ids follow the order of acceptance, and `bulk` marks one a bulk accept took."""

    id: int
    bulk: bool
    acceptances: int


_TURN_MATCH = "owner_id = ? AND asset_id = ? AND turn = ? AND edits_fingerprint = ?"
_INSERT_TURN = (
    "INSERT INTO accepted_turns (owner_id, asset_id, turn, edits_fingerprint, bulk, accepted_at) "
    "SELECT ?1, ?2, ?3, ?4, ?5, ?6 WHERE EXISTS "
    "(SELECT 1 FROM orientation_suspects WHERE owner_id = ?1 AND asset_id = ?2 AND status = 'pending')"
)


def _turn_key(item: TurnItem) -> tuple[str, int, str]:
    return item.asset_id, item.turn, item.edits_fingerprint


def accepted_turns(user: UserState) -> list[AcceptedTurn]:
    """Every stored accepted turn, in the order they were accepted."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT asset_id, turn, edits_fingerprint, id, bulk, acceptances FROM accepted_turns "
            "WHERE owner_id = ? ORDER BY id",
            (owner,),
        ).fetchall()
    return [AcceptedTurn(str(row[0]), int(row[1]), str(row[2]), int(row[3]), bool(row[4]), int(row[5])) for row in rows]


def stored_turns(user: UserState, items: Sequence[TurnItem]) -> set[TurnItem]:
    """The items stored as accepted now, each with the same turn and fingerprint."""
    stored = {_turn_key(turn) for turn in accepted_turns(user)}
    return {item for item in items if _turn_key(item) in stored}


def _accepted(
    conn: sqlite3.Connection, owner_id: str, item: TurnItem, client: Client, seen: Mapping[str, Seen], bulk: bool
) -> Decision:
    detail = _shown_detail(conn, owner_id, item.asset_id, seen.get(item.asset_id, Seen()), {"turn": item.turn})
    return Decision("turn", "accept", detail, client, bulk)


def _taken_back(asset_id: str, turn: int, client: Client, bulk: bool) -> Decision:
    return Decision("turn", "take_back", {"asset_id": asset_id, "turn": turn}, client, bulk)


def accept_turn(
    user: UserState, item: TurnItem, client: Client = "script", seen: Mapping[str, Seen] | None = None
) -> bool:
    """Store a turn the user accepted, replacing the asset's earlier one, and return False where it is not pending.

    The same turn accepted again keeps its place, and one a bulk accept took becomes the user's own.
    It is recorded, unless the turn is held and the photo's last answer is the user's own accept of it.
    """
    with _writing(user.config_dir) as conn:
        return _accept_turn_on(conn, user.owner_id, item, client, seen or {}, now())


def _accept_turn_on(
    conn: sqlite3.Connection,
    owner: str,
    item: TurnItem,
    client: Client,
    seen: Mapping[str, Seen],
    stamp: str,
) -> bool:
    """`accept_turn` in the caller's write transaction."""
    kept = conn.execute(
        f"UPDATE accepted_turns SET bulk = 0, acceptances = acceptances + 1 WHERE {_TURN_MATCH}",
        (owner, *_turn_key(item)),
    )
    if kept.rowcount:
        if _last_answer(conn, owner, item.asset_id) != ("accept", 0, item.turn, item.edits_fingerprint):
            record_decisions(conn, owner, [_accepted(conn, owner, item, client, seen, False)], stamp)
        return True
    conn.execute("DELETE FROM accepted_turns WHERE owner_id = ? AND asset_id = ?", (owner, item.asset_id))
    stored = bool(conn.execute(_INSERT_TURN, (owner, *_turn_key(item), 0, stamp)).rowcount)
    if stored:
        record_decisions(conn, owner, [_accepted(conn, owner, item, client, seen, False)], stamp)
    return stored


def correct_answer(
    user: UserState,
    asset_id: str,
    answer: DismissAnswer | int,
    edits_fingerprint: str,
    partners: Collection[str],
    mark: ChangeMark,
    client: Client,
    seen: Mapping[str, Seen],
) -> bool:
    """Replace a dismissed photo's answer in one transaction, recorded as a restore and then the new answer.

    True where the photo now holds the answer, one it already held included, which writes nothing.
    False, with nothing written, where it does not show dismissed, or a change journaled since `mark` is for it.
    """
    owner = user.owner_id
    stamp = now()
    with _writing(user.config_dir) as conn:
        row = _suspect(conn, owner, asset_id)
        moved = _changed_since(conn, owner, mark)
        if row is None or asset_id in moved or not moved.isdisjoint(partners):
            return False
        if row.status != "dismissed":
            if isinstance(answer, str):
                return False
            own = f"SELECT 1 FROM accepted_turns WHERE {_TURN_MATCH} AND bulk = 0"
            return conn.execute(own, (owner, asset_id, answer, edits_fingerprint)).fetchone() is not None
        if _dismiss_answers_on(conn, owner, [asset_id]).get(asset_id) == answer:
            return True
        _set_status_on(conn, owner, [asset_id], "pending", client, seen, "upright", False, stamp)
        if isinstance(answer, str):
            _set_status_on(conn, owner, [asset_id], "dismissed", client, seen, answer, False, stamp)
        elif not _accept_turn_on(conn, owner, TurnItem(asset_id, answer, edits_fingerprint), client, seen, stamp):
            raise sqlite3.IntegrityError("A restored photo took no turn")
        return True


def replace_bulk_turns(
    user: UserState,
    items: Sequence[TurnItem],
    client: Client = "script",
    seen: Mapping[str, Seen] | None = None,
    named: Sequence[TurnItem] | None = None,
    stale: Sequence[TurnItem] = (),
) -> None:
    """Replace the turns an earlier bulk accept took with these, in one transaction, leaving each of the user's own.

    One of the user's own named again counts as accepted again.
    `named` holds every turn the request named, those the server found stale among them, and None takes `items`.
    `stale` holds the stored turns that are out of date, which are dropped with no record.
    Any other turn the request no longer names is recorded as taken back where it is dropped.
    Then each one new to the set, or no longer the photo's last answer, is recorded as accepted.
    """
    owner = user.owner_id
    stamp = now()
    seen = seen or {}
    wanted = {(item.asset_id, item.turn) for item in (items if named is None else named)}
    held = "SELECT asset_id, turn, edits_fingerprint FROM accepted_turns WHERE owner_id = ? AND bulk = 1 ORDER BY id"
    with _writing(user.config_dir) as conn:
        before = [(str(row[0]), int(row[1]), str(row[2])) for row in conn.execute(held, (owner,)).fetchall()]
        conn.execute("DELETE FROM accepted_turns WHERE owner_id = ? AND bulk = 1", (owner,))
        conn.executemany(
            f"UPDATE accepted_turns SET acceptances = acceptances + 1 WHERE {_TURN_MATCH}",
            [(owner, *_turn_key(item)) for item in items],
        )
        conn.executemany(
            f"{_INSERT_TURN} AND NOT EXISTS (SELECT 1 FROM accepted_turns WHERE owner_id = ?1 AND asset_id = ?2)",
            [(owner, *_turn_key(item), 1, stamp) for item in items],
        )
        outdated = {_turn_key(item) for item in stale}
        records = [
            _taken_back(key[0], key[1], client, True) for key in before if key[:2] not in wanted and key not in outdated
        ]
        added = {(str(row[0]), int(row[1]), str(row[2])) for row in conn.execute(held, (owner,)).fetchall()} - set(
            before
        )
        for item in items:
            if (
                conn.execute(f"SELECT 1 FROM accepted_turns WHERE {_TURN_MATCH}", (owner, *_turn_key(item))).fetchone()
                is None
            ):
                continue
            last = _last_answer(conn, owner, item.asset_id)
            stands = last is not None and (last[0], last[2], last[3]) == ("accept", item.turn, item.edits_fingerprint)
            if _turn_key(item) in added or not stands:
                records.append(_accepted(conn, owner, item, client, seen, True))
        record_decisions(conn, owner, records, stamp)


def remove_turns(user: UserState, asset_ids: Sequence[str], client: Client = "script") -> int:
    """Delete the accepted turn of each asset, record each as taken back, and return how many had one."""
    owner = user.owner_id
    with _writing(user.config_dir) as conn:
        removed = conn.execute(
            "DELETE FROM accepted_turns WHERE owner_id = ? AND asset_id IN (SELECT value FROM json_each(?)) "
            "RETURNING id, asset_id, turn",
            (owner, json.dumps(list(asset_ids))),
        ).fetchall()
        bulk = len(set(asset_ids)) > 1
        record_decisions(conn, owner, [_taken_back(str(row[1]), int(row[2]), client, bulk) for row in sorted(removed)])
        return len(removed)


def drop_turns(user: UserState, turns: Sequence[AcceptedTurn]) -> None:
    """Delete each turn as it was read, so one accepted since, the same turn again included, stays."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.executemany(
            "DELETE FROM accepted_turns WHERE owner_id = ? AND id = ? AND acceptances = ?",
            [(owner, turn.id, turn.acceptances) for turn in turns],
        )


def spend_turn(conn: sqlite3.Connection, owner_id: str, item: TurnItem) -> None:
    """Delete the accepted turn an apply has landed, in the transaction that records its outcome.

    Another turn accepted for the asset meanwhile is not the one applied, so it stays for the next read to judge.
    """
    conn.execute(f"DELETE FROM accepted_turns WHERE {_TURN_MATCH}", (owner_id, *_turn_key(item)))


DETECTION_JOB = "refresh-faces"
DETECTION_OPEN_OUTCOMES = ("pending", "sent", "unknown")
REDRAW_EXPIRED = "the new edited preview was not seen within 24 hours, so readiness expired"


@dataclass(frozen=True)
class EditChange:
    """One row of the edit change journal, `asset_edit_changes`.

    `before` and `after` are edit lists as action and parameters, in Immich's sequence order.
    An apply has no `undo_of`, and an undo names the change it undoes there.
    """

    id: int
    run_id: int | None
    created_at: str
    asset_id: str
    mode: str
    before: list[dict[str, Any]]
    after: list[dict[str, Any]]
    baseline_sha256: str | None
    ready_at: str | None
    face_ids: list[str]
    outcome: str | None
    detail: str | None
    undo_of: int | None

    @property
    def landed(self) -> bool:
        """Whether the change may have reached Immich."""
        return self.outcome in LANDED_OUTCOMES

    @property
    def redraw_expired(self) -> bool:
        """Whether the change was taken as ready because its redraw was not seen in time, rather than seen."""
        return self.ready_at is not None and REDRAW_EXPIRED in (self.detail or "")


_CHANGE_COLUMNS = (
    "id, run_id, created_at, asset_id, mode, before_json, after_json, baseline_sha256, ready_at, face_ids_json, "
    "outcome, detail, undo_of"
)


def _change(row: tuple[Any, ...]) -> EditChange:
    return EditChange(
        id=int(row[0]),
        run_id=None if row[1] is None else int(row[1]),
        created_at=str(row[2] or ""),
        asset_id=str(row[3]),
        mode=str(row[4] or ""),
        before=json.loads(row[5]) if row[5] is not None else [],
        after=json.loads(row[6]) if row[6] is not None else [],
        baseline_sha256=row[7],
        ready_at=row[8],
        face_ids=json.loads(row[9]) if row[9] is not None else [],
        outcome=row[10],
        detail=row[11],
        undo_of=None if row[12] is None else int(row[12]),
    )


@dataclass(frozen=True)
class NewChange:
    """A change about to be journaled at step 5 of an apply or an undo, by the run `run_id` names."""

    run_id: int | None
    asset_id: str
    mode: str
    before: list[dict[str, Any]]
    after: list[dict[str, Any]]
    baseline_sha256: str
    face_ids: list[str]
    outcome: str
    undo_of: int | None = None


def _outcome_record(
    change_id: int,
    run_id: int | None,
    asset_id: str,
    mode: str,
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    outcome: str,
    undo_of: int | None,
) -> Decision:
    """The record of what one journaled change came to, which no user decided."""
    detail = {
        "asset_id": asset_id,
        "change_id": change_id,
        "undoes_change_id": undo_of,
        "before": before,
        "after": after,
        "outcome": outcome,
    }
    action: DecisionAction = "applied" if undo_of is None else "undone"
    return Decision("turn", action, detail, mode=mode or None, run_id=run_id)


def journal_change(user: UserState, change: NewChange, *, clear_proposal: bool) -> int:
    """Journal a change and, where asked, clear its suspect's proposal, in one transaction; return the change's id.

    A live change clears the proposal, since a turn is relative to the edits it was proposed against.
    A dry run clears nothing, and its `simulated` outcome is final, so it is recorded here.
    """
    owner = user.owner_id
    stamp = now()
    with closing(open_state(user.config_dir)) as conn:
        _begin(conn)
        try:
            cursor = conn.execute(
                "INSERT INTO asset_edit_changes "
                "(owner_id, run_id, created_at, asset_id, mode, before_json, after_json, "
                "baseline_sha256, ready_at, face_ids_json, outcome, detail, undo_of) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, ?)",
                (
                    owner,
                    change.run_id,
                    stamp,
                    change.asset_id,
                    change.mode,
                    json.dumps(change.before),
                    json.dumps(change.after),
                    change.baseline_sha256,
                    json.dumps(change.face_ids),
                    change.outcome,
                    change.undo_of,
                ),
            )
            if clear_proposal:
                _clear_proposal(conn, owner, change.asset_id)
            if change.outcome == "simulated":
                record_decisions(
                    conn,
                    owner,
                    [
                        _outcome_record(
                            int(cursor.lastrowid or 0),
                            change.run_id,
                            change.asset_id,
                            change.mode,
                            change.before,
                            change.after,
                            change.outcome,
                            change.undo_of,
                        )
                    ],
                    stamp,
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return int(cursor.lastrowid or 0)


def _clear_proposal(conn: sqlite3.Connection, owner_id: str, asset_id: str) -> None:
    """Drop a suspect's proposed turn with its confidence and edit fingerprint, keeping the rest of its row."""
    conn.execute(
        "UPDATE orientation_suspects SET proposed_turn = NULL, confidence = NULL, proposal_fingerprint = NULL, "
        "detector_json = NULL, updated_at = ? "
        "WHERE owner_id = ? AND asset_id = ? AND (proposed_turn IS NOT NULL OR confidence IS NOT NULL)",
        (now(), owner_id, asset_id),
    )


def _change_record(change: EditChange, outcome: str) -> Decision:
    return _outcome_record(
        change.id, change.run_id, change.asset_id, change.mode, change.before, change.after, outcome, change.undo_of
    )


def set_change_outcome(
    user: UserState, change_id: int, outcome: str, detail: str | None, applied: TurnItem | None = None
) -> None:
    """Record a change's outcome in place, on the row step 5 journaled, which `change_mark`'s race guard relies on.

    `applied` is the accepted turn an apply sent, which is spent where the outcome is a landed one.
    An outcome that differs from the one the row held is recorded.
    """
    owner = user.owner_id
    with _writing(user.config_dir) as conn:
        row = conn.execute(
            f"SELECT {_CHANGE_COLUMNS} FROM asset_edit_changes WHERE owner_id = ? AND id = ?",
            (owner, change_id),
        ).fetchone()
        conn.execute(
            "UPDATE asset_edit_changes SET outcome = ?, detail = ? WHERE owner_id = ? AND id = ?",
            (outcome, detail, owner, change_id),
        )
        if row is not None and row[10] != outcome:
            record_decisions(conn, owner, [_change_record(_change(row), outcome)])
        if applied is not None and outcome in LANDED_OUTCOMES:
            spend_turn(conn, owner, applied)


def set_ready(user: UserState, change_id: int, *, expired: bool = False) -> tuple[str, bool]:
    """Record that a change is ready, once, and answer its `ready_at` and whether it expired.

    `ready_at` never moves after it is first set, so a second reader gets the first one's answer.
    An expired change also gains `REDRAW_EXPIRED` in its detail, after any detail its outcome recorded.
    """
    owner = user.owner_id
    stamp = now()
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.execute(
            "UPDATE asset_edit_changes SET ready_at = ?, "
            "detail = CASE WHEN ? THEN coalesce(detail || '; ', '') || ? ELSE detail END "
            "WHERE owner_id = ? AND id = ? AND ready_at IS NULL",
            (stamp, expired, REDRAW_EXPIRED, owner, change_id),
        )
        row = conn.execute(
            "SELECT ready_at, detail FROM asset_edit_changes WHERE owner_id = ? AND id = ?", (owner, change_id)
        ).fetchone()
    if row is None or row[0] is None:
        return stamp, expired
    return str(row[0]), REDRAW_EXPIRED in (row[1] or "")


def asset_changes(
    user: UserState, asset_ids: Collection[str] | None = None, outcomes: tuple[str, ...] = LANDED_OUTCOMES
) -> dict[str, list[EditChange]]:
    """Each asset's changes whose outcome is in `outcomes`, applies and undos together, newest first.

    It reads the given assets, or every asset where none are given.
    By default it reads the landed changes, whose outcome is one of `LANDED_OUTCOMES`, since each may have reached
    Immich.
    """
    owner = user.owner_id
    if asset_ids is not None and not asset_ids:
        return {}
    marks = ", ".join("?" for _ in outcomes)
    query = f"SELECT {_CHANGE_COLUMNS} FROM asset_edit_changes WHERE owner_id = ? AND outcome IN ({marks})"
    params: tuple[str, ...] = (owner, *outcomes)
    if asset_ids is not None:
        # One JSON parameter, so a listing of any size stays under SQLite's limit on bound variables.
        query += " AND asset_id IN (SELECT value FROM json_each(?))"
        params = (*params, json.dumps(sorted(set(asset_ids))))
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(f"{query} ORDER BY id DESC", params).fetchall()
    found: dict[str, list[EditChange]] = {}
    for row in rows:
        change = _change(row)
        found.setdefault(change.asset_id, []).append(change)
    return found


def list_changes(user: UserState, asset_id: str | None, limit: int) -> list[EditChange]:
    """The journal's changes newest first, of one asset or of every asset."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        if asset_id is None:
            rows = conn.execute(
                f"SELECT {_CHANGE_COLUMNS} FROM asset_edit_changes WHERE owner_id = ? ORDER BY id DESC LIMIT ?",
                (owner, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_CHANGE_COLUMNS} FROM asset_edit_changes WHERE owner_id = ? AND asset_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (owner, asset_id, limit),
            ).fetchall()
    return [_change(row) for row in rows]


def interrupt_sent_changes(
    conn: sqlite3.Connection, owner_id: str, journal_id: int
) -> dict[str, tuple[int, str | None, str | None]]:
    """Set each change a run left `sent` to `interrupted`, in the startup sweep's transaction.

    Answer each change the run journaled, by its asset, as its id, outcome, and detail after that update.
    """
    closed = conn.execute(
        "UPDATE asset_edit_changes SET outcome = 'interrupted' WHERE owner_id = ? AND run_id = ? AND outcome = 'sent' "
        f"RETURNING {_CHANGE_COLUMNS}",
        (owner_id, journal_id),
    ).fetchall()
    record_decisions(conn, owner_id, [_change_record(_change(row), "interrupted") for row in sorted(closed)])
    rows = conn.execute(
        "SELECT asset_id, id, outcome, detail FROM asset_edit_changes WHERE owner_id = ? AND run_id = ? ORDER BY id",
        (owner_id, journal_id),
    ).fetchall()
    return {str(asset_id): (int(change_id), outcome, detail) for asset_id, change_id, outcome, detail in rows}


def open_detection_requests(user: UserState, asset_id: str, since: str | None) -> list[str]:
    """The creation times of the face detection requests for the asset still open, journaled at or after `since`.

    A request is open while its outcome is `pending`, `sent`, or `unknown`, and `since` None takes every one.
    """
    owner = user.owner_id
    outcomes = ", ".join("?" for _ in DETECTION_OPEN_OUTCOMES)
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            f"SELECT created_at, asset_ids_json FROM immich_job_requests WHERE owner_id = ? AND name = ? "
            f"AND outcome IN ({outcomes}) AND created_at >= ? ORDER BY id",
            (owner, DETECTION_JOB, *DETECTION_OPEN_OUTCOMES, since or ""),
        ).fetchall()
    return [str(created) for created, ids_json in rows if asset_id in json.loads(ids_json or "[]")]


@dataclass(frozen=True)
class JobRequest:
    """One row of `immich_job_requests`: an asset job request to Immich, journaled before it is sent.

    `immich_version` is the version read for the request, None where that read failed.
    """

    id: int
    created_at: str
    name: str
    asset_ids: list[str]
    mode: str
    immich_version: str | None
    outcome: str
    detail: str | None


_JOB_COLUMNS = "id, created_at, name, asset_ids_json, mode, immich_version, outcome, detail"


def _job_request(row: tuple[Any, ...]) -> JobRequest:
    return JobRequest(
        id=int(row[0]),
        created_at=str(row[1] or ""),
        name=str(row[2] or ""),
        asset_ids=json.loads(row[3] or "[]"),
        mode=str(row[4] or ""),
        immich_version=row[5],
        outcome=str(row[6] or ""),
        detail=row[7],
    )


def journal_job_request(
    user: UserState, name: str, asset_ids: list[str], mode: str, version: str | None, outcome: str
) -> int:
    """Journal one asset job request with its outcome so far, `pending` for one about to be sent; return its id."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO immich_job_requests "
            "(owner_id, created_at, name, asset_ids_json, mode, immich_version, outcome, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
            (owner, now(), name, json.dumps(asset_ids), mode, version, outcome),
        )
        return int(cursor.lastrowid or 0)


def set_job_request_outcome(user: UserState, request_id: int, outcome: str, detail: str | None) -> None:
    """Record a journaled job request's outcome once Immich answered it, or did not."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.execute(
            "UPDATE immich_job_requests SET outcome = ?, detail = ? WHERE owner_id = ? AND id = ?",
            (outcome, detail, owner, request_id),
        )


def job_requests(user: UserState, request_ids: Collection[int]) -> list[JobRequest]:
    """The given job requests, in the order they were journaled."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            f"SELECT {_JOB_COLUMNS} FROM immich_job_requests "
            "WHERE owner_id = ? AND id IN (SELECT value FROM json_each(?)) ORDER BY id",
            (owner, json.dumps(sorted(set(request_ids)))),
        ).fetchall()
    return [_job_request(row) for row in rows]


def unknown_pending_job_requests(config_dir: Path) -> int:
    """At startup, set every job request still `pending` to `unknown`, since Immich may have accepted it.

    Answer how many there were. A missing state.db has nothing to sweep and is left uncreated.
    """
    if not (config_dir / "state.db").exists():
        return 0
    with closing(open_state(config_dir)) as conn, conn:
        cursor = conn.execute(
            "UPDATE immich_job_requests SET outcome = 'unknown', "
            "detail = coalesce(detail || '; ', '') || 'interrupted before Immich answered' WHERE outcome = 'pending'"
        )
        return cursor.rowcount


def last_detection_request(user: UserState) -> str | None:
    """The creation time of the newest face detection request that may have reached Immich, or None."""
    owner = user.owner_id
    outcomes = ", ".join("?" for _ in DETECTION_OPEN_OUTCOMES)
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            f"SELECT max(created_at) FROM immich_job_requests "
            f"WHERE owner_id = ? AND name = ? AND outcome IN ({outcomes})",
            (owner, DETECTION_JOB, *DETECTION_OPEN_OUTCOMES),
        ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


_CONFIRMATION = "owner_id = ? AND person_id = ? AND face_id = ?"


def pair_detail(anchor_id: str, kind: str, candidate_id: str) -> dict[str, Any]:
    """How a record names the anchor and the person or face that a decision is about."""
    return {"anchor_id": anchor_id, "candidate_kind": kind, "candidate_id": candidate_id}


_DISMISSED_PAIR = (
    "owner_id = ?4 AND candidate_kind = ?1 AND ((anchor_person_id = ?2 AND candidate_id = ?3) OR "
    "(?1 = 'person' AND anchor_person_id = ?3 AND candidate_id = ?2))"
)
"""The stored rows of one pair. A person pair holds both ways, so it matches in either orientation."""
_RECORDED_PAIR = (
    "+owner_id = ?4 AND kind = 'person' AND json_extract(detail_json, '$.candidate_id') IN (?2, ?3) "
    "AND json_extract(detail_json, '$.candidate_kind') = ?1 "
    "AND (json_extract(detail_json, '$.anchor_id') = ?2 AND json_extract(detail_json, '$.candidate_id') = ?3 OR "
    "?1 = 'person' AND json_extract(detail_json, '$.anchor_id') = ?3 "
    "AND json_extract(detail_json, '$.candidate_id') = ?2)"
)
"""The records of one pair, matched the same way as its stored rows.

The `+` keeps the owner's index off, which would walk every record the owner has.
"""


def add_dismissal(
    user: UserState,
    anchor_id: str,
    kind: str,
    candidate_id: str,
    client: Client = "script",
    proposed: Mapping[str, Any] | None = None,
) -> None:
    """Store one dismissed candidate for an anchor; a pair already stored stays as it is.

    One that a run stored becomes the user's own, so the undo of that run leaves it.

    It is recorded with what was proposed, unless the pair is stored either way and that is still its last answer.
    """
    owner = user.owner_id
    stamp = now()
    pair = (kind, anchor_id, candidate_id, owner)
    with _writing(user.config_dir) as conn:
        stored = conn.execute(f"SELECT 1 FROM dismissals WHERE {_DISMISSED_PAIR}", pair).fetchone()
        last = conn.execute(
            f"SELECT action FROM decisions WHERE {_RECORDED_PAIR} ORDER BY id DESC LIMIT 1", pair
        ).fetchone()
        conn.execute(
            "INSERT OR IGNORE INTO dismissals (owner_id, created_at, anchor_person_id, candidate_kind, candidate_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (owner, stamp, anchor_id, kind, candidate_id),
        )
        conn.execute(f"UPDATE dismissals SET run_id = NULL WHERE {_DISMISSED_PAIR}", pair)
        if stored is None or last != ("not_same",):
            detail = {**pair_detail(anchor_id, kind, candidate_id), "proposed": proposed}
            record_decisions(conn, owner, [Decision("person", "not_same", detail, client, bulk=False)], stamp)


def _delete_dismissals(user: UserState, where: str, parameters: tuple[str, ...], client: Client, *, bulk: bool) -> int:
    """Delete the matching pairs, record each as taken back, once where it is stored both ways, and count the rows."""
    owner = user.owner_id
    with _writing(user.config_dir) as conn:
        rows = conn.execute(
            f"DELETE FROM dismissals WHERE {where} RETURNING id, anchor_person_id, candidate_kind, candidate_id",
            parameters,
        ).fetchall()
        records: dict[tuple[str, ...], Decision] = {}
        for _, anchor_id, kind, candidate_id in sorted(rows):
            sides = sorted((anchor_id, candidate_id)) if kind == "person" else (anchor_id, candidate_id)
            detail = pair_detail(anchor_id, kind, candidate_id)
            records.setdefault((kind, *sides), Decision("person", "take_back", detail, client, bulk))
        record_decisions(conn, owner, list(records.values()))
        return len(rows)


def clear_dismissal(user: UserState, anchor_id: str, kind: str, candidate_id: str, client: Client = "script") -> int:
    """Delete one pair the user takes back, record that, and return how many rows went.

    A person pair holds both ways, so it is deleted in both orientations.
    """
    return _delete_dismissals(user, _DISMISSED_PAIR, (kind, anchor_id, candidate_id, user.owner_id), client, bulk=False)


def clear_dismissals(user: UserState, anchor_id: str, client: Client = "script") -> int:
    """Delete every pair that hides something under an anchor, the person pairs stored the other way round included.

    The user asked for all of them at once, so each is recorded as taken back, in bulk.
    """
    where = "owner_id = ?2 AND (anchor_person_id = ?1 OR (candidate_kind = 'person' AND candidate_id = ?1))"
    return _delete_dismissals(user, where, (anchor_id, user.owner_id), client, bulk=True)


def dismissed_for(user: UserState, anchor_id: str) -> list[tuple[str, str]]:
    """Return the (kind, id) of every candidate hidden under an anchor, people before faces, each in id order.

    A person pair stored under another anchor hides that anchor here too.
    A pair whose person or face no longer exists is returned like any other, and a read never deletes one.
    The `+` keeps the unique index off the second arm, which would walk every dismissal the owner has.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT candidate_kind, candidate_id FROM dismissals WHERE owner_id = ?1 AND anchor_person_id = ?2 "
            "UNION SELECT 'person', anchor_person_id FROM dismissals "
            "WHERE +owner_id = ?1 AND candidate_kind = 'person' AND candidate_id = ?2 "
            "ORDER BY 1 DESC, 2",
            (owner, anchor_id),
        ).fetchall()
    return [(str(kind), str(candidate_id)) for kind, candidate_id in rows]


def all_dismissals(user: UserState) -> list[tuple[str, str, str]]:
    """Every stored dismissal as its anchor, kind, and candidate id, in that order."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT anchor_person_id, candidate_kind, candidate_id FROM dismissals WHERE owner_id = ? ORDER BY 1, 2, 3",
            (owner,),
        ).fetchall()
    return [(str(anchor_id), str(kind), str(candidate_id)) for anchor_id, kind, candidate_id in rows]


def add_confirmations(
    user: UserState, person_id: str, proposed: Mapping[str, Mapping[str, Any]], client: Client = "script"
) -> None:
    """Store that each face of `proposed`, by face id, is the person; one already stored stays as it is.

    Each is recorded with what was shown, unless it is stored and that is still the pair's last answer.
    """
    owner = user.owner_id
    stamp = now()
    with _writing(user.config_dir) as conn:
        records: list[Decision] = []
        for face_id, shown in proposed.items():
            pair = ("face", person_id, face_id, owner)
            stored = conn.execute(
                f"SELECT 1 FROM confirmations WHERE {_CONFIRMATION}", (owner, person_id, face_id)
            ).fetchone()
            last = conn.execute(
                f"SELECT action FROM decisions WHERE {_RECORDED_PAIR} ORDER BY id DESC LIMIT 1", pair
            ).fetchone()
            conn.execute(
                "INSERT OR IGNORE INTO confirmations (owner_id, person_id, face_id, created_at) VALUES (?, ?, ?, ?)",
                (owner, person_id, face_id, stamp),
            )
            if stored is None or last != ("confirm",):
                detail = {**pair_detail(person_id, "face", face_id), "proposed": shown}
                records.append(Decision("person", "confirm", detail, client, bulk=len(proposed) > 1))
        record_decisions(conn, owner, records, stamp)


def clear_confirmations(user: UserState, person_id: str, face_ids: Sequence[str], client: Client = "script") -> int:
    """Take back the stored answer of each face, record each one taken back, and return how many there were."""
    owner = user.owner_id
    wanted = list(dict.fromkeys(face_ids))
    with _writing(user.config_dir) as conn:
        records = [
            Decision("person", "unconfirm", pair_detail(person_id, "face", face_id), client, bulk=len(wanted) > 1)
            for face_id in wanted
            if conn.execute(f"DELETE FROM confirmations WHERE {_CONFIRMATION}", (owner, person_id, face_id)).rowcount
        ]
        record_decisions(conn, owner, records)
        return len(records)


def confirmed_faces(user: UserState, person_id: str) -> set[str]:
    """The faces stored as being the person, those since moved away or gone included."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT face_id FROM confirmations WHERE owner_id = ? AND person_id = ?", (owner, person_id)
        ).fetchall()
    return {str(row[0]) for row in rows}


def all_confirmations(user: UserState) -> list[tuple[str, str]]:
    """Every stored confirmation as its person and face id, in that order."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT person_id, face_id FROM confirmations WHERE owner_id = ? ORDER BY 1, 2", (owner,)
        ).fetchall()
    return [(str(person_id), str(face_id)) for person_id, face_id in rows]


def unpair(user: UserState, asset_ids: list[str]) -> list[str]:
    """Clear the pair link on both rows of each given asset's pair, and return the given ids that had one, in order.

    A turn the duplicate scan proposed goes with the link.
    It was the turn that made the copy match its partner, which a fix to the partner has changed since.
    """
    owner = user.owner_id
    stamp = now()
    with closing(open_state(user.config_dir)) as conn, conn:
        rows = conn.execute(
            "SELECT asset_id, pair_asset_id FROM orientation_suspects WHERE owner_id = ? AND pair_asset_id IS NOT NULL",
            (owner,),
        )
        linked = {str(asset) for row in rows for asset in row}
        changed = [asset_id for asset_id in asset_ids if asset_id in linked]
        for asset_id in changed:
            conn.execute(
                "UPDATE orientation_suspects SET pair_asset_id = NULL, updated_at = ?, "
                "proposed_turn = CASE source WHEN 'duplicates' THEN NULL ELSE proposed_turn END, "
                "confidence = CASE source WHEN 'duplicates' THEN NULL ELSE confidence END "
                "WHERE owner_id = ? AND pair_asset_id IS NOT NULL AND (asset_id = ? OR pair_asset_id = ?)",
                (stamp, owner, asset_id, asset_id),
            )
    return changed


@dataclass(frozen=True)
class ClipClassifier:
    """One stored CLIP turn classifier, with its weights as the little-endian float64 bytes the scan packs."""

    id: int
    model_name: str
    immich_version: str
    dimension: int
    weights: bytes
    reference_json: str
    sample_count: int
    holdout_accuracy: float
    trained_at: str


_CLASSIFIER_COLUMNS = (
    "id, model_name, immich_version, dimension, weights, reference_json, sample_count, holdout_accuracy, trained_at"
)


def clip_classifier(user: UserState, model_name: str, immich_version: str) -> ClipClassifier | None:
    """The newest classifier stored for the model and server version, or None where there is none."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            f"SELECT {_CLASSIFIER_COLUMNS} FROM clip_classifiers "
            "WHERE owner_id = ? AND model_name = ? AND immich_version = ? "
            "ORDER BY id DESC LIMIT 1",
            (owner, model_name, immich_version),
        ).fetchone()
    return None if row is None else ClipClassifier(*row)


def latest_clip_classifier(user: UserState) -> ClipClassifier | None:
    """The most recently trained classifier of any key, which the idle document shows."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            f"SELECT {_CLASSIFIER_COLUMNS} FROM clip_classifiers WHERE owner_id = ? ORDER BY id DESC LIMIT 1", (owner,)
        ).fetchone()
    return None if row is None else ClipClassifier(*row)


def store_clip_classifier(
    user: UserState,
    model_name: str,
    immich_version: str,
    dimension: int,
    weights: bytes,
    reference_json: str,
    sample_count: int,
    holdout_accuracy: float,
) -> int:
    """Store a classifier and drop the ones it replaces for the same key, with their checks, in one transaction.

    The old one stays until this commits, so a failed retrain leaves it in place.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        columns = _CLASSIFIER_COLUMNS.removeprefix("id, ")
        cursor = conn.execute(
            f"INSERT INTO clip_classifiers (owner_id, {columns}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                owner,
                model_name,
                immich_version,
                dimension,
                weights,
                reference_json,
                sample_count,
                holdout_accuracy,
                now(),
            ),
        )
        stored = int(cursor.lastrowid or 0)
        replaced = (
            "SELECT id FROM clip_classifiers WHERE owner_id = ? AND model_name = ? AND immich_version = ? AND id <> ?"
        )
        arguments = (owner, model_name, immich_version, stored)
        conn.execute(f"DELETE FROM clip_checks WHERE classifier_id IN ({replaced})", arguments)
        conn.execute(f"DELETE FROM clip_classifiers WHERE id IN ({replaced})", arguments)
    return stored


def clip_checked_ids(user: UserState, classifier_id: int) -> set[str]:
    """The assets stage 2 already checked with the classifier."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT asset_id FROM clip_checks "
            "WHERE classifier_id = (SELECT id FROM clip_classifiers WHERE owner_id = ? AND id = ?)",
            (owner, classifier_id),
        ).fetchall()
    return {str(row[0]) for row in rows}


def _store_opinion(conn: sqlite3.Connection, owner_id: str, opinion: Opinion, stamp: str) -> None:
    """Store the opinion in place of the detector's earlier one of the photo."""
    conn.execute(
        "INSERT OR REPLACE INTO turn_opinions "
        "(owner_id, asset_id, detector, turn, confidence, edits_fingerprint, detector_json, judged_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            owner_id,
            opinion.asset_id,
            opinion.detector,
            opinion.turn,
            opinion.confidence,
            opinion.edits_fingerprint,
            json.dumps(opinion.detail),
            stamp,
        ),
    )


def _by_asset(rows: Sequence[Sequence[Any]]) -> dict[str, list[Opinion]]:
    """Each asset's opinions, from rows that start with the asset and then the detector."""
    found: dict[str, list[Opinion]] = {}
    for asset_id, detector, turn, confidence, fingerprint, detail in rows:
        opinion = Opinion(asset_id, detector, turn, confidence, fingerprint, json.loads(detail))
        found.setdefault(asset_id, []).append(opinion)
    return found


def _opinions(conn: sqlite3.Connection, owner_id: str, asset_ids: Collection[str]) -> dict[str, list[Opinion]]:
    """Each asset's opinions, in the order of their detectors' names."""
    rows = conn.execute(
        "SELECT asset_id, detector, turn, confidence, edits_fingerprint, detector_json FROM turn_opinions "
        "WHERE owner_id = ? AND asset_id IN (SELECT value FROM json_each(?)) ORDER BY asset_id, detector",
        (owner_id, json.dumps(sorted(set(asset_ids)))),
    ).fetchall()
    return _by_asset(rows)


def turn_opinions(user: UserState, asset_ids: Collection[str]) -> dict[str, list[Opinion]]:
    """The named assets' opinions in one read, whatever edits each was judged against."""
    owner = user.owner_id
    if not asset_ids:
        return {}
    with closing(open_state(user.config_dir)) as conn:
        return _opinions(conn, owner, asset_ids)


def record_upright_opinions(user: UserState, opinions: Sequence[Opinion], fixed: set[str], mark: ChangeMark) -> None:
    """Store stage 1's upright opinions of queued photos, in one transaction.

    One is stored only for a photo whose row is pending, is not in `fixed`, and has no change journaled since the mark.
    """
    owner = user.owner_id
    stamp = now()
    with _writing(user.config_dir) as conn:
        blocked = fixed | _changed_since(conn, owner, mark)
        for opinion in opinions:
            row = _suspect(conn, owner, opinion.asset_id)
            if opinion.asset_id not in blocked and row is not None and row.status == "pending":
                _store_opinion(conn, owner, opinion, stamp)


def record_clip_check(
    user: UserState,
    classifier_id: int,
    opinion: Opinion,
    proposal: Proposal | None,
    fixed: set[str],
    mark: ChangeMark,
) -> str | None:
    """Write a candidate's check, opinion, and proposal in one transaction, and say what the proposal did.

    The answer is added, updated, or kept, or None where the candidate had no proposal.
    An asset with a change journaled since the mark gets neither the check nor the opinion, with or without a proposal.
    A proposal for an asset in `fixed`, or for a row no longer pending, gets neither too.
    A pending row that already has a turn keeps it, and the check and the opinion are written all the same.
    A later scan considers again an asset that got neither.
    """
    owner = user.owner_id
    stamp = now()
    asset_id = opinion.asset_id
    with closing(open_state(user.config_dir)) as conn:
        _begin(conn)
        try:
            outcome: str | None = None
            changed = _changed_since(conn, owner, mark)
            judged = asset_id not in changed
            if proposal is not None:
                outcome = _add_one(conn, owner, proposal, fixed | changed, stamp)
                row = _suspect(conn, owner, asset_id)
                judged = asset_id not in fixed | changed and row is not None and row.status == "pending"
            if judged:
                conn.execute(
                    "INSERT OR REPLACE INTO clip_checks (asset_id, classifier_id, best_turn, confidence, checked_at) "
                    "SELECT ?, id, ?, ?, ? FROM clip_classifiers WHERE owner_id = ? AND id = ?",
                    (asset_id, opinion.turn, opinion.confidence, stamp, owner, classifier_id),
                )
                _store_opinion(conn, owner, opinion, stamp)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return outcome


def record_rotation_look(
    user: UserState, opinion: Opinion, proposal: Proposal | None, fixed: set[str], mark: ChangeMark
) -> str | None:
    """Write the rotation model's opinion and proposal of a photo in one transaction, and say what the proposal did.

    The answer is added, updated, or kept, or None where the photo had no proposal.
    The opinion is of the unedited picture, so no edit, fix, dismissal, or journaled change keeps it out.
    A proposal changes no row that is dismissed, in `fixed`, or with a change journaled since the mark.
    A pending row that already has a turn keeps it.
    """
    owner = user.owner_id
    stamp = now()
    with _writing(user.config_dir) as conn:
        outcome = None
        if proposal is not None:
            outcome = _add_one(conn, owner, proposal, fixed | _changed_since(conn, owner, mark), stamp)
        _store_opinion(conn, owner, opinion, stamp)
    return outcome


def compared_suspects(user: UserState) -> set[str]:
    """The queued assets the `compared` filter takes: both the rotation model and CLIP have an opinion of each.

    The model judged the unedited picture at or below the mark, under its revision, and CLIP judged it too.
    CROSS JOIN keeps SQLite walking the queue, which is far smaller than the stored opinions.
    """
    owner = user.owner_id
    unedited = edits_fingerprint([])
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT s.asset_id FROM rotation_marks k "
            "CROSS JOIN orientation_suspects s ON s.owner_id = k.owner_id "
            "CROSS JOIN turn_opinions m "
            "ON m.owner_id = s.owner_id AND m.asset_id = s.asset_id AND m.detector = 'rotation' "
            "CROSS JOIN turn_opinions c "
            "ON c.owner_id = s.owner_id AND c.asset_id = s.asset_id AND c.detector = 'clip' "
            "WHERE k.owner_id = ? AND m.edits_fingerprint = ? AND c.edits_fingerprint = ? "
            "AND json_extract(m.detector_json, '$.revision') = k.revision "
            "AND json_extract(m.detector_json, '$.position') <= k.position",
            (owner, unedited, unedited),
        ).fetchall()
    return {str(row[0]) for row in rows}


def judged_ids(user: UserState, detector: str, revision: str) -> set[str]:
    """The assets with an opinion of the detector at the revision."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT asset_id FROM turn_opinions "
            "WHERE owner_id = ? AND detector = ? AND json_extract(detector_json, '$.revision') = ?",
            (owner, detector, revision),
        ).fetchall()
    return {str(row[0]) for row in rows}


def unqueued_opinions(user: UserState, detector: str, revision: str) -> list[Opinion]:
    """The detector's opinions at the revision that name a turn, of photos with no row in the queue."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT asset_id, detector, turn, confidence, edits_fingerprint, detector_json FROM turn_opinions m "
            "WHERE owner_id = ? AND detector = ? AND turn <> 0 AND json_extract(detector_json, '$.revision') = ? "
            "AND NOT EXISTS (SELECT 1 FROM orientation_suspects s "
            "WHERE s.owner_id = m.owner_id AND s.asset_id = m.asset_id) "
            "ORDER BY asset_id",
            (owner, detector, revision),
        ).fetchall()
    return [opinion for held in _by_asset(rows).values() for opinion in held]


def all_opinions(user: UserState) -> dict[str, list[Opinion]]:
    """Every stored opinion, whatever edits it was judged against, by asset."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT asset_id, detector, turn, confidence, edits_fingerprint, detector_json FROM turn_opinions "
            "WHERE owner_id = ? ORDER BY asset_id, detector",
            (owner,),
        ).fetchall()
    return _by_asset(rows)


@dataclass(frozen=True)
class RotationMark:
    """How far the rotation scan has got in its order of the library, under one revision of the model."""

    revision: str
    position: float


def rotation_mark(user: UserState) -> RotationMark | None:
    """The stored mark, or None where no scan has judged a photo in its order or run to its end."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute("SELECT revision, position FROM rotation_marks WHERE owner_id = ?", (owner,)).fetchone()
    return None if row is None else RotationMark(str(row[0]), float(row[1]))


def advance_rotation_mark(user: UserState, revision: str, position: float) -> None:
    """Move the mark up to the position, never down. A mark of another revision is replaced."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.execute(
            "INSERT INTO rotation_marks (owner_id, revision, position, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (owner_id) DO UPDATE SET "
            "position = CASE WHEN revision = excluded.revision THEN max(position, excluded.position) "
            "ELSE excluded.position END, revision = excluded.revision, updated_at = excluded.updated_at",
            (owner, revision, position, now()),
        )


@dataclass(frozen=True)
class DuplicatePair:
    """One judged pair, `first` sorting before `second`, with the engines' verdicts as the search wrote them."""

    first: str
    second: str
    source: str
    clip_score: float
    first_size: tuple[int, int]
    second_size: tuple[int, int]
    verdicts_json: str
    engine_key: str


@dataclass(frozen=True)
class DuplicateAnswer:
    """The user's answer on a pair, with its own copy of the pair, so the answer outlives the pair's row."""

    pair: DuplicatePair
    answer: str
    revised: bool


_PAIR_COLUMNS = (
    "first, second, source, clip_score, first_width, first_height, second_width, second_height, "
    "verdicts_json, engine_key"
)
_PAIR_MARKS = ", ".join("?" * 10)


def _pair(row: Sequence[Any]) -> DuplicatePair:
    return DuplicatePair(row[0], row[1], row[2], row[3], (row[4], row[5]), (row[6], row[7]), row[8], row[9])


def _pair_values(pair: DuplicatePair) -> tuple[Any, ...]:
    return (
        pair.first,
        pair.second,
        pair.source,
        pair.clip_score,
        *pair.first_size,
        *pair.second_size,
        pair.verdicts_json,
        pair.engine_key,
    )


def store_duplicate_pair(user: UserState, pair: DuplicatePair) -> None:
    """Add one judged pair, replacing a row of the same two assets."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.execute(
            f"INSERT OR REPLACE INTO duplicate_pairs (owner_id, {_PAIR_COLUMNS}, scored_at) "
            f"VALUES (?, {_PAIR_MARKS}, ?)",
            (owner, *_pair_values(pair), now()),
        )


def drop_stale_duplicate_pairs(user: UserState, engine_key: str) -> None:
    """Remove every pair judged by other engines or versions, so their verdicts are never mixed with new ones."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn, conn:
        conn.execute("DELETE FROM duplicate_pairs WHERE owner_id = ? AND engine_key <> ?", (owner, engine_key))


def duplicate_pairs(user: UserState, engine_key: str) -> list[tuple[DuplicatePair, str | None]]:
    """Every pair the given engines judged, with its answer, None while it waits."""
    owner = user.owner_id
    columns = ", ".join(f"p.{column}" for column in _PAIR_COLUMNS.split(", "))
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            f"SELECT {columns}, a.answer FROM duplicate_pairs p "
            "LEFT JOIN duplicate_answers a ON a.owner_id = p.owner_id AND a.first = p.first AND a.second = p.second "
            "WHERE p.owner_id = ? AND p.engine_key = ?",
            (owner, engine_key),
        ).fetchall()
    return [(_pair(row), row[10]) for row in rows]


def known_duplicate_pairs(user: UserState) -> set[tuple[str, str]]:
    """Every pair that is queued or answered, a skipped one included."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT first, second FROM duplicate_pairs WHERE owner_id = ?1 "
            "UNION SELECT first, second FROM duplicate_answers WHERE owner_id = ?1",
            (owner,),
        ).fetchall()
    return {(str(row[0]), str(row[1])) for row in rows}


def _duplicate_record(
    pair: DuplicatePair,
    answer: DecisionAction,
    client: Client,
    photos: Mapping[str, Photo],
    blind: bool,
) -> Decision:
    sides = {
        name: {"asset_id": asset_id, "sha1": photos.get(asset_id, Photo()).sha1, "width": size[0], "height": size[1]}
        for name, asset_id, size in (
            ("first", pair.first, pair.first_size),
            ("second", pair.second, pair.second_size),
        )
    }
    proposed = {
        "source": pair.source,
        "clip_score": pair.clip_score,
        "engine_key": pair.engine_key,
        "verdicts": json.loads(pair.verdicts_json),
    }
    return Decision("duplicate", answer, {**sides, "blind": blind, "proposed": proposed}, client, bulk=False)


def answer_duplicate_pair(
    user: UserState,
    first: str,
    second: str,
    answer: DuplicateChoice,
    client: Client = "script",
    photos: Mapping[str, Photo] | None = None,
) -> DuplicatePair | None:
    """Store the answer on a queued or answered pair and return that pair, or None where the pair is not known.

    Changing a stored same or different to another answer marks the row revised, and it stays revised.
    Such an answer showed the engines' verdicts, so the next one is not blind.
    An answer unlike the stored one is recorded, with `photos` identifying the two files.
    """
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        _begin(conn)
        try:
            row = None
            for table in ("duplicate_pairs", "duplicate_answers"):
                row = conn.execute(
                    f"SELECT {_PAIR_COLUMNS} FROM {table} WHERE owner_id = ? AND first = ? AND second = ?",
                    (owner, first, second),
                ).fetchone()
                if row is not None:
                    break
            if row is None:
                conn.execute("ROLLBACK")
                return None
            pair = _pair(row)
            held = conn.execute(
                "SELECT answer, revised FROM duplicate_answers WHERE owner_id = ? AND first = ? AND second = ?",
                (owner, first, second),
            ).fetchone()
            stamp = now()
            revised = held is not None and bool(held[1] or (held[0] != "skip" and held[0] != answer))
            conn.execute(
                f"INSERT OR REPLACE INTO duplicate_answers (owner_id, {_PAIR_COLUMNS}, answer, answered_at, revised) "
                f"VALUES (?, {_PAIR_MARKS}, ?, ?, ?)",
                (owner, *_pair_values(pair), answer, stamp, revised),
            )
            if held is None or held[0] != answer:
                record_decisions(
                    conn, owner, [_duplicate_record(pair, answer, client, photos or {}, not revised)], stamp
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return pair


def duplicate_answers(user: UserState) -> list[DuplicateAnswer]:
    """Every answer, by pair."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            f"SELECT {_PAIR_COLUMNS}, answer, revised FROM duplicate_answers WHERE owner_id = ? ORDER BY first, second",
            (owner,),
        ).fetchall()
    return [DuplicateAnswer(_pair(row), row[10], bool(row[11])) for row in rows]


def is_duplicate_asset(user: UserState, asset_id: str) -> bool:
    """Whether a queued or answered pair holds the asset."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            "SELECT 1 FROM duplicate_pairs WHERE owner_id = ?2 AND (first = ?1 OR second = ?1) "
            "UNION ALL SELECT 1 FROM duplicate_answers WHERE owner_id = ?2 AND (first = ?1 OR second = ?1) LIMIT 1",
            (asset_id, owner),
        ).fetchone()
    return row is not None


def take_duplicate_seed(user: UserState) -> int:
    """The seed of this search, 0 the first time, and leave the next one for the search after it."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        row = conn.execute(
            "INSERT INTO duplicate_seed (owner_id, next_seed) VALUES (?, 1) "
            "ON CONFLICT (owner_id) DO UPDATE SET next_seed = next_seed + 1 RETURNING next_seed - 1",
            (owner,),
        ).fetchone()
        conn.commit()
    return int(row[0])


@dataclass(frozen=True)
class PhotoFeatures:
    """What one analysis of a photo's preview found, or why it failed, which leaves the features None."""

    asset_id: str
    preview_version: str
    features_version: int
    failure: str | None = None
    color: bytes | None = None
    gray: bytes | None = None


@dataclass(frozen=True)
class HeldFeatures:
    """The versions a photo's stored features or failure are of."""

    preview_version: str
    features_version: int
    failed: bool


def held_features(user: UserState) -> dict[str, HeldFeatures]:
    """What is stored of each photo, without its features."""
    owner = user.owner_id
    with closing(open_state(user.config_dir)) as conn:
        rows = conn.execute(
            "SELECT asset_id, preview_version, features_version, failure IS NOT NULL FROM photo_features "
            "WHERE owner_id = ?",
            (owner,),
        ).fetchall()
    return {str(row[0]): HeldFeatures(str(row[1]), int(row[2]), bool(row[3])) for row in rows}


def store_features(user: UserState, photos: Sequence[PhotoFeatures]) -> None:
    """Store the analyses of a batch in one transaction, each replacing its photo's earlier row."""
    owner = user.owner_id
    stamp = now()
    with _writing(user.config_dir) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO photo_features (owner_id, asset_id, preview_version, features_version, failure, "
            "analyzed_at, color, gray) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    owner,
                    each.asset_id,
                    each.preview_version,
                    each.features_version,
                    each.failure,
                    stamp,
                    each.color,
                    each.gray,
                )
                for each in photos
            ],
        )


def drop_missing_features(user: UserState, present: Collection[str]) -> None:
    """Drop the rows of the photos that are not in `present`."""
    owner = user.owner_id
    with _writing(user.config_dir) as conn:
        rows = conn.execute("SELECT asset_id FROM photo_features WHERE owner_id = ?", (owner,)).fetchall()
        conn.executemany(
            "DELETE FROM photo_features WHERE owner_id = ? AND asset_id = ?",
            [(owner, str(row[0])) for row in rows if str(row[0]) not in present],
        )
