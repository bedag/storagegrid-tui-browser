from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from test_app_grids import FakeMgmt, grid, make_app, text_of, wait_for
from textual.widgets import DataTable, Static
from textual.widgets._data_table import default_cell_formatter

from sgbrowser.credentials import S3Credentials, TenantSession
from sgbrowser.deleter import DeleteResult, SkippedObject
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
    return [[str(c) for c in t.get_row_at(i)] for i in range(t.row_count)]


def status(screen):
    return text_of(screen.query_one("#objects-status", Static))


async def open_screen(app, pilot, client, bucket=BUCKET):
    await pilot.pause()
    if app.grid is None:
        app.grid = grid()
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
    latest_id = next(v["VersionId"] for v in versions(s3) if v["IsLatest"])
    older_id = next(v["VersionId"] for v in versions(s3) if not v["IsLatest"])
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
        assert latest_id in confirm_text
        await pilot.press("n")
        await wait_for(pilot, lambda: app.screen is screen)
        await pilot.pause()
        assert len(versions(s3)) == 2
        await pilot.press("x", "v")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("y")
        await wait_for(pilot, lambda: len(versions(s3)) == 1)
        assert versions(s3)[0]["VersionId"] == older_id  # the selected latest one is gone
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
        app.grid = grid()
        app.push_screen(ObjectsScreen(session_for(Broken()), BUCKET))
        await wait_for(pilot, lambda: any("AccessDenied" in n.message for n in app._notifications))
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(app.screen, ObjectsScreen))


async def test_confirm_enter_means_no_and_choice_escape_cancels(s3, tmp_path):
    put(s3, "doc")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        await pilot.press("x")
        await wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal))
        await pilot.press("escape")
        await wait_for(pilot, lambda: app.screen is screen)
        await pilot.press("x", "v")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.screen is screen)
        await pilot.pause()
        assert len(versions(s3)) == 1


async def test_lock_config_failure_shows_unknown(s3, tmp_path):
    put(s3, "doc")

    class NoLockConfig:
        def __init__(self, client):
            self._client = client

        def __getattr__(self, name):
            return getattr(self._client, name)

        def get_object_lock_configuration(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "m"}}, "x")

    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, NoLockConfig(s3))
        assert "Object-Lock: ?" in status(screen)
        assert any("AccessDenied" in n.message for n in app._notifications)
        await pilot.press("x", "v")  # fetch of per-row lock info failed too (moto: no retention)
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        assert "Sperrstatus unbekannt" in text_of(app.screen.query_one("#confirm-text", Static))


async def test_cursor_resets_after_page_change(s3, tmp_path):
    for i in range(150):
        put(s3, f"k{i:03d}")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        await pilot.press("down", "down", "down")
        assert screen.query_one(DataTable).cursor_row == 3
        await pilot.press("pagedown")
        await wait_for(pilot, lambda: "Seite 2" in status(screen) and "Lade" not in status(screen))
        assert screen.query_one(DataTable).cursor_row == 0


# -- external text is never markup (keys like "x[/b]" must not crash or change) ------

# Sorted. Listing uses Delimiter "/", so keys containing "/" appear as folders here.
MARKUP_KEYS = ["[bold]b", "[red]a-keep", "z"]


async def test_markup_like_keys_shown_raw(s3, tmp_path):
    for k in MARKUP_KEYS + ["[red]d[/x"]:
        put(s3, k)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        assert [r[0] for r in table_rows(screen)] == ["📁 [red]d[/"] + MARKUP_KEYS
        # What is drawn, not just what is stored: plain str cells would be parsed as markup.
        t = screen.query_one(DataTable)
        drawn = [default_cell_formatter(t.get_row_at(i)[0]).plain for i in range(t.row_count)]
        assert drawn == ["📁 [red]d[/"] + MARKUP_KEYS
        await pilot.pause()
        assert app.is_running


async def test_confirm_dialog_shows_raw_markup_key(s3, tmp_path):
    for k in MARKUP_KEYS:
        put(s3, k)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        await pilot.press("down", "x")  # cursor on "[red]a-keep"
        await wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal))
        title = text_of(app.screen.query_one("#choice-title", Static))
        assert title == "Löschen: [red]a-keep"
        assert "[v] Nur diese Version" in [text_of(w) for w in app.screen.query(Static)]
        await pilot.press("v")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        confirm_text = text_of(app.screen.query_one("#confirm-text", Static))
        assert "\nKey: [red]a-keep\n" in confirm_text
        await pilot.press("y")
        await wait_for(pilot, lambda: [v["Key"] for v in versions(s3)] == ["[bold]b", "z"])
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["[bold]b", "z"])
        assert app.is_running


async def test_confirm_dialog_with_closing_tag_key_does_not_crash(s3, tmp_path):
    put(s3, "x[/b]")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        assert [r[0] for r in table_rows(screen)] == ["📁 x[/"]
        await pilot.press("enter")  # into the "folder" x[/
        await wait_for(pilot, lambda: [r[0] for r in table_rows(screen)] == ["b]"])
        await pilot.press("x")
        await wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal))
        assert text_of(app.screen.query_one("#choice-title", Static)) == "Löschen: x[/b]"
        await pilot.press("v")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        assert "\nKey: x[/b]\n" in text_of(app.screen.query_one("#confirm-text", Static))
        await pilot.pause()
        assert app.is_running


async def test_skipped_markup_keys_notify_without_crash(s3, tmp_path):
    put(s3, "doc")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        skipped = [SkippedObject(k, "v1", "AccessDenied", "m[/i]") for k in ["x[/b]", "[red]a"]]
        screen._deleted(DeleteResult(0, skipped, False, False, None))
        screen._notify_error("Löschen fehlgeschlagen: x[/b]")
        for _ in range(5):
            await pilot.pause()
        assert app.is_running
        mine = [n for n in app._notifications if "x[/b]" in n.message]
        assert len(mine) == 2
        # Toast.render() parses the message as markup unless markup=False: "x[/b]" raises.
        assert all(not n.markup for n in mine)


# -- TLS warning (spec 7.1) ----------------------------------------------------------


async def test_tls_warning_shown_on_objects_screen(s3, tmp_path):
    put(s3, "doc")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        app.grid = grid(verify=False)
        screen = await open_screen(app, pilot, s3)
        warning = screen.query_one("#tls-warning", Static)
        assert "TLS-Prüfung deaktiviert" in text_of(warning)
        assert warning.display


async def test_no_tls_warning_on_objects_screen_when_verifying(s3, tmp_path):
    put(s3, "doc")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        assert not screen.query_one("#tls-warning", Static).display


async def test_status_lock_text_without_retention_period(s3, tmp_path):
    from sgbrowser.objects import BucketLockConfig

    put(s3, "doc")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_screen(app, pilot, s3)
        screen._lock_cfg = BucketLockConfig(True, "GOVERNANCE", None, None)
        screen._update_status(screen._state)
        assert "Object-Lock: an (Default GOVERNANCE) |" in status(screen)
        assert "None" not in status(screen)
        screen._lock_cfg = BucketLockConfig(True, "COMPLIANCE", None, 2)
        screen._update_status(screen._state)
        assert "Object-Lock: an (Default COMPLIANCE 2y) |" in status(screen)
