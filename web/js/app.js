const TOKEN_KEY = "seatdesk_token";

const loginForm = document.getElementById("login-form");
const emailInput = document.getElementById("email");
const passwordInput = document.getElementById("password");
const authHeadingEl = document.getElementById("auth-heading");
const authSubtitleEl = document.getElementById("auth-subtitle");
const demoHelpEl = document.getElementById("demo-help");
const authErrorEl = document.getElementById("auth-error");
const loginCardEl = document.getElementById("login-card");
const deskHeroEl = document.querySelector(".desk-hero");
const authTabsEl = document.querySelector(".auth-tabs");
const registerForm = document.getElementById("register-form");
const registerNameInput = document.getElementById("register-name");
const registerEmailInput = document.getElementById("register-email");
const registerPasswordInput = document.getElementById("register-password");
const logoutBtn = document.getElementById("logout-btn");
const sessionStatusEl = document.getElementById("session-status");
const primaryNavEl = document.querySelector(".primary-nav");
const roleNavLinkEl = document.getElementById("role-nav-link");

const searchForm = document.getElementById("search-form");
const originInput = document.getElementById("origin");
const destinationInput = document.getElementById("destination");
const maxFareInput = document.getElementById("max-fare");

const messageEl = document.getElementById("message");
const tripListEl = document.getElementById("trip-list");
const tripPaginationEl = document.getElementById("trip-pagination");

const studioMessageEl = document.getElementById("studio-message");
const studioTabsEl = document.querySelector(".studio-tabs");
const aiForm = document.getElementById("ai-form");
const aiQueryInput = document.getElementById("ai-query");
const aiChipsEl = document.getElementById("ai-chips");
const aiParsedEl = document.getElementById("ai-parsed");
const aiResultsEl = document.getElementById("ai-results");

const advisoryForm = document.getElementById("advisory-form");
const advisoryQueryInput = document.getElementById("advisory-query");
const advisoryChipsEl = document.getElementById("advisory-chips");
const advisoryResultsEl = document.getElementById("advisory-results");

const timetableForm = document.getElementById("timetable-form");
const routeSelectEl = document.getElementById("route-select");
const opASelectEl = document.getElementById("op-a");
const opBSelectEl = document.getElementById("op-b");
const timetableResultsEl = document.getElementById("timetable-results");

const loadDeskBtn = document.getElementById("load-desk-btn");
const deskContentEl = document.getElementById("desk-content");

const DESK_BOOKINGS_LIMIT = 20;

let lastTripQuery = { origin: "", destination: "", maxFare: "" };
let tripsPage = 1;
let tripSearchSeq = 0;
let lastAiQuery = "";
let aiSearchSeq = 0;
let advisorySearchSeq = 0;
let timetableSeq = 0;
let deskBookingsPage = 1;
let roleDeskSeq = 0;
let sessionSeq = 0;
let sessionVerificationSeq = 0;
let verifiedRole = null;
let lastTripItems = null;
let lastAiData = null;
let tripSearchButton = null;
let tripSearchButtonRequestSeq = null;
let roleDeskBusyButton = null;
let authBusyRequestSeq = 0;
let actionBusyRequestSeq = 0;
const busyButtons = new Set();

function setButtonBusy(button, busy) {
  if (!button) {
    return;
  }
  if (busy) {
    if (button.__seatdeskBusyState) {
      return;
    }
    button.__seatdeskBusyState = {
      disabled: button.disabled,
      ariaBusy: button.getAttribute("aria-busy"),
      hadAriaBusy: button.hasAttribute("aria-busy"),
      hadLoadingClass: button.classList.contains("is-loading"),
    };
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.classList.add("is-loading");
    busyButtons.add(button);
    return;
  }
  const state = button.__seatdeskBusyState;
  if (!state) {
    return;
  }
  button.disabled = state.disabled;
  if (state.hadAriaBusy) {
    button.setAttribute("aria-busy", state.ariaBusy);
  } else {
    button.removeAttribute("aria-busy");
  }
  if (!state.hadLoadingClass) {
    button.classList.remove("is-loading");
  }
  busyButtons.delete(button);
  delete button.__seatdeskBusyState;
}

function releaseTripSearchButton() {
  finishButtonBusy(tripSearchButton, tripSearchButtonRequestSeq);
  tripSearchButton = null;
  tripSearchButtonRequestSeq = null;
}

function releaseRoleDeskButton() {
  if (roleDeskBusyButton) {
    finishButtonBusy(roleDeskBusyButton, roleDeskBusyButton.__seatdeskRequestSeq);
  }
  roleDeskBusyButton = null;
}

function isDuplicateButtonRequest(button, key) {
  return Boolean(button && button.__seatdeskBusyState && button.__seatdeskRequestKey === key);
}

function startButtonBusy(button, key, requestSeq) {
  setButtonBusy(button, true);
  if (button) {
    button.__seatdeskRequestKey = key;
    button.__seatdeskRequestSeq = requestSeq;
  }
}

function finishButtonBusy(button, requestSeq) {
  if (!button || button.__seatdeskRequestSeq !== requestSeq) {
    return;
  }
  setButtonBusy(button, false);
  delete button.__seatdeskRequestKey;
  delete button.__seatdeskRequestSeq;
}

function releaseAllBusyButtons(preserveButton = null) {
  for (const button of Array.from(busyButtons)) {
    if (button === preserveButton) {
      continue;
    }
    setButtonBusy(button, false);
    delete button.__seatdeskRequestKey;
    delete button.__seatdeskRequestSeq;
  }
}

function enableTabKeyboardNavigation(tabList, selector) {
  tabList.addEventListener("keydown", event => {
    if (!(event.target instanceof Element)) {
      return;
    }
    const currentTab = event.target.closest(selector);
    if (!currentTab) {
      return;
    }
    const tabs = Array.from(tabList.querySelectorAll(selector));
    const currentIndex = tabs.indexOf(currentTab);
    if (currentIndex < 0) {
      return;
    }

    let nextIndex;
    switch (event.key) {
      case "ArrowRight":
        nextIndex = (currentIndex + 1) % tabs.length;
        break;
      case "ArrowLeft":
        nextIndex = (currentIndex - 1 + tabs.length) % tabs.length;
        break;
      case "Home":
        nextIndex = 0;
        break;
      case "End":
        nextIndex = tabs.length - 1;
        break;
      default:
        return;
    }

    event.preventDefault();
    tabs[nextIndex].focus();
    tabs[nextIndex].click();
  });
}

function updateSessionIndicator(text) {
  if (sessionStatusEl) {
    sessionStatusEl.textContent = text;
  }
  updateLogoutButton();
}

function updateLogoutButton() {
  if (logoutBtn) {
    logoutBtn.textContent = localStorage.getItem(TOKEN_KEY) ? "Sign Out" : "Please sign in";
  }
}

