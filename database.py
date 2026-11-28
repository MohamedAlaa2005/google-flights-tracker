import logging
import os
import time
from datetime import datetime, timezone
from typing import Dict, Set, Tuple

import psycopg2
from psycopg2.extras import RealDictCursor, execute_values
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("Database")

HOST = os.getenv("SUPABASE_POOLER_HOST", "aws-0-eu-west-1.pooler.supabase.com")
PASSWORD = os.getenv("SUPABASE_PASSWORD", "OlcvPogBrneuhYW7")
ONE_WAY_USER = os.getenv("SUPABASE_ONE_WAY_USER", "postgres.uopbpkiogtspjwiyiaxe")
ROUND_TRIP_USER = os.getenv("SUPABASE_ROUND_TRIP_USER", "postgres.afqmwnbuvsothamcbdpv")
PORT = int(os.getenv("SUPABASE_POOLER_PORT", "6543"))
FALLBACK_PORT = 5432 if PORT != 5432 else 6543


def get_connection(trip_type: str = "round-trip"):
    user = ROUND_TRIP_USER if trip_type == "round-trip" else ONE_WAY_USER
    ports = [PORT, FALLBACK_PORT]
    last_err = None
    for attempt in range(3):
        port = ports[attempt % len(ports)]
        try:
            return psycopg2.connect(
                host=HOST,
                user=user,
                password=PASSWORD,
                dbname="postgres",
                port=port,
                sslmode="require",
                connect_timeout=15,
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=5,
            )
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    raise last_err


