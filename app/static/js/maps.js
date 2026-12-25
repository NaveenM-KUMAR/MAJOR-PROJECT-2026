/**
 * Leaflet.js Interactive Map & Road Navigation Module for Community Parking System.
 * - Uses ONLY real browser Geolocation API coordinates as source (never hardcoded/default coords).
 * - Uses exact database parking_space latitude/longitude as destination.
 * - Routes via OSRM GeoJSON driving profile: {lon},{lat};{lon},{lat}?overview=full&geometries=geojson&steps=true
 * - Primary mirror: routing.openstreetmap.de/routed-car (verified reliable)
 * - Secondary mirror: router.project-osrm.org (fallback only if primary fails)
 * - Renders actual road-following polyline + turn-by-turn steps (no fake straight-line routes).
 */

window.CPS_NAV_DEBUG = false; // Set true in browser console to inspect GPS/OSRM routing logs
window.currentUserCoords = null;
window.activeSourceMarker = null;
window.activeRouteLayers = null;
window.activeRoutePolyline = null;
window.activeRouteSummaryControl = null;

const OSRM_DRIVING_ENDPOINTS = [
    { name: 'OSM OSRM Car', baseUrl: 'https://routing.openstreetmap.de/routed-car/route/v1/driving' },
    { name: 'Project OSRM Demo', baseUrl: 'https://router.project-osrm.org/route/v1/driving' },
];

function navLog(...args) {
    if (window.CPS_NAV_DEBUG) {
        console.log('[CPS-NAV DEBUG]', ...args);
    }
}

function navError(...args) {
    console.error('[CPS-NAV ERROR]', ...args);
}

function escapeMapHtml(str) {
    return String(str || '').replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[c]);
}

function validateLatLng(rawLat, rawLng, label = 'Coordinate') {
    const lat = Number(rawLat);
    const lng = Number(rawLng);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
        navError(`${label} is invalid/non-numeric:`, { rawLat, rawLng });
        return { ok: false, error: `${label} is missing or invalid.` };
    }
    if (Math.abs(lat) > 90 && Math.abs(lng) <= 90) {
        navError(`${label} appears SWAPPED (|lat| > 90)!`, { lat, lng });
        return { ok: false, error: `${label} latitude/longitude appear swapped.` };
    }
    if (lat < -90 || lat > 90 || lng < -180 || lng > 180) {
        navError(`${label} out of valid range:`, { lat, lng });
        return { ok: false, error: `${label} coordinates are out of valid bounds.` };
    }
    return { ok: true, lat, lng };
}

function showNavNotice(message, type = 'warning', map = null) {
    // Prefer an on-map HUD message when a Leaflet map is active
    const targetMap = map || getActiveLeafletMap();
    if (targetMap) {
        clearRouteHudOnly(targetMap);
        const bg = type === 'danger' ? 'border-danger' : (type === 'info' ? 'border-primary' : 'border-warning');
        const ctrl = L.control({ position: 'topright' });
        ctrl.onAdd = function() {
            const div = L.DomUtil.create('div', `p-3 bg-white rounded-3 shadow-lg border ${bg}`);
            div.style.maxWidth = '310px';
            div.style.zIndex = '1000';
            L.DomEvent.disableClickPropagation(div);
            L.DomEvent.disableScrollPropagation(div);
            div.innerHTML = `
                <div class="d-flex justify-content-between align-items-start gap-2">
                    <div class="small fw-semibold text-dark">${message}</div>
                    <button type="button" class="btn-close btn-sm flex-shrink-0" style="font-size:0.65rem;" onclick="clearActiveRoute()"></button>
                </div>
            `;
            return div;
        };
        ctrl.addTo(targetMap);
        window.activeRouteSummaryControl = ctrl;
        return;
    }
    alert(message.replace(/<[^>]+>/g, ''));
}

function getActiveLeafletMap() {
    return window.activeEmergencyMap || window.activeSearchMap || window.activeDetailsMap || null;
}

function clearRouteHudOnly(map) {
    const target = map || getActiveLeafletMap();
    if (window.activeRouteSummaryControl && target) {
        try { target.removeControl(window.activeRouteSummaryControl); } catch (e) {}
        window.activeRouteSummaryControl = null;
    }
}

function clearActiveRoute() {
    const map = getActiveLeafletMap();
    if (window.activeRouteLayers && map) {
        window.activeRouteLayers.forEach(layer => {
            try { map.removeLayer(layer); } catch (e) {}
        });
        window.activeRouteLayers = null;
    }
    if (window.activeRoutePolyline && map) {
        try { map.removeLayer(window.activeRoutePolyline); } catch (e) {}
        window.activeRoutePolyline = null;
    }
    clearRouteHudOnly(map);
}