function setRoleDeskButtonLabel(loaded) {
  if (loadDeskBtn) {
    loadDeskBtn.textContent = loaded ? "Refresh My Desk" : "Load My Desk";
  }
}

const AUTH_CARD_EXIT_MS = 320;
let authCardExitAnimation = null;

function setAuthCardVisible(visible) {
  if (!visible && authCardExitAnimation) {
    return;
  }
  if (visible && authCardExitAnimation) {
    authCardExitAnimation.cancel();
    authCardExitAnimation = null;
  }
  if (loginCardEl && !visible && !loginCardEl.classList.contains("is-hidden")) {
    const reduceMotion =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (!reduceMotion && typeof loginCardEl.animate === "function") {
      authCardExitAnimation = loginCardEl.animate(
        [
          { opacity: 1, transform: "translateY(0) scale(1)" },
          { opacity: 0, transform: "translateY(24px) scale(0.98)" },
        ],
        { duration: AUTH_CARD_EXIT_MS, easing: "ease", fill: "forwards" }
      );
      authCardExitAnimation.onfinish = () => {
        const animation = authCardExitAnimation;
        authCardExitAnimation = null;
        if (loginCardEl) {
          loginCardEl.classList.add("is-hidden");
        }
        if (deskHeroEl) {
          deskHeroEl.classList.add("is-authenticated");
        }
        if (animation) {
          animation.cancel();
        }
      };
      return;
    }
  }
  if (loginCardEl) {
    loginCardEl.classList.toggle("is-hidden", !visible);
  }
  if (deskHeroEl) {
    deskHeroEl.classList.toggle("is-authenticated", !visible);
  }
}

function setAuthError(text) {
  if (!authErrorEl) {
    return;
  }
  authErrorEl.textContent = text;
  authErrorEl.classList.toggle("is-hidden", !text);
}

function reportAuthError(text) {
  setAuthError(text);
  setMessage(text);
}

function parseRoleFromToken(token) {
  if (typeof token !== "string" || typeof atob !== "function") {
    return null;
  }
  const parts = token.split(".");
  if (parts.length !== 3 || !parts[1]) {
    return null;
  }
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), "=");
    const payload = JSON.parse(atob(padded));
    const role = payload && typeof payload.role === "string" ? payload.role : null;
    return ["passenger", "conductor", "operator"].includes(role) ? role : null;
  } catch {
    return null;
  }
}

function applyRoleFromToken(token, email, fallbackRole = null) {
  const role = parseRoleFromToken(token) || fallbackRole;
  updateRoleNavigation(role);
  renderCachedResults();
  setAuthCardVisible(false);
  updateSessionIndicator(role ? `Signed in: ${email} (${role})` : `Signed in: ${email}`);
}

function updateRoleNavigation(role) {
  verifiedRole = ["passenger", "conductor", "operator"].includes(role) ? role : null;
  if (roleNavLinkEl) {
    const destinations = {
      passenger: "My Bookings",
      conductor: "Boarding Desk",
      operator: "Operations",
    };
    if (verifiedRole) {
      roleNavLinkEl.textContent = destinations[verifiedRole];
      roleNavLinkEl.removeAttribute("hidden");
    } else {
      roleNavLinkEl.setAttribute("hidden", "");
      roleNavLinkEl.textContent = "My Bookings";
    }
  }
  if (studioTabsEl) {
    for (const tab of studioTabsEl.querySelectorAll(".studio-tab")) {
      tab.classList.toggle("is-role-primary", tab.getAttribute("data-tab") === "role" && Boolean(verifiedRole));
    }
  }
  if (roleNavLinkEl && roleNavLinkEl.getAttribute("aria-current") === "location") {
    setPrimaryNavigationCurrent(verifiedRole ? "role" : "trips");
  }
}

function setPrimaryNavigationCurrent(destination) {
  if (!primaryNavEl) {
    return;
  }
  const resolvedDestination = destination === "role" && !verifiedRole ? "trips" : destination;
  for (const link of primaryNavEl.children) {
    const linkDestination = link.id === "role-nav-link"
      ? "role"
      : link.getAttribute("data-studio-tab") ||
        (link.getAttribute("href") === "#search-panel" ? "trips" : "");
    const isCurrent = linkDestination === resolvedDestination &&
      !(linkDestination === "role" && link.hasAttribute("hidden"));
    link.classList.toggle("is-current", isCurrent);
    if (isCurrent) {
      link.setAttribute("aria-current", "location");
    } else {
      link.removeAttribute("aria-current");
    }
  }
}