def init_tables(run_backfills: bool = False):
    """Ensures required tables and columns exist on Supabase without triggering lock storms."""
    required_extra_cols = {
        "departure_date": "DATE",
        "return_date": "DATE",
        "days_before": "INT",
        "day_of_week": "VARCHAR(20)",
        "price_delta": "NUMERIC(10, 2) DEFAULT 0",
        "typical_price_min": "NUMERIC(10, 2)",
        "typical_price_max": "NUMERIC(10, 2)",
        "typical_price_range": "VARCHAR(50)",
        "is_self_transfer": "BOOLEAN DEFAULT FALSE",
        "distance_km": "INT",
        "cheapest_nonstop_price": "NUMERIC(10, 2)",
    }

    for trip_type in ["one-way", "round-trip"]:
        table = "round_trip_flights" if trip_type == "round-trip" else "one_way_flights"
        conn = None
        try:
            conn = get_connection(trip_type)
            cur = conn.cursor()

            # Check existing columns first so parallel CI workers don't acquire AccessExclusiveLocks needlessly.
            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s;
                """,
                (table,),
            )
            existing_cols = {row[0] for row in cur.fetchall()}

            if not existing_cols:
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS public.{table} (
                        id TEXT PRIMARY KEY,
                        origin_code VARCHAR(10) NOT NULL,
                        origin_city TEXT,
                        origin_country TEXT,
                        departure_airport_name TEXT,
                        destination_code VARCHAR(10) NOT NULL,
                        destination_city TEXT,
                        destination_country TEXT,
                        arrival_airport_name TEXT,
                        departure_date DATE NOT NULL,
                        return_date DATE,
                        current_lowest_price NUMERIC(10, 2) NOT NULL,
                        cheapest_nonstop_price NUMERIC(10, 2),
                        currency VARCHAR(10) DEFAULT 'USD',
                        price_delta NUMERIC(10, 2) DEFAULT 0,
                        price_labels TEXT,
                        price_rating VARCHAR(20) DEFAULT 'typical',
                        prediction_advice TEXT,
                        typical_price_min NUMERIC(10, 2),
                        typical_price_max NUMERIC(10, 2),
                        typical_price_range VARCHAR(50),
                        airline TEXT NOT NULL,
                        airline_code VARCHAR(10),
                        airline_logo TEXT,
                        stops VARCHAR(50),
                        stop_count INT DEFAULT 0,
                        stop_details TEXT,
                        is_self_transfer BOOLEAN DEFAULT FALSE,
                        departure_time VARCHAR(20),
                        arrival_time VARCHAR(20),
                        total_time VARCHAR(20),
                        duration_minutes INT,
                        days_before INT,
                        day_of_week VARCHAR(20),
                        distance_km INT,
                        source_url TEXT,
                        adults INT DEFAULT 1,
                        scraped_at TIMESTAMPTZ DEFAULT NOW()
                    );
                    """
                )
            else:
                for col_name, col_type in required_extra_cols.items():
                    if col_name not in existing_cols:
                        cur.execute(f"ALTER TABLE public.{table} ADD COLUMN IF NOT EXISTS {col_name} {col_type};")

            if run_backfills:
                cur.execute(
                    f"""
                    UPDATE public.{table}
                    SET is_self_transfer = TRUE
                    WHERE is_self_transfer IS DISTINCT FROM TRUE
                      AND (
                           airline ILIKE '%%self transfer%%'
                        OR airline ILIKE '%%self-transfer%%'
                        OR stop_details ILIKE '%%self transfer%%'
                        OR stop_details ILIKE '%%self-transfer%%'
                      );
                    """
                )
                cur.execute(
                    f"""
                    UPDATE public.{table}
                    SET
                        day_of_week = TRIM(TO_CHAR(departure_date, 'Day')),
                        days_before = GREATEST(0, (departure_date - (scraped_at AT TIME ZONE 'UTC')::date))
                    WHERE day_of_week IS NULL OR day_of_week = 'Unknown';
                    """
                )
                cur.execute(
                    f"""
                    WITH route_ranges AS (
                        SELECT DISTINCT ON (origin_code, destination_code)
                               origin_code, destination_code,
                               typical_price_min AS t_min,
                               typical_price_max AS t_max,
                               typical_price_range AS t_range
                        FROM public.{table}
                        WHERE typical_price_min IS NOT NULL AND typical_price_max IS NOT NULL
                        ORDER BY origin_code, destination_code, scraped_at DESC
                    )
                    UPDATE public.{table} f
                    SET
                        typical_price_min = rr.t_min,
                        typical_price_max = rr.t_max,
                        typical_price_range = rr.t_range,
                        price_rating = CASE
                            WHEN f.current_lowest_price < rr.t_min THEN 'low'
                            WHEN f.current_lowest_price > rr.t_max THEN 'high'
                            ELSE 'typical'
                        END,
                        price_labels = CASE
                            WHEN f.current_lowest_price < rr.t_min THEN 'Prices are currently low for your search'
                            WHEN f.current_lowest_price > rr.t_max THEN 'Prices are currently high for your search'
                            ELSE 'Prices are currently typical for your search'
                        END
                    FROM route_ranges rr
                    WHERE f.origin_code = rr.origin_code
                      AND f.destination_code = rr.destination_code
                      AND f.typical_price_min IS NULL;
                    """
                )

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS public.flight_price_history (
                    id BIGSERIAL PRIMARY KEY,
                    route_id VARCHAR(50) NOT NULL,
                    trip_type VARCHAR(20) NOT NULL DEFAULT '{trip_type}',
                    origin VARCHAR(10) NOT NULL,
                    destination VARCHAR(10) NOT NULL,
                    flight_date DATE NOT NULL,
                    price NUMERIC(10, 2) NOT NULL,
                    price_rating VARCHAR(20),
                    airline TEXT,
                    price_delta NUMERIC(10, 2) DEFAULT 0,
                    recorded_at TIMESTAMPTZ DEFAULT NOW()
                );
                """
            )

            conn.commit()
            cur.close()
            print(f"[Supabase DB] Table {table} initialized successfully.")
        except Exception as e:
            print(f"[Supabase DB] Error initializing {table}: {e}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def get_scraped_dates_today(trip_type: str = "one-way") -> Dict[Tuple[str, str], Set[str]]:
    """Return {(origin_code, destination_code): {YYYY-MM-DD, ...}} already scraped today (UTC)."""
    table = "round_trip_flights" if trip_type == "round-trip" else "one_way_flights"
    result: Dict[Tuple[str, str], Set[str]] = {}
    conn = None
    try:
        conn = get_connection(trip_type)
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT DISTINCT origin_code, destination_code, departure_date::text
            FROM public.{table}
            WHERE (scraped_at AT TIME ZONE 'UTC')::date = (NOW() AT TIME ZONE 'UTC')::date;
            """
        )
        for orig, dest, dep_str in cur.fetchall():
            result.setdefault((orig, dest), set()).add(str(dep_str)[:10])
        cur.close()
    except Exception as e:
        logger.warning("Could not fetch today's existing scraped dates: %s", e)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return result


