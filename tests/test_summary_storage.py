"""Exercise PM5 summary recovery through local storage and FIT export."""

import asyncio
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from garmin_fit_sdk import Decoder, Stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.c2_pm5 import PM5Coordinator
from custom_components.c2_pm5.memory_record import StoredWorkout
from custom_components.c2_pm5.workout_manager import (
    WorkoutError,
    WorkoutManager,
    history_duplicates,
)
from custom_components.c2_pm5.workout_recorder import WorkoutRecorder


class SummaryStorageTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant(self.enterContext(TemporaryDirectory()))
        self.manager = WorkoutManager(self.hass)
        self.address = "AA:BB:CC:DD:EE:FF"
        self.now = datetime(2026, 11, 21, 19, 27, 54, tzinfo=timezone.utc).timestamp()
        self.signal = self.enterContext(
            patch("custom_components.c2_pm5.workout_manager.async_dispatcher_send")
        )

    def summary(self, duration=120, distance=500):
        return {
            "workout_id": str(uuid4()),
            "name": "RowErg",
            "address": self.address,
            "start_time": self.now - duration,
            "end_time": self.now,
            "elapsed_seconds": duration,
            "distance_m": distance,
            "pm5_log_date": 0x355B,
            "pm5_log_time": 0x131B,
            "avg_heart_rate_bpm": 120,
            "partial": True,
            "summary_only": True,
            "samples": [],
            "sample_count": 0,
            "heart_rate_sample_count": 0,
        }

    def capture(self, duration=100, distance=400):
        start = self.now - 120
        return {
            "workout_id": str(uuid4()),
            "address": self.address,
            "name": "RowErg",
            "start_time": start,
            "end_time": start + duration,
            "elapsed_seconds": duration,
            "distance_m": distance,
            "partial": True,
            "sample_count": 1,
            "heart_rate_sample_count": 1,
            "samples": [{"timestamp": start + duration, "distance_m": distance, "heart_rate_bpm": 112}],
        }

    def recover_memory(self, duration=120.0, distance=500, address=4096, *, workout_type="Just Row"):
        stored = StoredWorkout(
            workout_type=workout_type, pm_time=datetime(2026, 11, 21, 19, 27),
            duration_s=duration, distance_m=distance, splits=1, record_address=address,
        )
        recorder = WorkoutRecorder(
            self.hass.loop, self.address, "RowErg", self.manager.record
        )
        recorder.recover_memory(stored, self.now + 7 * 86400)

    async def test_combine_six_ready_intervals_preserves_rest_and_local_workouts(self):
        rows = []
        for index in range(7):
            start = self.now + 150 * index
            row = self.capture(duration=120, distance=500)
            row.update(
                start_time=start, end_time=start + 120, partial=False,
                samples=[{"timestamp": start + 120, "distance_m": 500, "heart_rate_bpm": 112}],
            )
            self.manager.record(row)
            rows.append(row["workout_id"])
        await self.hass.async_block_till_done()
        kept = rows.pop()
        await self.manager.async_keep_workout(kept)
        with self.assertRaisesRegex(WorkoutError, "ready to upload"):
            await self.manager.async_combine_intervals([rows[0], kept], [], False)

        combined = await self.manager.async_combine_intervals(rows, [], False)
        self.assertEqual(combined["status"], "ready")
        self.assertEqual(combined["distance_m"], 3000)
        self.assertEqual(combined["elapsed_seconds"], 870)
        self.assertEqual(combined["timer_seconds"], 720)
        self.assertEqual(combined["heart_rate_sample_count"], 6)
        restarted = WorkoutManager(self.hass)
        await restarted.async_initialize()
        self.assertEqual(
            {row["workout_id"]: row["status"] for row in restarted.list_workouts()},
            {kept: "kept_local", combined["workout_id"]: "ready"},
        )
        with self.assertRaisesRegex(WorkoutError, "combined workout"):
            await restarted.async_upload(rows[0])
        fit = await restarted.async_export(combined["workout_id"])
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
        self.assertFalse(errors)
        self.assertEqual(len(messages["session_mesgs"]), 1)
        session = messages["session_mesgs"][0]
        laps = messages["lap_mesgs"]
        self.assertEqual(session["num_laps"], 6)
        self.assertEqual([lap["total_distance"] for lap in laps], [500] * 6)
        self.assertEqual([lap["total_elapsed_time"] for lap in laps], [150] * 5 + [120])
        self.assertEqual(sum(lap["total_elapsed_time"] for lap in laps), session["total_elapsed_time"])
        self.assertEqual(sum(lap["total_timer_time"] for lap in laps), session["total_timer_time"])
        for previous, following in zip(laps, laps[1:]):
            self.assertEqual(previous["timestamp"], following["start_time"])
        self.assertEqual([row["distance"] for row in messages["record_mesgs"]], list(range(500, 3001, 500)))
        self.assertEqual(len(messages["event_mesgs"]), 12)

    async def test_combining_overlapping_rows_requires_a_choice(self):
        full, duplicate = self.summary(), self.capture()
        duplicate.update(partial=False, heart_rate_sample_count=0, samples=[], sample_count=0)
        self.manager.record(full)
        self.manager.record(duplicate)
        await self.hass.async_block_till_done()
        interval, repeat = full["workout_id"], duplicate["workout_id"]
        with self.assertRaisesRegex(WorkoutError, "overlap"):
            await self.manager.async_combine_intervals([interval, repeat], [], False)
        self.assertEqual(len(self.manager.list_workouts()), 2)

        combined = await self.manager.async_combine_intervals([interval], [repeat], False)
        self.assertEqual(combined["distance_m"], full["distance_m"])
        self.assertTrue(combined["summary_only"])
        fit = await self.manager.async_export(combined["workout_id"])
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
        self.assertFalse(errors)
        self.assertEqual(messages["record_mesgs"][0]["distance"], full["distance_m"])

    async def test_interval_order_keeps_durations_and_known_rest_after_an_overlap(self):
        rows = []
        for offset in (0, 40, 130):
            start = self.now + offset
            row = self.capture(duration=60, distance=200)
            row.update(start_time=start, end_time=start + 60, samples=[])
            self.manager.record(row)
            rows.append(row["workout_id"])
        await self.hass.async_block_till_done()

        workout = await self.manager.async_combine_intervals(rows, [], True)
        self.assertEqual(workout["elapsed_seconds"], 210)
        self.assertEqual(workout["timer_seconds"], 180)
        self.assertEqual(workout["distance_m"], 600)
        self.assertEqual(
            [lap["start_time"] - self.now for lap in workout["laps"]], [0, 60, 150]
        )

    async def test_historical_memory_one_week_later_survives_restart_and_replay(self):
        self.recover_memory()
        self.recover_memory()
        await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual(row["end_time"], self.now - 54)
        self.assertEqual(row["start_time"], self.now - 54 - 120)
        self.assertEqual(row["summary_source"], "memory")
        self.assertTrue(row["partial"] and row["summary_only"])
        self.assertEqual((row["sample_count"], row["heart_rate_sample_count"]), (0, 0))
        fit = await self.manager.async_export(row["workout_id"])
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
        self.assertFalse(errors)
        self.assertEqual(messages["session_mesgs"][0]["total_distance"], 500)
        self.assertEqual(messages["lap_mesgs"][0]["total_elapsed_time"], 120)
        await self.manager.async_keep_workout(row["workout_id"])
        self.manager = WorkoutManager(self.hass)
        await self.manager.async_initialize()
        self.signal.reset_mock()
        self.recover_memory()
        await self.hass.async_block_till_done()
        [replayed] = self.manager.list_workouts()
        self.assertEqual(replayed["workout_id"], row["workout_id"])
        self.assertEqual(replayed["status"], "kept_local")
        self.signal.assert_not_called()

    async def test_memory_deduplicates_precise_live_finish_and_distinct_memory_locations(self):
        live = self.summary(120.09, 500.8)
        self.manager.record(live)
        self.recover_memory()
        self.recover_memory(address=4178)
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.manager.list_workouts()), 2)
        row = self.manager.get_summary(live["workout_id"])
        self.assertEqual(row["pm5_memory_address"], 4096)
        self.assertEqual((row["elapsed_seconds"], row["distance_m"]), (120.09, 500.8))
        self.assertEqual(row["avg_heart_rate_bpm"], 120)
        self.assertEqual(self.signal.call_count, 2)

    async def test_memory_does_not_merge_another_workout_type_at_the_same_minute(self):
        live = self.summary()
        live["workout_type"] = "Fixed distance (splits)"
        self.manager.record(live)
        self.recover_memory()
        await self.hass.async_block_till_done()
        self.assertCountEqual(
            [workout["workout_type"] for workout in self.manager.list_workouts()],
            ["Fixed distance (splits)", "Just Row"],
        )

    async def test_fixed_distance_memory_replay_and_live_summary_share_one_row(self):
        self.recover_memory(workout_type="Fixed distance")
        await self.hass.async_block_till_done()
        [recovered] = self.manager.list_workouts()
        await self.manager.async_keep_workout(recovered["workout_id"])
        self.recover_memory(workout_type="Fixed distance")
        live = self.summary(120.06, 500)
        live["workout_type"] = "Fixed distance (splits)"
        self.manager.record(live)
        await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual(row["workout_id"], recovered["workout_id"])
        self.assertEqual(row["status"], "kept_local")
        self.assertEqual(row["elapsed_seconds"], 120.06)

    async def test_memory_before_live_summary_keeps_resolved_track_and_precise_totals(self):
        capture = self.capture()
        self.manager.record(capture)
        await self.hass.async_block_till_done()
        workout_id = capture["workout_id"]
        await self.manager.async_keep_workout(workout_id)
        self.signal.reset_mock()
        self.recover_memory()
        await self.hass.async_block_till_done()
        [partial] = self.manager.list_workouts()
        self.assertEqual((partial["workout_id"], partial["distance_m"]), (workout_id, 500))
        self.manager = WorkoutManager(self.hass)
        await self.manager.async_initialize()
        # A live 0x39 is more precise than memory and also carries HR.
        self.manager.record(self.summary(120.06, 500.4))
        await self.hass.async_block_till_done()
        self.recover_memory()
        await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual((row["workout_id"], row["status"]), (workout_id, "kept_local"))
        self.assertFalse(row["summary_only"])
        self.assertEqual((row["elapsed_seconds"], row["distance_m"]), (120.06, 500.4))
        self.assertEqual(row["avg_heart_rate_bpm"], 120)
        self.assertEqual((await self.manager.async_get_workout(workout_id))["samples"], capture["samples"])
        self.signal.assert_not_called()

    async def test_memory_after_live_without_log_minute_keeps_precise_track(self):
        capture = self.capture(120.06, 500.4)
        capture.update(partial=False, workout_type="JustRow (splits)")
        self.manager.record(capture)
        self.recover_memory()
        await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual(row["workout_id"], capture["workout_id"])
        self.assertFalse(row["partial"] or row["summary_only"])
        self.assertEqual(row["workout_type"], capture["workout_type"])
        self.assertEqual((row["elapsed_seconds"], row["distance_m"]), (120.06, 500.4))
        self.assertEqual((await self.manager.async_get_workout(row["workout_id"]))["samples"], capture["samples"])
        self.signal.assert_called_once()

    async def test_shorter_ble_replay_preserves_existing_samples_on_memory_recovered_row(self):
        capture = self.capture()
        capture["samples"].insert(0, {"timestamp": capture["start_time"] + 1, "distance_m": 2})
        capture["sample_count"] = 2
        self.manager.record(capture)
        self.recover_memory()
        await self.hass.async_block_till_done()
        self.signal.reset_mock()
        live = self.summary(120.08, 500.6)
        live.update(
            summary_only=False, samples=[{"timestamp": self.now, "distance_m": 500.6}],
            sample_count=1, heart_rate_sample_count=0,
        )
        self.manager.record(live)
        await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual((row["elapsed_seconds"], row["distance_m"]), (120.08, 500.6))
        self.assertEqual(row["avg_heart_rate_bpm"], 120)
        self.assertEqual((row["sample_count"], row["heart_rate_sample_count"]), (2, 1))
        workout = await self.manager.async_get_workout(capture["workout_id"])
        self.assertEqual(workout["samples"], capture["samples"])
        self.signal.assert_not_called()

    async def test_repeated_memory_read_retries_failed_write(self):
        with patch.object(self.manager, "_write_recording", side_effect=OSError("disk full")):
            with self.assertLogs("custom_components.c2_pm5.workout_manager", level="ERROR"):
                self.recover_memory()
                await self.hass.async_block_till_done()
        self.assertFalse(self.manager.list_workouts())
        with self.assertLogs("custom_components.c2_pm5.workout_manager", level="INFO") as log:
            self.recover_memory()
            await self.hass.async_block_till_done()
            self.recover_memory()
            await self.hass.async_block_till_done()
        self.assertEqual(len(log.records), 1)
        self.assertIn("Recovered workout from PM5 memory", log.output[0])
        self.assertEqual(len(self.manager.list_workouts()), 1)
        self.signal.assert_called_once()

    async def test_direct_and_multiplexed_packets_through_coordinator(self):
        coordinator = PM5Coordinator(
            self.hass, Mock(spec=ConfigEntry, title="PM5"), self.address, "RowErg", self.manager
        )
        session = coordinator.session
        # 0x3A can precede 0x39 and use a different notification stream.
        extra = bytearray.fromhex("5b351b13") + bytearray(14)
        extra[9:11] = (180).to_bytes(2, "little")
        primary = bytearray.fromhex("5b351b13") + bytearray(16)
        primary[4:7] = (12000).to_bytes(3, "little")
        primary[7:10] = (5000).to_bytes(3, "little")
        with patch("custom_components.c2_pm5.time", return_value=self.now):
            session._handle_0080(session._uuid80, bytearray([0x3A]) + extra)
            session._handle_0039(session._uuid39, primary)
        coordinator.recorder.close()
        await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual((row["elapsed_seconds"], row["distance_m"]), (120, 500))
        self.assertTrue(row["summary_only"])
        self.assertEqual(row["avg_power_w"], 180)
        self.assertEqual(row["sample_count"], 0)
        self.signal.assert_called_once()

    async def test_summary_dedup_before_write_and_after_restart_and_fit(self):
        row = self.summary()
        self.manager.record(row)
        self.manager.record(self.summary())
        await self.hass.async_block_till_done()
        self.signal.assert_called_once()
        self.manager = WorkoutManager(self.hass)
        await self.manager.async_initialize()
        self.assertTrue(self.manager.has_saved_summary(self.address, 0x355B, 0x131B, 120, 500))
        self.manager.record(self.summary())
        self.manager.record(self.summary(22, 63))  # another finish in the same minute
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.manager.list_workouts()), 2)
        self.assertEqual(self.signal.call_count, 2)
        fit = await self.manager.async_export(row["workout_id"])
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
        self.assertFalse(errors)
        [endpoint] = messages["record_mesgs"]
        self.assertEqual(endpoint["distance"], 500)
        for field in ("heart_rate", "power", "cadence"):
            self.assertNotIn(field, endpoint)
        self.assertEqual(messages["session_mesgs"][0]["avg_heart_rate"], 120)
        self.assertEqual(messages["lap_mesgs"][0]["total_elapsed_time"], 120)

    async def test_history_prefers_the_duplicate_with_heart_rate_after_restart(self):
        captured = self.capture()
        duplicate = self.capture(duration=99.5, distance=399.5)
        duplicate["heart_rate_sample_count"] = 0
        duplicate["samples"][0].pop("heart_rate_bpm")
        self.manager.record(captured)
        self.manager.record(duplicate)
        await self.hass.async_block_till_done()

        self.manager = WorkoutManager(self.hass)
        await self.manager.async_initialize()
        rows = self.manager.list_workouts()
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            history_duplicates(rows), {duplicate["workout_id"]: captured["workout_id"]}
        )
        self.assertEqual((await self.manager.async_export(duplicate["workout_id"]))[8:12], b".FIT")

    async def test_history_keeps_distinct_or_ambiguous_workouts_visible(self):
        captured = self.capture(duration=120, distance=500)
        without_heart_rate = self.summary()
        without_heart_rate.pop("avg_heart_rate_bpm")
        other_monitor = dict(without_heart_rate, address="11:22:33:44:55:66")
        consecutive = dict(
            without_heart_rate, start_time=self.now, end_time=self.now + 120,
        )
        for other in (other_monitor, consecutive):
            self.assertEqual(history_duplicates([captured, other]), {})
        second_track = dict(captured, workout_id=str(uuid4()))
        self.assertEqual(history_duplicates([captured, second_track, without_heart_rate]), {})
        self.assertEqual(history_duplicates([without_heart_rate]), {})

        logged = self.summary()
        logged["pm5_memory_address"] = 1024
        without_heart_rate["pm5_memory_address"] = 2048
        self.assertEqual(history_duplicates([logged, without_heart_rate]), {})
        without_heart_rate["pm5_memory_address"] = logged["pm5_memory_address"]
        self.assertEqual(
            history_duplicates([logged, without_heart_rate]),
            {without_heart_rate["workout_id"]: logged["workout_id"]},
        )

    async def test_reconcile_saved_partial_preserves_samples_and_review(self):
        capture = self.capture()
        workout_id = capture["workout_id"]
        self.manager.record(capture)
        await self.hass.async_block_till_done()
        await self.manager.async_keep_workout(workout_id)
        self.signal.reset_mock()
        self.manager.record(self.summary())
        await self.hass.async_block_till_done()
        self.manager = WorkoutManager(self.hass)
        await self.manager.async_initialize()
        [row] = self.manager.list_workouts()
        self.assertEqual(row["workout_id"], workout_id)
        self.assertEqual(row["elapsed_seconds"], 120)
        self.assertEqual(row["distance_m"], 500)
        self.assertEqual(row["status"], "kept_local")
        self.assertTrue(row["partial"])
        self.assertFalse(row["summary_only"])
        self.assertEqual((await self.manager.async_get_workout(workout_id))["samples"], capture["samples"])
        self.signal.assert_not_called()

    async def test_rounded_pm_minute_keeps_an_earlier_identical_capture_separate(self):
        capture = self.capture(duration=10, distance=40)  # Ends at 19:26:04.
        self.manager.record(capture)
        await self.hass.async_block_till_done()
        coordinator = PM5Coordinator(
            self.hass, Mock(spec=ConfigEntry, title="PM5"), self.address, "RowErg", self.manager
        )
        # A second row finishes at 19:26:50 with the faster PM clock at 19:27.
        received = self.now - 64
        coordinator.recorder.receive(
            {
                "0039_log_entry_date": 0x355B,
                "0039_log_entry_time": 0x131B,
                "0039_elapsed_time_s": 10,
                "0039_distance_m": 40,
            },
            received,
        )
        coordinator.recorder.close()
        await self.hass.async_block_till_done()
        recovered, earlier = self.manager.list_workouts()
        self.assertEqual(earlier["workout_id"], capture["workout_id"])
        self.assertTrue(recovered["summary_only"])
        self.assertEqual(recovered["end_time"], received)
        self.assertEqual(recovered["pm5_end_minute"], received + 10)

    async def test_summary_arrives_during_first_write(self):
        started = asyncio.Event()
        release = asyncio.Event()
        real_executor = self.hass.async_add_executor_job

        async def hold_first_write(target, *args):
            if target == self.manager._write_recording and not started.is_set():
                started.set()
                await release.wait()
            return await real_executor(target, *args)

        capture = self.capture()
        with patch.object(self.hass, "async_add_executor_job", hold_first_write):
            self.manager.record(capture)
            await asyncio.wait_for(started.wait(), 5)
            self.manager.record(self.summary())
            release.set()
            await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual(row["workout_id"], capture["workout_id"])
        self.assertEqual(row["distance_m"], 500)
        self.signal.assert_called_once()

    async def test_live_track_finishes_after_its_summary_was_saved(self):
        summary = self.summary()
        self.manager.record(summary)
        await self.hass.async_block_till_done()
        capture = self.capture()
        self.manager.record(capture)
        await self.hass.async_block_till_done()
        [row] = self.manager.list_workouts()
        self.assertEqual(row["workout_id"], summary["workout_id"])
        self.assertEqual(row["sample_count"], 1)
        self.assertFalse(row["summary_only"])
        self.assertEqual(row["distance_m"], 500)
        self.signal.assert_called_once()

    async def test_failed_write_can_retry_without_losing_summary_or_duplicating(self):
        with patch.object(self.manager, "_write_recording", side_effect=OSError("disk full")):
            with self.assertLogs("custom_components.c2_pm5.workout_manager", level="ERROR"):
                self.manager.record(self.summary())
                await self.hass.async_block_till_done()
        self.assertFalse(self.manager.list_workouts())
        self.manager.record(self.summary())
        await self.manager.async_flush()
        self.assertEqual(len(self.manager.list_workouts()), 1)
        self.signal.assert_called_once()
