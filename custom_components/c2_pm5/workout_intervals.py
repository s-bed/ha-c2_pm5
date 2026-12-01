"""Build a single recorded activity from separately saved rowing pieces."""

from uuid import uuid4


def overlapping_workouts(first: dict, second: dict) -> bool:
    """Return whether the two original workout ranges share any time."""
    return max(first["start_time"], second["start_time"]) < min(
        first["end_time"], second["end_time"]
    )


def combine_intervals(rows: list[dict], source_ids: list[str]) -> dict:
    """Keep each piece's duration and distance, with observed gaps as rest."""
    first = rows[0]
    start = end = first["start_time"]
    previous_end = start
    distance = elapsed_total = timer = 0
    samples, laps, events = [], [], []
    offsets = {"stroke_count": 0, "total_calories": 0}

    for row in rows:
        gap = max(0, row["start_time"] - previous_end)
        lap_start = end + gap
        if gap:
            events.append({"timestamp": end, "event": "stop"})
        if gap or not laps:
            events.append({"timestamp": lap_start, "event": "start"})

        elapsed = row["elapsed_seconds"]
        lap_timer = row.get("timer_seconds", elapsed)
        end = lap_start + elapsed
        previous_end = row["end_time"]
        laps.append(
            {
                "start_time": lap_start,
                "end_time": end,
                "elapsed_seconds": elapsed,
                "timer_seconds": lap_timer,
                "distance_m": row["distance_m"],
            }
        )
        for original in row["samples"]:
            if not row["start_time"] <= original["timestamp"] <= row["end_time"]:
                continue
            relative = original["timestamp"] - row["start_time"]
            sample = dict(original, timestamp=lap_start + relative)
            if "distance_m" in sample:
                sample["distance_m"] += distance
            for field, offset in offsets.items():
                if offset is None:
                    sample.pop(field, None)
                elif field in sample:
                    sample[field] += offset
            samples.append(sample)
        for field, offset in offsets.items():
            total = row.get(field)
            offsets[field] = offset + total if offset is not None and total is not None else None
        distance += row["distance_m"]
        elapsed_total += gap + elapsed
        timer += lap_timer

    events.append({"timestamp": end, "event": "stop"})
    workout = {
        "workout_id": str(uuid4()),
        "address": first["address"],
        "name": first["name"],
        "time_zone": first["time_zone"],
        "start_time": start,
        "end_time": end,
        "elapsed_seconds": elapsed_total,
        "timer_seconds": timer,
        "distance_m": distance,
        "partial": not samples or any(row["partial"] for row in rows),
        "summary_only": not samples,
        "sample_count": len(samples),
        "heart_rate_sample_count": sum("heart_rate_bpm" in sample for sample in samples),
        "samples": samples,
        "laps": laps,
        "timer_events": events,
        "interval_count": len(laps),
        "combined_sources": source_ids,
    }
    for field, total in offsets.items():
        if total is not None:
            workout[field] = total
    for field, aggregate in (("min_heart_rate_bpm", min), ("max_heart_rate_bpm", max)):
        measured = [row[field] for row in rows if row.get(field) is not None]
        if measured:
            workout[field] = aggregate(measured)
    for field in ("avg_power_w", "avg_stroke_rate_spm", "avg_heart_rate_bpm"):
        if timer and all(row.get(field) is not None for row in rows):
            workout[field] = sum(
                row[field] * lap["timer_seconds"] for row, lap in zip(rows, laps)
            ) / timer
    return workout