def save_flights_batch(flights: list, trip_type: str = "round-trip") -> int:
    """High-performance atomic batch insertion/upsert per UTC scrape date."""
    if not flights:
        return 0

    table = "round_trip_flights" if trip_type == "round-trip" else "one_way_flights"
    last_err = None
    for attempt in range(2):
        conn = None
        try:
            conn = get_connection(trip_type)
            cur = conn.cursor()

            route_pairs = list(
                {
                    (f["origin_code"], f["destination_code"])
                    for f in flights
                    if f.get("origin_code") and f.get("destination_code")
                }
            )
            typical_cache = {}
            prev_prices = {}

            if route_pairs:
                try:
                    cur.execute(
                        f"""
                        SELECT DISTINCT ON (origin_code, destination_code)
                               origin_code, destination_code, typical_price_min, typical_price_max, typical_price_range
                        FROM public.{table}
                        WHERE (origin_code, destination_code) IN %s
                          AND typical_price_min IS NOT NULL
                          AND typical_price_max IS NOT NULL
                        ORDER BY origin_code, destination_code, scraped_at DESC
                        """,
                        (tuple(route_pairs),),
                    )
                    for r in cur.fetchall():
                        typical_cache[(r[0], r[1])] = (
                            float(r[2]) if r[2] is not None else None,
                            float(r[3]) if r[3] is not None else None,
                            r[4],
                        )
                except Exception as exc:
                    logger.warning("Failed pre-fetching typical_cache: %s", exc)
                    conn.rollback()

                # Strictly compare against prior UTC days so same-day re-runs never zero out price_delta.
                try:
                    if trip_type == "round-trip":
                        cur.execute(
                            f"""
                            SELECT DISTINCT ON (origin_code, destination_code, departure_date, return_date)
                                   origin_code, destination_code, departure_date, return_date, current_lowest_price
                            FROM public.{table}
                            WHERE (origin_code, destination_code) IN %s
                              AND return_date IS NOT NULL
                              AND (scraped_at AT TIME ZONE 'UTC')::date < (NOW() AT TIME ZONE 'UTC')::date
                            ORDER BY origin_code, destination_code, departure_date, return_date, scraped_at DESC
                            """,
                            (tuple(route_pairs),),
                        )
                        for r in cur.fetchall():
                            d_str = str(r[2])[:10] if r[2] else ""
                            ret_str = str(r[3])[:10] if r[3] else ""
                            prev_prices[(r[0], r[1], d_str, ret_str)] = float(r[4]) if r[4] is not None else None
                    else:
                        cur.execute(
                            f"""
                            SELECT DISTINCT ON (origin_code, destination_code, departure_date)
                                   origin_code, destination_code, departure_date, current_lowest_price
                            FROM public.{table}
                            WHERE (origin_code, destination_code) IN %s
                              AND (scraped_at AT TIME ZONE 'UTC')::date < (NOW() AT TIME ZONE 'UTC')::date
                            ORDER BY origin_code, destination_code, departure_date, scraped_at DESC
                            """,
                            (tuple(route_pairs),),
                        )
                        for r in cur.fetchall():
                            d_str = str(r[2])[:10] if r[2] else ""
                            prev_prices[(r[0], r[1], d_str)] = float(r[3]) if r[3] is not None else None
                except Exception as exc:
                    logger.warning("Failed pre-fetching prev_prices: %s", exc)
                    conn.rollback()

            utc_now = datetime.now(timezone.utc)
            utc_today = utc_now.date()
            utc_day_str = utc_now.strftime("%Y%m%d")
            rows_to_insert = []
            seen_ids = set()

            for fl in flights:
                dep_str = str(fl.get("departure_date") or fl.get("date") or "")[:10]
                ret_str = str(fl.get("return_date") or "")[:10] if fl.get("return_date") else None
                orig = fl["origin_code"]
                dest = fl["destination_code"]
                curr_price = float(fl.get("current_lowest_price") or 0.0)
                nonstop_p = fl.get("cheapest_nonstop_price")
                nonstop_p = float(nonstop_p) if nonstop_p is not None else None

                if trip_type == "round-trip":
                    prev_p = prev_prices.get((orig, dest, dep_str, ret_str or ""))
                else:
                    prev_p = prev_prices.get((orig, dest, dep_str))
                price_delta = round(curr_price - prev_p, 2) if (prev_p is not None and prev_p > 0) else 0.0

                try:
                    dep_dt = datetime.strptime(dep_str, "%Y-%m-%d").date()
                    days_before = fl.get("days_before") if fl.get("days_before") is not None else max(0, (dep_dt - utc_today).days)
                    day_of_week = fl.get("day_of_week") or dep_dt.strftime("%A")
                except Exception:
                    days_before = 0
                    day_of_week = "Unknown"

                t_min = fl.get("typical_price_min")
                t_max = fl.get("typical_price_max")
                t_range = fl.get("typical_price_range")
                if (t_min is None or t_max is None) and (orig, dest) in typical_cache:
                    c_min, c_max, c_rng = typical_cache[(orig, dest)]
                    t_min = t_min if t_min is not None else c_min
                    t_max = t_max if t_max is not None else c_max
                    t_range = t_range or c_rng

                p_rating = fl.get("price_rating", "typical")
                p_labels = fl.get("price_labels", "Prices are currently typical for your search")
                p_advice = fl.get("prediction_advice")
                if t_min is not None and t_max is not None and curr_price > 0:
                    if curr_price < float(t_min):
                        p_rating = "low"
                        p_labels = "Prices are currently low for your search"
                        status_txt = f"${curr_price:.0f} is low"
                    elif curr_price > float(t_max):
                        p_rating = "high"
                        p_labels = "Prices are currently high for your search"
                        status_txt = f"${curr_price:.0f} is high"
                    else:
                        p_rating = "typical"
                        p_labels = "Prices are currently typical for your search"
                        status_txt = f"${curr_price:.0f} is typical"
                    rng_txt = t_range or f"${float(t_min):.0f}–${float(t_max):.0f}"
                    p_advice = f"The least expensive flights usually cost between {rng_txt}. ({status_txt})"

                is_st = bool(
                    fl.get("is_self_transfer")
                    or "self transfer" in str(fl.get("airline", "")).lower()
                    or "self-transfer" in str(fl.get("airline", "")).lower()
                    or "self transfer" in str(fl.get("stop_details", "")).lower()
                    or "self-transfer" in str(fl.get("stop_details", "")).lower()
                )

                raw_id = fl.get("id") or (f"GF_RT_{orig}_{dest}_{dep_str}_{ret_str}" if ret_str else f"GF_{orig}_{dest}_{dep_str}")
                # Deterministic ID per UTC day enables idempotent retries without overwriting prior days' history.
                unique_id = f"{raw_id}_{utc_day_str}"
                if unique_id in seen_ids:
                    continue
                seen_ids.add(unique_id)

                rows_to_insert.append(
                    (
                        unique_id,
                        orig,
                        fl.get("origin_city"),
                        fl.get("origin_country"),
                        fl.get("departure_airport_name"),
                        dest,
                        fl.get("destination_city"),
                        fl.get("destination_country"),
                        fl.get("arrival_airport_name"),
                        dep_str,
                        ret_str,
                        curr_price,
                        nonstop_p,
                        fl.get("currency", "USD"),
                        price_delta,
                        p_labels,
                        p_rating,
                        p_advice,
                        t_min,
                        t_max,
                        t_range,
                        fl.get("airline") or "Unknown",
                        fl.get("airline_code"),
                        fl.get("airline_logo"),
                        fl.get("stops") or "Unknown",
                        fl.get("stop_count"),
                        fl.get("stop_details"),
                        is_st,
                        fl.get("departure_time"),
                        fl.get("arrival_time"),
                        fl.get("total_time") or "N/A",
                        fl.get("duration_minutes"),
                        days_before,
                        day_of_week,
                        fl.get("distance_km"),
                        fl.get("source_url"),
                        fl.get("adults", 1),
                    )
                )

            sql = f"""
                INSERT INTO public.{table} (
                    id, origin_code, origin_city, origin_country, departure_airport_name,
                    destination_code, destination_city, destination_country, arrival_airport_name,
                    departure_date, return_date, current_lowest_price, cheapest_nonstop_price, currency,
                    price_delta, price_labels, price_rating, prediction_advice,
                    typical_price_min, typical_price_max, typical_price_range,
                    airline, airline_code, airline_logo, stops, stop_count, stop_details, is_self_transfer,
                    departure_time, arrival_time, total_time, duration_minutes,
                    days_before, day_of_week, distance_km,
                    source_url, adults, scraped_at
                ) VALUES %s
                ON CONFLICT (id) DO UPDATE SET
                    current_lowest_price = EXCLUDED.current_lowest_price,
                    cheapest_nonstop_price = COALESCE(EXCLUDED.cheapest_nonstop_price, public.{table}.cheapest_nonstop_price),
                    price_delta = EXCLUDED.price_delta,
                    price_labels = EXCLUDED.price_labels,
                    price_rating = EXCLUDED.price_rating,
                    prediction_advice = EXCLUDED.prediction_advice,
                    typical_price_min = COALESCE(EXCLUDED.typical_price_min, public.{table}.typical_price_min),
                    typical_price_max = COALESCE(EXCLUDED.typical_price_max, public.{table}.typical_price_max),
                    typical_price_range = COALESCE(EXCLUDED.typical_price_range, public.{table}.typical_price_range),
                    airline = EXCLUDED.airline,
                    airline_code = EXCLUDED.airline_code,
                    stops = EXCLUDED.stops,
                    stop_count = EXCLUDED.stop_count,
                    stop_details = EXCLUDED.stop_details,
                    is_self_transfer = EXCLUDED.is_self_transfer,
                    duration_minutes = EXCLUDED.duration_minutes,
                    distance_km = COALESCE(EXCLUDED.distance_km, public.{table}.distance_km),
                    scraped_at = NOW();
            """
            execute_values(
                cur,
                sql,
                rows_to_insert,
                template="(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                page_size=500,
            )
            conn.commit()
            cur.close()
            return len(rows_to_insert)
        except Exception as exc:
            last_err = exc
            logger.warning("save_flights_batch attempt %d failed: %s", attempt + 1, exc)
            time.sleep(1.5)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    raise last_err


