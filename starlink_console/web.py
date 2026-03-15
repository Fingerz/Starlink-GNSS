from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
import os
import threading
import time
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .auth import generate_csrf_token, hash_password, verify_password
from .config import AppConfig, ReferenceProfile, load_paths, load_session_secret
from .db import Database
from .runtime import NMEAService, TelemetryHub
from .wifi import WiFiManager


def create_app() -> FastAPI:
    paths = load_paths()
    db = Database(paths)
    wifi = WiFiManager()
    telemetry = TelemetryHub(db, wifi=wifi)
    nmea = NMEAService(telemetry)

    app = FastAPI(title="Starlink GNSS Control Panel")
    app.state.paths = paths
    app.state.db = db
    app.state.telemetry = telemetry
    app.state.nmea = nmea
    app.state.wifi = wifi
    app.add_middleware(
        SessionMiddleware,
        secret_key=load_session_secret(paths),
        same_site="lax",
        session_cookie="starlink-console",
        https_only=False,
    )
    app.mount("/static", StaticFiles(directory=paths.static_dir), name="static")
    templates = Jinja2Templates(directory=paths.templates_dir)

    @app.on_event("startup")
    def _startup() -> None:
        telemetry.start()
        nmea.start(db.load_config())

    @app.on_event("shutdown")
    def _shutdown() -> None:
        nmea.stop()
        telemetry.stop()

    def require_user(request: Request) -> str:
        user = request.session.get("user")
        if not user:
            raise HTTPException(status_code=401)
        if "csrf" not in request.session:
            request.session["csrf"] = generate_csrf_token()
        return user

    def csrf_token(request: Request) -> str:
        token = request.session.get("csrf")
        if not token:
            token = generate_csrf_token()
            request.session["csrf"] = token
        return token

    def assert_csrf(request: Request) -> None:
        expected = request.session.get("csrf")
        actual = request.headers.get("X-CSRF-Token")
        if not expected or expected != actual:
            raise HTTPException(status_code=403, detail="CSRF validation failed")

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> HTMLResponse:
        if request.session.get("user"):
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "csrf_token": csrf_token(request),
                "bootstrap_password_path": str(paths.bootstrap_password_path),
                "current_year": datetime.now(timezone.utc).year,
            },
        )

    @app.post("/login")
    async def login(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        csrf: str = Form(...),
    ):
        if csrf != request.session.get("csrf"):
            raise HTTPException(status_code=403, detail="CSRF validation failed")
        stored = db.get_admin_hash(username)
        if not stored or not verify_password(password, stored):
            return templates.TemplateResponse(
                "login.html",
                {
                    "request": request,
                    "csrf_token": csrf_token(request),
                    "error": "Invalid username or password.",
                    "bootstrap_password_path": str(paths.bootstrap_password_path),
                    "current_year": datetime.now(timezone.utc).year,
                },
                status_code=401,
            )
        request.session["user"] = username
        request.session["csrf"] = generate_csrf_token()
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request, _user: str = Depends(require_user)):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request, user: str = Depends(require_user)) -> HTMLResponse:
        snapshot = telemetry.snapshot()
        return templates.TemplateResponse(
            "dashboard.html",
            {
                "request": request,
                "user": user,
                "snapshot": snapshot,
                "config": db.load_config(),
                "references": db.list_reference_profiles(),
                "interface_options": [item for item in snapshot["network"] if not item.get("is_loopback")],
                "csrf_token": csrf_token(request),
                "nmea_status": nmea.status(),
                "current_year": datetime.now(timezone.utc).year,
            },
        )

    @app.get("/api/state")
    async def api_state(_user: str = Depends(require_user)):
        payload = telemetry.snapshot()
        payload["nmea"] = nmea.status()
        return JSONResponse(payload)

    @app.get("/api/history")
    async def api_history(minutes: int = 60, _user: str = Depends(require_user)):
        return JSONResponse({"samples": db.recent_samples(minutes=minutes)})

    @app.get("/api/stream")
    async def api_stream(request: Request, _user: str = Depends(require_user)):
        watcher = telemetry.register_watcher()

        async def event_stream():
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    await asyncio.to_thread(watcher.wait, 2.0)
                    watcher.clear()
                    payload = telemetry.snapshot()
                    payload["nmea"] = nmea.status()
                    yield f"data: {json.dumps(payload)}\n\n"
            finally:
                telemetry.unregister_watcher(watcher)

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    @app.post("/api/config")
    async def update_config(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        payload = await request.json()
        current = db.load_config()
        updated = AppConfig(
            dish_addr=payload.get("dish_addr", current.dish_addr),
            starlink_interface=payload.get("starlink_interface", current.starlink_interface),
            web_interface=payload.get("web_interface", current.web_interface),
            nmea_interface=payload.get("nmea_interface", current.nmea_interface),
            nmea_mode=payload.get("nmea_mode", current.nmea_mode),
            nmea_enabled=bool(payload.get("nmea_enabled", current.nmea_enabled)),
            tcp_enabled=bool(payload.get("tcp_enabled", current.tcp_enabled)),
            tcp_port=int(payload.get("tcp_port", current.tcp_port)),
            udp_enabled=bool(payload.get("udp_enabled", current.udp_enabled)),
            udp_port=int(payload.get("udp_port", current.udp_port)),
            serial_enabled=bool(payload.get("serial_enabled", current.serial_enabled)),
            serial_port=payload.get("serial_port", current.serial_port),
            serial_baud=int(payload.get("serial_baud", current.serial_baud)),
            output_rate_hz=float(payload.get("output_rate_hz", current.output_rate_hz)),
            log_retention_days=int(payload.get("log_retention_days", current.log_retention_days)),
            monitor_interval_hz=float(payload.get("monitor_interval_hz", current.monitor_interval_hz)),
            gdl90_enabled=bool(payload.get("gdl90_enabled", current.gdl90_enabled)),
            grpc_enabled=bool(payload.get("grpc_enabled", current.grpc_enabled)),
            alert_reference_threshold_m=float(payload.get("alert_reference_threshold_m", current.alert_reference_threshold_m)),
            alert_divergence_threshold_m=float(payload.get("alert_divergence_threshold_m", current.alert_divergence_threshold_m)),
            alert_uncertainty_threshold_m=float(payload.get("alert_uncertainty_threshold_m", current.alert_uncertainty_threshold_m)),
            web_host=current.web_host,
            web_port=int(payload.get("web_port", current.web_port)),
        )
        requires_restart = (
            updated.web_interface != current.web_interface
            or updated.web_port != current.web_port
            or updated.web_host != current.web_host
        )
        db.save_config(updated)
        telemetry.reload()
        nmea.start(updated)
        if requires_restart:
            def _restart_self() -> None:
                time.sleep(1.0)
                os._exit(0)

            threading.Thread(target=_restart_self, daemon=True).start()
        return JSONResponse({"ok": True, "config": asdict(updated), "restarting": requires_restart})

    @app.post("/api/references")
    async def save_reference(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        payload = await request.json()
        profile = ReferenceProfile(
            profile_id=payload.get("profile_id"),
            name=payload["name"],
            latitude=float(payload["latitude"]),
            longitude=float(payload["longitude"]),
            altitude_m=float(payload.get("altitude_m", 0.0)),
            notes=payload.get("notes", ""),
            is_active=bool(payload.get("is_active", False)),
        )
        profile_id = db.upsert_reference_profile(profile)
        return JSONResponse({"ok": True, "profile_id": profile_id, "profiles": [asdict(p) for p in db.list_reference_profiles()]})

    @app.post("/api/nmea/{action}")
    async def nmea_control(action: str, request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        config = db.load_config()
        if action == "start":
            config.nmea_enabled = True
            db.save_config(config)
            nmea.start(config)
        elif action == "stop":
            config.nmea_enabled = False
            db.save_config(config)
            nmea.stop()
        elif action == "restart":
            nmea.start(config)
        else:
            raise HTTPException(status_code=404)
        return JSONResponse({"ok": True, "status": nmea.status(), "config": asdict(config)})

    @app.post("/api/account/password")
    async def change_password(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        payload = await request.json()
        current_hash = db.get_admin_hash(request.session["user"])
        if not current_hash or not verify_password(payload["current_password"], current_hash):
            raise HTTPException(status_code=400, detail="Current password is incorrect")
        db.update_admin_password(request.session["user"], hash_password(payload["new_password"]))
        return JSONResponse({"ok": True})

    @app.post("/api/wifi/scan")
    async def wifi_scan(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        return JSONResponse(wifi.scan())

    @app.post("/api/wifi/radio")
    async def wifi_radio(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        payload = await request.json()
        enabled = bool(payload.get("enabled"))
        result = wifi.set_radio(enabled)
        return JSONResponse(result)

    @app.post("/api/wifi/connect")
    async def wifi_connect(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        payload = await request.json()
        result = wifi.connect(
            ssid=payload["ssid"],
            password=payload.get("password"),
            hidden=bool(payload.get("hidden", False)),
            autoconnect=bool(payload.get("autoconnect", True)),
        )
        return JSONResponse(result)

    @app.post("/api/wifi/disconnect")
    async def wifi_disconnect(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        return JSONResponse(wifi.disconnect())

    @app.post("/api/wifi/forget")
    async def wifi_forget(request: Request, _user: str = Depends(require_user)):
        assert_csrf(request)
        payload = await request.json()
        return JSONResponse(wifi.forget(payload["uuid"]))

    return app
