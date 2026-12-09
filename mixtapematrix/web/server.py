"""
A small local HTTP server for the matrix builder.

It can browse folders and write matrix files (whose transform commands run in a
shell), so it listens on loopback only and guards the API two ways:

- every /api request needs the session token printed at startup, and
- the Host header must name this server, which defeats DNS rebinding.
"""

import json
import secrets
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import click

from mixtapematrix.routers.mp3_router import configure_tag_logging

from . import api
from .library import LibraryIndex

HOST = "127.0.0.1"
TOKEN_HEADER = "X-Mixtape-Token"
MAX_BODY = 5 * 1024 * 1024

# An allowlist of servable assets: request paths never touch the filesystem.
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}


class BuilderServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config_path: str, port: int = 0):
        super().__init__((HOST, port), _Handler)
        self.config_path = str(Path(config_path).absolute())
        self.token = secrets.token_urlsafe(24)
        self.index = LibraryIndex()
        port = self.server_address[1]
        self.hosts = {f"{HOST}:{port}", f"localhost:{port}"}

    @property
    def url(self) -> str:
        # The token travels in the fragment, which browsers never send to a server.
        return f"http://{HOST}:{self.server_address[1]}/#token={self.token}"

    def state(self) -> dict:
        """What the page needs at startup: the config file, if there is one."""
        state = {"path": self.config_path, "draft": None, "revision": None}
        if Path(self.config_path).exists():
            try:
                state.update(api.load(self.config_path))
            except api.ApiError as e:
                state["error"] = {"message": str(e), **e.details}
        return state


class _Handler(BaseHTTPRequestHandler):
    server: BuilderServer

    def log_message(self, format: str, *args) -> None:
        pass  # request logs would bury the URL and any real messages

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: dict, status: int = HTTPStatus.OK) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _error(self, status: int, message: str, **details) -> None:
        self._json({"message": message, **details}, status)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= MAX_BODY:
            raise api.ApiError("Request is too large", status=413)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            raise api.ApiError("Request body is not JSON") from None
        if not isinstance(body, dict):
            raise api.ApiError("Request body must be an object")
        return body

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        if self.headers.get("Host") not in self.server.hosts:
            return self._error(HTTPStatus.FORBIDDEN, "Unexpected Host header")
        url = urlsplit(self.path)
        if method == "GET" and url.path in ASSETS:
            name, content_type = ASSETS[url.path]
            asset = files(__package__).joinpath("static", name).read_bytes()
            return self._send(HTTPStatus.OK, asset, content_type)
        token = self.headers.get(TOKEN_HEADER, "")
        if not secrets.compare_digest(token.encode(), self.server.token.encode()):
            return self._error(
                HTTPStatus.UNAUTHORIZED,
                "Open the builder with the full URL that mixtape printed",
            )
        try:
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            self._json(self._route(method, url.path, query))
        except api.ApiError as e:
            self._error(e.status, str(e), **e.details)
        except Exception as e:  # noqa: BLE001
            # A bug must reach the page as a message, not as a dropped connection.
            click.echo(f"Error handling {method} {url.path}: {e!r}", err=True)
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"Unexpected error: {e}")

    def _route(self, method: str, path: str, query: dict) -> dict:
        server = self.server
        match method, path:
            case "GET", "/api/state":
                return server.state()
            case "GET", "/api/progress":
                return server.index.progress
            case "GET", "/api/browse":
                return api.browse(query.get("path"))
            case "GET", "/api/load":
                return api.load(query.get("path", ""))
            case "POST", "/api/library":
                body = self._body()
                return api.library(
                    server.index,
                    body.get("config_path") or server.config_path,
                    body.get("source_path", ""),
                    body.get("cache"),
                    bool(body.get("refresh")),
                )
            case "POST", "/api/preview":
                body = self._body()
                return api.preview(
                    server.index,
                    body.get("config_path") or server.config_path,
                    body.get("draft") or {},
                )
            case "POST", "/api/save":
                body = self._body()
                return api.save(
                    body.get("path", ""),
                    body.get("draft") or {},
                    body.get("revision"),
                    bool(body.get("overwrite")),
                )
            case "POST", "/api/mkdir":
                return api.make_directory(self._body().get("path", ""))
        raise api.ApiError("Not found", status=HTTPStatus.NOT_FOUND)


def serve(config_path: str, port: int = 0, open_browser: bool = True) -> None:
    """Run the builder until interrupted."""
    configure_tag_logging()
    try:
        server = BuilderServer(config_path, port)
    except OSError as e:
        raise click.ClickException(f"Could not start on port {port}: {e}") from None
    with server:
        click.echo(f"Mixtape builder running at {server.url}")
        click.echo("Press Ctrl+C to stop.")
        if open_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            click.echo("\nStopped.")
