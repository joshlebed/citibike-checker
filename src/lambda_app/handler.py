import json
import logging
import os
from dataclasses import dataclass

from citibike_parking.gbfs import compute_parking_summary

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO)


# Enough to stop looking: the dock walk ends at an entry with more than this many docks,
# the bike walk once it has found at least this many e-bikes.
LOW_AVAILABILITY_THRESHOLD = 3

# Defensive limits on incoming profile size to bound CPU/memory and protect
# upstream GBFS feed from amplification by maliciously oversized requests.
MAX_PROFILE_ENTRIES = 100
MAX_STATION_IDS = 200

# CORS headers attached to every Lambda response. The OPTIONS preflight is
# handled by API Gateway's mock integration (configured in template.yaml),
# but the actual POST response also needs Access-Control-Allow-Origin or
# the browser blocks it after the preflight succeeds.
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
}


@dataclass
class StationData:
    """Data for a single station."""

    id: str
    name: str
    docks: int
    ebikes: int
    classic: int


@dataclass
class EntryResult:
    """Processed result for a config entry (single station or group)."""

    name: str
    is_primary: bool
    is_group: bool
    stations: list[StationData]  # Single item for non-group, multiple for group

    @property
    def total_docks(self) -> int:
        return sum(s.docks for s in self.stations)

    @property
    def total_ebikes(self) -> int:
        return sum(s.ebikes for s in self.stations)

    @property
    def total_classic(self) -> int:
        return sum(s.classic for s in self.stations)

    @property
    def first_has_docks(self) -> bool:
        return self.stations[0].docks > 0 if self.stations else False

    @property
    def first_has_ebikes(self) -> bool:
        return self.stations[0].ebikes > 0 if self.stations else False


@dataclass
class DockLine:
    """One clause of dock output: a whole entry, or one member of a group."""

    name: str
    docks: int
    is_primary: bool
    collapsed: bool = False


@dataclass
class BikeLine:
    """One clause of bike output: a whole entry, or one member of a group."""

    name: str
    ebikes: int
    classic: int
    is_primary: bool
    collapsed: bool = False


def _get_body(event) -> dict:
    """Parse JSON body from request. Handles string or dict body, returns {} on failure."""
    body = event.get("body")
    if not body:
        return {}
    if isinstance(body, dict):
        return body
    try:
        return json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return {}


def _resolve_type(body: dict) -> str:
    """Determine 'docks' or 'bikes' from body's type param (takes priority) or q param."""
    count_type = body.get("type")
    if count_type in ("docks", "bikes"):
        return count_type

    q = body.get("q", "")
    if q and "bike" in q.lower():
        return "bikes"

    return "docks"


def _get_all_station_ids(profile: list) -> list[str]:
    """Extract all station IDs from a profile configuration."""
    ids = []
    for entry in profile:
        if "id" in entry:
            # Single station
            ids.append(entry["id"])
        elif "stations" in entry:
            # Group of stations
            for station in entry["stations"]:
                ids.append(station["id"])
    return ids


def _validate_profile_size(profile: list) -> str | None:
    """Returns an error message if profile exceeds size limits, else None."""
    if len(profile) > MAX_PROFILE_ENTRIES:
        return f"profile too large (max {MAX_PROFILE_ENTRIES} entries)"
    total = 0
    for entry in profile:
        if "id" in entry:
            total += 1
        elif "stations" in entry:
            stations = entry.get("stations") or []
            if not isinstance(stations, list):
                return "stations must be an array"
            total += len(stations)
        if total > MAX_STATION_IDS:
            return f"too many station IDs (max {MAX_STATION_IDS} total)"
    return None


def _bad_request(message: str, content_type: str):
    """Return a 400 response."""
    if content_type == "text/plain":
        return {
            "statusCode": 400,
            "headers": {"content-type": "text/plain", **CORS_HEADERS},
            "body": f"Error: {message}",
        }
    return {
        "statusCode": 400,
        "headers": {"content-type": "application/json", **CORS_HEADERS},
        "body": json.dumps({"error": message}),
    }


