// ATVBridge - Apple TV 3 client utility library (page scope safe).
// Pattern follows Apple's sample-aTV atvutils: ProxyDocument spinner + XHR +
// proxy.loadXML, with parsed-XML error dialogs.

var atvutils = ATVUtils = {
    esc: function (s) {
        return String(s === null || s === undefined ? "" : s)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    },

    makeErrorDocument: function (message, description) {
        var xml = '<?xml version="1.0" encoding="UTF-8"?>' +
            '<atv><body><dialog id="com.atvbridge.error">' +
            "<title>" + this.esc(message) + "</title>" +
            "<description>" + this.esc(description) + "</description>" +
            "</dialog></body></atv>";
        return atv.parseXML(xml);
    },

    loadError: function (message, description) {
        atv.loadXML(this.makeErrorDocument(message, description));
    },

    loadAndSwapError: function (message, description) {
        atv.loadAndSwapXML(this.makeErrorDocument(message, description));
    },

    // Show a spinner, fetch an XML page, swap it in.
    loadURL: function (url) {
        var me = this;
        var proxy = new atv.ProxyDocument;
        proxy.show();
        var xhr = new XMLHttpRequest();
        var cancelled = false;
        var timedOut = false;
        proxy.onCancel = function () {
            cancelled = true;
            try { xhr.abort(); } catch (e) {}
        };
        try {
            xhr.open("GET", url, true);
        } catch (e) {
            proxy.loadXML(me.makeErrorDocument("Bad URL", String(e)));
            return;
        }
        xhr.timeout = 120000;
        xhr.ontimeout = function () { timedOut = true; };
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== 4) { return; }
            if (cancelled) { return; }  // user backed out: not an error
            try {
                if (xhr.status === 200 && xhr.responseXML) {
                    proxy.loadXML(xhr.responseXML, function (ok) {
                        if (!ok) {
                            proxy.loadXML(me.makeErrorDocument(
                                "Cannot display page", url));
                        }
                    });
                } else if (timedOut) {
                    proxy.loadXML(me.makeErrorDocument(
                        "Still preparing",
                        url.indexOf("ytplay") >= 0
                            ? "The server is downloading this video (first play only). Press Play again in a minute - it will start instantly once ready."
                            : "The server took too long to answer. Check that it is running, then try again."));
                } else {
                    proxy.loadXML(me.makeErrorDocument(
                        "Request failed", "HTTP " + xhr.status + " - " + url));
                }
            } catch (e) {
                try {
                    proxy.loadXML(me.makeErrorDocument("Error", String(e)));
                } catch (e2) {}
            }
        };
        xhr.send(null);
    },

    // Same without a spinner; replaces the current page directly.
    loadAndSwapURL: function (url) {
        var me = this;
        var xhr = new XMLHttpRequest();
        var timedOut = false;
        try {
            xhr.open("GET", url, true);
        } catch (e) {
            atv.loadXML(me.makeErrorDocument("Bad URL", String(e)));
            return;
        }
        xhr.timeout = 120000;
        xhr.ontimeout = function () { timedOut = true; };
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== 4) { return; }
            try {
                if (xhr.status === 200 && xhr.responseXML) {
                    atv.loadXML(xhr.responseXML);
                } else if (timedOut) {
                    atv.loadXML(me.makeErrorDocument(
                        "Still preparing",
                        url.indexOf("ytplay") >= 0
                            ? "The server is downloading this video (first play only). Press Play again in a minute - it will start instantly once ready."
                            : "The server took too long to answer. Check that it is running, then try again."));
                } else {
                    atv.loadXML(me.makeErrorDocument(
                        "Request failed", "HTTP " + xhr.status));
                }
            } catch (e) {
                atv.loadXML(me.makeErrorDocument("Error", String(e)));
            }
        };
        xhr.send(null);
    },

    log: function (msg) {
        try { console.log(String(msg)); } catch (e) {}
    }
};
