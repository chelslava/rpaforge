"""Optional fleet control-plane service for RPAForge (ADR-008, issue #923).

Depends on ``rpaforge-core`` (never the reverse) and stores its namespaced
``orchestrator_*`` tables in the same PostgreSQL database as the work queue.
"""

from __future__ import annotations

from rpaforge_orchestrator._version import __version__
from rpaforge_orchestrator.app import (
    OrchestratorApp,
    OrchestratorConfig,
    OrchestratorSecurityError,
    build_server,
    serve,
)
from rpaforge_orchestrator.leader import DEFAULT_LEADER_LOCK_KEY, PgAdvisoryLeader
from rpaforge_orchestrator.schedules import OrchestratorScheduleManager
from rpaforge_orchestrator.store import OrchestratorControlPlane

__all__ = [
    "DEFAULT_LEADER_LOCK_KEY",
    "OrchestratorApp",
    "OrchestratorConfig",
    "OrchestratorControlPlane",
    "OrchestratorScheduleManager",
    "OrchestratorSecurityError",
    "PgAdvisoryLeader",
    "__version__",
    "build_server",
    "serve",
]
