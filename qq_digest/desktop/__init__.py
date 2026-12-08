"""Desktop runtime support shared by the Python sidecar and Electron supervisor."""

from .diagnostics import (
    RetryCancelledError,
    RetryExhaustedError,
    RetryPolicy,
    configure_rotating_logger,
    redact_data,
    redact_text,
)
from .napcat import (
    NapCatAPIError,
    NapCatConfigWriter,
    NapCatError,
    NapCatLaunchPlan,
    NapCatLoginAdapter,
    NapCatLoginSnapshot,
    NapCatWebUIClient,
    generate_napcat_secret,
)
from .napcat_supervisor import (
    NapCatProcessError,
    NapCatSupervisor,
    WindowsJobProcess,
    clean_normal_qq_environment,
)
from .paths import (
    DesktopPathError,
    DesktopPaths,
    MigrationResult,
    migrate_legacy_layout,
)

__all__ = [
    "DesktopPathError",
    "DesktopPaths",
    "MigrationResult",
    "NapCatAPIError",
    "NapCatConfigWriter",
    "NapCatError",
    "NapCatLaunchPlan",
    "NapCatLoginAdapter",
    "NapCatLoginSnapshot",
    "NapCatProcessError",
    "NapCatSupervisor",
    "NapCatWebUIClient",
    "RetryCancelledError",
    "RetryExhaustedError",
    "RetryPolicy",
    "WindowsJobProcess",
    "clean_normal_qq_environment",
    "configure_rotating_logger",
    "generate_napcat_secret",
    "migrate_legacy_layout",
    "redact_data",
    "redact_text",
]
