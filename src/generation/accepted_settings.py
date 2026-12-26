"""Leave out request settings a model refuses, instead of failing the question.

Models and gateways differ in which settings they accept, and few publish a list.
Their own error replies name the setting, so Sauron learns from those.
"""
import logging
import re

from src.config import settings

logger = logging.getLogger(__name__)

# These only tune an answer. Anything an administrator chose explicitly, such as
# a thinking level, is not listed: refusing that is an error they need to see.
OPTIONAL = ("seed", "temperature")
# For calls where turning thinking on or off is a hint rather than a choice.
THINKING_HINT = OPTIONAL + ("chat_template_kwargs",)

_REFUSAL_WORDING = re.compile(r"unsupported|not support|unrecogni[sz]ed|unknown|unexpected|not permitted"
                              r"|not allowed|require", re.IGNORECASE)

# What each model refused, by (base URL, model), kept until restart. Entries are
# (setting, value): a model can refuse one temperature and accept another.
_refused: dict[tuple[str, str], frozenset] = {}


class AcceptedSettings:
    """One request's settings, less those the model is known to refuse.

    Send ``payload``. If the reply is an error, call ``leave_out``: when it returns
    True, ``payload`` has changed and is worth sending again. Call ``remember``
    once a request succeeds, so later ones go straight through.
    """

    def __init__(self, payload: dict, *, model: str, base_url: str | None = None, optional=OPTIONAL):
        self._key = ((base_url or settings.vllm_base_url).rstrip("/"), model)
        self._optional = optional
        self._learned = frozenset()
        self.payload = self._adapted(payload, _refused.get(self._key, frozenset()))

    def _adapted(self, payload: dict, refused) -> dict:
        out = dict(payload)
        for name, value in refused:
            if name == "max_tokens":
                # Renamed, never dropped: an answer must not run on without a limit.
                if name in out:
                    out["max_completion_tokens"] = out.pop(name)
            elif name in self._optional and name in out and repr(out[name]) == value:
                del out[name]
        return out

    def leave_out(self, status: int, body: str) -> bool:
        if status not in (400, 422):
            return False
        found = {(name, repr(self.payload[name])) for name in self._optional
                 if name in self.payload and re.search(rf"\b{name}\b", body)}
        # "max_tokens is too large" is a real problem to report, not a refused name.
        if "max_tokens" in self.payload and re.search(r"\bmax_tokens\b", body) and _REFUSAL_WORDING.search(body):
            found.add(("max_tokens", None))
        if not found:
            return False
        logger.warning("Model %s doesn't accept %s; asking again without it",
                       self._key[1], ", ".join(sorted(name for name, _ in found)))
        self._learned |= found
        self.payload = self._adapted(self.payload, found)
        return True

    def remember(self) -> None:
        if self._learned:
            _refused[self._key] = _refused.get(self._key, frozenset()) | self._learned


def left_out(model: str, base_url: str) -> list[str]:
    """Names of the settings Sauron leaves out of ordinary requests to this model."""
    names = {name for name, _ in _refused.get((base_url.rstrip("/"), model), ())}
    return sorted(names.intersection(OPTIONAL))