def _fetch_station_data(profile: list) -> dict[str, StationData]:
    """
    Fetch real-time data for all stations in a profile.

    Returns dict of station_id -> StationData
    """
    station_ids = _get_all_station_ids(profile)

    summary = compute_parking_summary(
        station_ids,
        station_status_url=os.environ.get(
            "GBFS_STATION_STATUS_URL",
            "https://gbfs.citibikenyc.com/gbfs/en/station_status.json",
        ),
        station_information_url=os.environ.get(
            "GBFS_STATION_INFORMATION_URL",
            "https://gbfs.citibikenyc.com/gbfs/en/station_information.json",
        ),
        timeout_s=float(os.environ.get("GBFS_TIMEOUT_S", "8")),
    )

    return {
        s.station_id: StationData(
            id=s.station_id,
            name=s.name or "",
            docks=s.docks_available,
            ebikes=s.ebikes_available,
            classic=s.classic_bikes_available,
        )
        for s in summary.stations
    }


def _process_profile(
    profile: list, station_data: dict[str, StationData]
) -> list[EntryResult]:
    """
    Process a profile configuration into EntryResults with real-time data.
    """
    results = []

    def stations_of(members: list) -> list[StationData]:
        # The fetch fails on an unknown id, so the only ids without data are blank or padded ones: leave those out.
        found = [(m, station_data.get(m["id"])) for m in members]
        return [
            StationData(id=m["id"], name=m["name"], docks=d.docks, ebikes=d.ebikes, classic=d.classic)
            for m, d in found
            if d
        ]

    for entry in profile:
        is_group = "id" not in entry
        stations = stations_of(entry.get("stations") or [] if is_group else [entry])
        if stations:
            results.append(
                EntryResult(
                    name=entry["name"], is_primary=entry.get("primary", False), is_group=is_group, stations=stations
                )
            )

    return results


def _select_dock_lines(entries: list[EntryResult]) -> list[DockLine]:
    """
    Pick which dock entries to report, in speaking order.

    - Primary entries first, then backups
    - Skip entries with no docks
    - Stop after the first entry with more than LOW_AVAILABILITY_THRESHOLD docks
    - For groups: collapse to the total if the first station has docks, expand
      if the first is empty (skipping 0-dock members in expanded view)

    Shared by the English and JSON formatters so the two stay in sync.
    """
    ordered = [e for e in entries if e.is_primary] + [
        e for e in entries if not e.is_primary
    ]

    lines: list[DockLine] = []
    for entry in ordered:
        if not entry.is_group or entry.first_has_docks:
            if entry.total_docks > 0:
                lines.append(
                    DockLine(
                        name=entry.name,
                        docks=entry.total_docks,
                        is_primary=entry.is_primary,
                        collapsed=entry.is_group,
                    )
                )
        else:
            for station in entry.stations:
                if station.docks > 0:
                    lines.append(
                        DockLine(
                            name=f"{entry.name} {station.name}",
                            docks=station.docks,
                            is_primary=entry.is_primary,
                        )
                    )
                    if station.docks > LOW_AVAILABILITY_THRESHOLD:
                        break

        if lines and lines[-1].docks > LOW_AVAILABILITY_THRESHOLD:
            break

    return lines


def _format_docks_english(entries: list[EntryResult]) -> str:
    """Format dock availability as an English sentence."""
    lines = _select_dock_lines(entries)

    if not lines:
        return "No docks available"

    return ", ".join(f"{line.docks} docks at {line.name}" for line in lines)


def _select_bike_lines(entries: list[EntryResult]) -> tuple[list[BikeLine], int]:
    """
    Pick which entries to report e-bikes for, in speaking order, and how many e-bikes that found.

    - Primary entries first, then backups
    - Skip entries with no e-bikes
    - Stop once the e-bikes found so far reach LOW_AVAILABILITY_THRESHOLD
    - For groups: collapse to the total if the first station has e-bikes, expand
      if the first is empty (skipping 0-e-bike members in expanded view)

    Shared by the English and JSON formatters so the two stay in sync.
    """
    ordered = [e for e in entries if e.is_primary] + [e for e in entries if not e.is_primary]

    lines: list[BikeLine] = []
    found = 0
    for entry in ordered:
        if found >= LOW_AVAILABILITY_THRESHOLD:
            break
        if not entry.is_group or entry.first_has_ebikes:
            if entry.total_ebikes > 0:
                lines.append(
                    BikeLine(
                        name=entry.name,
                        ebikes=entry.total_ebikes,
                        classic=entry.total_classic,
                        is_primary=entry.is_primary,
                        collapsed=entry.is_group,
                    )
                )
                found += entry.total_ebikes
        else:
            for station in entry.stations:
                if found >= LOW_AVAILABILITY_THRESHOLD:
                    break
                if station.ebikes > 0:
                    lines.append(
                        BikeLine(
                            name=f"{entry.name} {station.name}",
                            ebikes=station.ebikes,
                            classic=station.classic,
                            is_primary=entry.is_primary,
                        )
                    )
                    found += station.ebikes

    return lines, found


