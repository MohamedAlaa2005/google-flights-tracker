#!/usr/bin/env python3
"""
Stand-Alone Top 250 Routes Google Flights Round-Trip Scraper & Supabase Synchronizer.
Supports balanced N-batch partitioning, optional same-day gap resumption, and fast schema init.
"""
import sys
import argparse
import logging
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import database
from routes import TOP_250_ROUTES
import google_flights_engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("Run250RoutesRoundTrip")


def resolve_route_slice(args):
    n = len(TOP_250_ROUTES)
    if args.num_batches and args.batch is not None:
        if args.batch < 1 or args.batch > args.num_batches:
            raise ValueError(f"--batch must be between 1 and --num-batches={args.num_batches}")
        chunk = (n + args.num_batches - 1) // args.num_batches
        start_idx = (args.batch - 1) * chunk
        end_idx = min(args.batch * chunk, n)
        return TOP_250_ROUTES[start_idx:end_idx], f"Batch {args.batch}/{args.num_batches} (Routes {start_idx + 1}-{end_idx})"
    if args.batch == 1:
        return TOP_250_ROUTES[0:100], "Batch 1 (Routes 1-100)"
    if args.batch == 2:
        return TOP_250_ROUTES[100:200], "Batch 2 (Routes 101-200)"
    if args.batch == 3:
        return TOP_250_ROUTES[200:250], "Batch 3 (Routes 201-250)"
    if args.start_index is not None or args.end_index is not None:
        start_idx = args.start_index or 0
        end_idx = args.end_index if args.end_index is not None else n
        return TOP_250_ROUTES[start_idx:end_idx], f"Routes {start_idx + 1}-{end_idx}"
    if args.limit:
        return TOP_250_ROUTES[: args.limit], f"First {args.limit} Routes"
    return TOP_250_ROUTES, "All 250 Routes"


def main():
    parser = argparse.ArgumentParser(description="Scrape Top 250 Routes Round-Trip on Google Flights and sync to Supabase.")
    parser.add_argument("--batch", type=int, default=None, help="Batch index (1-based)")
    parser.add_argument("--num-batches", type=int, default=None, help="Total balanced batches across 250 routes (e.g. 5)")
    parser.add_argument("--start-index", type=int, default=None, help="Custom starting route index (0-based)")
    parser.add_argument("--end-index", type=int, default=None, help="Custom ending route index (0-based)")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of routes to process (e.g. 5 for testing).")
    parser.add_argument("--days", type=int, default=14, help="Departure days to look ahead (default: 14).")
    parser.add_argument("--return-window", type=int, default=14, help="Max return days offset (default: 14, searching [1..14] days stay).")
    parser.add_argument("--delay", type=float, default=0.2, help="Delay between page requests (default: 0.2s).")
    parser.add_argument("--skip-existing-today", action="store_true", help="Skip (route, departure_date) pairs already scraped today (UTC).")
    parser.add_argument("--dry-run", action="store_true", help="Do not persist to Supabase.")
    args = parser.parse_args()

    try:
        database.init_tables(run_backfills=False)
    except Exception as init_err:
        logger.warning(f"Database schema init check bypassed: {init_err}")

    routes_to_run, batch_label = resolve_route_slice(args)
    total_routes = len(routes_to_run)
    save_db = not args.dry_run

    existing_today = database.get_scraped_dates_today("round-trip") if (args.skip_existing_today and save_db) else None
    if existing_today:
        logger.info(f"Resume mode active: loaded today's existing RT scrapes for {len(existing_today)} routes.")

    logger.info(f"==> Launching ROUND-TRIP batch scan across {total_routes} routes [{batch_label}] ({args.days} dep days, 1-{args.return_window}d return window) <==")
    start_time = datetime.now()

    def on_progress(r_idx, tot_routes, route_key, data):
        day = data.get("day")
        total = data.get("total_days")
        flight = data.get("flight") or {}
        price = flight.get("current_lowest_price", "--")
        airline = flight.get("airline", "Unknown")
        rating = flight.get("price_rating", "unknown").upper()
        ret_date = flight.get("return_date", "--")
        dep_date = flight.get("departure_date", "--")
        self_transfer = "Yes" if flight.get("is_self_transfer") else "No"
        logger.info(f"[{r_idx}/{tot_routes}] {route_key} | Dep {dep_date} -> Ret {ret_date} (Day {day}/{total}): ${price} ({airline}) | SelfTransfer: {self_transfer} | {rating}")

    stats = google_flights_engine.scrape_all_250_routes_round_trip(
        save_to_supabase=save_db,
        routes_subset=routes_to_run,
        days_count=args.days,
        return_window_days=args.return_window,
        delay_sec=args.delay,
        existing_dates_by_route=existing_today,
        on_route_progress=on_progress,
    )

    elapsed = datetime.now() - start_time
    logger.info("=" * 60)
    logger.info(f"ROUND-TRIP BATCH FINISHED in {elapsed}")
    logger.info(f"Routes processed: {stats['total_routes_processed']}/{total_routes}")
    logger.info(f"Cheapest round-trip flights saved to Supabase (round_trip_flights): {stats['total_saved_flights']}")
    logger.info("=" * 60)


if __name__ == "__main__":
    main()
