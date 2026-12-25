/**
 * Community Parking System — Core JavaScript
 */

document.addEventListener('DOMContentLoaded', () => {
    // Auto-dismiss alerts after 6 seconds
    const alerts = document.querySelectorAll('.alert-dismissible');
    alerts.forEach(alert => {
        setTimeout(() => {
            const bsAlert = new bootstrap.Alert(alert);
            bsAlert.close();
        }, 6000);
    });

    // Initialize Geolocation Auto-Detection if element exists
    const geoBtn = document.getElementById('detectLocationBtn');
    if (geoBtn) {
        const originalGeoHtml = geoBtn.innerHTML;
        geoBtn.addEventListener('click', () => {
            if (navigator.geolocation) {
                geoBtn.disabled = true;
                geoBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> Locating...';
                navigator.geolocation.getCurrentPosition(
                    (pos) => {
                        const lat = pos.coords.latitude;
                        const lng = pos.coords.longitude;
                        
                        const latInput = document.getElementById('latInput');
                        const lngInput = document.getElementById('lngInput');
                        if (latInput && lngInput) {
                            latInput.value = lat.toFixed(6);
                            lngInput.value = lng.toFixed(6);
                        }
                        
                        // If on search or emergency page, reload with coordinates
                        const urlParams = new URLSearchParams(window.location.search);
                        urlParams.set('lat', lat.toFixed(6));
                        urlParams.set('lng', lng.toFixed(6));
                        window.location.search = urlParams.toString();
                    },
                    (err) => {
                        geoBtn.disabled = false;
                        geoBtn.innerHTML = originalGeoHtml;
                        let reason = 'Could not retrieve your location.';
                        if (err && err.code === 1) reason = 'Location permission denied. Please allow location access in your browser.';
                        else if (err && err.code === 2) reason = 'Location signal unavailable on this device. Try moving near a window or pick manually.';
                        else if (err && err.code === 3) reason = 'Location request timed out. Please try again.';
                        showToast(reason, 'warning');
                    },
                    { enableHighAccuracy: true, timeout: 10000, maximumAge: 30000 }
                );
            } else {
                showToast('Geolocation is not supported by your browser.', 'danger');
            }
        });
    }

    function escapeHtml(str) {
        return String(str || '').replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        })[c]);
    }

    // Modern Bootstrap Toast Notification Helper
    function showToast(message, type = 'warning') {
        let toastContainer = document.getElementById('cps-toast-container');
        if (!toastContainer) {
            toastContainer = document.createElement('div');
            toastContainer.id = 'cps-toast-container';
            toastContainer.className = 'toast-container position-fixed bottom-0 end-0 p-3';
            toastContainer.style.zIndex = '1100';
            document.body.appendChild(toastContainer);
        }
        const toastEl = document.createElement('div');
        toastEl.className = `toast align-items-center text-bg-${type} border-0 shadow`;
        toastEl.setAttribute('role', 'alert');
        toastEl.setAttribute('aria-live', 'assertive');
        toastEl.setAttribute('aria-atomic', 'true');
        toastEl.innerHTML = `
            <div class="d-flex">
                <div class="toast-body small fw-semibold">
                    <i class="bi bi-info-circle me-1"></i> ${escapeHtml(message)}
                </div>
                <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast" aria-label="Close"></button>
            </div>
        `;
        toastContainer.appendChild(toastEl);
        if (typeof bootstrap !== 'undefined' && bootstrap.Toast) {
            const bsToast = new bootstrap.Toast(toastEl, { delay: 5000 });
            bsToast.show();
            toastEl.addEventListener('hidden.bs.toast', () => toastEl.remove());
        }
    }

    // Dynamic Live Slot Availability Check on legacy/simple single-date Booking Form
    // Skip when the unified multi-day booking controller (#durationSelector) is active on book.html
    const hasMultiDayController = document.getElementById('durationSelector') !== null;
    const bookingDateInput = document.getElementById('booking_date');
    const startTimeInput = document.getElementById('start_time');
    const endTimeInput = document.getElementById('end_time');
    const spaceIdInput = document.getElementById('parking_space_id');
    const availNotice = document.getElementById('liveAvailabilityNotice');
    const priceDisplay = document.getElementById('dynamicPriceDisplay');
    const pricePerHourVal = parseFloat(document.getElementById('pricePerHourVal')?.value || 0);

    function checkLiveAvailability() {
        if (hasMultiDayController) return;
        if (!bookingDateInput || !startTimeInput || !endTimeInput || !spaceIdInput || !availNotice) return;
        
        const dateVal = bookingDateInput.value;
        const startVal = startTimeInput.value;
        const endVal = endTimeInput.value;
        const spaceId = spaceIdInput.value;

        if (dateVal && startVal && endVal) {
            availNotice.innerHTML = '<span class="spinner-border spinner-border-sm text-primary"></span> Checking slot availability...';
            availNotice.className = 'alert alert-info py-2 small';

            fetch(`/api/parking/${spaceId}/availability?date=${dateVal}&start_time=${startVal}&end_time=${endVal}`)
                .then(res => res.json())
                .then(data => {
                    if (data.available) {
                        availNotice.innerHTML = `<i class="bi bi-check-circle-fill me-1"></i> ${data.message}`;
                        availNotice.className = 'alert alert-success py-2 small';
                    } else {
                        availNotice.innerHTML = `<i class="bi bi-exclamation-octagon-fill me-1"></i> ${data.message}`;
                        availNotice.className = 'alert alert-danger py-2 small';
                    }

                    // Calculate estimated price
                    if (priceDisplay && startVal < endVal) {
                        const sH = parseInt(startVal.split(':')[0]) + parseInt(startVal.split(':')[1])/60;
                        const eH = parseInt(endVal.split(':')[0]) + parseInt(endVal.split(':')[1])/60;
                        const dur = Math.max(0.5, eH - sH);
                        const estPrice = (dur * pricePerHourVal).toFixed(2);
                        priceDisplay.innerText = `₹${estPrice}`;
                    }
                })
                .catch(err => {
                    availNotice.innerHTML = 'Could not verify availability live.';
                    availNotice.className = 'alert alert-secondary py-2 small';
                });
        }
    }

    if (!hasMultiDayController && bookingDateInput && startTimeInput && endTimeInput) {
        bookingDateInput.addEventListener('change', checkLiveAvailability);
        startTimeInput.addEventListener('change', checkLiveAvailability);
        endTimeInput.addEventListener('change', checkLiveAvailability);
    }

    // Live role-scoped notification polling (Driver / Owner / Admin tabs stay independent)
    const notifRoot = document.getElementById('notifDropdownRoot');
    if (notifRoot) {
        const roleScope = notifRoot.dataset.roleScope || '';
        const badgeEl = document.getElementById('notifBadge');
        const chipEl = document.getElementById('notifNewChip');
        const listEl = document.getElementById('notifListContainer');

        function getCsrfToken() {
            const meta = document.querySelector('meta[name="csrf-token"]');
            return meta ? meta.getAttribute('content') || '' : '';
        }

        let pollTimer = null;

        function refreshNotifications() {
            const csrfVal = getCsrfToken();
            fetch(`/api/notifications?scope=${encodeURIComponent(roleScope)}&limit=8`)
                .then(res => {
                    if (res.status === 401 || res.status === 403) {
                        if (pollTimer) {
                            clearInterval(pollTimer);
                            pollTimer = null;
                        }
                        return null;
                    }
                    return res.ok ? res.json() : null;
                })
                .then(data => {
                    if (!data || !data.success) return;
                    const count = Number(data.unread_count || 0);
                    if (badgeEl) {
                        badgeEl.textContent = String(count);
                        badgeEl.classList.toggle('d-none', count <= 0);
                    }
                    if (chipEl) {
                        chipEl.textContent = `${count} new`;
                        chipEl.classList.toggle('d-none', count <= 0);
                    }
                    if (listEl && Array.isArray(data.notifications)) {
                        if (!data.notifications.length) {
                            listEl.innerHTML = '<li class="text-center text-muted small py-3">No notifications yet</li>';
                            return;
                        }
                        listEl.innerHTML = data.notifications.map(n => {
                            const unreadCls = n.is_read ? 'border-transparent' : 'bg-light border-primary-subtle';
                            const openBtn = n.link
                                ? `<a href="/notifications/open/${n.id}?scope=${encodeURIComponent(roleScope)}" class="small fw-semibold text-primary text-decoration-none" style="font-size:0.75rem;">Open <i class="bi bi-arrow-right"></i></a>`
                                : '';
                            const markBtn = n.is_read ? '' : `
                                <form action="/notifications/mark-read/${n.id}" method="POST" class="d-inline">
                                    <input type="hidden" name="csrf_token" value="${escapeHtml(csrfVal)}">
                                    <input type="hidden" name="scope" value="${escapeHtml(roleScope)}">
                                    <button type="submit" class="btn btn-link btn-sm p-0 text-decoration-none text-secondary" style="font-size:0.75rem;">Mark as read</button>
                                </form>`;
                            return `
                                <li class="mb-2 p-2 rounded border ${unreadCls}">
                                    <div class="d-flex justify-content-between align-items-start gap-2">
                                        <strong class="small text-dark">${escapeHtml(n.title)}</strong>
                                        <small class="text-muted flex-shrink-0" style="font-size:0.72rem;">${escapeHtml(n.created_at)}</small>
                                    </div>
                                    <p class="small text-muted mb-1">${escapeHtml(n.message)}</p>
                                    <div class="d-flex align-items-center gap-3">${openBtn}${markBtn}</div>
                                </li>`;
                        }).join('');
                    }
                })
                .catch(() => {});
        }

        pollTimer = setInterval(refreshNotifications, 30000);
    }
});
