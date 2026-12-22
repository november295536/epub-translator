"""Model providers. Callers use the LLMBackend protocol only; the backend of a
project comes from backend_for(its provider)."""

from __future__ import annotations

from src.llm.base import (  # noqa: F401
    EFFORT_LEVELS, KNOWN_LEVELS, AuthError, BackendUnavailableError, CallTimeoutError, CancelledError, Capabilities, Image, LLMBackend, LLMError, LLMRequest,
    LLMResponse, Message, ModelInfo, RateLimitError, RefusalError,
    TransientError, Usage,
)
from src.llm.claude_sdk import ClaudeSDK
from src.llm.copilot_sdk import CopilotSDK

# The providers, by the name stored in a project (project.json `backend`), in
# the order they are offered
BACKENDS = {CopilotSDK.name: CopilotSDK, ClaudeSDK.name: ClaudeSDK}
# The provider of new projects
DEFAULT_PROVIDER = CopilotSDK.name
# Names stored before 2.5.0, when a provider was called by its program
OLD_NAMES = {'claude-cli': 'claude', 'copilot-cli': 'copilot', 'copilot-sdk': 'copilot'}


def provider_name(name):
    """The provider `name` means: an old stored name is mapped to today's,
    anything else is returned as it is."""
    return OLD_NAMES.get(name, name) if isinstance(name, str) else name


def provider_label(name: str) -> str:
    """The provider's name as shown to the user (an unknown one as it is)."""
    return BACKENDS[name]().label if name in BACKENDS else name


def default_backend() -> LLMBackend:
    """The backend of a project that names none: Claude, the only one when
    projects had no such field (tests replace this)."""
    return ClaudeSDK()


def backend_for(name: str | None) -> LLMBackend:
    """The backend of the provider `name`; None: default_backend(). An
    unknown name raises ValueError."""
    if name is None:
        return default_backend()
    if name not in BACKENDS:
        raise ValueError(f'unknown provider: {name!r}')
    return BACKENDS[name]()
