import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import google_flights_engine as gfe
import run_250_routes
import run_250_routes_round_trip
import scheduler_service
import web_app


def test_clean_airline_name_and_iata():
    assert gfe.clean_airline_name("LufthansaSWISS") == "Lufthansa, SWISS"
    assert gfe.clean_airline_name("Aer LingusAmerican, British Airways") == "Aer Lingus, American, British Airways"
    assert gfe.clean_airline_name("DeltaOperated by Endeavor Air") == "Delta"
    # CamelCase single carriers must NOT be broken apart
    assert gfe.clean_airline_name("JetBlue") == "JetBlue"
    assert gfe.clean_airline_name("AirAsia") == "AirAsia"
    assert gfe.clean_airline_name("easyJet") == "easyJet"
    assert gfe.get_airline_code("Lufthansa, SWISS") == "LH"


def test_parse_flight_text_self_transfer_and_thin_space():
    card_self_transfer = (
        "6:20\u202fAM\n"
        "12:45\u202fPM\n"
        "+1\n"
        "Self transfer\n"
        "Wizz Air\n"
        "6 hr 25 min\n"
        "1 stop\n"
        "2 hr 10 min SAW\n"
        "From $156"
    )
    parsed = gfe.parse_flight_text(card_self_transfer, "2026-12-13")
    assert parsed is not None
    assert parsed["airline"] == "Wizz Air"
    assert parsed["is_self_transfer"] is True
    assert parsed["stops"] == 1
    assert parsed["duration_min"] == 385
    assert parsed["price_usd"] == 156
    assert parsed["dep_time"] == "06:20"
    assert parsed["arr_time"] == "12:45"
    assert parsed["arr_day_offset"] == 1


def test_parse_flight_text_multiday_and_roundtrip_label():
    card = (
        "11:55 PM\n"
        "8:15 AM+2\n"
        "Qatar Airways\n"
        "1 d 2 hr 20 min\n"
        "1 stop\n"
        "$1,245 round trip"
    )
    parsed = gfe.parse_flight_text(card, "2026-12-01")
    assert parsed is not None
    assert parsed["airline"] == "Qatar Airways"
    assert parsed["duration_min"] == 1440 + 120 + 20
    assert parsed["price_usd"] == 1245
    assert parsed["arr_day_offset"] == 2


def test_balanced_5_batch_partition_covers_all_250_routes():
    seen = []
    for b in range(1, 6):
        args = argparse.Namespace(batch=b, num_batches=5, start_index=None, end_index=None, limit=None)
        subset, _ = run_250_routes.resolve_route_slice(args)
        assert len(subset) == 50
        seen.extend((r["origin"], r["destination"]) for r in subset)
    assert len(seen) == 250
    assert len(set(seen)) == 250

    # Round-trip partition matches
    rt_args = argparse.Namespace(batch=3, num_batches=5, start_index=None, end_index=None, limit=None)
    rt_sub, _ = run_250_routes_round_trip.resolve_route_slice(rt_args)
    assert len(rt_sub) == 50


def test_modules_import_cleanly():
    assert scheduler_service.scheduler_instance is not None
    assert web_app.app is not None

