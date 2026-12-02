"""FastAPI app factory and uvicorn-in-a-thread runner.

The monitor process stays fully synchronous. Uvicorn runs on its own
asyncio loop in a daemon thread; the LogBroadcastHandler bridges records
from the main thread to that loop via ``loop.call_soon_threadsafe``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import math
import mimetypes
import os
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Callable, Dict, List

import uvicorn
from fastapi import (
    Body,
    Cookie,
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ..utils import cache
from .auth import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    SESSION_TTL,
    AuthConfig,
    RateLimiter,
    SessionManager,
    hash_password,
    verify_password,
)
from .config_api import ConfigFileService
from .config_auth import extract_credentials
from .found_export import iter_found_csv, iter_found_rows
from .hanggent_integration import HanggentIntegrationService, HanggentWatch
from .account_bridge_api import register_bridge_routes
from .log_handler import LogBroadcastHandler

# Ensure the vendored toml-edit-js WASM bundle is served with the right
# Content-Type. Python's mimetypes module learned .wasm in 3.10 but
# explicit registration is safer across patch versions.
mimetypes.add_type("application/wasm", ".wasm")

STATIC_DIR = Path(__file__).parent / "static"


def _verify_hanggent_token(token: str, secret: str) -> str | None:
    """Verify a Hanggent HS256 access token and return its user id."""
    try:
        encoded_header, encoded_payload, encoded_signature = token.split(".")
        signing_input = f"{encoded_header}.{encoded_payload}".encode()
        expected = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
        signature = base64.urlsafe_b64decode(
            encoded_signature + "=" * (-len(encoded_signature) % 4)
        )
        if not hmac.compare_digest(signature, expected):
            return None
        header = json.loads(
            base64.urlsafe_b64decode(encoded_header + "=" * (-len(encoded_header) % 4))
        )
        payload = json.loads(
            base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        )
        expires_at = float(payload["exp"])
        if (
            header.get("alg") != "HS256"
            or not math.isfinite(expires_at)
            or expires_at <= time.time()
        ):
            return None
        user_id = payload.get("id")
        return str(user_id) if isinstance(user_id, int) and user_id > 0 else None
    except (binascii.Error, KeyError, TypeError, UnicodeDecodeError, ValueError):
        return None


@dataclass
class WebUIConfig:
    host: str = "127.0.0.1"
    port: int = 8467
    config_files: List[Path] = field(default_factory=list)
    log_handler: LogBroadcastHandler | None = None
    base_path: str = ""


@dataclass
class StartupInfo:
    """Information about the running server, shown in the startup banner."""

    urls: List[str]
    username: str | None  # None in open mode
    host: str
    port: int
    exposed: bool


class AuthState:
    """Mutable auth state.

    On loopback (default) the web UI is always open — no password
    required.  When ``--webui-host`` exposes the server on a
    non-loopback interface, ``auth`` must be set (credentials from
    a marketplace config section or environment variables).
    """

    def __init__(self) -> None:
        self.auth: AuthConfig | None = None
        self.exposed: bool = False


def _resolve_auth(config: WebUIConfig) -> tuple[AuthState, StartupInfo]:
    """Build initial AuthState from config files and environment.

    On loopback the UI is always open.  When exposed (--webui-host),
    credentials are required — checked from ``[marketplace.*]`` config
    sections, then ``FACEBOOK_USERNAME`` / ``FACEBOOK_PASSWORD`` env
    vars.
    """
    exposed = config.host not in ("127.0.0.1", "localhost", "::1")
    state = AuthState()
    state.exposed = exposed

    if exposed:
        extracted = extract_credentials(config.config_files)
        if extracted.username and extracted.password:
            state.auth = AuthConfig(
                username=extracted.username,
                password_hash=hash_password(extracted.password),
                secret_key=secrets.token_urlsafe(32),
            )
        # If exposed with no credentials, start_webui() will reject this.

    info = StartupInfo(
        urls=_enumerate_urls(config.host, config.port),
        username=state.auth.username if state.auth else None,
        host=config.host,
        port=config.port,
        exposed=exposed,
    )
    return state, info


def _set_session_cookies(response: Response, token: str, csrf: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="strict",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=SESSION_TTL,
        httponly=False,  # JS reads this to echo via header
        samesite="strict",
    )


def _enumerate_urls(host: str, port: int) -> List[str]:
    if host in ("127.0.0.1", "localhost", "::1"):
        return [f"http://127.0.0.1:{port}"]
    if host in ("0.0.0.0", "::"):  # noqa: S104 — intentional bind-all
        # Enumerate local interface addresses so the user sees every reachable URL.
        urls = [f"http://127.0.0.1:{port}"]
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None):
                addr = str(info[4][0])
                if addr and addr not in ("127.0.0.1", "::1"):
                    if ":" in addr:
                        urls.append(f"http://[{addr}]:{port}")
                    else:
                        urls.append(f"http://{addr}:{port}")
        except socket.gaierror:
            pass
        # De-duplicate preserving order.
        seen: set[str] = set()
        unique: List[str] = []
        for url in urls:
            if url not in seen:
                seen.add(url)
                unique.append(url)
        return unique
    return [f"http://{host}:{port}"]


def create_app(
    config: WebUIConfig,
    state: AuthState,
    config_service: ConfigFileService,
    log_handler: LogBroadcastHandler,
) -> FastAPI:
    base_path = "/" + config.base_path.strip("/") if config.base_path.strip("/") else ""
    app = FastAPI(
        title="AI Marketplace Monitor",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    process_secret = secrets.token_urlsafe(32)
    sessions = SessionManager(process_secret)
    rate_limiter = RateLimiter()
    hanggent_integration = HanggentIntegrationService()

    def is_open() -> bool:
        """True when running on loopback — no password required."""
        return not state.exposed

    def require_session(
        request: Request,
        session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    ) -> str:
        if is_open():
            return "anonymous"
        if session is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        username = sessions.validate(session)
        if username is None:
            raise HTTPException(status_code=401, detail="Session expired")
        return username

    def require_csrf(
        request: Request,
        csrf_cookie: str | None = Cookie(default=None, alias=CSRF_COOKIE),
    ) -> None:
        if is_open():
            return  # open mode skips CSRF (nothing to protect)
        header = request.headers.get(CSRF_HEADER)
        if not header or not csrf_cookie or not secrets.compare_digest(header, csrf_cookie):
            raise HTTPException(status_code=403, detail="CSRF token mismatch")

    def require_config_admin(username: str = Depends(require_session)) -> str:
        """Keep config contents limited to local and dedicated admin sessions."""
        if username.startswith("hanggent:"):
            raise HTTPException(status_code=403, detail="Configuration access is restricted")
        return username

    def require_integration_token(request: Request) -> None:
        expected = os.environ.get("AIMM_INTEGRATION_TOKEN", "")
        authorization = request.headers.get("authorization", "")
        supplied = authorization.removeprefix("Bearer ").strip()
        if not expected:
            raise HTTPException(status_code=503, detail="Hanggent integration is not configured")
        if not authorization.startswith("Bearer ") or not secrets.compare_digest(
            supplied, expected
        ):
            raise HTTPException(status_code=401, detail="Invalid integration token")

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    @app.get("/api/auth/info")
    async def auth_info() -> Dict[str, Any]:
        """Return auth mode info for the frontend login screen."""
        return {
            "open": is_open(),
            "username_hint": state.auth.username if state.auth else None,
        }

    @app.post("/api/login")
    async def login(
        request: Request,
        response: Response,
        username: str = Form(""),
        password: str = Form(""),
    ) -> Dict[str, Any]:
        # Loopback — always open, no password needed.
        if is_open():
            token, csrf = sessions.issue("anonymous")
            _set_session_cookies(response, token, csrf)
            return {"username": "anonymous", "csrf": csrf}

        # Exposed — credentials required.
        client_ip = request.client.host if request.client else "unknown"
        if rate_limiter.is_locked(client_ip):
            raise HTTPException(status_code=429, detail="Too many failed attempts")

        assert state.auth is not None  # enforced by start_webui()
        if username != state.auth.username or not verify_password(
            password, state.auth.password_hash
        ):
            rate_limiter.record_failure(client_ip)
            raise HTTPException(status_code=401, detail="Invalid credentials")

        rate_limiter.reset(client_ip)
        token, csrf = sessions.issue(username)
        _set_session_cookies(response, token, csrf)
        return {"username": username, "csrf": csrf}

    @app.post("/api/hanggent/session")
    async def hanggent_session(request: Request, response: Response) -> Dict[str, Any]:
        """Exchange a signed Hanggent access token for a WebUI session."""
        shared_secret = os.environ.get("AIMM_HANGGENT_JWT_SECRET", "")
        authorization = request.headers.get("authorization", "")
        if not shared_secret:
            raise HTTPException(status_code=503, detail="Hanggent SSO is not configured")
        if not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Hanggent token required")
        user_id = _verify_hanggent_token(
            authorization.removeprefix("Bearer ").strip(), shared_secret
        )
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid Hanggent token")
        token, csrf = sessions.issue(f"hanggent:{user_id}")
        _set_session_cookies(response, token, csrf)
        return {"username": f"hanggent:{user_id}", "csrf": csrf}

    @app.post("/api/logout")
    async def logout(response: Response) -> Dict[str, Any]:
        response.delete_cookie(SESSION_COOKIE)
        response.delete_cookie(CSRF_COOKIE)
        return {"ok": True}

    @app.get("/api/status")
    async def status(username: str = Depends(require_session)) -> Dict[str, Any]:
        can_manage_config = not username.startswith("hanggent:")
        result: Dict[str, Any] = {
            "urls": _enumerate_urls(config.host, config.port),
            "auth_mode": "open" if is_open() else "authenticated",
            "open": is_open(),
            "can_manage_config": can_manage_config,
            "vnc_enabled": os.environ.get("AIMM_ENABLE_VNC") == "1"
            and Path(os.environ.get("AIMM_NOVNC_DIR", "/usr/share/novnc")).is_dir(),
        }
        if can_manage_config:
            result["config_files"] = [f.__dict__ for f in config_service.list_files()]
        return result

    register_bridge_routes(app, hanggent_integration, require_integration_token)

    def account_operation(user_id: int, operation: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        if user_id < 1:
            raise HTTPException(status_code=400, detail="Invalid Hanggent user")
        try:
            return operation()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail="marketplace_account_unavailable") from exc

    @app.get("/api/integration/users/{user_id}/account")
    def get_account(user_id: int, _: None = Depends(require_integration_token)) -> Dict[str, Any]:
        return account_operation(user_id, lambda: hanggent_integration.accounts.status(user_id))

    @app.put("/api/integration/users/{user_id}/account")
    def connect_account(
        user_id: int, body: Dict[str, Any], _: None = Depends(require_integration_token)
    ) -> Dict[str, Any]:
        return account_operation(
            user_id, lambda: hanggent_integration.connect_account(user_id, body)
        )

    @app.delete("/api/integration/users/{user_id}/account")
    def disconnect_account(
        user_id: int, _: None = Depends(require_integration_token)
    ) -> Dict[str, Any]:
        return account_operation(user_id, lambda: hanggent_integration.disconnect_account(user_id))

    @app.post("/api/integration/users/{user_id}/account/sessions")
    def begin_account_login(
        user_id: int, _: None = Depends(require_integration_token)
    ) -> Dict[str, Any]:
        return account_operation(
            user_id, lambda: hanggent_integration.begin_account_login(user_id)
        )

    @app.get("/api/integration/users/{user_id}/account/sessions/{session_id}")
    def inspect_account_login(
        user_id: int, session_id: str, _: None = Depends(require_integration_token)
    ) -> Dict[str, Any]:
        return account_operation(
            user_id,
            lambda: hanggent_integration.accounts.perform(
                user_id, session_id, {"action": "inspect"}
            ),
        )

    @app.post("/api/integration/users/{user_id}/account/sessions/{session_id}")
    def act_account_login(
        user_id: int,
        session_id: str,
        body: Dict[str, Any],
        _: None = Depends(require_integration_token),
    ) -> Dict[str, Any]:
        return account_operation(
            user_id, lambda: hanggent_integration.accounts.perform(user_id, session_id, body)
        )

    @app.delete("/api/integration/users/{user_id}/account/sessions/{session_id}")
    def close_account_login(
        user_id: int, session_id: str, _: None = Depends(require_integration_token)
    ) -> Dict[str, Any]:
        def close():
            # Verify ownership before closing any active browser.
            active = hanggent_integration.accounts.status(user_id)
            if active.get("session_id") != session_id:
                raise ValueError("marketplace_login_session_not_found")
            hanggent_integration.accounts.close(user_id)
            return hanggent_integration.accounts.status(user_id)

        return account_operation(user_id, close)

    @app.put("/api/integration/watches/{watch_key}")
    async def put_integration_watch(
        watch_key: str,
        body: Dict[str, Any],
        _: None = Depends(require_integration_token),
    ) -> Dict[str, Any]:
        try:
            phrases = body.get("search_phrases")
            if not isinstance(phrases, list) or not all(
                isinstance(value, str) for value in phrases
            ):
                raise ValueError("search_phrases must be a list of strings")
            hanggent_integration.upsert(
                watch_key,
                HanggentWatch(
                    search_phrases=phrases,
                    search_region=str(body.get("search_region", "")),
                    search_interval=str(body.get("search_interval", "60m")),
                    min_price=body.get("min_price")
                    if isinstance(body.get("min_price"), int)
                    else None,
                    max_price=body.get("max_price")
                    if isinstance(body.get("max_price"), int)
                    else None,
                    enabled=body.get("enabled", True) is True,
                    search_city=body.get("search_city"),
                    search_radius_km=body.get("search_radius_km"),
                ),
            )
            return {"ok": True, "watch_key": watch_key}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.put("/api/integration/users/{user_id}/settings")
    async def put_integration_settings(
        user_id: int,
        body: Dict[str, Any],
        _: None = Depends(require_integration_token),
    ) -> Dict[str, Any]:
        try:
            hanggent_integration.update_settings(user_id, body)
            return {"ok": True, "user_id": user_id}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/integration/watches/{watch_key}")
    async def delete_integration_watch(
        watch_key: str, _: None = Depends(require_integration_token)
    ) -> Dict[str, Any]:
        try:
            hanggent_integration.delete(watch_key)
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/integration/watches/{watch_key}/run")
    async def run_integration_watch(
        watch_key: str,
        payload: Annotated[Dict[str, Any] | None, Body()] = None,
        _: None = Depends(require_integration_token),
    ) -> Dict[str, Any]:
        try:
            hanggent_integration.validate_key(watch_key)
            if payload is not None and "run_id" in payload:
                receipt = hanggent_integration.enqueue_run(watch_key, payload["run_id"])
                return {"ok": True, "started": receipt["status"] == "running", **receipt}
            started = hanggent_integration.run(watch_key)
            return {"ok": True, "started": started}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to wake monitor: {exc}") from exc

    @app.get("/api/integration/watches/{watch_key}/runs/{run_id}")
    @app.get("/api/integration/watches/{watch_key}/runs/{run_id}/results")
    def get_integration_run(
        watch_key: str, run_id: int, request: Request, _: None = Depends(require_integration_token)
    ) -> Dict[str, Any]:
        try:
            return hanggent_integration.run_status(
                watch_key, run_id, request.url.path.endswith("/results")
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/integration/watches/{watch_key}/results")
    def get_integration_results(
        watch_key: str,
        limit: int = 100,
        _: None = Depends(require_integration_token),
    ) -> Dict[str, Any]:
        try:
            hanggent_integration.validate_key(watch_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        capped_limit = max(1, min(limit, 500))
        rows = hanggent_integration.results(watch_key, capped_limit)
        return {"results": rows[:capped_limit]}

    @app.get("/api/config/files")
    async def list_config_files(_: str = Depends(require_config_admin)) -> Dict[str, Any]:
        return {"files": [f.__dict__ for f in config_service.list_files()]}

    @app.get("/api/config/file/{file_id}")
    async def get_config_file(
        file_id: str, _: str = Depends(require_config_admin)
    ) -> Dict[str, Any]:
        try:
            content, mtime = config_service.read(file_id)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e)) from None
        from .config_api import scan_sections
        from .secrets_redact import MASK, has_mask

        sections = [
            {
                "name": s.name,
                "prefix": s.prefix,
                "suffix": s.suffix,
                "line_start": s.line_start,
                "line_end": s.line_end,
                "fields": s.fields,
            }
            for s in scan_sections(content)
        ]
        return {
            "content": content,
            "mtime": mtime,
            "has_masked_secrets": has_mask(content),
            "mask_token": MASK,
            "sections": sections,
        }

    @app.put("/api/config/file/{file_id}", response_model=None)
    async def put_config_file(
        file_id: str,
        body: Dict[str, Any],
        _: str = Depends(require_config_admin),
        __: None = Depends(require_csrf),
    ) -> Dict[str, Any]:
        content = body.get("content")
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="Missing 'content' field")
        base_mtime = body.get("base_mtime")
        try:
            new_mtime, ok, error = config_service.write(
                file_id, content, base_mtime if isinstance(base_mtime, (int, float)) else None
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e)) from None
        if not ok:
            status_code = 409 if error and "conflict" in error else 400
            return JSONResponse(  # type: ignore[return-value]
                status_code=status_code,
                content={"ok": False, "error": error, "mtime": new_mtime},
            )
        return {"ok": True, "mtime": new_mtime}

    @app.post("/api/config/validate")
    async def validate_config(
        body: Dict[str, Any],
        _: str = Depends(require_config_admin),
        __: None = Depends(require_csrf),
    ) -> Dict[str, Any]:
        content = body.get("content")
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="Missing 'content' field")
        ok, error = config_service.validate(content)
        return {"valid": ok, "error": error}

    @app.post("/api/monitor/restart")
    async def restart_monitor(
        _: str = Depends(require_session),
        __: None = Depends(require_csrf),
    ) -> Dict[str, Any]:
        """Wake the monitor by touching the config file.

        The file watcher interrupts the monitor's doze() sleep, causing
        it to reload the config and run all scheduled searches immediately.
        """
        try:
            path = config_service.editable_path
            path.touch()
            return {"ok": True, "message": "Monitor woken — searching all items now."}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to touch config: {e}") from e

    @app.get("/api/logs")
    async def get_logs(
        limit: int = 500,
        level: str = "DEBUG",
        kind: str | None = None,
        item: str | None = None,
        min_score: int | None = None,
        _: str = Depends(require_session),
    ) -> Dict[str, Any]:
        level_value = logging.getLevelName(level.upper())
        if not isinstance(level_value, int):
            level_value = 0
        return {
            "records": log_handler.snapshot(
                limit=limit,
                min_level=level_value,
                kind=kind,
                item=item,
                min_score=min_score,
            ),
            "capacity": log_handler._buffer.maxlen,
        }

    @app.websocket("/ws/stream")
    async def ws_stream(websocket: WebSocket) -> None:
        # In open mode (loopback) skip cookie check; otherwise require
        # a valid session cookie on the WebSocket handshake.
        if not is_open():
            session = websocket.cookies.get(SESSION_COOKIE)
            if not session or sessions.validate(session) is None:
                await websocket.close(code=4401)
                return

        await websocket.accept()
        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=1000)
        log_handler.subscribe(queue)
        try:
            # Send a brief hello so clients know the stream is live.
            await websocket.send_json({"type": "hello", "time": time.time()})
            while True:
                payload = await queue.get()
                await websocket.send_json({"type": "log", "record": payload})
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: S110 — client disconnected; nothing to handle
            pass
        finally:
            log_handler.unsubscribe(queue)

    # ------------------------------------------------------------------
    # Optional noVNC bridge (Docker deployments)
    # ------------------------------------------------------------------
    novnc_dir = os.environ.get("AIMM_NOVNC_DIR", "/usr/share/novnc")
    vnc_host = os.environ.get("AIMM_VNC_HOST", "127.0.0.1")
    vnc_port = int(os.environ.get("AIMM_VNC_PORT", "5900"))
    if os.environ.get("AIMM_ENABLE_VNC") == "1" and Path(novnc_dir).is_dir():
        app.mount("/vnc", StaticFiles(directory=novnc_dir, html=True), name="vnc")

        @app.websocket("/ws/vnc")
        async def ws_vnc(websocket: WebSocket) -> None:
            if not is_open():
                session = websocket.cookies.get(SESSION_COOKIE)
                if not session or sessions.validate(session) is None:
                    await websocket.close(code=4401)
                    return
            await websocket.accept(subprotocol="binary")
            try:
                reader, writer = await asyncio.open_connection(vnc_host, vnc_port)
            except OSError:
                await websocket.close(code=1011)
                return

            async def ws_to_tcp() -> None:
                try:
                    while True:
                        data = await websocket.receive_bytes()
                        writer.write(data)
                        await writer.drain()
                except WebSocketDisconnect:
                    pass
                finally:
                    writer.close()

            async def tcp_to_ws() -> None:
                try:
                    while True:
                        chunk = await reader.read(65536)
                        if not chunk:
                            break
                        await websocket.send_bytes(chunk)
                finally:
                    try:
                        await websocket.close()
                    except Exception:  # noqa: S110 — already closed
                        pass

            await asyncio.gather(ws_to_tcp(), tcp_to_ws(), return_exceptions=True)

    # ------------------------------------------------------------------
    # Static UI
    # ------------------------------------------------------------------
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
        static_version = hashlib.sha256(
            (STATIC_DIR / "app.js").read_bytes() + (STATIC_DIR / "app.css").read_bytes()
        ).hexdigest()[:12]

        @app.get("/")
        async def index() -> Response:
            html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
            return Response(
                html.replace("__AIMM_PUBLIC_BASE__", base_path).replace(
                    "__AIMM_STATIC_VERSION__", static_version
                ),
                media_type="text/html",
                headers={"Cache-Control": "no-store"},
            )

    # Sync def (not async): FastAPI runs it in a threadpool and Starlette
    # iterates the sync generator there too, so the blocking cache scan never
    # runs on the event loop. The body streams row-by-row rather than buffering
    # the whole CSV, keeping memory bounded for large exports.
    @app.get("/api/found.csv")
    def export_found_csv(_: str = Depends(require_session)) -> StreamingResponse:
        filename = f"found-items-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        return StreamingResponse(
            iter_found_csv(iter_found_rows(cache)),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return app


# ----------------------------------------------------------------------
# Thread runner
# ----------------------------------------------------------------------


class WebUIServer:
    """Runs uvicorn in a background thread."""

    def __init__(
        self,
        config: WebUIConfig,
        state: AuthState,
        config_service: ConfigFileService,
    ) -> None:
        if config.log_handler is None:
            raise ValueError("WebUIConfig.log_handler is required")
        self._config = config
        self._state = state
        self._config_service = config_service
        self._app = create_app(config, state, config_service, config.log_handler)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()

    def start(self) -> None:
        uv_config = uvicorn.Config(
            self._app,
            host=self._config.host,
            port=self._config.port,
            log_level="warning",
            access_log=False,
            lifespan="off",
        )
        self._server = uvicorn.Server(uv_config)

        def runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            assert self._config.log_handler is not None
            self._config.log_handler.attach_loop(loop)
            self._ready.set()
            try:
                loop.run_until_complete(self._server.serve())  # type: ignore[union-attr]
            finally:
                loop.close()

        self._thread = threading.Thread(target=runner, name="aimm-webui", daemon=True)
        self._thread.start()
        # Give the loop a moment to bind so attach_loop completes before
        # any log records are emitted.
        self._ready.wait(timeout=5)

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True


def start_webui(
    config: WebUIConfig, logger: logging.Logger | None = None
) -> tuple[WebUIServer, StartupInfo]:
    """Resolve auth, build the service, and start the server thread."""
    if config.log_handler is None:
        raise ValueError("WebUIConfig.log_handler is required")
    state, info = _resolve_auth(config)

    # --webui-host requires credentials. Refuse to expose without auth.
    if state.exposed and state.auth is None:
        raise RuntimeError(
            f"--webui-host {config.host} requires authentication. "
            "Set username/password in a [marketplace.*] config section "
            "or set FACEBOOK_USERNAME and FACEBOOK_PASSWORD environment "
            "variables. Omit --webui-host to run on 127.0.0.1 without "
            "a password."
        )

    config_service = ConfigFileService(config.config_files, logger=logger)
    server = WebUIServer(config, state, config_service)
    server.start()
    return server, info
