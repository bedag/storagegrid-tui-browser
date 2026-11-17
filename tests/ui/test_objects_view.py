from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from test_app_grids import FakeMgmt, make_app, text_of, wait_for
from textual.widgets import DataTable, Static

from sgbrowser.credentials import S3Credentials, TenantSession
from sgbrowser.ui.modals import ChoiceModal, ConfirmModal, TextPromptModal
from sgbrowser.ui.objects_view import ObjectsScreen

BUCKET = "test-bucket"


class _MotoRetentionShim:
    """moto 5 does not implement GetObjectRetention; emulate it from HeadObject
    (same approach as tests/test_objects.py)."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    def get_object_retention(self, **kw):
        head = self._client.head_object(**kw)
        if "ObjectLockMode" not in head:
            raise ClientError(
                {"Error": {"Code": "NoSuchObjectLockConfiguration", "Message": "none"}},
                "GetObjectRetention",
            )
        return {
            "Retention": {
                "Mode": head["ObjectLockMode"],
                "RetainUntilDate": head["ObjectLockRetainUntilDate"],
            }
        }


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y"
        )
        client.create_bucket(Bucket=BUCKET)
        client.put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        yield client


def session_for(client):
    return TenantSession("1", FakeMgmt(), S3Credentials("a", "b"), None, client)


def table_rows(screen):
    t = screen.query_one(DataTable)
    return [list(t.get_row_at(i)) for i in range(t.row_count)]


def status(screen):
    return text_of(screen.query_one("#objects-status", Static))


async def open_screen(app, pilot, client, bucket=BUCKET):
    await pilot.pause()
    app.push_screen(ObjectsScreen(session_for(client), bucket))
    await wait_for(pilot, lambda: isinstance(app.screen, ObjectsScreen))
    screen = app.screen
    await wait_for(pilot, lambda: bool(screen._entries))
    return screen


def put(s3, key, body=b"x", bucket=BUCKET):
    return s3.put_object(Bucket=bucket, Key=key, Body=body)


def versions(s3, prefix=""):
    resp = s3.list_object_versions(Bucket=BUCKET, Prefix=prefix)
    return resp.get("Versions", []) + resp.get("DeleteMarkers", [])


async def test_shows_folders_then_rows(s3, tmp_path):
    for k in ["a.txt", "logs/x", "z/y", "b.txt"]:
        put(s3, k, b"hello")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        rows = table_rows(screen)
        assert [r[0] for r in rows] == ["📁 logs/", "📁 z/", "a.txt", "b.txt"]
        assert rows[2][2] == "●"
        assert rows[2][4] == "5 B"
        assert len(rows[2][1]) == 12
        assert "Bucket: test-bucket" in status(screen)
        assert "Object-Lock: aus" in status(screen)
        assert "Seite 1" in status(screen)


async def test_enter_folder_and_backspace(s3, tmp_path):
    for k in ["top.txt", "logs/2026/a", "logs/b"]:
        put(s3, k)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        await pilot.press("enter")  # cursor on the "logs/" folder
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["📁 2026/", "b"])
        assert "Präfix: /logs/ " in status(screen)
        await pilot.press("enter")
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["a"])
        assert "Präfix: /logs/2026/" in status(screen)
        await pilot.press("backspace")
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["📁 2026/", "b"])
        await pilot.press("backspace")
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["📁 logs/", "top.txt"])
        assert "Präfix: / " in status(screen)


async def test_pagedown_pageup_roundtrip(s3, tmp_path):
    for i in range(250):
        put(s3, f"k{i:03d}")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        first = table_rows(screen)[0][0]
        assert len(table_rows(screen)) == 100

        async def settled(n):
            await wait_for(pilot, lambda: f"Seite {n}" in status(screen) and "Lade" not in status(screen))

        await pilot.press("pagedown")
        await settled(2)
        assert table_rows(screen)[0][0] == "k100"
        await pilot.press("pagedown")
        await settled(3)
        assert len(table_rows(screen)) == 50
        await pilot.press("pagedown")  # no next page: stays
        await pilot.pause()
        assert "Seite 3" in status(screen)
        await pilot.press("pageup")
        await settled(2)
        await pilot.press("pageup")
        await settled(1)
        assert table_rows(screen)[0][0] == first == "k000"
        assert len(table_rows(screen)) == 100


async def test_jump_to_prefix(s3, tmp_path):
    for k in ["a", "deep/er/file1", "deep/er/file2"]:
        put(s3, k)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        await pilot.press("g")
        await wait_for(pilot, lambda: isinstance(app.screen, TextPromptModal))
        await pilot.press(*"deep/er/", "enter")
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["file1", "file2"])
        assert "Präfix: /deep/er/" in status(screen)


async def test_lock_columns_filled_when_bucket_locked(s3, tmp_path):
    s3.create_bucket(Bucket="locked", ObjectLockEnabledForBucket=True)
    s3.put_object_lock_configuration(
        Bucket="locked",
        ObjectLockConfiguration={
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 3}},
        },
    )
    until = datetime.now(timezone.utc) + timedelta(days=2)
    s3.put_object(
        Bucket="locked", Key="held", Body=b"x", ObjectLockMode="COMPLIANCE",
        ObjectLockRetainUntilDate=until, ObjectLockLegalHoldStatus="ON",
    )  # fmt: skip
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, _MotoRetentionShim(s3), "locked")
        await wait_for(pilot, lambda: table_rows(screen)[0][6] == "COMPLIANCE")
        row = table_rows(screen)[0]
        assert row[7] == until.astimezone().strftime("%Y-%m-%d %H:%M")
        assert row[8] == "ON"
        assert "Object-Lock: an (Default GOVERNANCE 3d)" in status(screen)


async def test_delete_single_version_requires_confirm(s3, tmp_path):
    put(s3, "doc", b"v1")
    put(s3, "doc", b"v2")
    assert len(versions(s3)) == 2
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        assert len(table_rows(screen)) == 2
        await pilot.press("x")
        await wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal))
        await pilot.press("v")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        confirm_text = text_of(app.screen.query_one("#confirm-text", Static))
        assert "doc" in confirm_text and "1 Version" in confirm_text
        await pilot.press("n")
        await wait_for(pilot, lambda: app.screen is screen)
        await pilot.pause()
        assert len(versions(s3)) == 2
        await pilot.press("x", "v")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("y")
        await wait_for(pilot, lambda: len(versions(s3)) == 1)
        await wait_for(pilot, lambda: len(table_rows(screen)) == 1)


async def test_delete_all_versions_of_key(s3, tmp_path):
    put(s3, "doc", b"v1")
    put(s3, "doc", b"v2")
    put(s3, "doc2", b"other")  # shares the prefix "doc" but is another key
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        await pilot.press("x", "a")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        assert "2 Version" in text_of(app.screen.query_one("#confirm-text", Static))
        await pilot.press("y")
        await wait_for(pilot, lambda: [v["Key"] for v in versions(s3)] == ["doc2"])
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["doc2"])


async def test_delete_on_folder_does_nothing(s3, tmp_path):
    put(s3, "dir/a")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        await pilot.press("x")
        await pilot.pause()
        assert app.screen is screen


async def test_list_error_notifies_and_does_not_crash(tmp_path):
    class Broken:
        def get_object_lock_configuration(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "m"}}, "x")

        def list_object_versions(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "m"}}, "x")

    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(ObjectsScreen(session_for(Broken()), BUCKET))
        await wait_for(pilot, lambda: any("AccessDenied" in n.message for n in app._notifications))
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(app.screen, ObjectsScreen))