function focusLogin() {
  setAuthMode("login");
  emailInput.focus({ preventScroll: true });
  if (loginCardEl && typeof loginCardEl.scrollIntoView === "function") {
    loginCardEl.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

function clearStoredSession() {
  sessionSeq += 1;
  sessionVerificationSeq += 1;
  roleDeskSeq += 1;
  releaseTripSearchButton();
  releaseRoleDeskButton();
  releaseAllBusyButtons();
  localStorage.removeItem(TOKEN_KEY);
  updateRoleNavigation(null);
  setAuthCardVisible(true);
  setAuthError("");
  deskBookingsPage = 1;
  deskContentEl.removeAttribute("aria-busy");
  deskContentEl.replaceChildren();
  setRoleDeskButtonLabel(false);
  setStudioMessage("");
  updateSessionIndicator("Not signed in");
  if (lastTripItems) {
    renderTrips(lastTripItems);
  }
  if (lastAiData) {
    renderAiSearch(lastAiData);
  }
}

function clearIfUnauthorized(status) {
  if (status === 401) {
    clearStoredSession();
    focusLogin();
    setAuthError("Your session expired. Please sign in again.");
  }
}

function setMessage(text) {
  messageEl.textContent = text;
  messageEl.classList.remove("is-updated");
  void messageEl.offsetWidth;
  messageEl.classList.add("is-updated");
}

function setStudioMessage(text) {
  studioMessageEl.textContent = text;
}

function extractDetail(data, fallback) {
  if (data && typeof data.detail === "string") {
    return data.detail;
  }
  if (data && Array.isArray(data.detail) && data.detail[0] && typeof data.detail[0].msg === "string") {
    return data.detail[0].msg;
  }
  return fallback;
}

function showStudioDetail(data, fallback) {
  setStudioMessage(extractDetail(data, fallback));
}

function reportStudioOffline() {
  setStudioMessage("Could not reach SeatDesk");
}

function canShowBookingActions() {
  return !localStorage.getItem(TOKEN_KEY) || !verifiedRole || verifiedRole === "passenger";
}

function renderCachedResults() {
  if (lastTripItems) {
    renderTrips(lastTripItems);
  }
  if (lastAiData) {
    renderAiSearch(lastAiData);
  }
}

function renderTrips(items) {
  lastTripItems = Array.isArray(items) ? items : [];
  tripListEl.replaceChildren();
  if (!items || items.length === 0) {
    const emptyEl = document.createElement("p");
    emptyEl.className = "empty";
    emptyEl.textContent = "No trips found";
    tripListEl.appendChild(emptyEl);
    return;
  }

  for (const trip of items) {
    const card = document.createElement("article");
    card.className = "trip-card";

    const title = document.createElement("h3");
    title.textContent = `${trip.origin} to ${trip.destination}`;

    const meta = document.createElement("p");
    meta.textContent = `${trip.operator} - ${trip.bus_type}`;

    const departure = document.createElement("p");
    departure.textContent = trip.departure_at;

    const fare = document.createElement("p");
    fare.textContent = `INR ${trip.fare_inr}`;

    const seats = document.createElement("p");
    seats.textContent = `${trip.seats_left} seats left`;

    card.appendChild(title);
    card.appendChild(meta);
    card.appendChild(departure);
    card.appendChild(fare);
    card.appendChild(seats);
    if (canShowBookingActions()) {
      const bookBtn = document.createElement("button");
      bookBtn.type = "button";
      bookBtn.className = "book-btn";
      bookBtn.setAttribute("data-trip-id", String(trip.id));
      bookBtn.textContent = "Book 1 seat";
      card.appendChild(bookBtn);
    }
    tripListEl.appendChild(card);
  }
}

function renderTripPagination(total, limit, page) {
  if (!tripPaginationEl) {
    return;
  }
  const safeTotal = Number(total) || 0;
  const safeLimit = Number(limit) || 10;
  const totalPages = Math.max(1, Math.ceil(safeTotal / safeLimit));
  tripPaginationEl.replaceChildren();
  if (totalPages <= 1) {
    tripPaginationEl.classList.add("is-hidden");
    return;
  }

  tripPaginationEl.classList.remove("is-hidden");

  const prevBtn = document.createElement("button");
  prevBtn.type = "button";
  prevBtn.className = "secondary-btn";
  prevBtn.setAttribute("data-trip-page", String(page - 1));
  prevBtn.textContent = "Previous";
  prevBtn.disabled = page <= 1;

  const info = document.createElement("span");
  info.className = "trip-pagination-info";
  info.textContent = `Page ${page} of ${totalPages}`;

  const nextBtn = document.createElement("button");
  nextBtn.type = "button";
  nextBtn.className = "secondary-btn";
  nextBtn.setAttribute("data-trip-page", String(page + 1));
  nextBtn.textContent = "Next";
  nextBtn.disabled = page >= totalPages;

  tripPaginationEl.appendChild(prevBtn);
  tripPaginationEl.appendChild(info);
  tripPaginationEl.appendChild(nextBtn);
}

function loadTrips(updateMessage, requestedPage, reportError, triggerButton = null) {
  let origin = lastTripQuery.origin;
  let destination = lastTripQuery.destination;
  let maxFare = lastTripQuery.maxFare;
  let pageToLoad = tripsPage;

  if (updateMessage) {
    origin = originInput.value.trim();
    destination = destinationInput.value.trim();
    maxFare = maxFareInput.value.trim();
    if (maxFare !== "" && (!/^\d+$/.test(maxFare) || Number(maxFare) <= 0)) {
      tripSearchSeq += 1;
      releaseTripSearchButton();
      tripListEl.removeAttribute("aria-busy");
      setMessage("Max fare must be a positive whole number");
      return;
    }
    pageToLoad = 1;
  } else if (Number.isInteger(requestedPage) && requestedPage >= 1) {
    pageToLoad = requestedPage;
  }

  const requestKey = JSON.stringify([origin, destination, maxFare, pageToLoad]);
  if (isDuplicateButtonRequest(triggerButton, requestKey)) {
    return;
  }
  releaseTripSearchButton();
  const showStatus = Boolean(updateMessage || reportError);
  const requestSeq = ++tripSearchSeq;
  if (triggerButton) {
    tripSearchButton = triggerButton;
    tripSearchButtonRequestSeq = requestSeq;
    startButtonBusy(triggerButton, requestKey, requestSeq);
  }
  tripListEl.setAttribute("aria-busy", "true");
  fetchTrips(origin, destination, maxFare, pageToLoad)
    .then(data => {
      if (requestSeq !== tripSearchSeq) {
        return;
      }
      releaseTripSearchButton();
      tripListEl.removeAttribute("aria-busy");
      if (!Array.isArray(data.items)) {
        if (showStatus) {
          setMessage(extractDetail(data, "Could not load trips"));
        }
        return;
      }
      lastTripQuery = { origin: origin, destination: destination, maxFare: maxFare };
      tripsPage = Number(data.page) || pageToLoad;
      renderTrips(data.items);
      renderTripPagination(data.total, data.limit, tripsPage);
      if (showStatus) {
        setMessage(`${data.total} trips found`);
      }
    })
    .catch(() => {
      if (requestSeq !== tripSearchSeq) {
        return;
      }
      releaseTripSearchButton();
      tripListEl.removeAttribute("aria-busy");
      if (showStatus) {
        setMessage("Could not reach SeatDesk");
      }
    });
}

searchForm.addEventListener("submit", event => {
  event.preventDefault();
  const submitBtn = searchForm.querySelector('button[type="submit"]');
  loadTrips(true, undefined, undefined, submitBtn);
});

if (tripPaginationEl) {
  tripPaginationEl.addEventListener("click", event => {
    if (!(event.target instanceof Element) || tripListEl.hasAttribute("aria-busy")) {
      return;
    }
    const btn = event.target.closest("button[data-trip-page]");
    if (!btn || btn.disabled) {
      return;
    }
    const targetPage = Number(btn.getAttribute("data-trip-page"));
    if (!Number.isInteger(targetPage) || targetPage < 1 || targetPage === tripsPage) {
      return;
    }
    loadTrips(false, targetPage, true, btn);
  });
}

function setAuthMode(mode) {
  const isRegister = mode === "register";
  setAuthError("");
  if (authTabsEl) {
    for (const btn of authTabsEl.querySelectorAll(".auth-tab")) {
      const isCurrent = btn.getAttribute("data-auth-mode") === mode;
      btn.classList.toggle("is-active", isCurrent);
      btn.setAttribute("aria-selected", isCurrent ? "true" : "false");
      btn.setAttribute("tabindex", isCurrent ? "0" : "-1");
    }
  }
  loginForm.classList.toggle("is-hidden", isRegister);
  if (registerForm) {
    registerForm.classList.toggle("is-hidden", !isRegister);
  }
  if (authHeadingEl) {
    authHeadingEl.textContent = isRegister ? "Create Passenger Account" : "Sign in to SeatDesk";
  }
  if (authSubtitleEl) {
    authSubtitleEl.textContent = isRegister
      ? "New accounts register as passengers and sign in automatically."
      : "Demo: diya@mail.test · ops.manager@seatdesk.test · conductor.one@seatdesk.test (SeatDesk@2026)";
  }
  if (demoHelpEl) {
    demoHelpEl.hidden = isRegister;
  }
}

if (authTabsEl) {
  enableTabKeyboardNavigation(authTabsEl, ".auth-tab[data-auth-mode]");
  authTabsEl.addEventListener("click", event => {
    if (!(event.target instanceof Element)) {
      return;
    }
    const btn = event.target.closest(".auth-tab[data-auth-mode]");
    if (!btn) {
      return;
    }
    setAuthMode(btn.getAttribute("data-auth-mode"));
  });
}

loginForm.addEventListener("submit", event => {
  event.preventDefault();
  const submitBtn = loginForm.querySelector('button[type="submit"]');
  if (submitBtn && submitBtn.disabled) {
    return;
  }
  const email = emailInput.value.trim();
  const password = passwordInput.value;
  const submitSessionSeq = sessionSeq;
  const busyRequestSeq = ++authBusyRequestSeq;
  setAuthError("");
  startButtonBusy(submitBtn, "login", busyRequestSeq);

  loginRequest(email, password)
    .then(result => {
      if (submitSessionSeq !== sessionSeq) {
        return;
      }
      if (result.status === 200 && result.data.access_token) {
        clearStoredSession();
        localStorage.setItem(TOKEN_KEY, result.data.access_token);
        applyRoleFromToken(result.data.access_token, email);
        setMessage(`Logged in as ${email}`);
      } else {
        reportAuthError(extractDetail(result.data, "Login failed"));
      }
    })
    .catch(() => {
      if (submitSessionSeq !== sessionSeq) {
        return;
      }
      reportAuthError("Could not reach SeatDesk");
    })
    .finally(() => {
      finishButtonBusy(submitBtn, busyRequestSeq);
    });
});

if (registerForm) {
  registerForm.addEventListener("submit", event => {
    event.preventDefault();
    const submitBtn = registerForm.querySelector('button[type="submit"]');
    if (submitBtn && submitBtn.disabled) {
      return;
    }
    const fullName = registerNameInput.value.trim();
    const email = registerEmailInput.value.trim().toLowerCase();
    const password = registerPasswordInput.value;
    const submitSessionSeq = sessionSeq;
    const busyRequestSeq = ++authBusyRequestSeq;
    setAuthError("");
    startButtonBusy(submitBtn, "register", busyRequestSeq);

    registerRequest(email, password, fullName)
      .then(result => {
        if (submitSessionSeq !== sessionSeq) {
          return;
        }
        if (result.status === 201 && result.data.access_token) {
          clearStoredSession();
          localStorage.setItem(TOKEN_KEY, result.data.access_token);
          applyRoleFromToken(result.data.access_token, email, "passenger");
          setMessage(`Registered and signed in as ${email}`);
          registerForm.reset();
        } else {
          reportAuthError(extractDetail(result.data, "Registration failed"));
        }
      })
      .catch(() => {
        if (submitSessionSeq !== sessionSeq) {
          return;
        }
        reportAuthError("Could not reach SeatDesk");
      })
      .finally(() => {
        finishButtonBusy(submitBtn, busyRequestSeq);
      });
  });
}

logoutBtn.addEventListener("click", () => {
  if (!localStorage.getItem(TOKEN_KEY)) {
    clearStoredSession();
    focusLogin();
    setMessage("Please sign in to continue");
    return;
  }
  clearStoredSession();
  setMessage("Signed out");
});

function handleBookClick(event, buttonClass, reportMessage, onSuccess, fallbackError) {
  if (!(event.target instanceof Element) || !event.target.classList.contains(buttonClass)) {
    return;
  }

  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) {
    reportMessage("Please log in first");
    focusLogin();
    return;
  }

  const btn = event.target;
  if (btn.disabled) {
    return;
  }
  const tripId = Number(btn.getAttribute("data-trip-id"));
  const actionSessionSeq = sessionSeq;
  const busyRequestSeq = ++actionBusyRequestSeq;
  startButtonBusy(btn, "booking", busyRequestSeq);
  createBookingRequest(tripId, token)
    .then(res => {
      if (actionSessionSeq !== sessionSeq) {
        return;
      }
      if (res.status === 201) {
        reportMessage(`Seat held: booking #${res.data.id}, INR ${res.data.amount_inr}`);
        onSuccess();
      } else {
        clearIfUnauthorized(res.status);
        const detail = extractDetail(res.data, res.status === 401 ? "Session expired" : fallbackError);
        if (detail) {
          reportMessage(detail);
        }
      }
    })
    .catch(() => {
      if (actionSessionSeq !== sessionSeq) {
        return;
      }
      reportMessage("Could not reach SeatDesk");
    })
    .finally(() => {
      finishButtonBusy(btn, busyRequestSeq);
    });
}

tripListEl.addEventListener("click", event => {
  handleBookClick(event, "book-btn", setMessage, () => loadTrips(false), "Could not create booking");
});

/* Studio Workspace */
function activateStudioTab(tabName) {
  const selectedTab = Array.from(studioTabsEl.querySelectorAll(".studio-tab"))
    .find(tab => tab.getAttribute("data-tab") === tabName);
  if (!selectedTab) {
    return;
  }
  for (const btn of studioTabsEl.querySelectorAll(".studio-tab")) {
    const isCurrent = btn === selectedTab;
    btn.classList.toggle("is-active", isCurrent);
    btn.setAttribute("aria-selected", isCurrent ? "true" : "false");
    btn.setAttribute("tabindex", isCurrent ? "0" : "-1");
  }
  const panes = {
    ai: document.getElementById("pane-ai"),
    timetable: document.getElementById("pane-timetable"),
    role: document.getElementById("pane-role"),
  };
  for (const [key, paneEl] of Object.entries(panes)) {
    paneEl.classList.toggle("is-hidden", key !== tabName);
  }
  setPrimaryNavigationCurrent(tabName);
}

studioTabsEl.addEventListener("click", event => {
  if (!(event.target instanceof Element) || !event.target.classList.contains("studio-tab")) {
    return;
  }
  activateStudioTab(event.target.getAttribute("data-tab"));
});
enableTabKeyboardNavigation(studioTabsEl, ".studio-tab");

function openStudioDestination(tabName) {
  activateStudioTab(tabName);
  const pane = document.getElementById(`pane-${tabName}`);
  if (pane && typeof pane.scrollIntoView === "function") {
    pane.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

if (primaryNavEl) {
  primaryNavEl.addEventListener("click", event => {
    if (!(event.target instanceof Element)) {
      return;
    }
    if (event.target.getAttribute("href") === "#search-panel") {
      setPrimaryNavigationCurrent("trips");
      return;
    }
    const tabName = event.target.getAttribute("data-studio-tab");
    if (!tabName) {
      return;
    }
    event.preventDefault();
    openStudioDestination(tabName);
  });
}

if (roleNavLinkEl) {
  roleNavLinkEl.addEventListener("click", event => {
    event.preventDefault();
    if (!verifiedRole) {
      return;
    }
    openStudioDestination("role");
  });
}

function renderAiSearch(data) {
  lastAiData = data;
  aiParsedEl.replaceChildren();
  const parsed = data.parsed || {};
  const labels = [
    ["origin", parsed.origin],
    ["destination", parsed.destination],
    ["max_fare_inr", parsed.max_fare_inr !== null && parsed.max_fare_inr !== undefined ? `INR ${parsed.max_fare_inr}` : null],
    ["bus_type", parsed.bus_type],
  ];
  for (const [k, v] of labels) {
    if (v) {
      const pill = document.createElement("span");
      pill.className = "filter-pill";
      pill.textContent = `${k}: ${v}`;
      aiParsedEl.appendChild(pill);
    }
  }

  aiResultsEl.replaceChildren();
  if (!data.trips || data.trips.length === 0) {
    const empty = document.createElement("p");
    empty.className = "studio-hint";
    empty.textContent = "No matching future trips.";
    aiResultsEl.appendChild(empty);
    return;
  }

  for (const trip of data.trips) {
    const card = document.createElement("article");
    card.className = "mini-card";

    const h4 = document.createElement("h4");
    h4.textContent = `${trip.origin} to ${trip.destination}`;

    const info = document.createElement("p");
    info.textContent = `${trip.operator} · ${trip.bus_type}`;

    const price = document.createElement("p");
    price.textContent = `${trip.departure_at} · INR ${trip.fare_inr} (${trip.seats_left} left)`;

    card.appendChild(h4);
    card.appendChild(info);
    card.appendChild(price);
    if (canShowBookingActions()) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "studio-btn ai-book-btn";
      btn.setAttribute("data-trip-id", String(trip.id));
      btn.textContent = "Book 1 seat";
      card.appendChild(btn);
    }
    aiResultsEl.appendChild(card);
  }
}

function runAiSearch(queryText, showMessage = true, triggerButton = null) {
  if (!queryText) {
    aiSearchSeq += 1;
    setStudioMessage("Enter a search query");
    return;
  }
  if (isDuplicateButtonRequest(triggerButton, queryText)) {
    return;
  }
  const requestSeq = ++aiSearchSeq;
  startButtonBusy(triggerButton, queryText, requestSeq);
  aiResultsEl.setAttribute("aria-busy", "true");
  aiSearchTrips(queryText)
    .then(res => {
      if (requestSeq !== aiSearchSeq) {
        return;
      }
      if (res.status === 200) {
        lastAiQuery = queryText;
        renderAiSearch(res.data);
        if (showMessage) {
          setStudioMessage(`AI search matched ${res.data.total} trip(s)`);
        }
      } else if (showMessage) {
        aiParsedEl.replaceChildren();
        aiResultsEl.replaceChildren();
        showStudioDetail(res.data, "AI search failed");
      }
    })
    .catch(() => {
      if (requestSeq !== aiSearchSeq) {
        return;
      }
      if (showMessage) {
        reportStudioOffline();
      }
    })
    .finally(() => {
      finishButtonBusy(triggerButton, requestSeq);
      if (requestSeq === aiSearchSeq) {
        aiResultsEl.setAttribute("aria-busy", "false");
      }
    });
}

aiForm.addEventListener("submit", event => {
  event.preventDefault();
  const submitBtn = aiForm.querySelector('button[type="submit"]');
  runAiSearch(aiQueryInput.value.trim(), true, submitBtn);
});

aiChipsEl.addEventListener("click", event => {
  if (!(event.target instanceof Element) || !event.target.classList.contains("prompt-chip")) {
    return;
  }
  if (event.target.disabled) {
    return;
  }
  const promptText = event.target.getAttribute("data-ai-prompt");
  aiQueryInput.value = promptText;
  runAiSearch(promptText, true, event.target);
});

aiResultsEl.addEventListener("click", event => {
  handleBookClick(
    event,
    "ai-book-btn",
    setStudioMessage,
    () => {
      if (lastAiQuery) {
        runAiSearch(lastAiQuery, false);
      }
      loadTrips(false);
    },
    "Could not create booking"
  );
});

function runAdvisorySearch(queryText, triggerButton = null) {
  if (isDuplicateButtonRequest(triggerButton, queryText)) {
    return;
  }
  const requestSeq = ++advisorySearchSeq;
  startButtonBusy(triggerButton, queryText, requestSeq);
  advisoryResultsEl.setAttribute("aria-busy", "true");
  advisoryResultsEl.replaceChildren();

  const loading = document.createElement("p");
  loading.className = "advisory-state";
  loading.setAttribute("role", "status");
  loading.textContent = "Searching policy guidance…";
  advisoryResultsEl.appendChild(loading);

  searchAdvisories(queryText, 3)
    .then(res => {
      if (requestSeq !== advisorySearchSeq) {
        return;
      }
      advisoryResultsEl.replaceChildren();
      advisoryResultsEl.setAttribute("aria-busy", "false");
      if (res.status !== 200 || !Array.isArray(res.data)) {
        showStudioDetail(res.data, "Policy search error");
        return;
      }
      if (res.data.length === 0) {
        const empty = document.createElement("p");
        empty.className = "advisory-state";
        empty.setAttribute("role", "status");
        empty.textContent = "No matching policy guidance found.";
        advisoryResultsEl.appendChild(empty);
        setStudioMessage("No policy advisories found");
        return;
      }
      for (const [index, hit] of res.data.entries()) {
        const item = document.createElement("article");
        item.className = "advisory-hit";

        const rank = document.createElement("span");
        rank.className = "advisory-rank";
        rank.textContent = index === 0 ? "Top match" : `Match ${index + 1}`;

        const title = document.createElement("h4");
        title.textContent = hit.title;

        item.appendChild(rank);
        item.appendChild(title);
        advisoryResultsEl.appendChild(item);
      }
      setStudioMessage(`Top ${res.data.length} advisories ranked`);
    })
    .catch(() => {
      if (requestSeq !== advisorySearchSeq) {
        return;
      }
      advisoryResultsEl.replaceChildren();
      advisoryResultsEl.setAttribute("aria-busy", "false");
      reportStudioOffline();
    })
    .finally(() => {
      finishButtonBusy(triggerButton, requestSeq);
    });
}

advisoryForm.addEventListener("submit", event => {
  event.preventDefault();
  const submitBtn = advisoryForm.querySelector('button[type="submit"]');
  runAdvisorySearch(advisoryQueryInput.value.trim(), submitBtn);
});

advisoryChipsEl.addEventListener("click", event => {
  if (!(event.target instanceof Element) || !event.target.classList.contains("prompt-chip")) {
    return;
  }
  if (event.target.disabled) {
    return;
  }
  const promptText = event.target.getAttribute("data-adv-prompt");
  advisoryQueryInput.value = promptText;
  runAdvisorySearch(promptText, event.target);
});

timetableForm.addEventListener("submit", event => {
  event.preventDefault();
  const submitBtn = timetableForm.querySelector('button[type="submit"]');
  const requestKey = JSON.stringify([routeSelectEl.value, opASelectEl.value, opBSelectEl.value]);
  if (isDuplicateButtonRequest(submitBtn, requestKey)) {
    return;
  }
  const requestSeq = ++timetableSeq;
  startButtonBusy(submitBtn, requestKey, requestSeq);
  timetableResultsEl.setAttribute("aria-busy", "true");
  fetchTimetable(routeSelectEl.value, opASelectEl.value, opBSelectEl.value)
    .then(res => {
      if (requestSeq !== timetableSeq) {
        return;
      }
      timetableResultsEl.replaceChildren();
      if (res.status !== 200 || !Array.isArray(res.data)) {
        showStudioDetail(res.data, "Could not load timetable");
        return;
      }
      if (res.data.length === 0) {
        const empty = document.createElement("p");
        empty.className = "studio-hint";
        empty.textContent = "No future departures for selected operators.";
        timetableResultsEl.appendChild(empty);
      } else {
        for (const row of res.data) {
          const item = document.createElement("div");
          item.className = "timeline-item";

          const left = document.createElement("strong");
          left.textContent = `Trip #${row.trip_id} · ${row.departure_at}`;

          const badge = document.createElement("span");
          badge.className = "status-pill";
          badge.textContent = row.operator;

          item.appendChild(left);
          item.appendChild(badge);
          timetableResultsEl.appendChild(item);
        }
      }
      setStudioMessage(`Merged ${res.data.length} departure(s) via merge_sorted`);
    })
    .catch(() => {
      if (requestSeq !== timetableSeq) {
        return;
      }
      reportStudioOffline();
    })
    .finally(() => {
      finishButtonBusy(submitBtn, requestSeq);
      if (requestSeq === timetableSeq) {
        timetableResultsEl.setAttribute("aria-busy", "false");
      }
    });
});

function buildBookingRows(bookings, role) {
  const list = document.createElement("div");
  list.className = "booking-list";
  for (const b of bookings) {
    const row = document.createElement("div");
    row.className = "booking-row";

    const label = document.createElement("span");
    label.textContent = `#${b.id} · Trip ${b.trip_id} · ${b.seats} seat(s) · INR ${b.amount_inr} · ${b.status}`;

    const actions = document.createElement("div");
    actions.className = "booking-actions";

    if (role === "passenger" && b.status === "held") {
      const payBtn = document.createElement("button");
      payBtn.type = "button";
      payBtn.className = "studio-btn";
      payBtn.setAttribute("data-action", "pay");
      payBtn.setAttribute("data-booking-id", String(b.id));
      payBtn.textContent = "Pay Hold";
      actions.appendChild(payBtn);
    }
    if (role === "passenger" && (b.status === "held" || b.status === "confirmed")) {
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "secondary-btn";
      cancelBtn.setAttribute("data-action", "cancel");
      cancelBtn.setAttribute("data-booking-id", String(b.id));
      cancelBtn.textContent = "Cancel";
      actions.appendChild(cancelBtn);
    }
    if ((role === "operator" || role === "conductor") && b.status === "confirmed") {
      const boardBtn = document.createElement("button");
      boardBtn.type = "button";
      boardBtn.className = "secondary-btn";
      boardBtn.setAttribute("data-action", "boarded");
      boardBtn.setAttribute("data-booking-id", String(b.id));
      boardBtn.textContent = "Mark Boarded";
      actions.appendChild(boardBtn);
    }
    if ((role === "operator" || role === "conductor") && b.status === "boarded") {
      const compBtn = document.createElement("button");
      compBtn.type = "button";
      compBtn.className = "secondary-btn";
      compBtn.setAttribute("data-action", "completed");
      compBtn.setAttribute("data-booking-id", String(b.id));
      compBtn.textContent = "Mark Completed";
      actions.appendChild(compBtn);
    }

    row.appendChild(label);
    row.appendChild(actions);
    list.appendChild(row);
  }
  return list;
}

function renderPaginatedBookings(bData, role, page) {
  const total = Number(bData.total) || 0;
  const limit = Number(bData.limit) || DESK_BOOKINGS_LIMIT;
  const totalPages = Math.max(1, Math.ceil(total / limit));
  const items = Array.isArray(bData.items) ? bData.items : [];
  const start = total === 0 || items.length === 0 ? 0 : (page - 1) * limit + 1;
  const end = total === 0 || items.length === 0 ? 0 : start + items.length - 1;

  const summary = document.createElement("p");
  summary.className = "studio-hint";
  summary.textContent =
    total === 0
      ? "No bookings found."
      : `Showing bookings ${start}-${end} of ${total} (page ${page} of ${totalPages})`;
  deskContentEl.appendChild(summary);

  deskContentEl.appendChild(buildBookingRows(items, role));

  if (totalPages > 1) {
    const pager = document.createElement("div");
    pager.className = "desk-actions";

    const prevBtn = document.createElement("button");
    prevBtn.type = "button";
    prevBtn.className = "secondary-btn";
    prevBtn.setAttribute("data-desk-page", String(page - 1));
    prevBtn.textContent = "Previous Page";
    prevBtn.disabled = page <= 1;

    const nextBtn = document.createElement("button");
    nextBtn.type = "button";
    nextBtn.className = "secondary-btn";
    nextBtn.setAttribute("data-desk-page", String(page + 1));
    nextBtn.textContent = "Next Page";
    nextBtn.disabled = page >= totalPages;

    pager.appendChild(prevBtn);
    pager.appendChild(nextBtn);
    deskContentEl.appendChild(pager);
  }
}

function loadRoleDesk(
  showMessage = true,
  requestedPage = deskBookingsPage,
  reportError = showMessage,
  triggerButton = null,
  verifiedUser = null
) {
  releaseRoleDeskButton();
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) {
    roleDeskSeq += 1;
    deskContentEl.removeAttribute("aria-busy");
    deskContentEl.replaceChildren();
    const p = document.createElement("p");
    p.className = "studio-hint";
    p.textContent = "Sign in above first, then click Load My Desk.";
    deskContentEl.appendChild(p);
    if (showMessage) {
      setStudioMessage("Please log in first");
    }
    focusLogin();
    return;
  }

  const pageToLoad = Number.isInteger(requestedPage) && requestedPage >= 1 ? requestedPage : deskBookingsPage;
  const showError = Boolean(showMessage || reportError);
  const requestSeq = ++roleDeskSeq;
  if (triggerButton) {
    roleDeskBusyButton = triggerButton;
    startButtonBusy(triggerButton, "role-desk", requestSeq);
  }
  deskContentEl.setAttribute("aria-busy", "true");

  const userRequest = verifiedUser
    ? Promise.resolve({ status: 200, data: verifiedUser })
    : fetchMe(token);
  userRequest
    .then(meRes => {
      if (requestSeq !== roleDeskSeq) {
        return;
      }
      if (meRes.status !== 200) {
        deskContentEl.removeAttribute("aria-busy");
        clearIfUnauthorized(meRes.status);
        releaseRoleDeskButton();
        if (showError || meRes.status === 401) {
          showStudioDetail(meRes.data, "Session invalid");
        }
        return;
      }
      const user = meRes.data;
      if (!user || !["passenger", "conductor", "operator"].includes(user.role)) {
        deskContentEl.removeAttribute("aria-busy");
        releaseRoleDeskButton();
        if (showError) {
          setStudioMessage("Could not verify your role");
        }
        return;
      }
      updateRoleNavigation(user.role);
      setAuthCardVisible(false);
      setAuthError("");
      if (lastTripItems) {
        renderTrips(lastTripItems);
      }
      if (lastAiData) {
        renderAiSearch(lastAiData);
      }
      const createRoleBanner = () => {
        const banner = document.createElement("p");
        banner.className = "status-pill";
        banner.textContent = `${user.full_name} (${user.role}) · ${user.email}`;
        return banner;
      };

      if (user.role === "passenger") {
        return fetchBookings(token, pageToLoad, DESK_BOOKINGS_LIMIT).then(bRes => {
          if (requestSeq !== roleDeskSeq) {
            return;
          }
          deskContentEl.removeAttribute("aria-busy");
          releaseRoleDeskButton();
          if (bRes.status !== 200 || !Array.isArray(bRes.data.items)) {
            clearIfUnauthorized(bRes.status);
            if (showError || bRes.status === 401) {
              showStudioDetail(bRes.data, "Could not load bookings");
            }
            return;
          }
          updateSessionIndicator(`Signed in: ${user.email} (${user.role})`);
          deskBookingsPage = Number(bRes.data.page) || pageToLoad;
          deskContentEl.replaceChildren(createRoleBanner());
          renderPaginatedBookings(bRes.data, user.role, deskBookingsPage);
          setRoleDeskButtonLabel(true);
          if (showMessage) {
            setStudioMessage(`Loaded ${bRes.data.total} booking(s) for ${user.email}`);
          }
        });
      } else if (user.role === "conductor") {
        deskContentEl.removeAttribute("aria-busy");
        releaseRoleDeskButton();
        updateSessionIndicator(`Signed in: ${user.email} (${user.role})`);
        const form = document.createElement("form");
        form.id = "conductor-form";
        form.className = "inline-action-form";
        form.addEventListener("submit", event => event.preventDefault());
        const idInput = document.createElement("input");
        idInput.id = "conductor-booking-id";
        idInput.type = "number";
        idInput.min = "1";
        idInput.placeholder = "Booking ID (e.g. 111)";
        idInput.setAttribute("aria-label", "Booking ID");
        idInput.required = true;

        const boardBtn = document.createElement("button");
        boardBtn.type = "button";
        boardBtn.className = "studio-btn";
        boardBtn.setAttribute("data-conductor-status", "boarded");
        boardBtn.textContent = "Mark Boarded";

        const compBtn = document.createElement("button");
        compBtn.type = "button";
        compBtn.className = "secondary-btn";
        compBtn.setAttribute("data-conductor-status", "completed");
        compBtn.textContent = "Mark Completed";

        form.appendChild(idInput);
        form.appendChild(boardBtn);
        form.appendChild(compBtn);
        deskContentEl.replaceChildren(createRoleBanner(), form);
        setRoleDeskButtonLabel(true);
        if (showMessage) {
          setStudioMessage(`Conductor boarding desk ready for ${user.full_name}`);
        }
      } else if (user.role === "operator") {
        return Promise.all([
          fetchOperatorSummary(token),
          fetchBookings(token, pageToLoad, DESK_BOOKINGS_LIMIT),
        ]).then(([sumRes, bRes]) => {
          if (requestSeq !== roleDeskSeq) {
            return;
          }
          deskContentEl.removeAttribute("aria-busy");
          releaseRoleDeskButton();
          if (sumRes.status === 401 || bRes.status === 401) {
            clearStoredSession();
            focusLogin();
            const errRes = sumRes.status === 401 ? sumRes : bRes;
            showStudioDetail(errRes.data, "Session invalid");
            return;
          }
          if (sumRes.status !== 200) {
            if (showError) {
              showStudioDetail(sumRes.data, "Could not load operator summary");
            }
            return;
          }
          if (bRes.status !== 200 || !Array.isArray(bRes.data.items)) {
            if (showError) {
              showStudioDetail(bRes.data, "Could not load bookings");
            }
            return;
          }

          updateSessionIndicator(`Signed in: ${user.email} (${user.role})`);
          deskBookingsPage = Number(bRes.data.page) || pageToLoad;
          const s = sumRes.data;
          const kpis = document.createElement("div");
          kpis.className = "kpi-grid";
          const items = [
            ["Net Revenue", `INR ${s.revenue_inr}`],
            ["Busiest Corridor", `${s.busiest_route} (${s.busiest_route_seats} seats)`],
            ["Confirmed", String(s.bookings_by_status.confirmed || 0)],
            ["Active Holds", String(s.bookings_by_status.held || 0)],
          ];
          for (const [k, v] of items) {
            const box = document.createElement("div");
            box.className = "kpi-box";
            const lbl = document.createElement("span");
            lbl.className = "kpi-label";
            lbl.textContent = k;
            const val = document.createElement("span");
            val.className = "kpi-value";
            val.textContent = v;
            box.appendChild(lbl);
            box.appendChild(val);
            kpis.appendChild(box);
          }

          const actions = document.createElement("div");
          actions.className = "desk-actions";
          const relBtn = document.createElement("button");
          relBtn.type = "button";
          relBtn.className = "studio-btn";
          relBtn.setAttribute("data-action", "release-stale");
          relBtn.textContent = "Release Stale Holds (>15m)";
          actions.appendChild(relBtn);

          deskContentEl.replaceChildren(createRoleBanner(), kpis, actions);
          renderPaginatedBookings(bRes.data, user.role, deskBookingsPage);
          setRoleDeskButtonLabel(true);
          if (showMessage) {
            setStudioMessage("Operator summary loaded");
          }
        });
      } else {
        deskContentEl.removeAttribute("aria-busy");
        releaseRoleDeskButton();
      }
    })
    .catch(() => {
      if (requestSeq !== roleDeskSeq) {
        return;
      }
      deskContentEl.removeAttribute("aria-busy");
      releaseRoleDeskButton();
      if (showError) {
        reportStudioOffline();
      }
    });
}

loadDeskBtn.addEventListener("click", () => {
  if (loadDeskBtn.disabled) {
    return;
  }
  loadRoleDesk(true, 1, true, loadDeskBtn);
});

function runDeskRequest(btn, makeRequest, onSuccess, fallback) {
  if (btn.disabled) {
    return;
  }
  const actionSessionSeq = sessionSeq;
  const busyRequestSeq = ++actionBusyRequestSeq;
  startButtonBusy(btn, "desk-action", busyRequestSeq);
  makeRequest()
    .then(res => {
      if (actionSessionSeq !== sessionSeq) {
        return;
      }
      if (res.status === 200) {
        onSuccess(res);
      } else {
        clearIfUnauthorized(res.status);
        showStudioDetail(res.data, fallback);
      }
    })
    .catch(() => {
      if (actionSessionSeq !== sessionSeq) {
        return;
      }
      reportStudioOffline();
    })
    .finally(() => {
      finishButtonBusy(btn, busyRequestSeq);
    });
}

deskContentEl.addEventListener("click", event => {
  if (!(event.target instanceof Element)) {
    return;
  }
  const btn = event.target.closest("button");
  if (!btn || btn.disabled) {
    return;
  }
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) {
    setStudioMessage("Please log in first");
    focusLogin();
    return;
  }

  const targetPage = btn.getAttribute("data-desk-page");
  if (targetPage) {
    if (deskContentEl.hasAttribute("aria-busy")) {
      return;
    }
    const parsedPage = Number(targetPage);
    if (Number.isInteger(parsedPage) && parsedPage >= 1 && parsedPage !== deskBookingsPage) {
      loadRoleDesk(false, parsedPage, true, btn);
    }
    return;
  }

  const conductorStatus = btn.getAttribute("data-conductor-status");
  if (conductorStatus) {
    const idField = document.getElementById("conductor-booking-id");
    const rawId = idField ? idField.value.trim() : "";
    const bid = Number(rawId);
    if (!rawId || !Number.isInteger(bid) || bid <= 0) {
      setStudioMessage("Enter a valid booking ID");
      return;
    }
    runDeskRequest(
      btn,
      () => updateBookingStatusRequest(bid, conductorStatus, token),
      res => setStudioMessage(`Booking #${res.data.id} moved to ${res.data.status}`),
      "Could not update booking"
    );
    return;
  }

  const action = btn.getAttribute("data-action");
  if (!action) {
    return;
  }
  if (action === "release-stale") {
    runDeskRequest(
      btn,
      () => releaseStaleHoldsRequest(token),
      res => {
        setStudioMessage(`Released ${res.data.released} stale hold(s): [${res.data.booking_ids.join(", ")}]`);
        loadRoleDesk(false);
        loadTrips(false);
      },
      "Could not release stale holds"
    );
    return;
  }

  const bookingId = Number(btn.getAttribute("data-booking-id"));
  if (action === "pay") {
    runDeskRequest(
      btn,
      () => payBookingRequest(bookingId, token),
      res => {
        setStudioMessage(`Booking #${res.data.id} confirmed (INR ${res.data.amount_inr} charged)`);
        loadRoleDesk(false);
      },
      "Could not pay hold"
    );
  } else if (action === "cancel") {
    runDeskRequest(
      btn,
      () => cancelBookingRequest(bookingId, token),
      res => {
        setStudioMessage(`Booking #${res.data.id} cancelled · refund INR ${res.data.refund_inr}`);
        loadRoleDesk(false);
        loadTrips(false);
      },
      "Could not cancel booking"
    );
  } else if (action === "boarded" || action === "completed") {
    runDeskRequest(
      btn,
      () => updateBookingStatusRequest(bookingId, action, token),
      res => {
        setStudioMessage(`Booking #${res.data.id} updated to ${res.data.status}`);
        loadRoleDesk(false);
      },
      "Could not update booking"
    );
  }
});