function createParkingMarkerIcon(space) {
    const priceText = space && space.price_per_hour != null ? `₹${Math.round(Number(space.price_per_hour))}/hr` : 'P';
    return L.divIcon({
        className: 'custom-parking-marker',
        html: `
            <div class="parking-badge-pin" title="${escapeMapHtml(space ? space.title : 'Parking Space')}">
                <div class="parking-badge-bubble">
                    <span class="parking-badge-p">P</span>
                    <span>${priceText}</span>
                </div>
                <div class="parking-badge-arrow"></div>
                <div class="parking-badge-shadow"></div>
            </div>
        `,
        iconSize: [84, 44],
        iconAnchor: [42, 44],
        popupAnchor: [0, -44]
    });
}

function createEmergencyMarkerIcon(space) {
    const priceText = space && space.price_per_hour != null ? `₹${Math.round(Number(space.price_per_hour))}/hr` : 'P';
    return L.divIcon({
        className: 'custom-parking-marker',
        html: `
            <div class="parking-badge-pin" title="${escapeMapHtml(space ? space.title : 'Emergency Parking')}">
                <div class="parking-badge-bubble" style="background: linear-gradient(135deg, #dc2626 0%, #b91c1c 100%); border: 2px solid #ffffff; box-shadow: 0 4px 14px rgba(220, 38, 38, 0.5);">
                    <span class="parking-badge-p" style="color: #dc2626; font-weight: 900;">P</span>
                    <span>${priceText}</span>
                </div>
                <div class="parking-badge-arrow" style="border-top-color: #b91c1c;"></div>
                <div class="parking-badge-shadow"></div>
            </div>
        `,
        iconSize: [84, 44],
        iconAnchor: [42, 44],
        popupAnchor: [0, -44]
    });
}

function createUserMarkerIcon() {
    return L.divIcon({
        className: 'custom-user-marker',
        html: `
            <div class="user-gps-pulse" title="Your Current GPS Location">
                <div class="pulse-ring"></div>
                <div class="dot"></div>
            </div>
        `,
        iconSize: [28, 28],
        iconAnchor: [14, 14],
        popupAnchor: [0, -14]
    });
}

function setOrUpdateSourceMarker(map, lat, lng, accuracyMeters = null) {
    if (!map) return null;
    const accText = accuracyMeters ? `<br><small class="text-muted">Accuracy: ±${Math.round(accuracyMeters)} m</small>` : '';
    const popupHtml = `<strong class="text-primary"><i class="bi bi-geo-alt-fill me-1"></i>Your Current Location</strong><br><small class="font-monospace">${lat.toFixed(6)}, ${lng.toFixed(6)}</small>${accText}`;

    if (window.activeSourceMarker && map.hasLayer(window.activeSourceMarker)) {
        window.activeSourceMarker.setLatLng([lat, lng]).setPopupContent(popupHtml);
    } else {
        window.activeSourceMarker = L.marker([lat, lng], { icon: createUserMarkerIcon(), zIndexOffset: 900 })
            .addTo(map)
            .bindPopup(popupHtml);
    }
    return window.activeSourceMarker;
}

/**
 * Retrieves the user's REAL current GPS coordinates from the browser Geolocation API.
 * NEVER fabricates or substitutes hardcoded/default/random coordinates.
 */
function getCurrentUserGps(onSuccess, onError, options = {}) {
    if (!navigator.geolocation) {
        const msg = 'Geolocation is not supported by your browser.';
        navError(msg);
        if (onError) onError({ code: 0, message: msg });
        return;
    }

    const geoOpts = {
        enableHighAccuracy: true,
        timeout: options.timeout || 12000,
        maximumAge: options.maximumAge !== undefined ? options.maximumAge : 0,
    };

    navigator.geolocation.getCurrentPosition(
        (pos) => {
            const check = validateLatLng(pos.coords.latitude, pos.coords.longitude, 'Current GPS');
            if (!check.ok) {
                if (onError) onError({ code: -1, message: check.error });
                return;
            }
            const coords = {
                lat: check.lat,
                lng: check.lng,
                accuracy: pos.coords.accuracy || null,
                timestamp: new Date(pos.timestamp || Date.now()).toISOString(),
            };
            window.currentUserCoords = coords;
            navLog('Captured current GPS location:', coords);
            if (onSuccess) onSuccess(coords);
        },
        (err) => {
            let msg = 'Unable to retrieve your current GPS location.';
            if (err && err.code === 1) {
                msg = 'GPS permission was denied. Please allow Location access in your browser address bar to navigate from your actual location.';
            } else if (err && err.code === 2) {
                msg = 'GPS location signal is unavailable on this device. Enable Location Services / Wi-Fi positioning and retry.';
            } else if (err && err.code === 3) {
                msg = 'GPS location request timed out. Please move near a window or retry.';
            }
            navError('Geolocation failed:', { code: err && err.code, rawMessage: err && err.message, msg });
            if (onError) onError({ code: err ? err.code : -1, message: msg });
        },
        geoOpts
    );
}

/**
 * Shared non-recursive navigation trigger:
 * 1. Validates destination DB coordinates & facility ID.
 * 2. Retrieves REAL current GPS location (fresh if missing or stale).
 * 3. Calls drawDrivingRoute() against OSRM driving API.
 */
