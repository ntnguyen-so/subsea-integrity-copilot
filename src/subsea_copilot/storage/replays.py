"""Replay sessions, observations, history corpus, windows, episodes, and monitor leases."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from pydantic import JsonValue

from ..contracts import (
    CanonicalObservation,
    MonitoringEpisode,
    RawRecord,
    ReplaySession,
    WindowSnapshot,
    utc_now,
)
from .base import StoreCore
from .errors import REPLAY_SOURCE_FIELDS, Conflict, ScopeError, history_search_query


class ReplayStoreMixin(StoreCore):
    """Persistence for replays, raw/canonical observations, history, windows, and episodes."""

    def create_replay(self, session: ReplaySession) -> ReplaySession:
        """Return current controls on retry only when the immutable creation inputs match."""
        self._scope(session)
        with self._tx() as conn:
            inserted = conn.execute(
                "INSERT INTO subsea.replays (tenant_id,site_id,id,payload,version)"
                " VALUES (%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id,site_id,id) DO NOTHING RETURNING id",
                (
                    self.tenant_id,
                    self.site_id,
                    session.id,
                    Jsonb(session.model_dump(mode="json")),
                    session.version,
                ),
            ).fetchone()
            if inserted is None:
                previous = self._get(conn, "replays", session.id, ReplaySession, lock=True)
                if any(
                    getattr(previous, field) != getattr(session, field)
                    for field in REPLAY_SOURCE_FIELDS
                ):
                    raise Conflict("idempotency_conflict")
                return previous
            self._event(conn, session.id, "replay.state", session.model_dump(mode="json"))
        return session

    def get_replay(self, id: str) -> ReplaySession:
        with self._tx(read=True) as conn:
            return self._get(conn, "replays", id, ReplaySession)

    def list_replays(self) -> list[ReplaySession]:
        with self._tx(read=True) as conn:
            return [
                ReplaySession.model_validate(row["payload"])
                for row in conn.execute("SELECT payload FROM subsea.replays ORDER BY id")
            ]

    def recorded_investigations(
        self,
        replay: ReplaySession,
        pack_version: str,
    ) -> list[dict[str, Any]]:
        self._scope(replay)
        with self._tx(read=True) as conn:
            return conn.execute(
                """
                SELECT t.id AS task_id, t.state, w.end_seconds AS source_seconds,
                       w.id AS snapshot_id, w.payload->>'input_hash' AS input_hash,
                       t.payload->>'created_at' AS created_at, 'saved' AS origin
                FROM subsea.tasks t
                JOIN subsea.replays r ON r.tenant_id=t.tenant_id AND r.site_id=t.site_id
                    AND r.id=t.generation_id
                JOIN subsea.windows w ON w.tenant_id=t.tenant_id AND w.site_id=t.site_id
                    AND w.id=t.snapshot_id AND w.generation_id=t.generation_id
                WHERE t.parent_id IS NULL AND t.state IN ('SUCCEEDED','ABSTAINED','FAILED')
                    AND t.payload->>'mode'='live'
                    AND r.payload->>'scenario'=%s AND (r.payload->>'seed')::bigint=%s
                    AND r.payload->>'source_version'=%s
                    AND (r.payload->>'epoch')::timestamptz=%s
                    AND (r.payload->>'duration_seconds')::integer=%s
                    AND w.payload->>'pack_version'=%s
                ORDER BY w.end_seconds, t.payload->>'created_at'
                """,
                (
                    replay.scenario,
                    replay.seed,
                    replay.source_version,
                    replay.epoch,
                    replay.duration_seconds,
                    pack_version,
                ),
            ).fetchall()

    def list_monitor_replays(
        self,
        source_version: str,
        hop_seconds: int,
        lateness_seconds: int,
        unavailable_dispatch: Sequence[str],
    ) -> list[ReplaySession]:
        with self._tx(read=True) as conn:
            rows = conn.execute(
                """
                SELECT r.payload FROM subsea.replays r
                WHERE r.payload->>'source_version' = %s
                AND r.payload->>'state' IN ('PLAYING','PAUSED','COMPLETED')
                AND (
                    r.payload->>'state' = 'PLAYING'
                    OR (
                        r.payload->>'investigation_window_id' IS NULL
                        AND (
                            (r.payload->>'last_endpoint')::numeric < LEAST(
                                (r.payload->>'duration_seconds')::numeric,
                                FLOOR(((r.payload->>'clock_seconds')::numeric - %s) / %s) * %s
                            )
                            OR EXISTS (
                                SELECT 1 FROM subsea.episodes e
                                WHERE e.tenant_id=r.tenant_id AND e.site_id=r.site_id
                                AND e.generation_id=r.id
                                AND e.payload->>'pending_window_id' IS NOT NULL
                            )
                        )
                    )
                    OR (
                        r.payload->>'investigation_window_id' IS NOT NULL
                        AND NOT EXISTS (
                            SELECT 1 FROM subsea.tasks t
                            WHERE t.tenant_id=r.tenant_id AND t.site_id=r.site_id
                            AND t.generation_id=r.id AND t.parent_id IS NULL
                            AND t.snapshot_id=r.payload->>'investigation_window_id'
                        )
                        AND NOT EXISTS (
                            SELECT 1 FROM subsea.episodes e
                            WHERE e.tenant_id=r.tenant_id AND e.site_id=r.site_id
                            AND e.generation_id=r.id
                            AND e.payload->>'current_window_id'
                                = r.payload->>'investigation_window_id'
                            AND e.payload->>'dispatch_status' = ANY(%s)
                        )
                    )
                )
                ORDER BY r.id
                """,
                (
                    source_version,
                    lateness_seconds,
                    hop_seconds,
                    hop_seconds,
                    list(unavailable_dispatch),
                ),
            )
            return [ReplaySession.model_validate(row["payload"]) for row in rows]

    def save_replay(
        self, session: ReplaySession, expected_version: int | None = None
    ) -> ReplaySession:
        self._scope(session)
        with self._tx() as conn:
            previous = self._generation(conn, session.id)
            return self._save_replay(
                conn,
                session,
                previous,
                session.version if expected_version is None else expected_version,
            )

    def _save_replay(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        session: ReplaySession,
        previous: ReplaySession,
        expected_version: int,
    ) -> ReplaySession:
        if previous.version != expected_version:
            raise Conflict("version_conflict")
        for field in ("created_at", *REPLAY_SOURCE_FIELDS):
            if getattr(previous, field) != getattr(session, field):
                raise Conflict("generation_identity_conflict")
        for window_id in (session.latest_window_id, session.investigation_window_id):
            if window_id:
                window = self._get(conn, "windows", window_id, WindowSnapshot)
                if window.generation_id != session.id:
                    raise ScopeError("scope_error")
        saved = session.model_copy(
            update={"version": previous.version + 1, "updated_at": utc_now()}
        )
        conn.execute(
            "UPDATE subsea.replays SET payload=%s,version=%s WHERE id=%s",
            (Jsonb(saved.model_dump(mode="json")), saved.version, saved.id),
        )
        self._event(conn, saved.id, "replay.state", saved.model_dump(mode="json"))
        return saved

    def replay_control_applied(
        self, generation_id: str, idempotency_key: str, action_hash: str
    ) -> bool:
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            existing = conn.execute(
                "SELECT action_hash FROM subsea.control_requests "
                "WHERE generation_id=%s AND idempotency_key=%s",
                (generation_id, idempotency_key),
            ).fetchone()
            if existing and existing["action_hash"] != action_hash:
                raise Conflict("idempotency_conflict")
            return existing is not None

    def save_controlled_replay(
        self,
        session: ReplaySession,
        idempotency_key: str,
        action_hash: str,
        expected_version: int,
    ) -> ReplaySession:
        self._scope(session)
        if not idempotency_key or not action_hash or len(idempotency_key) > 200:
            raise ValueError("Bounded control identity and action hash are required")
        with self._tx() as conn:
            previous = self._generation(conn, session.id)
            existing = conn.execute(
                "SELECT action_hash,payload FROM subsea.control_requests "
                "WHERE generation_id=%s AND idempotency_key=%s",
                (session.id, idempotency_key),
            ).fetchone()
            if existing:
                if existing["action_hash"] != action_hash:
                    raise Conflict("idempotency_conflict")
                return ReplaySession.model_validate(existing["payload"])
            saved = self._save_replay(conn, session, previous, expected_version)
            conn.execute(
                "INSERT INTO subsea.control_requests "
                "(tenant_id,site_id,generation_id,idempotency_key,action_hash,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    self.tenant_id,
                    self.site_id,
                    session.id,
                    idempotency_key,
                    action_hash,
                    Jsonb(saved.model_dump(mode="json")),
                ),
            )
            return saved

    def save_observations(
        self, generation_id: str, records: Sequence[CanonicalObservation]
    ) -> None:
        """Append bounded committed chunks; an interrupted call is safe to retry."""
        rows: list[dict[str, JsonValue]] = []
        for record in records:
            payload = record.model_dump(mode="json")
            rows.append(
                {
                    "identity": record.identity,
                    "raw_hash": self._content_hash(record.original.model_dump(mode="json")),
                    "payload_hash": self._content_hash(payload),
                    "observed_at": payload["observed_at"],
                    "payload": payload,
                }
            )
        # A catch-up batch can contain an entire replay. Preparation must not hold
        # the generation fence, and ingestion must not add a round trip per record.
        if not rows:
            with self._tx() as conn:
                self._generation(conn, generation_id)
            return
        for offset in range(0, len(rows), 512):
            encoded = json.dumps(
                rows[offset : offset + 512],
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            with self._tx() as conn:
                self._generation(conn, generation_id)
                conn.execute(
                    "INSERT INTO subsea.observations "
                    "(tenant_id,site_id,generation_id,identity,raw_hash,payload_hash,"
                    "observed_at,payload) SELECT %s,%s,%s,identity,raw_hash,payload_hash,"
                    "observed_at,payload FROM jsonb_to_recordset(%s::jsonb) AS incoming("
                    "identity text,raw_hash text,payload_hash text,observed_at timestamptz,"
                    "payload jsonb)"
                    " ON CONFLICT DO NOTHING",
                    (self.tenant_id, self.site_id, generation_id, encoded),
                )

    def observations(
        self, generation_id: str, start: datetime | None = None, end: datetime | None = None
    ) -> list[CanonicalObservation]:
        """Read latest masks per raw variant, quarantining all conflicting source identities."""
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            rows = conn.execute(
                "WITH originals AS ("
                " SELECT DISTINCT ON (identity,raw_hash) identity,raw_hash,payload,observed_at "
                " FROM subsea.observations WHERE generation_id=%s "
                " ORDER BY identity,raw_hash,ordinal DESC"
                "), marked AS (SELECT *,count(*) OVER (PARTITION BY identity) AS variants "
                " FROM originals) SELECT * FROM marked "
                "WHERE (%s::timestamptz IS NULL OR observed_at >= %s) "
                "AND (%s::timestamptz IS NULL OR observed_at < %s)",
                (generation_id, start, start, end, end),
            ).fetchall()
            result = []
            for row in rows:
                record = CanonicalObservation.model_validate(row["payload"])
                if row["variants"] > 1:
                    record = record.model_copy(update={"validity": "conflicted", "value": None})
                result.append(record)
            return sorted(result, key=lambda item: (item.observed_at, item.identity, item.id))

    def sensor_records(
        self,
        generation_id: str,
        sensor_id: str | list[str],
        start: datetime,
        end: datetime,
        received_until: datetime,
    ) -> list[RawRecord]:
        """Read a sensor group, retaining arrival-visible conflicts outside the event window."""
        selected_ids = [sensor_id] if isinstance(sensor_id, str) else sensor_id
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            rows = conn.execute(
                "WITH selected AS ("
                " SELECT DISTINCT identity FROM subsea.observations "
                " WHERE generation_id=%s AND observed_at >= %s AND observed_at < %s "
                " AND payload->>'sensor_id'=ANY(%s::text[]) "
                " AND (payload->>'received_at')::timestamptz <= %s"
                ") SELECT DISTINCT ON (o.identity,o.raw_hash) o.payload->'original' AS original "
                "FROM subsea.observations o WHERE o.generation_id=%s "
                "AND o.identity=ANY(ARRAY(SELECT identity FROM selected)) "
                "AND (o.payload->>'received_at')::timestamptz <= %s "
                "ORDER BY o.identity,o.raw_hash,o.ordinal DESC",
                (
                    generation_id,
                    start,
                    end,
                    selected_ids,
                    received_until,
                    generation_id,
                    received_until,
                ),
            ).fetchall()
            return [RawRecord.model_validate(row["original"]) for row in rows]

    def install_history(self, documents: list[dict[str, Any]]) -> str:
        """Pin a content-addressed corpus; insertion retries cannot replace old document bodies."""
        ordered = sorted(documents, key=lambda row: row["id"])
        encoded_documents: list[JsonValue] = list(ordered)
        version = self._content_hash(encoded_documents)
        with self._tx() as conn:
            for document in documents:
                conn.execute(
                    "INSERT INTO subsea.history_documents "
                    "(tenant_id,site_id,corpus_version,id,available_at,authored_at,"
                    "effective_from,asset_ids,scenarios,payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (
                        self.tenant_id,
                        self.site_id,
                        version,
                        document["id"],
                        document["available_at"],
                        document["authored_at"],
                        document["effective_from"],
                        document["asset_ids"],
                        document["scenarios"],
                        Jsonb(document),
                    ),
                )
                retained = conn.execute(
                    "SELECT payload FROM subsea.history_documents "
                    "WHERE corpus_version=%s AND id=%s",
                    (version, document["id"]),
                ).fetchone()
                if retained is None or retained["payload"] != document:
                    raise Conflict("immutable_history")
        return version

    def history_documents(
        self,
        generation_id: str,
        version: str,
        as_of: datetime,
        *,
        query: str | None = None,
        assets: list[str] | None = None,
        ids: list[str] | None = None,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Rank bounded search hits, or retrieve all incident-visible explicit IDs."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 256:
            raise ValueError("History retrieval limit must be between 1 and 256.")
        if limit > 6 and not self.qualification:
            raise ValueError("Larger candidate pools require an explicit qualification store.")
        query = history_search_query(query) if query is not None else None
        with self._tx(read=True) as conn:
            replay = self._get(conn, "replays", generation_id, ReplaySession)
            rows = conn.execute(
                "SELECT payload FROM subsea.history_documents "
                "WHERE corpus_version=%s AND available_at<=%s AND authored_at<=%s "
                "AND effective_from<=%s AND (cardinality(scenarios)=0 OR %s=ANY(scenarios)) "
                "AND (%s::text[] IS NULL OR asset_ids && %s::text[]) "
                "AND (%s::text[] IS NULL OR id=ANY(%s::text[])) "
                "AND (%s::text IS NULL OR search_vector @@ websearch_to_tsquery('english',%s)) "
                "ORDER BY (payload->>'status'='approved') DESC, "
                "ts_rank(search_vector,websearch_to_tsquery('english',coalesce(%s,''))) DESC, "
                "effective_from DESC,id LIMIT %s",
                (
                    version,
                    as_of,
                    as_of,
                    as_of,
                    replay.scenario,
                    assets,
                    assets,
                    ids,
                    ids,
                    query,
                    query,
                    query,
                    limit if ids is None else len(ids),
                ),
            ).fetchall()
            return [row["payload"] for row in rows]

    def save_window(self, snapshot: WindowSnapshot) -> WindowSnapshot:
        """Append evidence once, enforcing a same-interval predecessor chain for revisions."""
        self._scope(snapshot)
        with self._tx() as conn:
            self._generation(conn, snapshot.generation_id)
            old = conn.execute(
                "SELECT payload FROM subsea.windows WHERE id=%s", (snapshot.id,)
            ).fetchone()
            if old:
                if old["payload"] != snapshot.model_dump(mode="json"):
                    raise Conflict("immutable_evidence")
                return WindowSnapshot.model_validate(old["payload"])
            if snapshot.predecessor_id:
                prior = self._get(conn, "windows", snapshot.predecessor_id, WindowSnapshot)
                if (
                    prior.generation_id,
                    prior.end_seconds,
                    prior.revision + 1,
                    prior.window_start,
                    prior.window_end,
                ) != (
                    snapshot.generation_id,
                    snapshot.end_seconds,
                    snapshot.revision,
                    snapshot.window_start,
                    snapshot.window_end,
                ):
                    raise Conflict("revision_conflict")
            elif snapshot.revision != 1:
                raise Conflict("revision_conflict")
            conn.execute(
                "INSERT INTO subsea.windows "
                "(tenant_id,site_id,id,generation_id,end_seconds,revision,predecessor_id,payload)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    self.tenant_id,
                    self.site_id,
                    snapshot.id,
                    snapshot.generation_id,
                    snapshot.end_seconds,
                    snapshot.revision,
                    snapshot.predecessor_id,
                    Jsonb(snapshot.model_dump(mode="json")),
                ),
            )
            self._event(
                conn,
                snapshot.generation_id,
                "window.revised" if snapshot.predecessor_id else "window.completed",
                {"window_id": snapshot.id, "revision": snapshot.revision},
                snapshot_id=snapshot.id,
                simulated_seconds=snapshot.clock_seconds,
            )
        return snapshot

    def get_window(self, id: str) -> WindowSnapshot:
        with self._tx(read=True) as conn:
            return self._get(conn, "windows", id, WindowSnapshot)

    def list_windows(self, generation_id: str, limit: int = 120) -> list[WindowSnapshot]:
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            return [
                WindowSnapshot.model_validate(row["payload"])
                for row in conn.execute(
                    "SELECT DISTINCT ON (end_seconds) payload FROM subsea.windows "
                    "WHERE generation_id=%s ORDER BY end_seconds DESC,revision DESC LIMIT %s",
                    (generation_id, max(0, min(limit, 1000))),
                )
            ]

    def save_episode(self, episode: MonitoringEpisode) -> MonitoringEpisode:
        self._scope(episode)
        with self._tx() as conn:
            self._generation(conn, episode.generation_id)
            for id in (
                episode.basis_window_id,
                episode.current_window_id,
                episode.pending_window_id,
            ):
                if id and self._get(conn, "windows", id, WindowSnapshot).generation_id != (
                    episode.generation_id
                ):
                    raise ScopeError("scope_error")
            previous = conn.execute(
                "SELECT payload FROM subsea.episodes WHERE id=%s", (episode.id,)
            ).fetchone()
            if previous and previous["payload"]["generation_id"] != episode.generation_id:
                raise ScopeError("scope_error")
            if previous and previous["payload"]["basis_window_id"] != episode.basis_window_id:
                raise Conflict("episode_basis_conflict")
            count = conn.execute(
                "SELECT count(*) AS n FROM subsea.tasks WHERE episode_id=%s "
                "AND parent_id IS NULL AND automatic",
                (episode.id,),
            ).fetchone()
            assert count
            episode = episode.model_copy(update={"auto_roots": int(count["n"])})
            conn.execute(
                "INSERT INTO subsea.episodes (tenant_id,site_id,id,generation_id,payload)"
                " VALUES (%s,%s,%s,%s,%s) ON CONFLICT (tenant_id,site_id,id)"
                " DO UPDATE SET payload=excluded.payload",
                (
                    self.tenant_id,
                    self.site_id,
                    episode.id,
                    episode.generation_id,
                    Jsonb(episode.model_dump(mode="json")),
                ),
            )
            self._event(
                conn,
                episode.generation_id,
                "episode.changed",
                episode.model_dump(mode="json"),
                snapshot_id=episode.current_window_id,
            )
        return episode

    def list_episodes(self, generation_id: str) -> list[MonitoringEpisode]:
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            return [
                MonitoringEpisode.model_validate(row["payload"])
                for row in conn.execute(
                    "SELECT payload FROM subsea.episodes WHERE generation_id=%s ORDER BY id",
                    (generation_id,),
                )
            ]

    def acquire_monitor_lease(self, generation_id: str, owner: str, ttl_seconds: int = 10) -> bool:
        if not owner or ttl_seconds <= 0:
            raise ValueError("A lease owner and positive TTL are required")
        with self._tx() as conn:
            self._generation(conn, generation_id)
            return (
                conn.execute(
                    "INSERT INTO subsea.monitor_leases "
                    "(tenant_id,site_id,generation_id,owner,expires_at)"
                    " VALUES (%s,%s,%s,%s,clock_timestamp()+%s*interval '1 second')"
                    " ON CONFLICT (tenant_id,site_id,generation_id) DO UPDATE "
                    "SET owner=excluded.owner,expires_at=excluded.expires_at "
                    "WHERE monitor_leases.owner=excluded.owner "
                    "OR monitor_leases.expires_at<=clock_timestamp() RETURNING owner",
                    (self.tenant_id, self.site_id, generation_id, owner, ttl_seconds),
                ).fetchone()
                is not None
            )

    def release_monitor_lease(self, generation_id: str, owner: str) -> None:
        with self._tx() as conn:
            self._generation(conn, generation_id)
            conn.execute(
                "DELETE FROM subsea.monitor_leases WHERE generation_id=%s AND owner=%s",
                (generation_id, owner),
            )
