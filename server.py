#!/usr/bin/env python3
"""
Self-hosted owner-system supervisor for chatters_council.

Runs main.py as a supervised service on the owner's machine with:
- Explicit CouncilServiceFSM lifecycle transitions
- Bounded exponential backoff auto-restart on transient crashes
- Clean SIGINT / SIGTERM shutdown
- Optional localhost-only /health HTTP endpoint (127.0.0.1)
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

import config
from service_fsm import CouncilServiceFSM, CouncilServiceState

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("chatters_council.server")


def _parse_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


class CouncilServiceSupervisor:
    """Supervises main.py on the owner's host with an explicit FSM and local health probe."""

    def __init__(
        self,
        command: Optional[list[str]] = None,
        health_host: str = "127.0.0.1",
        health_port: int = 8082,
        base_backoff: float = 2.0,
        max_backoff: float = 60.0,
        stable_uptime_seconds: float = 60.0,
        max_consecutive_failures: int = 10,
    ):
        self.command = command or [sys.executable, str(BASE_DIR / "main.py")]
        self.health_host = health_host
        self.health_port = health_port
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self.stable_uptime_seconds = stable_uptime_seconds
        self.max_consecutive_failures = max_consecutive_failures

        self.fsm = CouncilServiceFSM("chatters-council")
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._started_at: Optional[float] = None
        self._restarts: int = 0
        self._consecutive_failures: int = 0
        self._httpd: Optional[HTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None

    def snapshot(self) -> dict:
        with self._lock:
            uptime = round(time.monotonic() - self._started_at, 1) if self._started_at else 0.0
            pid = self._proc.pid if (self._proc and self._proc.poll() is None) else None
            return {
                "service": "chatters-council",
                "state": self.fsm.current_state.value,
                "execution_mode": getattr(config, "EXECUTION_MODE", "paper"),
                "pid": pid,
                "restarts": self._restarts,
                "consecutive_failures": self._consecutive_failures,
                "uptime_seconds": uptime,
            }

    def start_health_server(self) -> Optional[int]:
        if self.health_port <= 0:
            return None
        supervisor = self

        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path not in ("/health", "/"):
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(supervisor.snapshot()).encode("utf-8")
                healthy = supervisor.fsm.current_state in (
                    CouncilServiceState.INITIALIZING,
                    CouncilServiceState.RUNNING,
                )
                self.send_response(200 if healthy else 503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        self._httpd = HTTPServer((self.health_host, self.health_port), HealthHandler)
        bound_port = self._httpd.server_address[1]
        self._http_thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="council-health",
            daemon=True,
        )
        self._http_thread.start()
        logger.info("Local health endpoint listening on http://%s:%d/health", self.health_host, bound_port)
        return bound_port

    def stop_health_server(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def request_stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            if self.fsm.current_state not in (
                CouncilServiceState.STOPPING,
                CouncilServiceState.STOPPED,
            ):
                try:
                    self.fsm.transition_to(CouncilServiceState.STOPPING, "shutdown requested")
                except Exception:
                    pass
            proc = self._proc
        if proc and proc.poll() is None:
            proc.terminate()

    def run(self) -> int:
        if not config.get_active_agents():
            self.fsm.transition_to(CouncilServiceState.FAILED, "no bot tokens configured")
            logger.error("No council bot tokens configured in .env; refusing to start.")
            return 1

        self.start_health_server()
        try:
            while not self._stop_event.is_set():
                with self._lock:
                    self.fsm.transition_to(CouncilServiceState.INITIALIZING, "launching council worker")
                    self._proc = subprocess.Popen(self.command, cwd=str(BASE_DIR))
                    self._started_at = time.monotonic()
                    self.fsm.transition_to(CouncilServiceState.RUNNING, f"pid={self._proc.pid}")
                logger.info("Started chatters-council worker (pid=%s)", self._proc.pid)

                rc = self._proc.wait()
                run_duration = time.monotonic() - (self._started_at or time.monotonic())

                if self._stop_event.is_set():
                    break

                if run_duration >= self.stable_uptime_seconds:
                    self._consecutive_failures = 0
                else:
                    self._consecutive_failures += 1

                self._restarts += 1
                if self._consecutive_failures >= self.max_consecutive_failures:
                    with self._lock:
                        self.fsm.transition_to(CouncilServiceState.FAILED, f"exit={rc} crash loop")
                    logger.error(
                        "Council worker exited with code %s %d times in a row; halting supervisor.",
                        rc,
                        self._consecutive_failures,
                    )
                    return 1

                delay = min(
                    self.max_backoff,
                    self.base_backoff * (2 ** max(0, self._consecutive_failures - 1)),
                )
                with self._lock:
                    self.fsm.transition_to(CouncilServiceState.DEGRADED, f"exit={rc}")
                logger.warning(
                    "Council worker exited (code=%s after %.1fs). Restarting in %.1fs.",
                    rc,
                    run_duration,
                    delay,
                )
                if self._stop_event.wait(delay):
                    break

            with self._lock:
                if self.fsm.current_state != CouncilServiceState.STOPPED:
                    if self.fsm.current_state != CouncilServiceState.STOPPING:
                        self.fsm.transition_to(CouncilServiceState.STOPPING, "exiting")
                    self.fsm.transition_to(CouncilServiceState.STOPPED, "clean shutdown")
            return 0
        finally:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self.stop_health_server()


def main() -> int:
    health_host = os.getenv("COUNCIL_HEALTH_HOST", "127.0.0.1").strip() or "127.0.0.1"
    health_port = _parse_int("COUNCIL_HEALTH_PORT", 8082, minimum=0)
    supervisor = CouncilServiceSupervisor(health_host=health_host, health_port=health_port)

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; stopping chatters-council service.", signum)
        supervisor.request_stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    return supervisor.run()


if __name__ == "__main__":
    sys.exit(main())