def save_flight(flight: dict, trip_type: str = "round-trip"):
    """Saves a single flight record (wraps save_flights_batch)."""
    return save_flights_batch([flight], trip_type=trip_type) > 0


def get_flights(trip_type: str = "round-trip", limit: int = 250):
    table = "round_trip_flights" if trip_type == "round-trip" else "one_way_flights"
    conn = get_connection(trip_type)
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"SELECT * FROM public.{table} ORDER BY scraped_at DESC, departure_date ASC LIMIT %s;", (limit,))
        rows = cur.fetchall()
        cur.close()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def clear_flights(trip_type: str = "round-trip"):
    table = "round_trip_flights" if trip_type == "round-trip" else "one_way_flights"
    conn = get_connection(trip_type)
    try:
        cur = conn.cursor()
        cur.execute(f"DELETE FROM public.{table};")
        conn.commit()
        cur.close()
        return True
    finally:
        conn.close()


def get_db_stats():
    stats = {}
    for t in ["one-way", "round-trip"]:
        table = "round_trip_flights" if t == "round-trip" else "one_way_flights"
        try:
            conn = get_connection(t)
            cur = conn.cursor()
            cur.execute(f"SELECT count(*) FROM public.{table};")
            cnt = cur.fetchone()[0]
            cur.close()
            conn.close()
            stats[t] = {"connected": True, "count": cnt, "host": HOST}
        except Exception as e:
            stats[t] = {"connected": False, "count": 0, "error": str(e), "host": HOST}
    return stats


def test_supabase_connection():
    start = time.time()
    try:
        conn = get_connection("one-way")
        cur = conn.cursor()
        cur.execute("SELECT 1;")
        cur.fetchone()
        cur.close()
        conn.close()
        latency_ms = round((time.time() - start) * 1000, 1)
        return {
            "success": True,
            "host": HOST,
            "port": PORT,
            "latencyMs": latency_ms,
            "oneWayUser": ONE_WAY_USER,
            "roundTripUser": ROUND_TRIP_USER,
            "message": f"Connected to Supabase ({latency_ms}ms)",
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "host": HOST,
        }
