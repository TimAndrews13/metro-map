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
// How often an open station sign re-asks for its board; the server polls the
// sign feed every 20 s, so this keeps an open sign within ~30 s of WMATA's.
const SIGN_REFRESH_MS = 10_000;
const SIGN_ROWS = 3;
const STATION_LAYERS = ["station-transfer-ring", "station-plain"];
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
  stationRoutes: {}, // station_id -> [route_id, ...]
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
  state.stationRoutes = {};
  for (const feature of data.stations.features) {
    state.stationRoutes[feature.properties.station_id] = feature.properties.route_ids;
  }
  boardCache.clear();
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

  map.on("mousemove", onPointerMove);
  map.getCanvas().addEventListener("mouseleave", () => {
    if (!stationSign?.pinned) closeStationSign();
  });
  map.on("click", onMapClick);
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
    refreshTrainSign();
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
// Signs: next-train boards styled like the station platform signs.
//
// Stations: hover shows the sign; click pins it (needed on touch screens,
// which cannot hover). Trains: click shows the next stops.

let stationSign = null; // {stationId, name, popup, pinned, timer}
let trainSign = null; // {vehicleId, popup}
const boardCache = new Map(); // station_id -> {at, data}

function onPointerMove(event) {
  if (!map.getLayer("trains")) return;
  const train = map.queryRenderedFeatures(event.point, { layers: ["trains"] })[0];
  const station = train ? null : stationAt(event.point);
  map.getCanvas().style.cursor = train || station ? "pointer" : "";
  if (stationSign?.pinned) return;
  // A train on top of a station wins, so clicking it isn't hidden by a sign.
  const stationId = station?.properties.station_id ?? null;
  if (stationId === (stationSign?.stationId ?? null)) return;
  if (station) openStationSign(station, false);
  else closeStationSign();
}

function onMapClick(event) {
  const train = map.queryRenderedFeatures(event.point, { layers: ["trains"] })[0];
  if (train) {
    if (!stationSign?.pinned) closeStationSign();
    openTrainSign(train.properties.vehicle_id);
    return;
  }
  const station = stationAt(event.point);
  if (station) openStationSign(station, true);
}

function stationAt(point) {
  const layers = STATION_LAYERS.filter((id) => map.getLayer(id));
  return map.queryRenderedFeatures(point, { layers })[0] ?? null;
}

function openStationSign(feature, pinned) {
  const { station_id: stationId, name } = feature.properties;
  if (stationSign?.stationId === stationId && stationSign.pinned === pinned) return;
  closeStationSign();
  const popup = new Popup({
    className: pinned ? "sign-popup" : "sign-popup sign-hover",
    closeButton: pinned,
    closeOnClick: pinned,
    maxWidth: "none",
    offset: 16,
  })
    .setLngLat(feature.geometry.coordinates)
    .setHTML(stationSignHtml(stationId, name, cachedBoard(stationId)))
    .addTo(map);
  const sign = { stationId, name, popup, pinned, timer: null };
  popup.on("close", () => {
    clearInterval(sign.timer);
    if (stationSign === sign) stationSign = null;
  });
  stationSign = sign;
  sign.timer = setInterval(() => updateStationSign(sign, true), SIGN_REFRESH_MS);
  updateStationSign(sign, false);
}

function closeStationSign() {
  stationSign?.popup.remove(); // fires "close", which clears the state
}

async function updateStationSign(sign, force) {
  const cached = boardCache.get(sign.stationId);
  let data = cached?.data;
  if (force || !cached || Date.now() - cached.at > SIGN_REFRESH_MS) {
    try {
      data = await getJson(`/api/stations/${encodeURIComponent(sign.stationId)}/board`);
      boardCache.set(sign.stationId, { at: Date.now(), data });
    } catch (error) {
      console.warn("board fetch failed", error);
      data = data ?? { error: true };
    }
  }
  if (stationSign === sign) sign.popup.setHTML(stationSignHtml(sign.stationId, sign.name, data));
}

function cachedBoard(stationId) {
  return boardCache.get(stationId)?.data ?? null;
}

function stationSignHtml(stationId, name, board) {
  const routes = state.stationRoutes[stationId] ?? [];
  const title = `<div class="sign-title">${escapeHtml(name)} ${routes.map(badgeHtml).join("")}</div>`;

  let body;
  if (!board) body = `<div class="sign-empty">Loading…</div>`;
  else if (board.error) body = `<div class="sign-empty">Arrival times unavailable</div>`;
  else if (board.boards.length === 0) body = `<div class="sign-empty">No trains predicted</div>`;
  else {
    const levels = new Set(board.boards.map((b) => b.location_code)).size;
    body = `<div class="sign-boards">${board.boards.map((b) => trackBoardHtml(b, levels > 1)).join("")}</div>`;
  }

  const notes = [];
  if (board?.status?.stale) notes.push(`<span class="sign-warn">Predictions may be out of date</span>`);
  for (const alert of alertsForStation(stationId)) {
    notes.push(`<span class="sign-warn">⚠ ${escapeHtml(alert.header_text)}</span>`);
  }
  return `<div class="sign">${title}${body}${signFoot(notes)}</div>`;
}

/** One track's sign. The heading names where its trains go, which tells the
 *  direction better than WMATA's track number does. */
