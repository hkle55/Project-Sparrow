"""Parse TripShot's public route data (shuttle services that run on TripShot).

One request per route returns today's rides: `liveRides` have a bus on them (with its
latest GPS report) and `nonliveRides` haven't started yet. Each ride lists every stop it
will visit with a scheduled time, TripShot's ETA, and a status. All times are UTC.
"""

from __future__ import annotations

from datetime import date, datetime

from .models import TransitDataError, TripShotSnapshot, TripShotVisit


def live_url(host: str, route_id: str) -> str:
    return f"https://{host}/v2/p/shared/route/{route_id}/live"


def live_params(day: date) -> dict[str, str]:
    # Rides that started yesterday and run past midnight belong to yesterday's service day.
    return {"day": day.isoformat(), "includePreviousDayRidesSpanningMidnight": "true"}


def parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    dt = datetime.fromisoformat(text)  # handles "Z" and TripShot's 12 fraction digits
    if dt.tzinfo is None:
        raise ValueError(f"TripShot time without a time zone: {text!r}")
    return dt


def _one_key(obj: dict) -> tuple[str, dict]:
    """TripShot tags variants as single-key objects, e.g. {"Awaiting": {...}}."""
    ((key, value),) = obj.items()
    return key, value


def _ride_visits(
    ride: dict, vehicle_id: str | None, seen_at: datetime | None
) -> list[TripShotVisit]:
    ride_state, _ = _one_key(ride["state"])
    eta_at = parse_time(ride.get("lastEtaUpdate"))
    out = []
    # The position in stopStatus numbers the visits. TripShot's own viaIdx restarts on
    # every lap of a loop, so it repeats within one ride.
    for position, raw in enumerate(ride["stopStatus"]):
        state, v = _one_key(raw)
        scheduled = parse_time(v.get("scheduledDepartureTime"))
        if scheduled is None:
            continue  # nothing to plan around
        out.append(
            TripShotVisit(
                ride_id=ride["rideId"],
                visit=position,
                stop_id=v["stopId"],
                state=state,
                scheduled=scheduled,
                expected=parse_time(v.get("expectedArrivalTime")),
                ride_state=ride_state,
                vehicle_id=vehicle_id,
                vehicle_seen_at=seen_at,
                eta_updated_at=eta_at,
            )
        )
    return out


def parse_route_live(payload: dict, fetched_at: datetime) -> TripShotSnapshot:
    """Parse a /live response. `fetched_at` stands in for the feed time when no ride has
    an ETA timestamp (for example late at night, with no rides left)."""
    try:
        data = payload["InternalRouteLiveData"]
        visits: list[TripShotVisit] = []
        # "exact" = timetabled rides; "inexact" (headway-only) routes have no times to use.
        for direction in data.get("exactLiveData") or []:
            for live in direction.get("liveRides") or []:
                status = live.get("vehicleStatus") or {}
                gps_ok = status.get("liveDataAvailable") is True
                vehicle = live.get("vehicle") or {}
                visits += _ride_visits(
                    live["ride"],
                    vehicle_id=(vehicle.get("name") or status.get("name")) if gps_ok else None,
                    seen_at=parse_time(status.get("when")) if gps_ok else None,
                )
            for ride in direction.get("nonliveRides") or []:
                visits += _ride_visits(ride, vehicle_id=None, seen_at=None)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise TransitDataError(f"unexpected TripShot response: {exc!r}") from exc
    stamps = [v.eta_updated_at for v in visits if v.eta_updated_at is not None]
    return TripShotSnapshot(feed_timestamp=max(stamps, default=fetched_at), visits=visits)
