"""Store recorded workouts and guard explicit Garmin upload attempts."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import CONF_ADDRESS, CONF_GARMIN_ACCOUNT, DOMAIN, SIGNAL_WORKOUT_UPDATED
from .fit_export import encode_workout
from .garmin_upload import (
    GARMIN_UPLOAD_ACTION,
    async_upload_workout,
    garmin_account,
    garmin_account_ready,
)
from .workout_intervals import combine_intervals, overlapping_workouts
from .workout_recorder import matches_memory_totals, matches_memory_workout_type, summary_identity

_LOGGER = logging.getLogger(__name__)
_UNCERTAIN = "The upload outcome is uncertain. Check Garmin before retrying."
REVIEW_STATUSES = frozenset({"ready", "needs_review"})
_RESOLVED_STATUSES = ("uploaded", "kept_local")
_REVIEW_FIELDS = {"status", "error", "upload_attempt", "garmin_entity_id"}


class WorkoutError(Exception):
    """A workout could not be read or its upload could not be authorized."""


def _summary_identity(workout: dict) -> tuple | None:
    if workout.get("pm5_log_date") is None or workout.get("pm5_log_time") is None:
        return None
    return summary_identity(
        workout["address"],
        workout["pm5_log_date"],
        workout["pm5_log_time"],
        workout["elapsed_seconds"],
        workout["distance_m"],
    )


def _matches_logged_memory(row: dict, workout: dict) -> bool:
    """Cross-check a stored result against a workout with a known PM log minute."""
    if (
        row.get("pm5_log_date") != workout["pm5_log_date"]
        or row.get("pm5_log_time") != workout["pm5_log_time"]
        or row["address"].upper() != workout["address"].upper()
        or not matches_memory_workout_type(row.get("workout_type"), workout.get("workout_type"))
    ):
        return False
    saved_address = row.get("pm5_memory_address")
    new_address = workout.get("pm5_memory_address")
    if saved_address is not None and new_address is not None and saved_address != new_address:
        return False
    return matches_memory_totals(
        row["elapsed_seconds"], row["distance_m"],
        workout["elapsed_seconds"], workout["distance_m"],
    )


def _matches_capture(capture: dict, summary: dict) -> bool:
    """Correlate a fresh finish with a recording saved before its summary arrived."""
    if (
        capture["address"].upper() != summary["address"].upper()
        or "pm5_log_date" in capture
    ):
        return False
    # The PM clock is set to the nearest minute. Allow for that rounding when
    # comparing its finish minute with wall-clock timestamps from live packets.
    # A rounded-up PM minute can fall after the summary's estimated end time.
    # Older recordings only stored the estimated end.
    minute = summary.get("pm5_end_minute", int(summary["end_time"]) // 60 * 60)
    earliest_end, latest_end = minute - 30, minute + 90
    from_memory = summary.get("summary_source") == "memory"
    if from_memory:
        if not matches_memory_workout_type(capture.get("workout_type"), summary.get("workout_type")):
            return False
        same_totals = matches_memory_totals(
            capture["elapsed_seconds"], capture["distance_m"],
            summary["elapsed_seconds"], summary["distance_m"],
        )
    else:
        same_totals = (
            round(capture["elapsed_seconds"] * 100) == round(summary["elapsed_seconds"] * 100)
            and round(capture["distance_m"] * 10) == round(summary["distance_m"] * 10)
        )
    if same_totals:
        return earliest_end <= capture["end_time"] <= latest_end
    if (
        not capture["partial"]
        or capture["elapsed_seconds"] > summary["elapsed_seconds"]
        or capture["distance_m"] > summary["distance_m"]
    ):
        return False
    # For a truncated capture require its observed track to overlap *every*
    # possible placement of the row in the PM's minute. Two consecutive short
    # workouts in that minute would otherwise look like the same activity.
    duration = summary["elapsed_seconds"]
    return (
        earliest_end <= capture["start_time"] + duration <= latest_end
        and capture["end_time"] > latest_end - duration
        and capture["start_time"] < earliest_end
    )


def _matches_history_duplicate(first: dict, second: dict) -> bool:
    if not overlapping_workouts(first, second):
        return False
    first_type, second_type = first.get("workout_type"), second.get("workout_type")
    if (
        first_type and second_type and first_type != second_type
        and not matches_memory_workout_type(first_type, second_type)
    ):
        return False
    first_key, second_key = _summary_identity(first), _summary_identity(second)
    if first_key and second_key:
        first_record = first.get("pm5_memory_address")
        second_record = second.get("pm5_memory_address")
        return (
            first_key[:3] == second_key[:3]
            and (first_record is None or second_record is None or first_record == second_record)
            and matches_memory_totals(
                first["elapsed_seconds"], first["distance_m"],
                second["elapsed_seconds"], second["distance_m"],
            )
        )
    if first_key and first.get("summary_only") and _matches_capture(second, first):
        return True
    if second_key and second.get("summary_only") and _matches_capture(first, second):
        return True
    # Unlogged copies may lose the last few live packets. Require close
    # agreement on both time range and totals before hiding either row.
    return (
        abs(first["start_time"] - second["start_time"]) <= 5
        and abs(first["end_time"] - second["end_time"]) <= 5
        and abs(first["elapsed_seconds"] - second["elapsed_seconds"]) <= 2
        and abs(first["distance_m"] - second["distance_m"]) <= 2
    )


def history_duplicates(workouts: list[dict]) -> dict[str, str]:
    """Map copies without heart rate to a matching workout on the same PM5."""
    with_heart_rate = defaultdict(list)
    without_heart_rate = []
    for workout in workouts:
        if workout.get("combined_sources"):
            continue
        if workout.get("heart_rate_sample_count") or any(
            workout.get(field) not in (None, 0, 255)
            for field in ("avg_heart_rate_bpm", "min_heart_rate_bpm", "max_heart_rate_bpm")
        ):
            with_heart_rate[workout["address"].upper()].append(workout)
        else:
            without_heart_rate.append(workout)

    duplicates = {}
    for workout in without_heart_rate:
        matches = [
            row for row in with_heart_rate.get(workout["address"].upper(), ())
            if _matches_history_duplicate(workout, row)
        ]
        if len(matches) == 1:
            duplicates[workout["workout_id"]] = matches[0]["workout_id"]
    return duplicates


def _with_track(capture: dict, summary: dict, workout_id: str) -> dict:
    """Keep measured samples, including a track already written to disk."""
    merged = dict(capture)
    merged.update((key, value) for key, value in summary.items() if value is not None)
    for key in _REVIEW_FIELDS:
        merged.pop(key, None)
    # The final live counters can be more precise than the memory totals.
    if summary.get("summary_source") == "memory":
        if matches_memory_totals(
            capture["elapsed_seconds"], capture["distance_m"],
            summary["elapsed_seconds"], summary["distance_m"],
        ):
            merged.update(elapsed_seconds=capture["elapsed_seconds"], distance_m=capture["distance_m"])
        if capture.get("workout_type") is not None:
            merged["workout_type"] = capture["workout_type"]
    merged.update(
        workout_id=workout_id,
        start_time=capture["start_time"],
        end_time=capture["start_time"] + merged["elapsed_seconds"],
        partial=capture["partial"],
        summary_only=False,
        sample_count=capture.get("sample_count", 0),
        heart_rate_sample_count=capture.get("heart_rate_sample_count", 0),
        samples=capture.get("samples"),
    )
    return merged


def _atomic_write(path: Path, data: bytes) -> None:
    """Replace a private file only after the new data has been written."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(temp.name)
    try:
        with temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class WorkoutManager:
    """Keep completed recordings independently of Bluetooth and Garmin."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._directory = Path(hass.config.path(".storage", f"{DOMAIN}_workouts"))
        self._garmin_directory = Path(hass.config.path("garmin_activities", DOMAIN))
        self._workouts: dict[str, dict] = {}
        self._unsaved: dict[str, dict] = {}
        self._summary_keys: set[tuple] = set()
        self._combined_sources: set[str] = set()
        self._lock = asyncio.Lock()
        self.last_error: str | None = None

    async def async_initialize(self) -> None:
        self._workouts, self.last_error = await self.hass.async_add_executor_job(
            self._load_summaries
        )
        self._combined_sources = {
            source for workout in self._workouts.values()
            for source in workout.get("combined_sources", ())
        }
        self._summary_keys = {
            key
            for workout in self._workouts.values()
            if workout.get("summary_source") != "memory"
            and (key := _summary_identity(workout)) is not None
        }

    def _load_summaries(self) -> tuple[dict[str, dict], str | None]:
        workouts = {}
        error = None
        for path in self._directory.glob("*.jsonl"):
            try:
                workout_id = path.stem
                if str(UUID(workout_id, version=4)) != workout_id:
                    continue
                with path.open(encoding="utf-8") as recording:
                    summary = json.loads(recording.readline())
                if (
                    not isinstance(summary, dict)
                    or summary.get("workout_id") != workout_id
                ):
                    raise ValueError("Invalid workout summary")

                summary.update(status="ready", error=None, upload_attempt=0)
                try:
                    upload = json.loads(
                        self._upload_path(workout_id).read_text("utf-8")
                    )
                except FileNotFoundError:
                    pass
                except (ValueError, OSError):
                    # An unreadable upload record may stand for a completed send.
                    summary.update(status="needs_review", error=_UNCERTAIN)
                    _LOGGER.exception(
                        "Could not read upload status for PM5 workout %s", workout_id
                    )
                else:
                    if (
                        isinstance(upload, dict)
                        and upload.get("status") in _RESOLVED_STATUSES
                    ):
                        summary.update(upload)
                    else:
                        if isinstance(upload, dict):
                            summary.update(upload)
                        summary.update(status="needs_review", error=_UNCERTAIN)

                workouts[workout_id] = summary
            except (OSError, ValueError):
                error = "One or more saved workouts could not be read."
                _LOGGER.exception("Could not read PM5 workout %s", path.name)
        return workouts, error

    def _upload_path(self, workout_id: str) -> Path:
        return self._directory / f"{workout_id}.upload.json"

    def _get_summary(self, workout_id: str) -> dict:
        try:
            summary = self._workouts[workout_id]
        except KeyError as err:
            raise WorkoutError("Workout not found.") from err
        if workout_id in self._combined_sources:
            return dict(summary, status="combined")
        return summary

    def get_summary(self, workout_id: str) -> dict:
        """Return the current saved review state for one workout."""
        return dict(self._get_summary(workout_id))

    def workout_options(self, address: str) -> Mapping:
        """Read current review settings for the monitor that recorded a workout."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.disabled_by is None and entry.data[CONF_ADDRESS] == address:
                return entry.options
        return {}

    def list_workouts(self) -> list[dict]:
        """Return compact history for the status panel."""
        return [
            dict(summary)
            for summary in sorted(
                self._workouts.values(),
                key=lambda workout: workout["start_time"],
                reverse=True,
            )
            if summary["workout_id"] not in self._combined_sources
        ]

    async def async_combine_intervals(
        self, interval_ids: list[str], duplicate_ids: list[str], adjust_overlaps: bool
    ) -> dict:
        """Replace selected ready entries in history with one uploadable workout."""
        source_ids = interval_ids + duplicate_ids
        if not interval_ids or len(source_ids) < 2 or len(source_ids) != len(set(source_ids)):
            raise WorkoutError("Select at least two distinct workouts and count at least one interval.")
        async with self._lock:
            sources = [self._get_summary(workout_id) for workout_id in source_ids]
            if any(row["status"] != "ready" or row.get("combined_sources") for row in sources):
                raise WorkoutError("Choose individual workouts that are ready to upload.")
            if len({row["address"].upper() for row in sources}) != 1:
                raise WorkoutError("Choose workouts recorded on the same PM5.")

            intervals = sorted(sources[:len(interval_ids)], key=lambda row: row["start_time"])
            for duplicate in sources[len(interval_ids):]:
                if not any(overlapping_workouts(duplicate, interval) for interval in intervals):
                    raise WorkoutError("A duplicate must overlap an interval you are counting.")
            if not adjust_overlaps and any(
                overlapping_workouts(first, second)
                for first, second in zip(intervals, intervals[1:])
            ):
                raise WorkoutError("Some intervals overlap. Mark duplicates or use interval order.")

            rows = [await self.async_get_workout(row["workout_id"]) for row in intervals]
            combined = combine_intervals(rows, source_ids)
            samples = combined.pop("samples")
            workout_id = combined["workout_id"]
            try:
                await self.hass.async_add_executor_job(
                    self._write_recording, workout_id, combined, samples
                )
            except (OSError, ValueError) as err:
                raise WorkoutError("The combined workout could not be saved.") from err

            self._combined_sources.update(source_ids)
            self._workouts[workout_id] = dict(combined, status="ready", error=None, upload_attempt=0)
            for updated in (*source_ids, workout_id):
                async_dispatcher_send(self.hass, SIGNAL_WORKOUT_UPDATED, updated)
            return self.get_summary(workout_id)

    def has_saved_summary(
        self, address: str, date: int, time: int, elapsed: float, distance: float
    ) -> bool:
        """Include pending saves so a repeated packet cannot queue a second row."""
        key = summary_identity(address, date, time, elapsed, distance)
        return key in self._summary_keys

    def _reconcile(self, workout: dict) -> dict | None:
        """Prefer a known row's ID and its most detailed measurements."""
        recordings = {
            key: row for key, row in (self._workouts | self._unsaved).items()
            if not row.get("combined_sources")
        }
        from_memory = workout.get("summary_source") == "memory"
        if "pm5_log_date" in workout:
            logged = [
                row for row in recordings.values()
                if (from_memory or row.get("summary_source") == "memory")
                and _matches_logged_memory(row, workout)
            ]
            if from_memory and logged:
                if (
                    len(logged) != 1
                    or logged[0].get("pm5_memory_address") is not None
                    or workout.get("pm5_memory_address") is None
                ):
                    return None
                # Associate the physical record with the existing live result.
                # Its address distinguishes consecutive identical short rows.
                previous = logged[0]
                return {
                    **{k: v for k, v in previous.items() if k not in _REVIEW_FIELDS},
                    "pm5_memory_address": workout["pm5_memory_address"],
                    "samples": previous.get("samples"),
                }
            if len(logged) == 1:
                previous = logged[0]
                upgraded = dict(
                    workout, workout_id=previous["workout_id"], summary_source="bluetooth",
                    pm5_memory_address=previous.get("pm5_memory_address"),
                )
                if not previous.get("summary_only") and (
                    workout.get("summary_only")
                    or previous["sample_count"] > workout["sample_count"]
                ):
                    return _with_track(previous, upgraded, previous["workout_id"])
                return upgraded
            if not workout.get("summary_only"):
                return workout
        if workout.get("summary_only"):
            matches = [row for row in recordings.values() if _matches_capture(row, workout)]
        else:
            matches = [
                row for row in recordings.values()
                if row.get("summary_only") and _matches_capture(workout, row)
            ]
        if len(matches) != 1:
            return None if from_memory and matches else workout
        previous = matches[0]
        if workout.get("summary_only"):
            capture, summary = previous, workout
        else:
            capture, summary = workout, previous
        return _with_track(capture, summary, previous["workout_id"])

    def record(self, workout: dict) -> None:
        """Queue a new recording for an immediate private write."""
        if workout["workout_id"] in self._workouts or workout["workout_id"] in self._unsaved:
            return
        key = _summary_identity(workout)
        if key is not None and workout.get("summary_source") != "memory":
            if key in self._summary_keys:
                _LOGGER.debug("Ignored repeated PM5 finish summary for %s", workout["address"])
                return
            self._summary_keys.add(key)
        workout = self._reconcile(workout)
        if workout is None:
            if self._unsaved:
                # A repeated read may be the first opportunity after a disk error.
                self.hass.async_create_task(self.async_flush(), "Retry saving PM5 workouts")
            return
        workout_id = workout["workout_id"]
        self._unsaved[workout_id] = {"time_zone": self.hass.config.time_zone, **workout}
        self.hass.async_create_task(
            self.async_flush(), f"Save PM5 workout {workout_id}"
        )

    async def async_flush(self) -> None:
        async with self._lock:
            for workout_id, workout in list(self._unsaved.items()):
                summary = {
                    key: value for key, value in workout.items() if key != "samples"
                }
                try:
                    await self.hass.async_add_executor_job(
                        self._write_recording, workout_id, summary, workout["samples"]
                    )
                except (OSError, ValueError):
                    _LOGGER.exception("Could not save PM5 workout %s", workout_id)
                    continue
                if workout_id in self._workouts:
                    previous = self._workouts[workout_id]
                    self._workouts[workout_id] = {
                        **summary, **{k: previous[k] for k in _REVIEW_FIELDS if k in previous}
                    }
                else:
                    self._workouts[workout_id] = dict(
                        summary, status="ready", error=None, upload_attempt=0
                    )
                    async_dispatcher_send(self.hass, SIGNAL_WORKOUT_UPDATED, workout_id)
                    if summary.get("summary_source") == "memory":
                        _LOGGER.info(
                            "Recovered workout from PM5 memory (%s): %.1f s, %d m",
                            summary["address"], summary["elapsed_seconds"], summary["distance_m"],
                        )
                _LOGGER.debug(
                    "Saved PM5 workout %s (%s), %.2f s, %.1f m",
                    workout_id, workout["address"], workout["elapsed_seconds"], workout["distance_m"],
                )
                if self._unsaved[workout_id] is workout:
                    del self._unsaved[workout_id]
            if self._unsaved:
                self.last_error = "A completed workout could not be saved."
            elif self.last_error == "A completed workout could not be saved.":
                self.last_error = None

    def _write_recording(
        self, workout_id: str, summary: dict, samples: list[dict] | None
    ) -> None:
        # Read only the first line when loading the history at startup.
        header = json.dumps(summary, separators=(",", ":"), allow_nan=False)
        if samples is None:
            samples = self._read_samples(workout_id)
        track = json.dumps(samples, separators=(",", ":"), allow_nan=False)
        _atomic_write(
            self._directory / f"{workout_id}.jsonl", f"{header}\n{track}\n".encode()
        )

    def _read_samples(self, workout_id: str) -> list[dict]:
        with (self._directory / f"{workout_id}.jsonl").open(
            encoding="utf-8"
        ) as recording:
            recording.readline()
            return json.load(recording)

    async def async_get_workout(self, workout_id: str) -> dict:
        summary = self.get_summary(workout_id)
        try:
            samples = await self.hass.async_add_executor_job(
                self._read_samples, workout_id
            )
        except (OSError, ValueError) as err:
            raise WorkoutError("The saved workout samples could not be read.") from err
        return dict(summary, samples=samples)

    async def async_export(self, workout_id: str) -> bytes:
        workout = await self.async_get_workout(workout_id)
        try:
            return await self.hass.async_add_executor_job(
                encode_workout, workout, workout["time_zone"]
            )
        except (ValueError, OverflowError) as err:
            raise WorkoutError("The workout could not be encoded as FIT.") from err

    async def _save_upload_state(self, workout_id: str, state: dict) -> None:
        # Store.async_save may log write errors without raising them. Here a
        # confirmed write is needed before starting the external service call.
        await self.hass.async_add_executor_job(
            _atomic_write, self._upload_path(workout_id), json.dumps(state).encode()
        )
        self._workouts[workout_id].update(state)

    async def _remove_upload_copy(self, path: Path) -> None:
        try:
            await self.hass.async_add_executor_job(path.unlink, True)
        except OSError:
            _LOGGER.warning("Could not remove temporary PM5 upload %s", path, exc_info=True)

    async def async_upload(
        self,
        workout_id: str,
        entity_id: str | None = None,
        retry: bool = False,
        upload_attempt: int | None = None,
    ) -> dict:
        """Send one approved FIT file to the selected Garmin account."""
        async with self._lock:
            summary = self._get_summary(workout_id)
            if summary["status"] in ("uploading", "uploaded"):
                return dict(summary)
            if summary["status"] == "kept_local":
                raise WorkoutError("This workout was marked to be kept locally.")
            if summary["status"] == "combined":
                raise WorkoutError("Upload the combined workout from the history.")
            if summary["status"] == "needs_review" and (
                not retry or upload_attempt != summary["upload_attempt"]
            ):
                raise WorkoutError(_UNCERTAIN)
            if not self.hass.services.has_service(*GARMIN_UPLOAD_ACTION):
                raise WorkoutError("The Garmin Connect upload action is unavailable.")
            if entity_id is None:
                if summary["status"] == "needs_review":
                    # A retry without an override stays on the original destination.
                    entity_id = summary.get("garmin_entity_id")
                else:
                    options = self.workout_options(summary["address"])
                    account = garmin_account(
                        self.hass, options.get(CONF_GARMIN_ACCOUNT)
                    )
                    entity_id = account["entity_id"] if account else None
            if entity_id is None:
                raise WorkoutError(
                    "Select a Garmin Connect account or configure a default."
                )
            if not garmin_account_ready(self.hass, entity_id):
                raise WorkoutError("Select an available Garmin Connect account.")

            fit = await self.async_export(workout_id)
            # Garmin Connect accepts upload files under garmin_activities/.
            path = self._garmin_directory / f"{workout_id}-{uuid4().hex}.fit"
            attempt = {
                "status": "uploading",
                "error": None,
                "upload_attempt": summary["upload_attempt"] + 1,
                "garmin_entity_id": entity_id,
            }
            try:
                await self.hass.async_add_executor_job(_atomic_write, path, fit)
                await self._save_upload_state(workout_id, attempt)
            except asyncio.CancelledError:
                await self._remove_upload_copy(path)
                raise
            except OSError as err:
                await self._remove_upload_copy(path)
                raise WorkoutError(
                    "The upload could not be prepared in local storage."
                ) from err

        try:
            await async_upload_workout(self.hass, path, entity_id)
        except asyncio.CancelledError:
            await self._finish_upload(
                workout_id, dict(attempt, status="needs_review", error=_UNCERTAIN)
            )
            raise
        except Exception as err:
            _LOGGER.warning(
                "Garmin upload failed for PM5 workout %s", workout_id, exc_info=True
            )
            await self._finish_upload(
                workout_id, dict(attempt, status="needs_review", error=_UNCERTAIN)
            )
            raise WorkoutError(_UNCERTAIN) from err
        finally:
            await self._remove_upload_copy(path)

        await self._finish_upload(workout_id, dict(attempt, status="uploaded"))
        return dict(self._get_summary(workout_id))

    async def async_keep_workout(self, workout_id: str) -> None:
        """Decline a Garmin upload and retain the recording and its FIT export."""
        async with self._lock:
            summary = self._get_summary(workout_id)
            if summary["status"] == "kept_local":
                return
            if summary["status"] not in REVIEW_STATUSES:
                raise WorkoutError(
                    "A workout already uploading or sent cannot be skipped."
                )
            state = {
                "status": "kept_local",
                "error": None,
                "upload_attempt": summary["upload_attempt"],
            }
            if "garmin_entity_id" in summary:
                state["garmin_entity_id"] = summary["garmin_entity_id"]
            try:
                await self._save_upload_state(workout_id, state)
            except OSError as err:
                raise WorkoutError("The review decision could not be saved.") from err
            async_dispatcher_send(self.hass, SIGNAL_WORKOUT_UPDATED, workout_id)

    async def _finish_upload(self, workout_id: str, state: dict) -> None:
        async with self._lock:
            try:
                await self._save_upload_state(workout_id, state)
            except OSError as err:
                _LOGGER.exception(
                    "Could not save upload status for PM5 workout %s", workout_id
                )
                self._workouts[workout_id].update(
                    status="needs_review", error=_UNCERTAIN
                )
                raise WorkoutError(_UNCERTAIN) from err
            finally:
                async_dispatcher_send(self.hass, SIGNAL_WORKOUT_UPDATED, workout_id)