function trackBoardHtml(board, showLines) {
  const destinations = [
    ...new Set(board.trains.filter((t) => t.route_id).map((t) => t.destination_name ?? t.destination)),
  ];
  const heading = destinations.length ? `To ${destinations.slice(0, 2).join(" / ")}` : `Track ${board.track}`;
  const lines = showLines ? board.route_ids.map(badgeHtml).join("") : "";

  const rows = board.trains.map(
    (t) => `<tr>
      <td class="ln">${lineCell(t.route_id)}</td>
      <td class="car">${t.cars ?? "-"}</td>
      <td class="dest">${escapeHtml(t.route_id ? t.destination : t.destination_name ?? t.destination)}</td>
      <td class="min">${minuteCell(t.minutes, t.status)}</td>
    </tr>`,
  );
  if (rows.length === 0) rows.push(`<tr><td colspan="4" class="none">No trains</td></tr>`);
  while (rows.length < SIGN_ROWS) rows.push(`<tr><td colspan="4">&nbsp;</td></tr>`);

  return `<div class="sign-board">
    <div class="sign-board-head">${lines}${escapeHtml(heading)}</div>
    <table>
      <thead><tr><th>LN</th><th>CAR</th><th>DEST</th><th class="min">MIN</th></tr></thead>
      <tbody>${rows.join("")}</tbody>
    </table>
  </div>`;
}

function lineCell(route) {
  const info = state.routes[route];
  if (!info) return "--";
  return `<span class="ln-dot" style="background:${info.color}"></span>${escapeHtml(info.line_code)}`;
}

function minuteCell(minutes, status) {
  if (status) return `<span class="blink">${status}</span>`;
  return escapeHtml(minutes);
}

function signFoot(notes) {
  return notes.length ? `<div class="sign-foot">${notes.join("<br>")}</div>` : "";
}

// Trains ---------------------------------------------------------------------

function openTrainSign(vehicleId) {
  trainSign?.popup.remove();
  const vehicle = findVehicle(vehicleId);
  if (!vehicle) return;
  const popup = new Popup({ className: "sign-popup", maxWidth: "none", offset: 14 })
    .setLngLat([vehicle.lon, vehicle.lat])
    .setHTML(trainSignHtml(vehicle, null))
    .addTo(map);
  const sign = { vehicleId, popup };
  popup.on("close", () => {
    if (trainSign === sign) trainSign = null;
  });
  trainSign = sign;
  refreshTrainSign();
}

/** Re-fetch the open train's next stops; called on click and on every poll. */
async function refreshTrainSign() {
  const sign = trainSign;
  if (!sign) return;
  const vehicle = findVehicle(sign.vehicleId);
  if (!vehicle) {
    sign.popup.setHTML(`<div class="sign"><div class="sign-empty">This train is no longer reported</div></div>`);
    return;
  }
  sign.popup.setLngLat([vehicle.lon, vehicle.lat]); // follow the train
  let data = null;
  if (vehicle.service_class === "revenue") {
    try {
      data = await getJson(`/api/trains/${encodeURIComponent(vehicle.vehicle_id)}/next`);
    } catch (error) {
      console.warn("next-stop fetch failed", error);
      data = { error: true };
    }
  } else {
    data = { stops: [] };
  }
  if (trainSign === sign) sign.popup.setHTML(trainSignHtml(vehicle, data));
}

function trainSignHtml(vehicle, data) {
  const route = vehicle.route_id;
  const info = state.routes[route];
  let title;
  if (info) {
    const to = data?.destination ? ` to ${escapeHtml(data.destination)}` : "";
    title = `${badgeHtml(route)} ${escapeHtml(info.long_name)} Line${to}`;
  } else {
    title = vehicle.service_class === "non_revenue" ? "Train not in service" : "Unassigned train";
  }

  let body;
  if (!info) body = "";
  else if (!data) body = `<div class="sign-empty">Loading…</div>`;
  else if (data.error) body = `<div class="sign-empty">Arrival times unavailable</div>`;
  else if (data.stops.length === 0) body = `<div class="sign-empty">No upcoming stops reported</div>`;
  else {
    const rows = data.stops.map(
      (stop) => `<tr><td class="dest">${escapeHtml(stop.name)}</td><td class="min">${minuteCell(stop.minutes, stop.status)}</td></tr>`,
    );
    body = `<div class="sign-board"><table>
      <thead><tr><th>NEXT STOP</th><th class="min">MIN</th></tr></thead>
      <tbody>${rows.join("")}</tbody>
    </table></div>`;
  }

  const notes = [`Car ${escapeHtml(vehicle.label || vehicle.vehicle_id)}`];
  if (vehicle.timestamp) notes.push(`Position reported ${timeFormat.format(new Date(vehicle.timestamp))}`);
  if (data?.status?.stale) notes.push(`<span class="sign-warn">Arrival times may be out of date</span>`);
  return `<div class="sign"><div class="sign-title">${title}</div>${body}${signFoot(notes)}</div>`;
}

function findVehicle(vehicleId) {
  return state.live?.vehicles.find((v) => v.vehicle_id === vehicleId) ?? null;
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
  if (live?.prediction_status.stale) pills.push(["warn", "Station signs are stale"]);
  if (live?.trip_update_status.stale) pills.push(["warn", "Train arrival times are stale"]);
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
