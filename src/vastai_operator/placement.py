"""Where a VastOrder may rent: hard limits, soft preferences, host spread.

Kopf-free. The Order controller applies it to search results; the group and
the launcher use the host fields it publishes.

Vast.ai reports an offer's location as one string, ``geolocation``:
``"California, US"`` for the US and Canada (state or province, then the
country code) and ``"Czechia, CZ"`` elsewhere (country name, code). Offers
without it exist. The country is already the first, server-side filter
(``location.countries``); everything here runs on the returned offers:

* hard: allowed countries again (defence in depth), allowed subdivisions,
  unknown location, price ceiling. A rejected offer never reaches status.
* soft: preferred subdivisions rank first; price breaks ties. A preferred
  offer above the ceiling is still rejected -- a preference never buys a
  more expensive machine than the budget.
* excluded machines and hosts are rejected first, in every region.
* fallback: ``fallbackRegions`` are tried, in order, only when the primary
  region has no acceptable offer; budget and unknown handling still apply and
  the region actually used is published in status.
* spread: ``spreadBy`` names the fields (machineId, hostId) two replicas of
  one group must not share; the group controller enforces it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

US_STATES = {
    "Alabama": "AL",
    "Alaska": "AK",
    "Arizona": "AZ",
    "Arkansas": "AR",
    "California": "CA",
    "Colorado": "CO",
    "Connecticut": "CT",
    "Delaware": "DE",
    "District of Columbia": "DC",
    "Florida": "FL",
    "Georgia": "GA",
    "Hawaii": "HI",
    "Idaho": "ID",
    "Illinois": "IL",
    "Indiana": "IN",
    "Iowa": "IA",
    "Kansas": "KS",
    "Kentucky": "KY",
    "Louisiana": "LA",
    "Maine": "ME",
    "Maryland": "MD",
    "Massachusetts": "MA",
    "Michigan": "MI",
    "Minnesota": "MN",
    "Mississippi": "MS",
    "Missouri": "MO",
    "Montana": "MT",
    "Nebraska": "NE",
    "Nevada": "NV",
    "New Hampshire": "NH",
    "New Jersey": "NJ",
    "New Mexico": "NM",
    "New York": "NY",
    "North Carolina": "NC",
    "North Dakota": "ND",
    "Ohio": "OH",
    "Oklahoma": "OK",
    "Oregon": "OR",
    "Pennsylvania": "PA",
    "Rhode Island": "RI",
    "South Carolina": "SC",
    "South Dakota": "SD",
    "Tennessee": "TN",
    "Texas": "TX",
    "Utah": "UT",
    "Vermont": "VT",
    "Virginia": "VA",
    "Washington": "WA",
    "West Virginia": "WV",
    "Wisconsin": "WI",
    "Wyoming": "WY",
}
CA_PROVINCES = {
    "Alberta": "AB",
    "British Columbia": "BC",
    "Manitoba": "MB",
    "New Brunswick": "NB",
    "Newfoundland and Labrador": "NL",
    "Nova Scotia": "NS",
    "Ontario": "ON",
    "Prince Edward Island": "PE",
    "Quebec": "QC",
    "Saskatchewan": "SK",
}
_SUBDIVISIONS = {"US": US_STATES, "CA": CA_PROVINCES}

SPREAD_FIELDS = {"machineId": "machine_id", "hostId": "host_id"}

# Named regions. A region is a country list plus, for the US and Canada, an
# optional subdivision list. Explicit allowedCountries/allowedSubdivisions in
# the spec override the preset. The US split follows the time zones the
# majority of each state uses; it is a routing hint, not geography.
_US_EAST = (
    "CT",
    "DC",
    "DE",
    "FL",
    "GA",
    "IN",
    "KY",
    "MA",
    "MD",
    "ME",
    "MI",
    "NC",
    "NH",
    "NJ",
    "NY",
    "OH",
    "PA",
    "RI",
    "SC",
    "TN",
    "VA",
    "VT",
    "WV",
)
_US_CENTRAL = (
    "AL",
    "AR",
    "IA",
    "IL",
    "KS",
    "LA",
    "MN",
    "MO",
    "MS",
    "ND",
    "NE",
    "OK",
    "SD",
    "TX",
    "WI",
)
_US_WEST = ("AK", "AZ", "CA", "CO", "HI", "ID", "MT", "NM", "NV", "OR", "UT", "WA", "WY")
_EU = (
    "AT",
    "BE",
    "BG",
    "CH",
    "CY",
    "CZ",
    "DE",
    "DK",
    "EE",
    "ES",
    "FI",
    "FR",
    "GB",
    "GR",
    "HR",
    "HU",
    "IE",
    "IS",
    "IT",
    "LI",
    "LT",
    "LU",
    "LV",
    "MT",
    "NL",
    "NO",
    "PL",
    "PT",
    "RO",
    "SE",
    "SI",
    "SK",
)
REGIONS: dict[str, tuple[tuple[str, ...], tuple[str, ...] | None]] = {
    "us-east": (("US",), _US_EAST),
    "us-central": (("US",), _US_CENTRAL),
    "us-west": (("US",), _US_WEST),
    "us": (("US",), None),
    "ca-east": (("CA",), ("NB", "NL", "NS", "ON", "PE", "QC")),
    "ca-west": (("CA",), ("AB", "BC", "MB", "SK")),
    "eu": (_EU, None),
}

REJECT_COUNTRY = "country not allowed"
REJECT_SUBDIVISION = "subdivision not allowed"
REJECT_UNKNOWN = "location unknown"
REJECT_PRICE = "above maxHourlyCostUSD"
REJECT_MACHINE = "machine excluded"
REJECT_HOST = "host excluded"


def parse_location(geolocation: str | None) -> tuple[str | None, str | None]:
    """``"California, US"`` -> ("US", "CA"); ``"Czechia, CZ"`` -> ("CZ", None).

    A name that is not a known state or province is not guessed at: the
    subdivision stays None, which counts as unknown.
    """
    text = (geolocation or "").strip()
    if not text:
        return None, None
    head, sep, tail = text.rpartition(",")
    if not sep:
        code = text.upper()
        return (code, None) if len(code) == 2 and code.isalpha() else (None, None)
    country = tail.strip().upper()
    if len(country) != 2 or not country.isalpha():
        return None, None
    region = head.strip()
    table = _SUBDIVISIONS.get(country)
    if table is None:
        return country, None
    return country, table.get(region)


@dataclass(frozen=True)
class Placement:
    region: str | None = None
    allowed_countries: frozenset[str] | None = None
    allowed_subdivisions: frozenset[str] | None = None
    preferred_subdivisions: frozenset[str] = frozenset()
    reject_unknown: bool = False
    spread_by: tuple[str, ...] = ()
    max_hourly_cost: float | None = None
    fallback_regions: tuple[str, ...] = ()
    exclude_machines: frozenset[int] = frozenset()
    exclude_hosts: frozenset[int] = frozenset()

    @classmethod
    def from_spec(cls, spec: Mapping[str, Any]) -> Placement:
        raw = spec.get("placement") or {}
        location = spec.get("location") or {}
        region = raw.get("region")
        if region is not None and region not in REGIONS:
            raise ValueError(f"unknown placement.region {region!r}; known: {sorted(REGIONS)}")
        fallbacks = tuple(raw.get("fallbackRegions") or ())
        unknown = [r for r in fallbacks if r not in REGIONS]
        if unknown:
            raise ValueError(
                f"unknown placement.fallbackRegions {unknown}; known: {sorted(REGIONS)}"
            )

        preset_countries, preset_subs = REGIONS[region] if region else (None, None)
        countries = raw.get("allowedCountries")
        if countries is None:
            countries = preset_countries
        if countries is None:
            countries = location.get("countries")
        subdivisions = raw.get("allowedSubdivisions")
        if subdivisions is None:
            subdivisions = preset_subs
        spread = tuple(f for f in raw.get("spreadBy") or () if f in SPREAD_FIELDS)
        cost = raw.get("maxHourlyCostUSD")
        return cls(
            region=region,
            allowed_countries=_codes(countries),
            allowed_subdivisions=_codes(subdivisions),
            preferred_subdivisions=_codes(raw.get("preferredSubdivisions")) or frozenset(),
            reject_unknown=raw.get("unknownLocation", "allow") == "reject",
            spread_by=spread,
            max_hourly_cost=None if cost is None else float(cost),
            fallback_regions=fallbacks,
            exclude_machines=frozenset(map(int, raw.get("excludeMachines") or ())),
            exclude_hosts=frozenset(map(int, raw.get("excludeHosts") or ())),
        )

    def for_region(self, region: str) -> Placement:
        """The same hard limits (budget, unknown handling, spread, exclusions) in
        another region. Preferences belong to the primary region and are dropped."""
        countries, subdivisions = REGIONS[region]
        return Placement(
            region=region,
            allowed_countries=frozenset(countries),
            allowed_subdivisions=None if subdivisions is None else frozenset(subdivisions),
            reject_unknown=self.reject_unknown,
            spread_by=self.spread_by,
            max_hourly_cost=self.max_hourly_cost,
            exclude_machines=self.exclude_machines,
            exclude_hosts=self.exclude_hosts,
        )

    def search_countries(self) -> tuple[str, ...]:
        """Countries the server-side search must return so that the primary
        region and every fallback can be evaluated. Empty = no restriction."""
        if self.allowed_countries is None:
            return ()
        allowed = set(self.allowed_countries)
        for region in self.fallback_regions:
            allowed.update(REGIONS[region][0])
        return tuple(sorted(allowed))

    def excluded(self, machine_id: int | None, host_id: int | None) -> str | None:
        """An unknown id counts as excluded: it may be one of them."""
        if self.exclude_machines and (machine_id is None or machine_id in self.exclude_machines):
            return REJECT_MACHINE
        if self.exclude_hosts and (host_id is None or host_id in self.exclude_hosts):
            return REJECT_HOST
        return None

    def reject_reason(
        self, country: str | None, subdivision: str | None, price: float
    ) -> str | None:
        if self.max_hourly_cost is not None and price > self.max_hourly_cost:
            return REJECT_PRICE
        if country is None:
            return REJECT_UNKNOWN if self.reject_unknown or self.allowed_countries else None
        if self.allowed_countries is not None and country not in self.allowed_countries:
            return REJECT_COUNTRY
        needs_subdivision = self.allowed_subdivisions is not None or self.reject_unknown
        if needs_subdivision and subdivision is None and country in _SUBDIVISIONS:
            return REJECT_UNKNOWN
        if (
            self.allowed_subdivisions is not None
            and subdivision is not None
            and subdivision not in self.allowed_subdivisions
        ):
            return REJECT_SUBDIVISION
        return None

    def preferred(self, subdivision: str | None) -> bool:
        return subdivision is not None and subdivision in self.preferred_subdivisions


@dataclass(frozen=True)
class Placed:
    """One accepted offer with its parsed location."""

    raw: Any  # vast_client.Offer
    country: str | None
    subdivision: str | None
    preferred: bool


def without_excluded(
    offers: Iterable[dict[str, Any]], order_spec: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """``status.matchingOffers`` entries that the spec does not exclude now. The
    status can be older than the exclusion, for example when a search failed."""
    raw = order_spec.get("placement") or {}
    # Only the two lists, so they also hold while the rest does not parse.
    lists = {key: raw.get(key) for key in ("excludeMachines", "excludeHosts")}
    rules = Placement.from_spec({"placement": lists})
    return [o for o in offers if not rules.excluded(o.get("machineId"), o.get("hostId"))]


def place(offers: Iterable[Any], placement: Placement) -> tuple[list[Placed], Counter[str]]:
    """Accepted offers, best first, and how many were rejected for each reason.

    Best = preferred subdivision first, then price. ``offers`` are
    ``vast_client.Offer`` objects (anything with geolocation and dph_total).
    """
    accepted: list[Placed] = []
    rejected: Counter[str] = Counter()
    for offer in offers:
        country, subdivision = parse_location(offer.geolocation)
        reason = placement.excluded(
            getattr(offer, "machine_id", None), getattr(offer, "host_id", None)
        ) or placement.reject_reason(
            country, subdivision, offer.dph_total
        )
        if reason:
            rejected[reason] += 1
            continue
        accepted.append(Placed(offer, country, subdivision, placement.preferred(subdivision)))
    accepted.sort(key=lambda p: (not p.preferred, p.raw.dph_total))
    return accepted, rejected


@dataclass(frozen=True)
class Outcome:
    accepted: list[Placed]
    rejected: Counter[str]
    region_in_use: str | None
    fell_back: bool


def place_with_fallback(offers: Iterable[Any], placement: Placement) -> Outcome:
    """Primary region first; a fallback region only when the primary has no
    acceptable offer at all. Fallback order is the spec's order. The caller
    must publish ``region_in_use``/``fell_back`` so the move is visible."""
    pool = list(offers)
    accepted, rejected = place(pool, placement)
    if accepted or not placement.fallback_regions:
        return Outcome(accepted, rejected, placement.region, False)
    for region in placement.fallback_regions:
        alt, _ = place(pool, placement.for_region(region))
        if alt:
            return Outcome(alt, rejected, region, True)
    return Outcome([], rejected, placement.region, False)


def _codes(value: Iterable[str] | None) -> frozenset[str] | None:
    return None if value is None else frozenset(str(v).upper() for v in value)


def spread_key(offer: Mapping[str, Any], fields: Iterable[str]) -> tuple[Any, ...]:
    """The values two replicas must not share, from a status.matchingOffers entry."""
    return tuple((f, offer.get(f)) for f in fields if offer.get(f) is not None)