function navigateWithLiveGps(map, destLat, destLng, spaceTitle, spaceId) {
    const destCheck = validateLatLng(destLat, destLng, `Destination (Space #${spaceId || 'N/A'})`);
    if (!destCheck.ok) {
        showNavNotice(`<i class="bi bi-exclamation-octagon-fill text-danger me-1"></i>${escapeMapHtml(destCheck.error)}`, 'danger', map);
        return;
    }

    navLog('Navigation requested:', {
        selected_space_id: spaceId || null,
        destination_title: spaceTitle || null,
        destination_lat: destCheck.lat,
        destination_lng: destCheck.lng,
    });

    showNavNotice(
        `<span class="spinner-border spinner-border-sm text-primary me-2"></span>Detecting your current GPS location...`,
        'info',
        map
    );

    // Always capture fresh GPS when user explicitly triggers navigation
    getCurrentUserGps(
        (origin) => {
            setOrUpdateSourceMarker(map, origin.lat, origin.lng, origin.accuracy);
            drawDrivingRoute(map, origin.lat, origin.lng, destCheck.lat, destCheck.lng, spaceTitle, spaceId, origin.accuracy);
        },
        (err) => {
            const googleFallback = `https://www.google.com/maps/dir/?api=1&destination=${destCheck.lat},${destCheck.lng}&travelmode=driving&dir_action=navigate`;
            showNavNotice(
                `<div class="text-danger fw-bold mb-1"><i class="bi bi-geo-alt-fill me-1"></i>Source Location Required</div>` +
                `<div class="text-muted mb-2">${escapeMapHtml(err.message)}</div>` +
                `<a href="${googleFallback}" target="_blank" rel="noopener" class="btn btn-outline-primary btn-sm rounded-pill w-100">` +
                `<i class="bi bi-map me-1"></i>Open Destination in Google Maps</a>`,
                'danger',
                map
            );
        }
    );
}

/**
 * Entry point used by Search, Emergency, Details, and QR Ticket buttons.
 */
function startTurnByTurnNavigation(destLat, destLng, spaceTitle, spaceId) {
    const activeMap = getActiveLeafletMap();
    if (activeMap) {
        navigateWithLiveGps(activeMap, destLat, destLng, spaceTitle, spaceId);
        return;
    }

    // Pages with no embedded Leaflet map (e.g., QR Ticket page)
    const destCheck = validateLatLng(destLat, destLng, `Destination (Space #${spaceId || 'N/A'})`);
    if (!destCheck.ok) {
        alert(destCheck.error);
        return;
    }

    getCurrentUserGps(
        (origin) => {
            const navUrl = `https://www.google.com/maps/dir/?api=1&origin=${origin.lat},${origin.lng}&destination=${destCheck.lat},${destCheck.lng}&travelmode=driving&dir_action=navigate`;
            navLog('Opening external Google Maps navigation with verified origin/dest:', navUrl);
            window.open(navUrl, '_blank', 'noopener');
        },
        () => {
            const navUrl = `https://www.google.com/maps/dir/?api=1&destination=${destCheck.lat},${destCheck.lng}&travelmode=driving&dir_action=navigate`;
            navLog('GPS unavailable on ticket page; opening Google Maps destination-only URL:', navUrl);
            window.open(navUrl, '_blank', 'noopener');
        }
    );
}

function formatStepInstruction(step) {
    const m = step.maneuver || {};
    const type = (m.type || '').toLowerCase();
    const mod = (m.modifier || '').replace(/_/g, ' ');
    const road = step.name ? ` onto ${step.name}` : '';
    const distM = Number(step.distance || 0);
    const distTxt = distM >= 1000 ? `${(distM / 1000).toFixed(1)} km` : `${Math.round(distM)} m`;

    if (type === 'depart') return { text: `Head ${mod || 'forward'}${road}`, dist: distTxt };
    if (type === 'arrive') return { text: `Arrive at parking destination`, dist: '' };
    if (type === 'roundabout' || type === 'rotary') return { text: `Enter roundabout${road}`, dist: distTxt };
    if (type === 'turn' || type === 'end of road' || type === 'fork' || type === 'merge') {
        return { text: `${type.charAt(0).toUpperCase() + type.slice(1)} ${mod}${road}`.trim(), dist: distTxt };
    }
    return { text: `${mod ? mod.charAt(0).toUpperCase() + mod.slice(1) : 'Continue'}${road}`.trim(), dist: distTxt };
}