def _format_bikes_english(entries: list[EntryResult]) -> str:
    """Format bike availability as an English sentence; classic bikes only when e-bikes are short."""
    lines, found = _select_bike_lines(entries)
    parts = [f"{line.ebikes} ebikes at {line.name}" for line in lines]

    if found < LOW_AVAILABILITY_THRESHOLD:
        ordered = [e for e in entries if e.is_primary] + [e for e in entries if not e.is_primary]
        classic_parts = [f"{e.total_classic} classic at {e.name}" for e in ordered if e.total_classic > 0]
        if classic_parts and parts:
            parts.append("also " + ", ".join(classic_parts))
        else:
            parts.extend(classic_parts)

    if not parts:
        return "No bikes available"

    return ", ".join(parts)


def _format_docks_json(entries: list[EntryResult]) -> dict:
    """Format dock availability as JSON."""
    lines = _select_dock_lines(entries)

    stations = []
    for line in lines:
        station = {"name": line.name, "docks": line.docks, "primary": line.is_primary}
        if line.collapsed:
            station["collapsed"] = True
        stations.append(station)

    return {
        "type": "docks",
        "total_primary": sum(e.total_docks for e in entries if e.is_primary),
        "showing_backups": any(not s["primary"] for s in stations),
        "stations": stations,
    }


def _format_bikes_json(entries: list[EntryResult]) -> dict:
    """Format bike availability as JSON."""
    lines, found = _select_bike_lines(entries)

    stations = []
    for line in lines:
        station = {"name": line.name, "ebikes": line.ebikes, "classic": line.classic, "primary": line.is_primary}
        if line.collapsed:
            station["collapsed"] = True
        stations.append(station)

    return {
        "type": "bikes",
        "total_primary_ebikes": sum(e.total_ebikes for e in entries if e.is_primary),
        "showing_backups": any(not s["primary"] for s in stations),
        "showing_classic": found < LOW_AVAILABILITY_THRESHOLD,
        "stations": stations,
    }


def _respond(event, as_json: bool):
    """The request, answered as JSON or as one English sentence."""
    content_type = "application/json" if as_json else "text/plain"
    body = _get_body(event)
    profile = body.get("profile")

    if not profile or not isinstance(profile, list):
        return _bad_request("profile is required and must be an array", content_type)

    size_err = _validate_profile_size(profile)
    if size_err:
        return _bad_request(size_err, content_type)

    docks = _resolve_type(body) == "docks"

    try:
        entries = _process_profile(profile, _fetch_station_data(profile))
        if as_json:
            answer = json.dumps(_format_docks_json(entries) if docks else _format_bikes_json(entries))
        else:
            answer = _format_docks_english(entries) if docks else _format_bikes_english(entries)
        logger.info(f"Response: {answer}")
    except Exception as e:
        logger.error(f"Error processing request: {e}", exc_info=True)
        return {
            "statusCode": 500,
            "headers": {"content-type": content_type, **CORS_HEADERS},
            "body": json.dumps({"error": "internal error"}) if as_json else "Error: internal error",
        }

    return {
        "statusCode": 200,
        "headers": {"content-type": f"{content_type}; charset=utf-8", "cache-control": "no-store", **CORS_HEADERS},
        "body": answer,
    }


def citibike_check(event, context):
    """Returns JSON with station counts."""
    logger.info("citibike_check called")
    return _respond(event, as_json=True)


def citibike_check_english(event, context):
    """Returns English sentence describing station counts."""
    logger.info("citibike_check_english called")
    return _respond(event, as_json=False)
