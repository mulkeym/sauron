"""The emergency account: its password, the wait after wrong ones, and the way back in."""
import json
import logging
from pathlib import Path

import pytest

from src.auth import emergency
from src.config import settings
from src.db.metadata import MetadataStore


@pytest.fixture(autouse=True)
def account(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_password", "right horse")
    monkeypatch.setattr(settings, "emergency_account", True)
    monkeypatch.setattr(settings, "wrong_passwords", 5)
    emergency.forget()
    clock = type("Clock", (), {"now": 1000.0})()
    monkeypatch.setattr(emergency, "monotonic", lambda: clock.now)
    return clock


def check(password="right horse", name="admin", where="10.0.0.1"):
    return emergency.check(name, password, where)


def test_right_and_wrong():
    assert check() == emergency.Checked(True, 0)
    for name, password in (("admin", "wrong"), ("root", "right horse"), ("admin", ""), ("", ""), ("Admin", "right horse")):
        assert not check(password, name).ok


def test_a_blank_password_never_fits(monkeypatch):
    monkeypatch.setattr(settings, "admin_password", "")
    assert not check("").ok


def test_letters_of_any_language(monkeypatch):
    monkeypatch.setattr(settings, "admin_password", "pässwörd-日本")
    assert check("pässwörd-日本").ok and not check("pässwörd").ok


def test_waiting_after_wrong_passwords(account):
    assert [check("x").wait for _ in range(5)] == [0, 0, 0, 0, 30]
    assert check() == emergency.Checked(False, 30)  # also with the right one
    account.now += 10
    assert check().wait == 20
    account.now += 20
    assert check("x").wait == 60
    waits = []
    for _ in range(6):
        account.now += 100_000 / 100
        waits.append(check("x").wait)
    assert waits == [120, 240, 480, 900, 900, 900]
    assert check(where="10.0.0.2").ok
    account.now += 900
    assert check().ok
    assert [check("x").wait for _ in range(5)] == [0, 0, 0, 0, 30]


def test_the_number_can_be_changed(monkeypatch):
    monkeypatch.setattr(settings, "wrong_passwords", 2)
    assert [check("x").wait for _ in range(2)] == [0, 30]


def test_old_mistakes_are_forgotten(account):
    for _ in range(4):
        check("x")
    account.now += 3601
    assert [check("x").wait for _ in range(4)] == [0] * 4


def test_only_so_many_addresses_are_remembered():
    for number in range(3000):
        check("x", where=f"10.0.{number // 256}.{number % 256}")
    assert len(emergency.mistakes) <= 1000


def test_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "emergency_account", False)
    assert not check().ok


def test_the_built_in_password_is_known(monkeypatch):
    assert not emergency.built_in_password()
    monkeypatch.setattr(settings, "admin_password", "password123")
    assert emergency.built_in_password()


# The first start

async def started(tmp_path, name="meta.db"):
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/{name}")
    await store.init()
    await store.engine.dispose()
    return store


@pytest.mark.asyncio
async def test_a_new_installation_gets_a_password_of_its_own(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(settings, "admin_password", "password123")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    store = await started(tmp_path)
    assert store.new_installation
    with caplog.at_level(logging.WARNING):
        made = emergency.first_password(store)
    assert len(made) >= 16 and settings.admin_password == made and caplog.text.count(made) == 1
    assert json.loads(Path("data/settings.json").read_text())["admin_password"] == made
    again = await started(tmp_path)
    assert not again.new_installation and emergency.first_password(again) is None and settings.admin_password == made


@pytest.mark.asyncio
@pytest.mark.parametrize("variable", ["ADMIN_PASSWORD", "admin_password"])
async def test_a_password_from_the_environment_is_kept(tmp_path, monkeypatch, variable):
    monkeypatch.setattr(settings, "admin_password", "from-outside")
    monkeypatch.setenv(variable, "from-outside")
    assert emergency.first_password(await started(tmp_path)) is None and settings.admin_password == "from-outside"


@pytest.mark.asyncio
async def test_an_existing_installation_keeps_its_password(tmp_path, monkeypatch):
    await started(tmp_path)
    monkeypatch.setattr(settings, "admin_password", "password123")
    assert emergency.first_password(await started(tmp_path)) is None and settings.admin_password == "password123"


def test_a_blank_variable_counts_as_none(monkeypatch):
    from src.config import Settings
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    monkeypatch.setenv("ADMIN_USERNAME", " ")
    made = Settings()
    assert (made.admin_username, made.admin_password) == ("admin", "password123")


# The command on the server

def test_the_command_brings_it_back(monkeypatch, capsys):
    Path("data").mkdir()
    Path("data/settings.json").write_text(json.dumps({"emergency_account": False, "admin_password": "old", "chunk_size": 999}))
    emergency.main(["on"])
    saved = json.loads(Path("data/settings.json").read_text())
    assert (saved["emergency_account"], saved["admin_password"], saved["chunk_size"]) == (True, "old", 999)
    said = capsys.readouterr().out
    assert "Restart Sauron" in said and "old" not in said
    emergency.main(["password"])
    saved = json.loads(Path("data/settings.json").read_text())
    said = capsys.readouterr().out
    assert len(saved["admin_password"]) >= 16 and said.count(saved["admin_password"]) == 1 and saved["emergency_account"] is True
    with pytest.raises(SystemExit):
        emergency.main(["something"])


def test_the_command_without_saved_settings(capsys):
    emergency.main(["password"])
    assert len(json.loads(Path("data/settings.json").read_text())["admin_password"]) >= 16


def test_the_command_leaves_a_broken_file_alone():
    Path("data").mkdir()
    Path("data/settings.json").write_text("{broken")
    with pytest.raises(SystemExit):
        emergency.main(["on"])
    assert Path("data/settings.json").read_text() == "{broken"