async function fetchOsrmDrivingRoute(startLat, startLng, endLat, endLng) {
    let lastError = null;
    for (const provider of OSRM_DRIVING_ENDPOINTS) {
        // CRITICAL: OSRM requires {longitude},{latitude};{longitude},{latitude}
        const osrmUrl = `${provider.baseUrl}/${startLng},${startLat};${endLng},${endLat}?overview=full&geometries=geojson&steps=true`;
        navLog(`Requesting route from ${provider.name}:`, osrmUrl);

        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 12000);
        try {
            const res = await fetch(osrmUrl, { signal: controller.signal });
            clearTimeout(timer);
            navLog(`Routing API response status (${provider.name}):`, res.status, res.statusText);

            if (!res.ok) {
                throw new Error(`${provider.name} returned HTTP ${res.status}`);
            }

            const data = await res.json();
            navLog(`Routing API payload (${provider.name}):`, {
                code: data.code,
                routes_count: data.routes ? data.routes.length : 0,
                message: data.message || null,
            });

            if (data.code !== 'Ok') {
                const msg = data.message || `Routing service returned status "${data.code}"`;
                // Definitive no-route response from a healthy server — don't mask it
                if (data.code === 'NoRoute' || data.code === 'NoSegment') {
                    return { ok: false, provider: provider.name, url: osrmUrl, error: `No driving route available (${data.code}: ${msg}).` };
                }
                throw new Error(msg);
            }

            if (!data.routes || !data.routes.length) {
                return { ok: false, provider: provider.name, url: osrmUrl, error: 'Routing service returned zero routes.' };
            }

            const route = data.routes[0];
            if (!route.geometry || route.geometry.type !== 'LineString' || !Array.isArray(route.geometry.coordinates) || route.geometry.coordinates.length < 2) {
                return { ok: false, provider: provider.name, url: osrmUrl, error: 'Returned route geometry is empty or invalid.' };
            }

            return { ok: true, provider: provider.name, url: osrmUrl, route };
        } catch (err) {
            clearTimeout(timer);
            const reason = err && err.name === 'AbortError' ? `${provider.name} timed out after 12s` : (err ? err.message : String(err));
            navError(`Routing attempt failed (${provider.name}):`, reason);
            lastError = reason;
        }
    }
    return { ok: false, provider: null, url: null, error: lastError || 'All road routing servers are unreachable.' };
}

/**
 * Draws the ACTUAL road-following driving route from OSRM onto the Leaflet map.
 * Never fakes a straight-line route on API failure.
 */
