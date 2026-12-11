// Live rail map. Reads only this server's /api/static and /api/live; the
// browser never talks to WMATA, so the API key stays on the server.
//
// Look: lines run side by side on shared track (corridors from /api/static,
// offset by their `slot`), stations are white circles with a black outline,
// transfer stations are bullseyes, and terminals get a lettered line badge.

import {
  Map as MapLibreMap,
  NavigationControl,
  Popup,
} from "https://unpkg.com/maplibre-gl@6.21.0/dist/maplibre-gl.mjs";

const STYLE_URL = "https://tiles.openfreemap.org/styles/positron";
const POLL_MS = 15_000;
const INK = "#231F20";
const NON_REVENUE = "#8A8A8A";
const TIME_ZONE = "America/New_York";
const FONT_REGULAR = ["Noto Sans Regular"];
const FONT_BOLD = ["Noto Sans Bold"];

// Width of one line band in pixels at each zoom stop. Offsets and station
// sizes are multiples of this, so parallel bands always touch exactly.
const BAND = [
  [9, 2],
  [11, 3.5],
  [13, 6],
  [15, 9],
  [17, 13],
];

const state = {
  routes: {}, // route_id -> {short_name, long_name, color, text_color, ...}
  platforms: {}, // platform_id -> {station_id, name, ...}
  stationNames: {}, // station_id -> name
  headsigns: {}, // `${route_id}/${direction}` -> headsign
  terminalCount: {}, // route_id -> number of terminal stations
  staticSha: null,
  live: null,
  lastOk: null,
  connected: true,
};

const timeFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: TIME_ZONE,
  hour: "numeric",
  minute: "2-digit",
  second: "2-digit",
});

const map = new MapLibreMap({
  container: "map",
  style: STYLE_URL,
  center: [-77.03, 38.9],
  zoom: 10.5,
  customAttribution: "Transit data: WMATA",
});
map.addControl(new NavigationControl({ showCompass: false }), "top-right");

// ---------------------------------------------------------------------------
// Expressions

/** Interpolate `perBand(width)` across the BAND zoom stops. */
function byBand(perBand) {
  const stops = BAND.flatMap(([zoom, width]) => [zoom, perBand(width)]);
  return ["interpolate", ["linear"], ["zoom"], ...stops];
}

// ---------------------------------------------------------------------------
// Static layers

async function loadStatic() {
  const data = await getJson("/api/static");
  state.routes = data.routes;
  state.platforms = data.platforms;
  state.staticSha = data.static_status.archive_sha256;
  state.stationNames = {};
  for (const feature of data.stations.features) {
    state.stationNames[feature.properties.station_id] = feature.properties.name;
  }
  state.headsigns = {};
  for (const feature of data.lines.features) {
    const { route_id: route, direction_id: direction, headsign } = feature.properties;
    state.headsigns[`${route}/${direction}`] = headsign;
  }
  state.terminalCount = {};
  for (const feature of data.stations.features) {
    for (const route of feature.properties.terminal_for) {
      state.terminalCount[route] = (state.terminalCount[route] ?? 0) + 1;
    }
  }

  for (const feature of data.corridors.features) {
    feature.properties.color = routeColor(feature.properties.route_id);
  }
  setSource("corridors", data.corridors);
  setSource("stations", data.stations);
  setSource("badges", badgeFeatures(data.stations));
  ensureBadgeImages();
  ensureStaticLayers();
  renderLegend(data.stations);
}

