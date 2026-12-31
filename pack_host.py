"""Serve the published client pack to computers on this network. Read only.

    python pack_host.py <folder client_pack.py --publish wrote> [--bind 0.0.0.0] [--port 8766]

Separate from the manager on purpose: clients must be able to update while the
manager is closed. No sign-in: it only hands out a list of public mods, plus any
jar Modrinth does not have, so keep it on the home network.
"""

import argparse
import functools
import http.server
import os
import sys


class Handler(http.server.SimpleHTTPRequestHandler):
    server_version = "KellexPack"
    sys_version = ""

    def list_directory(self, path):
        self.send_error(404)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, *args):
        if sys.stderr:      # None under pythonw
            super().log_message(*args)


class Server(http.server.ThreadingHTTPServer):
    # The updater asks for every mod at once; the default queue of 5 refuses some.
    request_queue_size = 256
    daemon_threads = True
    # On Windows the default lets a second copy silently share the port.
    allow_reuse_address = os.name != "nt"


def make_server(folder, bind="0.0.0.0", port=8766):
    if not os.path.isfile(os.path.join(folder, "pack.toml")):
        raise SystemExit(f"{folder} has no pack.toml; run client_pack.py --publish first")
    return Server((bind, port), functools.partial(Handler, directory=folder))


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("folder")
    a.add_argument("--bind", default="0.0.0.0")
    a.add_argument("--port", type=int, default=8766)
    o = a.parse_args()
    make_server(o.folder, o.bind, o.port).serve_forever()
