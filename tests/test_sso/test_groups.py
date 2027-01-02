"""Which groups a sign-in names, how they are shown, and what they give."""
from types import SimpleNamespace

import pytest

from src.sso import groups

NETWORK = "CN=Network Team,OU=Groups,DC=example,DC=org"
MICROSOFT = "3f2a91c4-0000-4000-8000-1b7e55d0a001"


def row(value, gives=(), panel=False):
    return SimpleNamespace(value=value, gives=list(gives), panel=panel)


@pytest.mark.parametrize("fields, name, expected", [
    ({"groups": ["/network", "/field"]}, "groups", ["/network", "/field"]),
    ({"memberOf": NETWORK}, "memberOf", [NETWORK]),  # one text, with commas of its own
    ({"groups": [7, "a", None, "", "  ", "a", True]}, "groups", ["7", "a"]),
    ({"groups": [{"name": "network"}, {"value": "field"}, {"display": "x"}]}, "groups", ["network", "field"]),
    ({"realm_access": {"roles": ["reader"]}}, "realm_access.roles", ["reader"]),
    ({"resource_access": {"my.app": {"roles": ["reader"]}}}, "resource_access.my.app.roles", ["reader"]),
    ({"https://example.org/claims/groups": ["a"]}, "https://example.org/claims/groups", ["a"]),
    ({"a.b": ["exact"], "a": {"b": ["nested"]}}, "a.b", ["exact"]),
    ({"groups": [" a "]}, "groups", [" a "]),  # the whole value counts, as it came
])
def test_groups_in_every_form(fields, name, expected):
    found = groups.groups_in(fields, name)
    assert (found.groups, found.state) == (expected, "ok")


@pytest.mark.parametrize("fields, name", [({"sub": "p-1"}, "groups"), ({"groups": None}, "groups"), ({"a": "text"}, "a.b"), ({"groups": ["x"]}, "")])
def test_a_missing_field(fields, name):
    assert groups.groups_in(fields, name) == groups.Found([], "missing")


def test_an_empty_list_isnt_missing():
    assert groups.groups_in({"groups": []}, "groups") == groups.Found([], "ok")


@pytest.mark.parametrize("fields", [
    {"_claim_names": {"groups": "src1"}, "_claim_sources": {"src1": {"endpoint": "https://graph.example.org"}}},
    {"hasgroups": True}, {"hasgroups": "true"},
])
def test_too_many_groups_to_send(fields):
    assert groups.groups_in({"sub": "p-1", **fields}, "groups") == groups.Found([], "too_many")
    # Another field that did arrive still counts.
    assert groups.groups_in({"roles": ["reader"], **fields}, "roles") == groups.Found(["reader"], "ok")


def test_every_field_is_shown_and_the_likely_one_marked():
    shown = groups.fields_of({"sub": "p-1", "email": "dana@example.org", "email_verified": True, "exp": 1, "iat": 1, "nonce": "n", "groups": ["/network", "/field"],
                              "realm_access": {"roles": ["reader"]}, "empty": [], "address": {"country": "X"}})
    assert [(f.name, f.values) for f in shown] == [
        ("groups", ["/network", "/field"]), ("realm_access.roles", ["reader"]), ("address.country", ["X"]), ("email", ["dana@example.org"]),
        ("email_verified", ["true"]), ("empty", []), ("sub", ["p-1"])]
    assert [f.name for f in shown if f.suggested] == ["groups"]


@pytest.mark.parametrize("fields, name", [
    ({"memberOf": [NETWORK], "email": "a@example.org"}, "memberOf"), ({"roles": ["a"]}, "roles"), ({"groups": ["a"], "roles": ["b"]}, "groups"),
    ({"http://schemas.example.org/claims/Group": ["a"]}, "http://schemas.example.org/claims/Group"), ({"isMemberOf": "a"}, "isMemberOf"),
    ({"realm_access": {"roles": ["a"]}}, "realm_access.roles"), ({"company_groups": ["a"]}, "company_groups"),
])
def test_the_suggested_field(fields, name):
    assert [f.name for f in groups.fields_of(fields) if f.suggested] == [name]


def test_nothing_is_suggested_without_a_likely_field():
    assert not any(f.suggested for f in groups.fields_of({"amr": ["pwd"], "scope": "openid", "aud": ["a"], "groups": [], "hasgroups": True}))


@pytest.mark.parametrize("value, short", [
    ("/network", "/network"), ("network", "network"), (r"EXAMPLE\Network", "Network"), (NETWORK, "Network Team"), (r"CN=Field\, East,OU=Groups", "Field, East"),
    ("cn=ops,dc=example", "ops"), ("OU=Field,DC=example", "Field"), (MICROSOFT, MICROSOFT), ("a=b", "a=b"), ("CN=", "CN="), ("network@example.org", "network@example.org"),
])
def test_the_short_name(value, short):
    assert groups.short(value) == short


@pytest.mark.parametrize("value, expected", [
    ("/network", "network"), ("Network", "network"), (r"EXAMPLE\Network", "network"), ("CN=network,OU=Groups", "network"), ("/it/network", "network"),
    ("Field Service", "field_service"), ("field-service", "field_service"), ("ALL", None), ("/all", None), ("net", None), (MICROSOFT, None), ("", None),
])
def test_suggestions(value, expected):
    assert groups.suggestion(value, ["network", "field_service", "ALL", "all"]) == expected


def test_no_suggestion_if_two_fit():
    assert groups.suggestion("/NETWORK", ["network", "Network"]) is None
    assert groups.suggestion("Network", ["network", "Network"]) == "Network"  # the very same spelling


def test_only_the_mapping_gives_rights():
    rows = [row("/network", ["network"]), row("/field-service", ["network", "field"]), row("/admins", panel=True), row("/odd", ["ALL", "odd", "@everyone"]), row("/wiki")]
    assert groups.gives(rows, ["/field-service"]) == groups.Rights(["network", "field"], False)
    assert groups.gives(rows, ["/field-service", "/network"]) == groups.Rights(["network", "field"], False)
    assert groups.gives(rows, ["/admins"]) == groups.Rights([], True)
    assert groups.gives(rows, ["/odd"]) == groups.Rights(["odd"], False)
    # The same name as in Sauron, another spelling, or a group that leads nowhere.
    assert groups.gives(rows, ["network", "/Network", "/wiki", "ALL"]) == groups.Rights([], False)
    assert groups.gives([], ["/network"]) == groups.Rights([], False)