function ensureStaticLayers() {
  if (map.getLayer("corridor-casing")) return;

  // A white casing under each band separates the lines from the street map.
  map.addLayer({
    id: "corridor-casing",
    type: "line",
    source: "corridors",
    layout: { "line-join": "round", "line-cap": "round" },
    paint: {
      "line-color": "#FFFFFF",
      "line-width": byBand((w) => ["+", ["*", ["get", "route_count"], w], 3]),
    },
  });
  map.addLayer({
    id: "corridor-lines",
    type: "line",
    source: "corridors",
    layout: { "line-join": "round", "line-cap": "round" },
    paint: {
      "line-color": ["get", "color"],
      "line-width": byBand((w) => w),
      // Positive offsets go to the right of the drawing direction; every
      // segment on a corridor is drawn the same way, so bands never swap.
      "line-offset": byBand((w) => ["*", ["get", "slot"], w]),
    },
  });

  // Alert highlight ring, drawn under the station symbol.
  map.addLayer({
    id: "station-alert",
    type: "circle",
    source: "stations",
    filter: ["in", ["get", "station_id"], ["literal", []]],
    paint: {
      "circle-radius": byBand((w) => w * 3),
      "circle-color": "rgba(178, 94, 0, 0.18)",
      "circle-stroke-color": "#B25E00",
      "circle-stroke-width": 2.5,
    },
  });

  // Ordinary stations: one size everywhere, whatever the number of lines,
  // as on the printed map. Only transfer stations are larger.
  map.addLayer({
    id: "station-plain",
    type: "circle",
    source: "stations",
    filter: ["!", ["get", "is_transfer"]],
    paint: {
      "circle-radius": byBand((w) => w * 1.2),
      "circle-color": "#FFFFFF",
      "circle-stroke-color": INK,
      "circle-stroke-width": byBand((w) => Math.max(1.2, w * 0.3)),
    },
  });

  // Transfer stations: bullseye = thick black ring, white gap, black dot.
  map.addLayer({
    id: "station-transfer-ring",
    type: "circle",
    source: "stations",
    filter: ["get", "is_transfer"],
    paint: {
      "circle-radius": byBand((w) => w * 2.1),
      "circle-color": "#FFFFFF",
      "circle-stroke-color": INK,
      "circle-stroke-width": byBand((w) => Math.max(2, w * 0.6)),
    },
  });
  map.addLayer({
    id: "station-transfer-dot",
    type: "circle",
    source: "stations",
    filter: ["get", "is_transfer"],
    paint: {
      "circle-radius": byBand((w) => w * 0.9),
      "circle-color": INK,
    },
  });

  // Labels: transfer stations in bold from zoom 11, the rest from 12.5.
  for (const [id, transfer, minzoom, font] of [
    ["station-labels-transfer", true, 11, FONT_BOLD],
    ["station-labels", false, 12.5, FONT_REGULAR],
  ]) {
    map.addLayer({
      id,
      type: "symbol",
      source: "stations",
      minzoom,
      filter: transfer ? ["get", "is_transfer"] : ["!", ["get", "is_transfer"]],
      layout: {
        "text-field": ["get", "name"],
        "text-font": font,
        "text-size": ["interpolate", ["linear"], ["zoom"], 11, 11, 15, 14],
        "text-anchor": "left",
        "text-offset": [1.1, 0],
        "text-optional": true,
      },
      paint: {
        "text-color": INK,
        "text-halo-color": "#FFFFFF",
        "text-halo-width": 1.6,
      },
    });
  }

  // Terminal badges: the line's letter in a circle of the line's colour.
  map.addLayer({
    id: "terminal-badges",
    type: "symbol",
    source: "badges",
    layout: {
      "icon-image": ["concat", "badge-", ["get", "route_id"]],
      "icon-offset": ["get", "offset"],
      "icon-allow-overlap": true,
      "icon-ignore-placement": true,
    },
  });

  map.on("click", "station-plain", showStationPopup);
  map.on("click", "station-transfer-ring", showStationPopup);
  for (const layer of ["station-plain", "station-transfer-ring", "trains"]) {
    map.on("mouseenter", layer, () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", layer, () => (map.getCanvas().style.cursor = ""));
  }
}

/** One badge feature per (terminal station, route), fanned out so they don't overlap. */
function badgeFeatures(stations) {
  const features = [];
  for (const station of stations.features) {
    const routes = station.properties.terminal_for;
    routes.forEach((route, index) => {
      features.push({
        type: "Feature",
        geometry: station.geometry,
        properties: {
          route_id: route,
          // Pixels: up and to the left of the station, one badge width apart.
          offset: [-18 - index * 24, -18],
        },
      });
    });
  }
  return { type: "FeatureCollection", features };
}

function ensureBadgeImages() {
  const ratio = window.devicePixelRatio || 1;
  const size = 22;
  for (const [route, info] of Object.entries(state.routes)) {
    const name = `badge-${route}`;
    if (map.hasImage(name)) continue;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = size * ratio;
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    ctx.beginPath();
    ctx.arc(size / 2, size / 2, size / 2 - 1, 0, Math.PI * 2);
    ctx.fillStyle = info.color;
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#FFFFFF";
    ctx.stroke();
    ctx.fillStyle = info.text_color;
    ctx.font = "bold 12px Helvetica, Arial, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(info.short_name, size / 2, size / 2 + 0.5);
    map.addImage(name, ctx.getImageData(0, 0, size * ratio, size * ratio), {
      pixelRatio: ratio,
    });
  }
}

// ---------------------------------------------------------------------------
// Live trains

async function pollLive() {
  try {
    const live = await getJson("/api/live");
    state.live = live;
    state.lastOk = new Date();
    state.connected = true;
    if (live.static_status.archive_sha256 !== state.staticSha) {
      await loadStatic(); // a new static feed was swapped in on the server
    }
    renderTrains(live);
    renderAlerts(live);
  } catch (error) {
    console.warn("live poll failed; keeping last data", error);
    state.connected = false;
  }
  renderStatus();
}

function renderTrains(live) {
  const features = live.vehicles.map((vehicle) => ({
    type: "Feature",
    geometry: { type: "Point", coordinates: [vehicle.lon, vehicle.lat] },
    properties: {
      ...vehicle,
      icon: vehicle.route_id && state.routes[vehicle.route_id] ? `train-${vehicle.route_id}` : "train-out",
      // GTFS bearing: degrees clockwise from north. Unknown -> point north.
      heading: vehicle.bearing ?? 0,
    },
  }));
  setSource("trains", { type: "FeatureCollection", features });

  if (!map.getLayer("trains")) {
    ensureTrainImages();
    map.addLayer({
      id: "trains",
      type: "symbol",
      source: "trains",
      layout: {
        "icon-image": ["get", "icon"],
        "icon-rotate": ["get", "heading"],
        // Rotate with the map, so a train keeps pointing along its track.
        "icon-rotation-alignment": "map",
        "icon-size": ["interpolate", ["linear"], ["zoom"], 9, 0.55, 12, 0.85, 15, 1.25, 17, 1.6],
        "icon-allow-overlap": true,
        "icon-ignore-placement": true,
      },
    });
    map.on("click", "trains", showTrainPopup);
  }
  // Fade trains when the vehicle feed is stale, so old positions don't look live.
  map.setPaintProperty("trains", "icon-opacity", live.vehicle_status.stale ? 0.45 : 1);
}

/**
 * Train icons: a rounded rectangle pointing up (north), so `icon-rotate` by
 * the GTFS bearing turns it to the direction of travel. A white stripe marks
 * the front. Trains out of service are hollow, so they never look like Silver.
 */
function ensureTrainImages() {
  const ratio = window.devicePixelRatio || 1;
  const width = 10;
  const height = 22;
  const pad = 2;
  const draw = (name, fill, stroke, hollow) => {
    if (map.hasImage(name)) return;
    const canvas = document.createElement("canvas");
    canvas.width = (width + pad * 2) * ratio;
    canvas.height = (height + pad * 2) * ratio;
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    ctx.beginPath();
    ctx.roundRect(pad, pad, width, height, 3);
    ctx.fillStyle = hollow ? "#FFFFFF" : fill;
    ctx.fill();
    ctx.lineWidth = hollow ? 2 : 1.5;
    ctx.strokeStyle = stroke;
    ctx.stroke();
    // Windshield stripe at the front (top) of the car.
    ctx.fillStyle = hollow ? stroke : "#FFFFFF";
    ctx.fillRect(pad + 2, pad + 3, width - 4, 2.5);
    map.addImage(name, ctx.getImageData(0, 0, canvas.width, canvas.height), {
      pixelRatio: ratio,
    });
  };
  for (const [route, info] of Object.entries(state.routes)) {
    draw(`train-${route}`, info.color, "#FFFFFF", false);
  }
  draw("train-out", NON_REVENUE, "#6B6B6B", true);
}

// ---------------------------------------------------------------------------
// Popups

function showTrainPopup(event) {
  const p = event.features[0].properties;
  const route = p.route_id || null;
  const title = route
    ? `${badgeHtml(route)} ${escapeHtml(state.routes[route].long_name)} Line train`
    : `Train ${escapeHtml(p.vehicle_id)} (${p.service_class === "non_revenue" ? "not in service" : "unassigned"})`;

  const rows = [];
  const direction = p.direction_id === "" || p.direction_id == null ? null : Number(p.direction_id);
  // Only name a destination when the line has one terminal per direction;
  // Silver's eastbound trains split between Largo and New Carrollton.
  const headsign = route != null && direction != null ? state.headsigns[`${route}/${direction}`] : null;
  if (headsign && (state.terminalCount[route] ?? 0) <= 2) rows.push(`Toward ${escapeHtml(headsign)}`);
  const next = stopName(p.stop_id);
  if (next) rows.push(`${statusVerb(p.current_status)} ${escapeHtml(next)}`);
  if (p.timestamp) rows.push(`Reported ${timeFormat.format(new Date(p.timestamp))}`);
  rows.push(`Car ${escapeHtml(p.label || p.vehicle_id)}`);

  new Popup({ closeButton: true })
    .setLngLat(event.lngLat)
    .setHTML(popupHtml(title, rows))
    .addTo(map);
}

function showStationPopup(event) {
  const p = event.features[0].properties;
  // GeoJSON array properties arrive as JSON strings in MapLibre events.
  const routes = typeof p.route_ids === "string" ? JSON.parse(p.route_ids) : p.route_ids;
  const title = `${escapeHtml(p.name)}`;
  const rows = [routes.map(badgeHtml).join(" ")];
  for (const alert of alertsForStation(p.station_id)) rows.push(`⚠ ${escapeHtml(alert.header_text)}`);
  new Popup().setLngLat(event.lngLat).setHTML(popupHtml(title, rows)).addTo(map);
}

function popupHtml(title, rows) {
  return `<div class="popup-title">${title}</div>${rows
    .map((row) => `<div class="popup-row">${row}</div>`)
    .join("")}`;
}

function statusVerb(status) {
  if (status === "STOPPED_AT") return "Stopped at";
  if (status === "INCOMING_AT") return "Arriving at";
  return "Next stop:";
}

function stopName(stopId) {
  if (!stopId) return null;
  const platform = state.platforms[stopId];
  const stationId = platform ? platform.station_id : stopId;
  return state.stationNames[stationId] ?? platform?.name ?? null;
}

// ---------------------------------------------------------------------------
// Alerts, status, legend

function renderAlerts(live) {
  const panel = document.getElementById("alerts");
  const list = document.getElementById("alert-list");
  panel.hidden = live.alerts.length === 0;
  document.getElementById("alert-count").textContent = live.alerts.length || "";
  list.replaceChildren(
    ...live.alerts.map((alert) => {
      const item = document.createElement("li");
      const routes = alert.route_ids.map(badgeHtml).join(" ");
      item.innerHTML = `<div class="alert-header">${routes} ${escapeHtml(alert.header_text || "Service alert")}</div>${
        alert.description_text ? `<div class="alert-body">${escapeHtml(alert.description_text)}</div>` : ""
      }`;
      return item;
    }),
  );

  const stationIds = new Set();
  for (const alert of live.alerts) {
    for (const stopId of alert.stop_ids) {
      stationIds.add(state.platforms[stopId]?.station_id ?? stopId);
    }
  }
  if (map.getLayer("station-alert")) {
    map.setFilter("station-alert", ["in", ["get", "station_id"], ["literal", [...stationIds]]]);
  }
}

function alertsForStation(stationId) {
  if (!state.live) return [];
  return state.live.alerts.filter((alert) =>
    alert.stop_ids.some((stopId) => (state.platforms[stopId]?.station_id ?? stopId) === stationId),
  );
}

function renderStatus() {
  const live = state.live;
  const time = document.getElementById("status-time");
  const trains = document.getElementById("status-trains");
  const badges = document.getElementById("status-badges");

  time.textContent = state.lastOk ? `Updated ${timeFormat.format(state.lastOk)}` : "Waiting for data…";
  if (live) {
    const inService = live.vehicles.filter((v) => v.service_class === "revenue").length;
    trains.textContent = `${inService} trains in service`;
  }

  const pills = [];
  if (!state.connected) pills.push(["bad", "Connection lost: showing last data"]);
  if (live?.vehicle_status.stale) pills.push(["warn", "Train positions are stale"]);
  if (live?.alert_status.stale) pills.push(["warn", "Alerts are stale"]);
  const feed = live?.static_status;
  if (feed?.state === "expired") pills.push(["bad", `Schedule data expired ${feed.feed_end_date}`]);
  if (feed?.state === "expiring") pills.push(["warn", `Schedule data ends ${feed.feed_end_date}`]);
  if (feed?.state === "unknown") pills.push(["warn", "Schedule data has no end date"]);
  badges.innerHTML = pills
    .map(([kind, text]) => `<span class="pill ${kind}">${escapeHtml(text)}</span>`)
    .join(" ");
}

function renderLegend(stations) {
  const terminals = {};
  for (const station of stations.features) {
    for (const route of station.properties.terminal_for) {
      (terminals[route] ??= []).push(station.properties.name);
    }
  }
  const list = document.getElementById("legend-lines");
  const ordered = Object.entries(state.routes).sort(
    ([a], [b]) => legendRank(a) - legendRank(b) || a.localeCompare(b),
  );
  list.replaceChildren(
    ...ordered.map(([route, info]) => {
      const item = document.createElement("li");
      const ends = (terminals[route] ?? []).sort().map(escapeHtml).join(" · ");
      item.innerHTML = `${badgeHtml(route)}<span><span class="line-name">${escapeHtml(
        info.long_name,
      )}</span> <span class="terminals">${ends}</span></span>`;
      return item;
    }),
  );
}

// Legend order of the printed system map; unknown routes sort last.
const LEGEND_ORDER = ["RED", "YELLOW", "GREEN", "ORANGE", "SILVER", "BLUE"];

function legendRank(route) {
  const rank = LEGEND_ORDER.indexOf(route);
  return rank === -1 ? LEGEND_ORDER.length : rank;
}

function badgeHtml(route) {
  const info = state.routes[route];
  if (!info) return "";
  return `<span class="badge" style="background:${info.color};color:${info.text_color}" title="${escapeHtml(
    info.long_name,
  )} Line">${escapeHtml(info.short_name)}</span>`;
}

// ---------------------------------------------------------------------------
// Helpers

function routeColor(route) {
  return state.routes[route]?.color ?? NON_REVENUE;
}

function setSource(id, data) {
  const source = map.getSource(id);
  if (source) source.setData(data);
  else map.addSource(id, { type: "geojson", data });
}

async function getJson(url) {
  const response = await fetch(url, { cache: "no-store" });
  if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
  return response.json();
}

function escapeHtml(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char],
  );
}

for (const toggle of document.querySelectorAll(".card-toggle")) {
  toggle.addEventListener("click", () => {
    const expanded = toggle.getAttribute("aria-expanded") === "true";
    toggle.setAttribute("aria-expanded", String(!expanded));
  });
}

map.on("load", async () => {
  try {
    await loadStatic();
  } catch (error) {
    console.error("could not load static layers", error);
    state.connected = false;
    renderStatus();
    return;
  }
  await pollLive();
  setInterval(pollLive, POLL_MS);
});
