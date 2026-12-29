"""Errors the web layer knows how to turn into a customer-safe reply."""

from __future__ import annotations


class LLMError(RuntimeError):
    """The model could not produce a usable answer."""


class LLMUnavailable(LLMError):
    """Credentials, deployment, or connectivity prevent any call from working."""


class LLMCallFailed(LLMError):
    """One call failed (timeout, rate limit, server error). Retrying may work."""


class LLMOutputInvalid(LLMError):
    """The model answered, but not in the required structure."""


class PipelineTimeout(LLMError):
    """The whole quote ran past its deadline."""


class RatingError(ValueError):
    """The product cannot be priced for this applicant."""


class SessionBusy(RuntimeError):
    """Another request is already changing this chat."""


class StoreUnavailable(RuntimeError):
    """The session store cannot be reached."""
