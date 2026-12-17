"""Entry point called from MainActivity (Chaquopy). Starts the DARIAN web server in background threads."""
import os
import threading

import darian_web as d

_srv = None


def start():
    global _srv
    if _srv is not None:
        return True
    # no runtime pip inside the APK: libraries are bundled at build time
    d.try_install_mutagen = lambda: None
    try:
        _srv = d.ThreadingHTTPServer((d.HOST, d.PORT), d.Handler)
    except OSError:
        return True  # already running (port in use)
    _srv.daemon_threads = True
    threading.Thread(target=d.LIB.scan, daemon=True).start()
    threading.Thread(target=_srv.serve_forever, daemon=True).start()
    return True