async function drawDrivingRoute(map, startLat, startLng, endLat, endLng, spaceTitle, spaceId, sourceAccuracy = null) {
    if (!map) return;

    const srcCheck = validateLatLng(startLat, startLng, 'Route Origin');
    const dstCheck = validateLatLng(endLat, endLng, `Route Destination (Space #${spaceId || 'N/A'})`);
    if (!srcCheck.ok || !dstCheck.ok) {
        showNavNotice(`<i class="bi bi-exclamation-octagon-fill text-danger me-1"></i>${escapeMapHtml(srcCheck.error || dstCheck.error)}`, 'danger', map);
        return;
    }

    clearActiveRoute();
    setOrUpdateSourceMarker(map, srcCheck.lat, srcCheck.lng, sourceAccuracy);

    showNavNotice(
        `<span class="spinner-border spinner-border-sm text-primary me-2"></span>Computing road route to <strong>${escapeMapHtml(spaceTitle || 'parking spot')}</strong>...`,
        'info',
        map
    );

    const result = await fetchOsrmDrivingRoute(srcCheck.lat, srcCheck.lng, dstCheck.lat, dstCheck.lng);
    if (!result.ok) {
        const googleFallback = `https://www.google.com/maps/dir/?api=1&origin=${srcCheck.lat},${srcCheck.lng}&destination=${dstCheck.lat},${dstCheck.lng}&travelmode=driving&dir_action=navigate`;
        showNavNotice(
            `<div class="text-danger fw-bold mb-1"><i class="bi bi-exclamation-triangle-fill me-1"></i>Road Route Unavailable</div>` +
            `<div class="text-muted mb-2">${escapeMapHtml(result.error)}</div>` +
            `<a href="${googleFallback}" target="_blank" rel="noopener" class="btn btn-primary btn-sm rounded-pill w-100">` +
            `<i class="bi bi-map me-1"></i>Open Route in Google Maps</a>`,
            'danger',
            map
        );
        return;
    }

    const route = result.route;
    // Convert GeoJSON [longitude, latitude] -> Leaflet [latitude, longitude]
    const geojsonCoords = route.geometry.coordinates;
    const leafletCoords = geojsonCoords.map(coord => [coord[1], coord[0]]);
    const distanceKm = (Number(route.distance) / 1000).toFixed(2);
    const durationMin = Math.max(1, Math.round(Number(route.duration) / 60));
    const steps = (route.legs && route.legs[0] && Array.isArray(route.legs[0].steps)) ? route.legs[0].steps : [];

    navLog('Route decoded successfully:', {
        provider: result.provider,
        selected_space_id: spaceId || null,
        source_lat_lng: [srcCheck.lat, srcCheck.lng],
        dest_lat_lng: [dstCheck.lat, dstCheck.lng],
        geometry_type: route.geometry.type,
        point_count: geojsonCoords.length,
        first_geojson_lon_lat: geojsonCoords[0],
        last_geojson_lon_lat: geojsonCoords[geojsonCoords.length - 1],
        first_leaflet_lat_lon: leafletCoords[0],
        last_leaflet_lat_lon: leafletCoords[leafletCoords.length - 1],
        distance_km: distanceKm,
        duration_min: durationMin,
        steps_count: steps.length,
    });

    // Clear loading HUD and draw real road polyline
    clearActiveRoute();

    const outerGlow = L.polyline(leafletCoords, {
        color: '#1d4ed8',
        weight: 9,
        opacity: 0.35,
        lineJoin: 'round',
        lineCap: 'round'
    }).addTo(map);

    const innerLine = L.polyline(leafletCoords, {
        color: '#2563eb',
        weight: 5,
        opacity: 0.95,
        lineJoin: 'round',
        lineCap: 'round'
    }).addTo(map);

    window.activeRouteLayers = [outerGlow, innerLine];
    window.activeRoutePolyline = innerLine;

    // Fit map cleanly around BOTH endpoints + entire road route
    const routeBounds = innerLine.getBounds();
    routeBounds.extend([srcCheck.lat, srcCheck.lng]);
    routeBounds.extend([dstCheck.lat, dstCheck.lng]);
    map.fitBounds(routeBounds, { padding: [55, 55] });

    // Format turn-by-turn steps
    const stepsHtml = steps.slice(0, 12).map((st, idx) => {
        const info = formatStepInstruction(st);
        return `<li class="py-1 border-bottom d-flex justify-content-between gap-2" style="font-size:0.74rem;">
            <span>${idx + 1}. ${escapeMapHtml(info.text)}</span>
            <span class="text-muted flex-shrink-0">${escapeMapHtml(info.dist)}</span>
        </li>`;
    }).join('');

    const googleNavUrl = `https://www.google.com/maps/dir/?api=1&origin=${srcCheck.lat},${srcCheck.lng}&destination=${dstCheck.lat},${dstCheck.lng}&travelmode=driving&dir_action=navigate`;

    const infoCard = L.control({ position: 'topright' });
    infoCard.onAdd = function() {
        const div = L.DomUtil.create('div', 'p-3 bg-white rounded-3 shadow-lg border');
        div.style.maxWidth = '300px';
        div.style.zIndex = '1000';
        L.DomEvent.disableClickPropagation(div);
        L.DomEvent.disableScrollPropagation(div);
        div.innerHTML = `
            <div class="d-flex align-items-center justify-content-between mb-2">
                <span class="badge bg-primary px-2 py-1"><i class="bi bi-compass-fill me-1"></i>Road Route (${escapeMapHtml(result.provider)})</span>
                <button type="button" class="btn-close btn-sm" style="font-size:0.65rem;" onclick="clearActiveRoute()"></button>
            </div>
            <div class="fw-bold text-dark small mb-1">${escapeMapHtml(spaceTitle || 'Destination Parking Spot')}</div>
            <div class="text-muted font-monospace mb-2" style="font-size:0.68rem;">
                From: ${srcCheck.lat.toFixed(5)}, ${srcCheck.lng.toFixed(5)}<br>
                To: ${dstCheck.lat.toFixed(5)}, ${dstCheck.lng.toFixed(5)}
            </div>
            <div class="d-flex justify-content-between text-muted small mb-2 p-2 bg-light rounded border">
                <span><i class="bi bi-speedometer2 text-danger me-1"></i><strong>${distanceKm} km</strong></span>
                <span><i class="bi bi-clock-history text-primary me-1"></i><strong>~${durationMin} mins</strong></span>
            </div>
            ${stepsHtml ? `
                <details class="mb-2">
                    <summary class="small fw-semibold text-primary" style="cursor:pointer;">Turn-by-Turn Directions (${steps.length} steps)</summary>
                    <ul class="list-unstyled mb-0 mt-1" style="max-height:140px; overflow-y:auto;">${stepsHtml}</ul>
                </details>
            ` : ''}
            ${spaceId ? `
                <a href="/driver/book/${spaceId}" class="btn btn-primary btn-sm w-100 py-1 rounded-pill fw-bold shadow-sm mb-1">
                    <i class="bi bi-calendar2-check me-1"></i> Reserve Spot
                </a>
            ` : ''}
            <a href="${googleNavUrl}" target="_blank" rel="noopener" class="btn btn-outline-success btn-sm w-100 py-1 rounded-pill mb-1">
                <i class="bi bi-cursor-fill me-1"></i> Launch in Google Maps
            </a>
            <button type="button" class="btn btn-outline-secondary btn-sm w-100 py-1 rounded-pill" onclick="clearActiveRoute()">
                <i class="bi bi-x-circle me-1"></i> Clear Route
            </button>
        `;
        return div;
    };
    infoCard.addTo(map);
    window.activeRouteSummaryControl = infoCard;
}

