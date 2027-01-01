"""
Explicit Finite State Machine (FSM) governing the self-hosted chatters_council supervisor.
"""

from __future__ import annotations

from enum import Enum
from typing import Dict, Set


class InvalidServiceTransitionError(Exception):
    """Raised when an invalid service lifecycle state transition is attempted."""


class CouncilServiceState(Enum):
    STOPPED = "STOPPED"
    INITIALIZING = "INITIALIZING"
    RUNNING = "RUNNING"
    DEGRADED = "DEGRADED"
    STOPPING = "STOPPING"
    FAILED = "FAILED"


class CouncilServiceFSM:
    """Typed FSM managing the chatters_council owner-hosted daemon lifecycle."""

    _VALID_TRANSITIONS: Dict[CouncilServiceState, Set[CouncilServiceState]] = {
        CouncilServiceState.STOPPED: {
            CouncilServiceState.INITIALIZING,
            CouncilServiceState.FAILED,
        },
        CouncilServiceState.INITIALIZING: {
            CouncilServiceState.RUNNING,
            CouncilServiceState.DEGRADED,
            CouncilServiceState.STOPPING,
            CouncilServiceState.FAILED,
        },
        CouncilServiceState.RUNNING: {
            CouncilServiceState.DEGRADED,
            CouncilServiceState.STOPPING,
            CouncilServiceState.FAILED,
        },
        CouncilServiceState.DEGRADED: {
            CouncilServiceState.INITIALIZING,
            CouncilServiceState.STOPPING,
            CouncilServiceState.FAILED,
        },
        CouncilServiceState.STOPPING: {
            CouncilServiceState.STOPPED,
            CouncilServiceState.FAILED,
        },
        CouncilServiceState.FAILED: {
            CouncilServiceState.STOPPED,
            CouncilServiceState.INITIALIZING,
        },
    }

    def __init__(self, service_name: str = "chatters-council"):
        self.service_name = service_name
        self._state = CouncilServiceState.STOPPED

    @property
    def current_state(self) -> CouncilServiceState:
        return self._state

    def transition_to(self, new_state: CouncilServiceState, reason: str = "") -> None:
        if new_state == self._state:
            return
        allowed = self._VALID_TRANSITIONS.get(self._state, set())
        if new_state not in allowed:
            raise InvalidServiceTransitionError(
                f"Service [{self.service_name}] illegal transition from {self._state.value} to {new_state.value} ({reason})"
            )
        self._state = new_state
