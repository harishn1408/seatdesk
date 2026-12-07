"""LLM query extraction client (offline mock default, optional Gemini mode)."""
import logging
import os
import re

from dotenv import load_dotenv
from pydantic import ValidationError

from mock_llm import KNOWN_CITIES, mock_parse_trip_request
from schemas import TripQuery

load_dotenv()
logger = logging.getLogger("seatdesk")
_TRIP_REQUEST_WORDS = {
    "a", "ac", "an", "the", "bus", "buses", "coach", "seater", "sleeper", "trip", "trips",
    "travel", "travelling", "ride", "journey", "ticket", "tickets", "seat", "seats",
    "route", "routes", "cheap", "cheaper", "cheapest", "budget", "looking", "search",
    "find", "need", "want", "go", "going", "head", "take", "book", "get", "show", "please",
    "i", "me", "my", "we", "can", "available", "anything", "some", "one", "leaving",
    "departing", "arriving", "visit", "see", "reach",
}


class LLMParseError(Exception):
    """Raised when the model returns an empty or schema-invalid response."""


def _has_unrecognized_route_endpoint(text: str) -> bool:
    known_cities = {city.lower() for city in KNOWN_CITIES}
    for match in re.finditer(r"\b([a-z]+)\s+to\s+([a-z]+)\b", text.lower()):
        origin, destination = match.groups()
        if origin in known_cities and destination not in known_cities:
            return True
        if (
            destination in known_cities
            and origin not in known_cities
            and origin not in _TRIP_REQUEST_WORDS
        ):
            return True
    return False


def _validate_trip_query_json(raw: str, source: str) -> TripQuery:
    if not raw or not raw.strip():
        raise LLMParseError("Could not understand trip search query")
    try:
        parsed = TripQuery.model_validate_json(raw)
    except ValidationError as exc:
        raise LLMParseError(f"Invalid structured query from {source}") from exc
    if parsed.origin is None and parsed.destination is None and parsed.max_fare_inr is None and parsed.bus_type is None:
        raise LLMParseError("Could not understand trip search query")
    return parsed


def extract_trip_query(text: str) -> TripQuery:
    """Parse free-text trip search input into a validated TripQuery."""
    mode = (os.getenv("LLM_MODE") or "mock").strip().lower()
    if mode == "mock":
        if _has_unrecognized_route_endpoint(text):
            raise LLMParseError("Could not understand trip search query")
        try:
            raw = mock_parse_trip_request(text)
        except ValueError as exc:
            raise LLMParseError("Invalid structured query from mock") from exc
        return _validate_trip_query_json(raw, "mock")

    if mode == "gemini":
        api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise LLMParseError("GEMINI_API_KEY is not configured")
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise LLMParseError("google-genai package is not installed") from exc

        try:
            client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=15_000))
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=text,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=TripQuery,
                    system_instruction=(
                        "Extract origin, destination, max_fare_inr, and bus_type "
                        "(AC Sleeper, AC Seater, or Non-AC Seater) from the request. "
                        "Use null when a filter is absent."
                    ),
                ),
            )
        except Exception as exc:
            single_line_err = " ".join(str(exc).splitlines())
            logger.error("Gemini trip query extraction failed (%s): %s", type(exc).__name__, single_line_err)
            raise LLMParseError("AI search provider request failed") from exc
        return _validate_trip_query_json(getattr(response, "text", None) or "", "Gemini")

    raise LLMParseError(f"Unsupported LLM_MODE: {mode}")