function verifySession(token, expectedSessionSeq) {
  const verificationSeq = ++sessionVerificationSeq;
  return fetchMe(token)
    .then(res => {
      if (
        expectedSessionSeq !== sessionSeq ||
        verificationSeq !== sessionVerificationSeq ||
        localStorage.getItem(TOKEN_KEY) !== token
      ) {
        return;
      }
      if (res.status === 200 && res.data && res.data.email && ["passenger", "conductor", "operator"].includes(res.data.role)) {
        updateRoleNavigation(res.data.role);
        setAuthCardVisible(false);
        setAuthError("");
        updateSessionIndicator(`Signed in: ${res.data.email} (${res.data.role})`);
        if (lastTripItems) {
          renderTrips(lastTripItems);
        }
        if (lastAiData) {
          renderAiSearch(lastAiData);
        }
        activateStudioTab("role");
        loadRoleDesk(false, 1, true, null, res.data);
      } else if (res.status === 401) {
        clearStoredSession();
        setAuthError("Your session expired. Please sign in again.");
      } else {
        updateRoleNavigation(null);
        setAuthCardVisible(true);
        renderCachedResults();
        updateSessionIndicator("Session stored (unverified)");
        setAuthError("Could not verify your session. You can keep browsing or sign in again.");
      }
    })
    .catch(() => {
      if (
        expectedSessionSeq !== sessionSeq ||
        verificationSeq !== sessionVerificationSeq ||
        localStorage.getItem(TOKEN_KEY) !== token
      ) {
        return;
      }
      updateRoleNavigation(null);
      setAuthCardVisible(true);
      renderCachedResults();
      updateSessionIndicator("Session stored");
      setAuthError("Could not verify your session. You can keep browsing or sign in again.");
    });
}

function syncSessionStatusOnLoad() {
  const token = localStorage.getItem(TOKEN_KEY);
  updateLogoutButton();
  if (!token) {
    updateRoleNavigation(null);
    setAuthCardVisible(true);
    updateSessionIndicator("Not signed in");
    return;
  }
  verifySession(token, sessionSeq);
}

document.addEventListener("DOMContentLoaded", () => {
  syncSessionStatusOnLoad();
  loadTrips(true);
});

setPrimaryNavigationCurrent("trips");