function initSearchMap(mapElementId, spaces, centerLat = 12.9141, centerLng = 74.8560, hasExplicitUserCoords = false) {
    const mapContainer = document.getElementById(mapElementId);
    if (!mapContainer) return;

    window.currentUserCoords = hasExplicitUserCoords ? { lat: Number(centerLat), lng: Number(centerLng) } : null;
    window.activeSourceMarker = null;

    const map = L.map(mapElementId).setView([centerLat, centerLng], 13);
    window.activeSearchMap = map;
    window.activeEmergencyMap = null;
    window.activeDetailsMap = null;

    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        attribution: '&copy; OpenStreetMap contributors'
    }).addTo(map);

    const bounds = [];
    if (hasExplicitUserCoords) {
        const chk = validateLatLng(centerLat, centerLng, 'URL GPS Origin');
        if (chk.ok) {
            setOrUpdateSourceMarker(map, chk.lat, chk.lng);
            bounds.push([chk.lat, chk.lng]);
        }
    }

    // Attempt live browser GPS in background (never replaces map bounds with fake coords)
    getCurrentUserGps(
        (origin) => {
            setOrUpdateSourceMarker(map, origin.lat, origin.lng, origin.accuracy);
        },
        () => {}
    );

    window.parkingMarkers = {};

    if (Array.isArray(spaces)) {
        spaces.forEach(space => {
            const chk = validateLatLng(space.latitude, space.longitude, `Search Space #${space.id}`);
            if (!chk.ok) return;

            const marker = L.marker([chk.lat, chk.lng], { icon: createParkingMarkerIcon(space) }).addTo(map);
            bounds.push([chk.lat, chk.lng]);
            window.parkingMarkers[space.id] = marker;

            const popupEl = document.createElement('div');
            popupEl.style.minWidth = '220px';
            popupEl.innerHTML = `
                <div class="badge bg-success-subtle text-success border border-success mb-1" style="font-size:0.7rem;">
                    <i class="bi bi-shield-check me-1"></i>Verified Spot #${escapeMapHtml(space.id)}
                </div>
                <h6 style="margin-bottom: 4px; font-weight: 700; color: #0f172a;">${escapeMapHtml(space.title)}</h6>
                <p style="margin-bottom: 4px; font-size: 0.85rem; color: #64748b;">
                    <i class="bi bi-geo-alt-fill text-danger me-1"></i>${escapeMapHtml(space.locality)}
                </p>
                <div class="font-monospace text-muted mb-2" style="font-size:0.7rem;">${chk.lat.toFixed(5)}, ${chk.lng.toFixed(5)}</div>
                <div style="font-size: 0.95rem; font-weight: 800; color: #059669; margin-bottom: 8px;">
                    ₹${escapeMapHtml(space.price_per_hour)}/hr
                </div>
                <div class="d-flex flex-column gap-1">
                    <div class="d-flex gap-1">
                        <button type="button" class="btn btn-success btn-sm text-white flex-grow-1 js-nav-btn" style="padding: 4px 8px; font-size: 0.8rem; font-weight: 700;">
                            <i class="bi bi-cursor-fill me-1"></i> Start Nav
                        </button>
                    </div>
                    <a href="/driver/parking/${encodeURIComponent(space.id)}" class="btn btn-outline-secondary btn-sm" style="padding: 3px 8px; font-size: 0.78rem;">
                        View Details &amp; Book
                    </a>
                </div>
            `;
            popupEl.querySelector('.js-nav-btn').addEventListener('click', () => {
                navigateWithLiveGps(map, chk.lat, chk.lng, space.title, space.id);
            });
            marker.bindPopup(popupEl);
        });
    }

    window.drawRouteToSpace = function(destLat, destLng, spaceTitle, spaceId) {
        navigateWithLiveGps(map, destLat, destLng, spaceTitle, spaceId);
    };

    window.focusSpaceMarker = function(spaceId) {
        if (window.parkingMarkers && window.parkingMarkers[spaceId] && window.activeSearchMap) {
            const marker = window.parkingMarkers[spaceId];
            window.activeSearchMap.setView(marker.getLatLng(), 16);
            marker.openPopup();
            const mapEl = document.getElementById('searchMap');
            if (mapEl && window.innerWidth < 992) {
                mapEl.scrollIntoView({ behavior: 'smooth' });
            }
        }
    };

    const legend = L.control({ position: 'bottomleft' });
    legend.onAdd = function() {
        const div = L.DomUtil.create('div', 'map-legend-card');
        div.innerHTML = `
            <div class="d-flex align-items-center gap-2 mb-1">
                <span style="display:inline-block; width:12px; height:12px; border-radius:50%; background:#2563eb; border:2px solid #fff; box-shadow:0 0 4px rgba(0,0,0,0.3);"></span>
                <span class="text-dark small fw-bold">Your Current GPS</span>
            </div>
            <div class="d-flex align-items-center gap-2">
                <span style="display:inline-flex; align-items:center; justify-content:center; width:16px; height:16px; border-radius:50%; background:#10b981; color:#fff; font-size:10px; font-weight:900;">P</span>
                <span class="text-dark small fw-bold">Available Parking (P)</span>
            </div>
        `;
        return div;
    };
    legend.addTo(map);

    if (bounds.length > 1) {
        map.fitBounds(bounds, { padding: [50, 50], maxZoom: 15 });
    } else if (bounds.length === 1) {
        map.setView(bounds[0], 14);
    }
}

