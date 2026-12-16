"""TripShot shuttle support: parsing, honest labeling, config, and a mixed commute via the API.

The fixture is hand-made (generic IDs), shaped like a real /live response at NOW.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import main as main_mod
from app.api.schemas import DataInfo
from app.config import ConfigError, RouteOption, Settings, parse_config
from app.predictions.arrivals import Kind, build_tripshot_arrivals
from app.service import combine_data_info
from app.transit.client import TransitClient
from app.transit.models import TransitDataError
from app.transit.tripshot import parse_route_live, parse_time
from tests.feedbuilder import Stop, Trip, build_feed

FIXTURE = Path(__file__).parent / "fixtures" / "tripshot_live.json"
NOW = datetime(2026, 12, 16, 23, 20, tzinfo=UTC)
HOST = "example.tripshot.com"
OPT = RouteOption(
    route="LOOP", direction_id=None, stop_id="stop-A", stop_name="Stop A", walk_min=5,
    provider="tripshot", tripshot_host=HOST, tripshot_route_id="route-1",
)
SET = Settings()


def m(minutes: float) -> datetime:
    return NOW + timedelta(minutes=minutes)


@pytest.fixture
def payload():
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def snapshot(payload):
    return parse_route_live(payload, fetched_at=NOW)


# --- parsing ---------------------------------------------------------------------------


def test_parse_time_accepts_twelve_fraction_digits():
    # TripShot sends 12 digits; Python keeps microseconds (6) and drops the rest.
    assert parse_time("2026-12-16T21:14:09.748746141000Z") == datetime(
        2026, 12, 16, 21, 14, 9, 748746, tzinfo=UTC
    )
    assert parse_time(None) is None


def test_parse_visits_vehicles_and_feed_time(snapshot):
    a = snapshot.for_stop("stop-A")
    live = [v for v in a if v.ride_id == "ride-live"]
    assert [(v.visit, v.state) for v in live] == [(0, "Departed"), (2, "Awaiting"), (4, "Awaiting")]
    assert {v.vehicle_id for v in live} == {"V-1"}
    assert live[1].vehicle_seen_at == NOW - timedelta(seconds=10) + timedelta(microseconds=123456)
    # A bus without working GPS doesn't count as a vehicle we can see.
    nogps = next(v for v in a if v.ride_id == "ride-nogps")
    assert nogps.vehicle_id is None and nogps.vehicle_seen_at is None
    # Not-started rides have no vehicle; a visit without a scheduled time is skipped.
    assert all(v.vehicle_id is None for v in a if v.ride_id.startswith("ride-sch"))
    assert snapshot.for_stop("stop-C") == []
    assert snapshot.feed_timestamp == NOW - timedelta(seconds=5) + timedelta(microseconds=123456)


def test_empty_day_uses_fetch_time():
    snap = parse_route_live({"InternalRouteLiveData": {"exactLiveData": []}}, fetched_at=NOW)
    assert snap.visits == [] and snap.feed_timestamp == NOW


@pytest.mark.parametrize("bad", [{}, {"InternalRouteLiveData": {"exactLiveData": [{
    "liveRides": [{"ride": {"rideId": "x", "state": "Active", "stopStatus": []}}]}]}}])
def test_malformed_payload_is_a_transit_error(bad):
    with pytest.raises(TransitDataError):
        parse_route_live(bad, fetched_at=NOW)


# --- labeling --------------------------------------------------------------------------


def test_labels_each_visit_honestly(snapshot):
    out = build_tripshot_arrivals(OPT, NOW, snapshot, SET)
    assert [(a.trip_id, a.kind, a.at, a.vehicle_id) for a in out] == [
        ("ride-live#2", Kind.LIVE, m(9) + timedelta(microseconds=123456), "V-1"),
        ("ride-accepted#0", Kind.ESTIMATED, m(21), None),  # not started, ETA moved
        ("ride-nogps#0", Kind.ESTIMATED, m(27), None),  # bus but no GPS
        ("ride-scheduled#0", Kind.SCHEDULED, m(30), None),  # ETA is just the timetable
        ("ride-live#4", Kind.ESTIMATED, m(48), None),  # same bus, one lap later
    ]
    # Departed, Skipped, Canceled and unknown statuses never show up.
    assert all(a.trip_id.split("#")[0] != "ride-odd" for a in out)
    assert out[0].scheduled == m(8) and out[0].route == "LOOP"


def test_old_live_data_is_stale_then_falls_back_to_timetable(snapshot):
    later = NOW + timedelta(minutes=3)  # GPS 190 s old
    out = build_tripshot_arrivals(OPT, later, snapshot, SET)
    kinds = {a.trip_id: a.kind for a in out}
    assert kinds["ride-live#2"] == Kind.STALE
    assert kinds["ride-accepted#0"] == Kind.SCHEDULED  # its ETA is too old to use

    much_later = NOW + timedelta(minutes=11)  # past discard_after_s: timetable only
    out = build_tripshot_arrivals(OPT, much_later, snapshot, SET)
    assert {a.kind for a in out} == {Kind.SCHEDULED}
    assert "ride-live#2" not in {a.trip_id for a in out}  # its scheduled time has passed
    assert next(a for a in out if a.trip_id == "ride-live#4").at == m(48)


@pytest.mark.parametrize("eta_s, shown", [(-30, True), (-120, False)])
def test_bus_at_the_stop_counts_within_grace(payload, eta_s, shown):
    ride = payload["InternalRouteLiveData"]["exactLiveData"][0]["liveRides"][0]["ride"]
    visit = ride["stopStatus"][2]["Awaiting"]
    visit["expectedArrivalTime"] = (NOW + timedelta(seconds=eta_s)).isoformat()
    ride["stopStatus"][2] = {"Present": visit}  # TripShot: the bus is at the stop
    snap = parse_route_live(payload, fetched_at=NOW)
    ids = {a.trip_id for a in build_tripshot_arrivals(OPT, NOW, snap, SET)}
    assert ("ride-live#2" in ids) is shown  # 60 s grace, same as SEPTA


def test_no_data_means_no_arrivals():
    assert build_tripshot_arrivals(OPT, NOW, None, SET) == []


# --- config ----------------------------------------------------------------------------


def _profile(*options, preferred=None):
    mode = {"label": "To Home", "options": list(options)}
    if preferred:
        mode["preferred_route"] = preferred
    return {"modes": {"home": mode}}


SEPTA_40 = {"route": "40", "direction_id": 0, "stop_id": "S40", "walk_min": 5}
SHUTTLE = {"provider": "tripshot", "tripshot_host": HOST, "tripshot_route_id": "route-1",
           "route": "LOOP", "stop_id": "stop-A", "stop_name": "Stop A", "walk_min": 5}


def test_config_tripshot_option():
    cfg = parse_config(_profile(SEPTA_40, SHUTTLE, preferred="LOOP"))
    septa, shuttle = cfg.modes["home"].options
    assert septa.provider == "septa" and septa.direction_id == 0
    assert shuttle.provider == "tripshot" and shuttle.direction_id is None
    assert shuttle.tripshot_host == HOST and shuttle.tripshot_route_id == "route-1"


@pytest.mark.parametrize("change, message", [
    ({"provider": "bus2000"}, "provider must be one of"),
    ({"tripshot_route_id": None}, "missing field"),
    ({"tripshot_host": "evil.example.com"}, "tripshot_host"),
    ({"route": "40"}, "different route label"),
])
def test_config_rejects_bad_tripshot_option(change, message):
    shuttle = {k: v for k, v in {**SHUTTLE, **change}.items() if v is not None}
    with pytest.raises(ConfigError, match=message):
        parse_config(_profile(SEPTA_40, shuttle))


# --- status for a commute with two feeds ------------------------------------------------


def test_combined_status_is_the_worst():
    live = DataInfo(status="live", feed_age_s=20, fetched_at=100)
    down = DataInfo(status="offline", feed_age_s=None, fetched_at=None, error="LOOP: boom")
    both = combine_data_info([live, down])
    assert both.status == "offline" and both.error == "LOOP: boom"
    assert both.feed_age_s == 20 and both.fetched_at == 100
    assert combine_data_info([live]) is live


# --- end to end: SEPTA 40 + shuttle through the API -----------------------------------


class Upstream:
    def __init__(self, tripshot: dict):
        self.tripshot, self.tripshot_down, self.requests = tripshot, False, []
        self.feed = build_feed(
            NOW - timedelta(seconds=20), [Trip("t40", route="40", direction_id=0,
                                               stops=[Stop("S40", m(12))])]
        )

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req.url)
        if req.url.host == HOST:
            if self.tripshot_down:
                raise httpx.ConnectError("unreachable", request=req)
            return httpx.Response(200, json=self.tripshot)
        if req.url.path.endswith(".pb"):
            return httpx.Response(200, content=self.feed)
        return httpx.Response(200, json={})  # no SEPTA schedule needed here


def _client(upstream, monkeypatch):
    monkeypatch.setattr(main_mod, "now_utc", lambda: NOW)
    cfg = parse_config(_profile(SEPTA_40, SHUTTLE, preferred="LOOP"))
    tc = TransitClient({"40"}, {"S40"}, cfg.settings.tz, clock=lambda: NOW, attempts=1,
                       http=httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    app = main_mod.create_app(cfg, tc, db_path=":memory:", collect=False, access_token="")
    return TestClient(app)


def test_mixed_commute_shows_both_and_prefers_shuttle(payload, monkeypatch):
    up = Upstream(payload)
    with _client(up, monkeypatch) as c:
        body = c.get("/api/v1/commute/home").json()
    ts = [u for u in up.requests if u.host == HOST]
    assert ts[0].path == "/v2/p/shared/route/route-1/live"
    assert ts[0].params["day"] == "2026-12-16"  # local (New York) service day
    r40, loop = body["routes"]
    assert [a["kind"] for a in r40["arrivals"]] == ["live"]
    assert loop["route"] == "LOOP" and loop["preferred"]
    assert [a["kind"] for a in loop["arrivals"]] == ["live", "estimated", "estimated"]
    # Shuttle at +9 boards within 5 min of the 40 at +12, so the preferred shuttle wins.
    assert body["rec"]["route"] == "LOOP" and body["rec"]["kind"] == "live"
    assert body["data"]["status"] == "live"


def test_shuttle_outage_keeps_septa_and_says_so(payload, monkeypatch):
    up = Upstream(payload)
    up.tripshot_down = True
    with _client(up, monkeypatch) as c:
        body = c.get("/api/v1/commute/home").json()
    r40, loop = body["routes"]
    assert loop["arrivals"] == [] and r40["arrivals"]
    assert body["rec"]["route"] == "40"  # still get a bus home
    assert body["data"]["status"] == "offline" and "LOOP" in body["data"]["error"]


def test_work_commute_never_calls_tripshot(payload, monkeypatch):
    up = Upstream(payload)
    with _client(up, monkeypatch) as c:
        c.get("/api/v1/commute/work")  # not configured in this profile
        c.get("/api/v1/observe/options")
    assert all(u.host != HOST for u in up.requests)
