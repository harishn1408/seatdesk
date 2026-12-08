const configuredApiBase = document.querySelector('meta[name="seatdesk-api-base"]')?.content.trim();
const API_BASE = (configuredApiBase || "http://127.0.0.1:8000").replace(/\/+$/, "");

function buildTripsUrl(origin, destination, maxFare, page) {
  const params = [];
  if (origin) {
    params.push("origin=" + encodeURIComponent(origin));
  }
  if (destination) {
    params.push("destination=" + encodeURIComponent(destination));
  }
  if (maxFare) {
    params.push("max_fare=" + encodeURIComponent(maxFare));
  }
  if (page && page > 1) {
    params.push("page=" + encodeURIComponent(page));
  }
  const query = params.join("&");
  return query ? `${API_BASE}/trips?${query}` : `${API_BASE}/trips`;
}

function fetchTrips(origin, destination, maxFare, page) {
  return fetch(buildTripsUrl(origin, destination, maxFare, page)).then(res => res.json());
}

function parseResponsePayload(rawText) {
  const trimmed = rawText ? rawText.trim() : "";
  if (!trimmed) {
    return {};
  }
  try {
    return JSON.parse(trimmed);
  } catch {
    return { detail: trimmed.slice(0, 200) };
  }
}

function requestJsonWithStatus(path, method, body, token) {
  const headers = {};
  if (body !== null && body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const options = { method: method, headers: headers };
  if (body !== null && body !== undefined) {
    options.body = JSON.stringify(body);
  }
  return fetch(`${API_BASE}${path}`, options).then(res =>
    res.text().then(raw => ({ status: res.status, data: parseResponsePayload(raw) }))
  );
}

function postJsonWithStatus(path, body, token) {
  return requestJsonWithStatus(path, "POST", body, token);
}

function loginRequest(email, password) {
  return postJsonWithStatus("/auth/login", { email: email, password: password }, null);
}

function registerRequest(email, password, fullName) {
  return postJsonWithStatus("/auth/register", {
    email: email,
    password: password,
    full_name: fullName,
  }, null);
}

function createBookingRequest(tripId, token) {
  return postJsonWithStatus("/bookings", { trip_id: tripId, seats: 1 }, token);
}

function aiSearchTrips(query) {
  return postJsonWithStatus("/ai/search", { query: query }, null);
}

function searchAdvisories(query, topK) {
  const url = `/advisories/search?q=${encodeURIComponent(query)}&top_k=${encodeURIComponent(topK || 3)}`;
  return requestJsonWithStatus(url, "GET", null, null);
}

function fetchTimetable(routeId, operatorA, operatorB) {
  const url = `/routes/${encodeURIComponent(routeId)}/timetable?operator_a=${encodeURIComponent(operatorA)}&operator_b=${encodeURIComponent(operatorB)}`;
  return requestJsonWithStatus(url, "GET", null, null);
}

function fetchMe(token) {
  return requestJsonWithStatus("/auth/me", "GET", null, token);
}

function fetchBookings(token, page, limit) {
  const safePage = page || 1;
  const safeLimit = limit || 20;
  return requestJsonWithStatus(
    `/bookings?page=${encodeURIComponent(safePage)}&limit=${encodeURIComponent(safeLimit)}`,
    "GET",
    null,
    token
  );
}

function payBookingRequest(bookingId, token) {
  return postJsonWithStatus(`/bookings/${encodeURIComponent(bookingId)}/pay`, null, token);
}

function cancelBookingRequest(bookingId, token) {
  return postJsonWithStatus(`/bookings/${encodeURIComponent(bookingId)}/cancel`, null, token);
}

function updateBookingStatusRequest(bookingId, statusValue, token) {
  return requestJsonWithStatus(`/bookings/${encodeURIComponent(bookingId)}/status`, "PATCH", { status: statusValue }, token);
}

function fetchOperatorSummary(token) {
  return requestJsonWithStatus("/operator/summary", "GET", null, token);
}

function releaseStaleHoldsRequest(token) {
  return postJsonWithStatus("/operator/release-stale-holds", null, token);
}