function initDetailsMap(mapElementId, lat, lng, title, address, spaceId = null) {
    const mapContainer = document.getElementById(mapElementId);
    if (!mapContainer) return;

    const dstCheck = validateLatLng(lat, lng, `Details Space #${spaceId || 'N/A'}`);
    if (!dstCheck.ok) return;

    navLog('Details map initialized for destination:', { spaceId, title, lat: dstCheck.lat, lng: dstCheck.lng });

    const map = L.map(mapElementId).setView([dstCheck.lat, dstCheck.lng], 15);
    window.activeDetailsMap = map;
    window.activeSearchMap = null;
    window.activeEmergencyMap = null;
    window.currentUserCoords = null;
    window.activeSourceMarker = null;

    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        attribution: '&copy; OpenStreetMap contributors'
    }).addTo(map);

    const popupEl = document.createElement('div');
    popupEl.innerHTML = `
        <strong>${escapeMapHtml(title)}</strong><br>
        <small class="text-muted">${escapeMapHtml(address)}</small><br>
        <small class="font-monospace text-muted">${dstCheck.lat.toFixed(6)}, ${dstCheck.lng.toFixed(6)}</small><br>
        <button type="button" class="btn btn-success btn-sm text-white w-100 mt-2 py-1 fw-bold js-nav-btn">
            <i class="bi bi-cursor-fill me-1"></i> Navigate From My Location
        </button>
    `;
    popupEl.querySelector('.js-nav-btn').addEventListener('click', () => {
        navigateWithLiveGps(map, dstCheck.lat, dstCheck.lng, title, spaceId);
    });

    L.marker([dstCheck.lat, dstCheck.lng], { icon: createParkingMarkerIcon({ title, price_per_hour: null }) })
        .addTo(map)
        .bindPopup(popupEl)
        .openPopup();

    // Automatically detect real GPS location and render road route if permitted
    getCurrentUserGps(
        (origin) => {
            setOrUpdateSourceMarker(map, origin.lat, origin.lng, origin.accuracy);
            drawDrivingRoute(map, origin.lat, origin.lng, dstCheck.lat, dstCheck.lng, title, spaceId, origin.accuracy);
        },
        (err) => {
            navLog('Details map auto-GPS skipped:', err.message);
        }
    );
}

