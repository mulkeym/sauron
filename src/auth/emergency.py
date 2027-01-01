"""The one account with a password, for the case that no sign-in service can be reached.

On the server, this brings it back or gives it a new password:

    python -m src.auth.emergency on
    python -m src.auth.emergency password
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from src.config import ONLY_CHOSEN, Settings, settings

logger = logging.getLogger(__name__)
SETTINGS = Path("data/settings.json")
SHORTEST, LONGEST = 30, 900  # seconds to wait after too many wrong passwords
FORGOTTEN = 3600  # seconds after which mistakes no longer count
REMEMBERED = 1000  # addresses


@dataclass(frozen=True)
class Checked:
    ok: bool
    wait: int  # seconds until the next try counts
    looked: bool = field(default=True, compare=False)  # False if it was too early, so the password wasn't even compared


@dataclass
class Mistakes:
    number: int
    last: float
    until: float


mistakes: dict[str, Mistakes] = {}


def forget() -> None:
    mistakes.clear()


def _same(typed: str, right: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(typed.encode()).digest(), hashlib.sha256(right.encode()).digest())


def check(name: str, password: str, where: str) -> Checked:
    """``where`` is the address somebody comes from. Others don't have to wait for their mistakes."""
    now, before = monotonic(), mistakes.get(where)
    if before and now < before.until:
        return Checked(False, math.ceil(before.until - now), looked=False)
    right = _same(name, settings.admin_username) & _same(password, settings.admin_password)
    if right and settings.admin_password and settings.emergency_account:
        mistakes.pop(where, None)
        return Checked(True, 0)
    number = before.number + 1 if before and now - before.last < FORGOTTEN else 1
    wait = min(LONGEST, SHORTEST * 2 ** min(20, number - settings.wrong_passwords)) if number >= settings.wrong_passwords else 0
    mistakes.pop(where, None)
    while len(mistakes) >= REMEMBERED:
        mistakes.pop(next(iter(mistakes)))
    mistakes[where] = Mistakes(number, now, now + wait)
    return Checked(False, wait)


def built_in_password() -> bool:
    """Whether the password is the one that everybody can read in Sauron's code."""
    return settings.admin_password == Settings.model_fields["admin_password"].default


def _from_environment() -> bool:
    from dotenv import dotenv_values
    given = {**dotenv_values(".env"), **os.environ}
    return any(name.lower() == "admin_password" and (value or "").strip() for name, value in given.items())


def first_password(store) -> str | None:
    """A new installation without a password gets one. It is in the log this one time."""
    if not store.new_installation or not built_in_password() or _from_environment():
        return None
    from src.admin.settings_catalog import apply_live, persist_settings, prepare_update
    values = prepare_update({"admin_password": secrets.token_urlsafe(15)})
    persist_settings(values)
    apply_live(values)
    logger.warning("This is a new installation. Sign in to the control panel as %s with the password %s and change it under Settings, Single sign-on. "
                   "It isn't shown again.", settings.admin_username, settings.admin_password)
    return settings.admin_password


def _change_file(**values) -> None:
    try:
        saved = json.loads(SETTINGS.read_text())
        if not isinstance(saved, dict):
            raise ValueError
    except FileNotFoundError:
        saved = {ONLY_CHOSEN: True}
    except (OSError, ValueError):
        sys.exit(f"{SETTINGS} can't be read, so nothing was changed.")
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".settings-", dir=SETTINGS.parent)
    with os.fdopen(handle, "w") as file:
        json.dump(saved | values, file, indent=2)
    if os.geteuid() == 0:  # Sauron itself doesn't run as root and has to be able to read it.
        owner = SETTINGS.parent.stat()
        os.chown(temporary, owner.st_uid, owner.st_gid)
    os.replace(temporary, SETTINGS)


def main(arguments: list[str]) -> None:
    if arguments == ["on"]:
        _change_file(emergency_account=True)
        print("The emergency account is on again, with its password as before. Restart Sauron now.")
    elif arguments == ["password"]:
        made = secrets.token_urlsafe(15)
        _change_file(emergency_account=True, admin_password=made)
        print(f"The emergency account is on. Its new password is {made}\nRestart Sauron now.")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
