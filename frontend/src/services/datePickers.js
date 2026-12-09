// Date/time pickers (flatpickr) shared by all tool pages.
// Kept in an external file instead of inline <script> blocks so the pages work under the
// Content-Security-Policy (script-src without 'unsafe-inline').
// Load it as a classic script right after flatpickr.min.js:
//   <script src="/src_frontend/services/datePickers.js"></script>
// Add data-keep-default-time to that tag to keep flatpickr's own default time (12:00) instead of 00:00:00.
(function () {
    if (typeof flatpickr !== "function") {
        console.error("datePickers.js: flatpickr is not loaded.");
        return;
    }
    const script = document.currentScript;
    const midnight = script && "keepDefaultTime" in script.dataset
        ? {} : { defaultHour: 0, defaultMinute: 0, defaultSecond: 0 };

    const configs = {
        ".datetime": { enableTime: true, enableSeconds: true, dateFormat: "Y-m-d H:i:S", time_24hr: true, ...midnight },
        ".date": { enableTime: false, dateFormat: "Y-m-d", time_24hr: true, ...midnight },
        ".datetime-interval": {
            noCalendar: true, enableTime: true, enableSeconds: true, dateFormat: "H:i:S", time_24hr: true, ...midnight
        },
    };
    for (const [selector, options] of Object.entries(configs)) {
        if (document.querySelector(selector)) flatpickr(selector, options);
    }
})();