function initEmergencyMap(mapElementId, spaces, centerLat = 12.9141, centerLng = 74.8560, hasExplicitUserCoords = false) {
    const mapContainer = document.getElementById(mapElementId);
    if (!mapContainer) return;

    window.currentUserCoords = hasExplicitUserCoords ? { lat: Number(centerLat), lng: Number(centerLng) } : null;
    window.activeSourceMarker = null;

    const map = L.map(mapElementId).setView([centerLat, centerLng], 14);
    window.activeEmergencyMap = map;
    window.activeSearchMap = null;
    window.activeDetailsMap = null;

    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        attribution: '&copy; OpenStreetMap contributors | Community Parking GPS',
        maxZoom: 19
    }).addTo(map);

    const bounds = [];
    if (hasExplicitUserCoords) {
        const chk = validateLatLng(centerLat, centerLng, 'URL GPS Origin');
        if (chk.ok) {
            setOrUpdateSourceMarker(map, chk.lat, chk.lng);
            bounds.push([chk.lat, chk.lng]);
        }
    }

    // Retrieve real browser GPS (never fakes default coords as user location)
    getCurrentUserGps(
        (origin) => {
            setOrUpdateSourceMarker(map, origin.lat, origin.lng, origin.accuracy);
        },
        () => {}
    );

    window.emergencyMarkers = {};

    if (Array.isArray(spaces)) {
        spaces.forEach(space => {
            const chk = validateLatLng(space.latitude, space.longitude, `Emergency Space #${space.id}`);
            if (!chk.ok) return;

            const marker = L.marker([chk.lat, chk.lng], { icon: createEmergencyMarkerIcon(space) }).addTo(map);
            bounds.push([chk.lat, chk.lng]);
            window.emergencyMarkers[space.id] = marker;

            const distDisplay = space.distance_km !== undefined ? `${space.distance_km} km away` : 'Nearby';
            const popupEl = document.createElement('div');
            popupEl.style.minWidth = '230px';
            popupEl.innerHTML = `
                <div class="d-flex justify-content-between align-items-center mb-1">
                    <span class="badge bg-danger-subtle text-danger border border-danger fw-bold" style="font-size:0.7rem;">
                        <i class="bi bi-lightning-charge-fill me-1"></i>EMERGENCY BAY #${escapeMapHtml(space.id)}
                    </span>
                    <span class="badge bg-light text-dark border small">${escapeMapHtml(distDisplay)}</span>
                </div>
                <h6 style="margin: 4px 0; font-weight: 700; color: #0f172a;">${escapeMapHtml(space.title)}</h6>
                <p style="margin-bottom: 4px; font-size: 0.82rem; color: #64748b;">
                    <i class="bi bi-geo-alt-fill text-danger me-1"></i>${escapeMapHtml(space.locality || space.address)}
                </p>
                <div class="font-monospace text-muted mb-1" style="font-size:0.7rem;">${chk.lat.toFixed(5)}, ${chk.lng.toFixed(5)}</div>
                <div style="font-size: 0.95rem; font-weight: 800; color: #dc2626; margin-bottom: 8px;">
                    ₹${escapeMapHtml(space.price_per_hour)}/hr &bull; <span class="text-success" style="font-size:0.8rem; font-weight:700;">${escapeMapHtml(space.total_slots)} slots</span>
                </div>
                <div class="d-flex gap-1">
                    <button type="button" class="btn btn-danger btn-sm text-white flex-grow-1 fw-bold js-nav-btn" style="padding: 5px 8px; font-size: 0.82rem;">
                        <i class="bi bi-sign-turn-right-fill me-1"></i> Navigate on Map
                    </button>
                    <a href="/driver/book/${encodeURIComponent(space.id)}?emergency=1" class="btn btn-outline-dark btn-sm fw-semibold" style="padding: 5px 8px; font-size: 0.82rem;">
                        Reserve
                    </a>
                </div>
            `;
            popupEl.querySelector('.js-nav-btn').addEventListener('click', () => {
                navigateWithLiveGps(map, chk.lat, chk.lng, space.title, space.id);
            });
            marker.bindPopup(popupEl);
        });
    }

    window.navigateOnEmergencyMap = function(destLat, destLng, spaceTitle, spaceId) {
        navigateWithLiveGps(map, destLat, destLng, spaceTitle, spaceId);
        const mapEl = document.getElementById(mapElementId);
        if (mapEl && window.innerWidth < 992) {
            mapEl.scrollIntoView({ behavior: 'smooth' });
        }
    };

    window.focusEmergencyMarker = function(spaceId) {
        if (window.emergencyMarkers && window.emergencyMarkers[spaceId]) {
            const marker = window.emergencyMarkers[spaceId];
            map.setView(marker.getLatLng(), 16);
            marker.openPopup();
            const mapEl = document.getElementById(mapElementId);
            if (mapEl && window.innerWidth < 992) {
                mapEl.scrollIntoView({ behavior: 'smooth' });
            }
        }
    };

    // Recenter button uses REAL browser GPS only (never fake fallback)
    const recenterCtrl = L.control({ position: 'topleft' });
    recenterCtrl.onAdd = function() {
        const btn = L.DomUtil.create('button', 'btn btn-light btn-sm shadow-sm border fw-bold');
        btn.innerHTML = '<i class="bi bi-crosshair2 text-danger"></i> My Location';
        btn.title = 'Center on My Current GPS Location';
        btn.style.marginTop = '10px';
        L.DomEvent.disableClickPropagation(btn);
        btn.onclick = function(e) {
            e.preventDefault();
            getCurrentUserGps(
                (origin) => {
                    const m = setOrUpdateSourceMarker(map, origin.lat, origin.lng, origin.accuracy);
                    map.setView([origin.lat, origin.lng], 15);
                    if (m) m.openPopup();
                },
                (err) => {
                    showNavNotice(`<i class="bi bi-geo-alt-fill text-danger me-1"></i>${escapeMapHtml(err.message)}`, 'warning', map);
                }
            );
        };
        return btn;
    };
    recenterCtrl.addTo(map);

    const legend = L.control({ position: 'bottomleft' });
    legend.onAdd = function() {
        const div = L.DomUtil.create('div', 'map-legend-card');
        div.innerHTML = `
            <div class="d-flex align-items-center gap-2 mb-1">
                <span style="display:inline-block; width:12px; height:12px; border-radius:50%; background:#2563eb; border:2px solid #fff; box-shadow:0 0 4px rgba(0,0,0,0.3);"></span>
                <span class="text-dark small fw-bold">Your Current GPS</span>
            </div>
            <div class="d-flex align-items-center gap-2">
                <span style="display:inline-flex; align-items:center; justify-content:center; width:18px; height:18px; border-radius:50%; background:#dc2626; color:#fff; font-size:10px; font-weight:900;">P</span>
                <span class="text-dark small fw-bold">Emergency Parking Bay</span>
            </div>
        `;
        return div;
    };
    legend.addTo(map);

    if (bounds.length > 1) {
        map.fitBounds(bounds, { padding: [50, 50], maxZoom: 15 });
    } else if (bounds.length === 1) {
        map.setView(bounds[0], 14);
    }
}
