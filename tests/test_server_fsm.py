import json
import sys
import urllib.request
import pytest

from service_fsm import (
    CouncilServiceFSM,
    CouncilServiceState,
    InvalidServiceTransitionError,
)
from server import CouncilServiceSupervisor


def test_council_service_fsm_valid_and_invalid_transitions():
    fsm = CouncilServiceFSM("chatters-council")
    assert fsm.current_state == CouncilServiceState.STOPPED

    fsm.transition_to(CouncilServiceState.INITIALIZING)
    fsm.transition_to(CouncilServiceState.RUNNING)
    fsm.transition_to(CouncilServiceState.DEGRADED)
    fsm.transition_to(CouncilServiceState.INITIALIZING)
    fsm.transition_to(CouncilServiceState.RUNNING)
    fsm.transition_to(CouncilServiceState.STOPPING)
    fsm.transition_to(CouncilServiceState.STOPPED)

    with pytest.raises(InvalidServiceTransitionError):
        fsm.transition_to(CouncilServiceState.RUNNING)


def test_council_supervisor_local_health_endpoint():
    sup = CouncilServiceSupervisor(
        command=[sys.executable, "-c", "import time; time.sleep(0.1)"],
        health_host="127.0.0.1",
        health_port=18082,
    )
    port = sup.start_health_server()
    try:
        sup.fsm.transition_to(CouncilServiceState.INITIALIZING)
        sup.fsm.transition_to(CouncilServiceState.RUNNING)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["service"] == "chatters-council"
            assert data["state"] == "RUNNING"
    finally:
        sup.stop_health_server()
