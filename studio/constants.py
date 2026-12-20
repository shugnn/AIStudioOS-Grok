"""Exit codes, enums, and other contract constants."""

STUDIO_VERSION = "0.7.0-p17"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUTH_DENIED = 2
EXIT_EMERGENCY_STOP = 3
EXIT_USAGE = 4
EXIT_CONFIG = 5
EXIT_NOT_RUNNING = 6
EXIT_LOCKED = 7

# Product-scheduler bounded retry: 3 retries after the first failure (4 attempts total).
MAX_RETRIES = 3
MAX_ATTEMPTS = MAX_RETRIES + 1

WHITELIST_ACTIONS = ("acknowledge", "resume")

PHASE_STARTED = "started"
PHASE_COMPLETED = "completed"
PHASE_REJECTED_STOP = "rejected_stop"
PHASE_SKIPPED_IDEMPOTENT = "skipped_idempotent"
PHASE_CYCLE_STARTED = "cycle_started"
PHASE_CYCLE_COMPLETED = "cycle_completed"
PHASE_RECOVERED = "recovered"
PHASE_RETRY = "retry"
PHASE_FAILED = "failed"
PHASE_LOCK_REJECTED = "lock_rejected"
PHASE_HALTED = "halted"
PHASE_HOST_STALL = "host_stall"

VALID_PHASES = (
    PHASE_STARTED,
    PHASE_COMPLETED,
    PHASE_REJECTED_STOP,
    PHASE_SKIPPED_IDEMPOTENT,
    PHASE_CYCLE_STARTED,
    PHASE_CYCLE_COMPLETED,
    PHASE_RECOVERED,
    PHASE_RETRY,
    PHASE_FAILED,
    PHASE_LOCK_REJECTED,
    PHASE_HALTED,
    PHASE_HOST_STALL,
)

SOURCE_PRODUCT_SCHEDULER = "product-scheduler"
SOURCE_CLI = "cli"

# P24 registration: "http" (urllib worker) and "routed" (per-task worker_backend).
BACKEND_KINDS = ("script", "null", "llm", "http", "routed")
ROLES = ("manager", "worker", "verifier")

BUILTIN_TASK_ID = "builtin-hash-fixture"
