// ATVBridge - application entry point.
// Served as part of application.js; __ATVB_HOST__ is replaced at serve time
// with the hijacked domain the Apple TV is talking to.

var ATVBRIDGE_HOST = "__ATVB_HOST__";
var ATVBRIDGE_BASE = "https://" + ATVBRIDGE_HOST;

function atvbridgeB64(url) {
    // base64url of the UTF-8 URL, matching Python base64.urlsafe_b64encode
    return btoa(unescape(encodeURIComponent(url)))
        .replace(/\+/g, "-")
        .replace(/\//g, "_")
        .replace(/=+$/, "");
}

function atvbridgeLog(level, args) {
    try {
        var msg = level + ": ";
        for (var i = 0; i < args.length; i++) {
            var a = args[i];
            try {
                msg += (typeof a === "object") ? JSON.stringify(a) : String(a);
            } catch (e) {
                msg += String(a);
            }
            msg += " ";
        }
        var xhr = new XMLHttpRequest();
        xhr.open("POST", ATVBRIDGE_BASE + "/log", true);
        xhr.setRequestHeader("Content-Type", "text/plain");
        xhr.send(msg);
    } catch (e) {}
}

function atvbridgeHookConsole() {
    // The ATV has no console; relay everything to the server log.
    try {
        var orig = {
            log: console.log,
            warn: console.warn,
            error: console.error
        };
        console.log = function () {
            atvbridgeLog("LOG", arguments);
            if (orig.log) { orig.log.apply(console, arguments); }
        };
        console.warn = function () {
            atvbridgeLog("WARN", arguments);
            if (orig.warn) { orig.warn.apply(console, arguments); }
        };
        console.error = function () {
            atvbridgeLog("ERROR", arguments);
            if (orig.error) { orig.error.apply(console, arguments); }
        };
    } catch (e) {}
}

function atvbridgeTextEntry(opts) {
    var t = new atv.TextEntry();
    t.type = opts.type || "emailAddress";
    t.title = opts.title || "";
    t.instructions = opts.instructions || "";
    t.label = opts.label || "";
    t.footnote = opts.footnote || "";
    t.defaultValue = opts.defaultValue || null;
    t.defaultToAppleID = false;
    t.onSubmit = function (value) {
        if (opts.onSubmit) { opts.onSubmit(value); }
    };
    t.onCancel = function () {};
    try {
        t.show();
    } catch (e) {
        // firmware may not know this entry type - fall back to the plain keyboard
        t.type = "emailAddress";
        try { t.show(); } catch (e2) {}
    }
}

atv.openVideoURL = function () {
    atvbridgeTextEntry({
        type: "url",
        title: "Open video link",
        instructions: "Type or paste a video page URL",
        label: "URL",
        onSubmit: function (value) {
            value = String(value || "").replace(/^\s+|\s+$/g, "");
            if (!value) { return; }
            if (value.indexOf("http") !== 0) { value = "https://" + value; }
            atvutils.loadURL(ATVBRIDGE_BASE + "/xml/tryplay.xml?src=" + atvbridgeB64(value));
        }
    });
};

atv.openSiteURL = function () {
    atvbridgeTextEntry({
        type: "url",
        title: "Open website",
        instructions: "Type or paste a website URL",
        label: "URL",
        onSubmit: function (value) {
            value = String(value || "").replace(/^\s+|\s+$/g, "");
            if (!value) { return; }
            if (value.indexOf("http") !== 0) { value = "https://" + value; }
            atvutils.loadURL(ATVBRIDGE_BASE + "/xml/read.xml?src=" + atvbridgeB64(value));
        }
    });
};

atv.config = {
    // ATVBridge loads its own root page from atv.onAppEntry
    doesJavaScriptLoadRoot: true
};

atv.onAppEntry = function () {
    atvbridgeHookConsole();
    var fw = "";
    try { fw = atv.device.softwareVersion; } catch (e) {}
    atvbridgeLog("LOG", ["ATVBridge entry on", ATVBRIDGE_HOST, "firmware", fw]);
    atvutils.loadURL(ATVBRIDGE_BASE + "/xml/home.xml");
};

atv.onAppExit = function () {};
