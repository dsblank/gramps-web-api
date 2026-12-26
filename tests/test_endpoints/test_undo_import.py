"""Tests for undoing an import through the transaction history."""

import sys
from unittest.mock import patch

import pytest

from gramps_webapi.auth.const import ROLE_OWNER

from .. import ExampleDbBase
from . import test_importers
from .util import fetch_header

HISTORY = "/api/transactions/history/"
KINDS = "people families events places citations sources repositories media notes tags"

GEDCOM = """0 HEAD
1 SOUR T
1 GEDC
2 VERS {version}
{form}0 @I1@ INDI
1 NAME Ann /Lee/
1 BIRT
2 DATE 1 JAN 1900
2 PLAC Leeds
0 @I2@ INDI
1 NAME Bob /Lee/
0 @F1@ FAM
1 HUSB @I2@
1 CHIL @I1@
0 TRLR
"""
FILES = {
    "ged": GEDCOM.format(version="5.5.1", form="2 FORM LINEAGE-LINKED\n1 CHAR UTF-8\n"),
    "ged7": GEDCOM.format(version="7.0", form=""),
    "csv": "Person,Surname,Given,Birth date,Birth place\n[I1],Lee,Ann,1900,Leeds\n",
    "vcf": "BEGIN:VCARD\nVERSION:3.0\nN:Lee;Ann;;;\nFN:Ann Lee\nBDAY:19000101\nEND:VCARD\n",
}


@pytest.fixture(name="client")
def fixture_client():
    """A client for a new, empty tree."""
    empty = test_importers.TestImportersExtensionFile
    empty.setUpClass()
    yield empty.client, fetch_header(empty.client, role=ROLE_OWNER)
    empty.tearDownClass()


def snapshot(client, headers):
    """Return every object in the tree, without the time of its last change."""
    result = {}
    for kind in KINDS.split():
        res = client.get(f"/api/{kind}/", headers=headers)
        assert res.status_code == 200
        # putting an edited object back counts as a change, so its time is new
        result[kind] = {
            obj["handle"]: {k: v for k, v in obj.items() if k != "change"}
            for obj in res.json
        }
    return result


def do_import(client, headers, extension, data):
    """Import a file and return the transaction's history entry."""
    res = client.post(f"/api/importers/{extension}/file", data=data, headers=headers)
    assert res.status_code == 201, res.data
    return client.get(f"{HISTORY}?sort=-id", headers=headers).json[0]


def undo(client, headers, transaction):
    """Undo a transaction."""
    return client.post(f"{HISTORY}{transaction['id']}/undo", headers=headers)


@pytest.mark.parametrize("name", FILES)
def test_undo_import(client, name):
    """Undoing an import leaves the tree as it was, for every format."""
    http, headers = client
    do_import(http, headers, "ged", FILES["ged"])
    before = snapshot(http, headers)
    transaction = do_import(http, headers, name.rstrip("7"), FILES[name])
    assert snapshot(http, headers) != before
    handles = [change["obj_handle"] for change in transaction["changes"]]
    assert handles and len(handles) == len(set(handles))
    url = f"{HISTORY}{transaction['id']}/undo"
    assert http.get(url, headers=headers).json["can_undo_without_force"]
    assert undo(http, headers, transaction).status_code == 200
    assert snapshot(http, headers) == before


def test_undo_import_example(client):
    """Undo and redo the example tree, on top of another import."""
    http, headers = client
    do_import(http, headers, "ged", FILES["ged"])
    before = snapshot(http, headers)
    with open(ExampleDbBase().path, "rb") as file:
        transaction = do_import(http, headers, "gramps", file.read())
    after = snapshot(http, headers)
    assert len(after["people"]) > 2000
    assert undo(http, headers, transaction).status_code == 200
    assert snapshot(http, headers) == before
    undone = http.get(f"{HISTORY}?sort=-id", headers=headers).json[0]
    assert undo(http, headers, undone).status_code == 200
    redone = snapshot(http, headers)
    assert {k: set(v) for k, v in redone.items()} == {
        k: set(v) for k, v in after.items()
    }


def test_edit_after_import_is_a_conflict(client):
    """A record edited since the import is reported, and kept without force."""
    http, headers = client
    transaction = do_import(http, headers, "ged", FILES["ged"])
    person = http.get("/api/people/", headers=headers).json[0]
    person["private"] = True
    res = http.put(
        f"/api/people/{person['handle']}",
        json={"_class": "Person", **person},
        headers=headers,
    )
    assert res.status_code == 200
    before = snapshot(http, headers)
    check = http.get(f"{HISTORY}{transaction['id']}/undo", headers=headers).json
    assert [c["handle"] for c in check["conflicts"]] == [person["handle"]]
    assert undo(http, headers, transaction).status_code == 400
    assert snapshot(http, headers) == before


def test_failed_import_leaves_nothing(client):
    """An import that fails partway changes neither the tree nor the history."""
    http, headers = client
    with open(ExampleDbBase().path, "rb") as file:
        data = file.read()
    before = snapshot(http, headers)
    count = len(http.get(HISTORY, headers=headers).json)
    # Gramps loads its plugins as top-level modules, on first use
    url = "/api/importers/gramps/file"
    assert http.post(f"{url}?dry_run=1", data=data, headers=headers).status_code == 200
    parser = sys.modules["importxml"].GrampsParser
    # the task dry-runs the file first, so only the real import may fail
    original = parser.fix_families
    calls = []

    def fail(self):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("fail")
        return original(self)

    with patch.object(parser, "fix_families", fail):
        try:
            res = http.post(url, data=data, headers=headers)
            assert res.status_code >= 400
        except RuntimeError:
            pass
    assert len(calls) == 2
    assert snapshot(http, headers) == before
    assert len(http.get(HISTORY, headers=headers).json) == count
    # and the next import still works
    transaction = do_import(http, headers, "ged", FILES["ged"])
    assert transaction["changes"]
