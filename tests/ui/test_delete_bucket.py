import asyncio
import threading
import time
from datetime import datetime, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from moto.core.models import DEFAULT_ACCOUNT_ID
from moto.s3.models import s3_backends
from test_app_grids import FakeMgmt, grid, make_app, text_of, wait_for
from test_tenants_buckets import Harness, open_buckets, open_tenants, tenant_login
from textual import events
from textual.widgets import Button, Checkbox, DataTable, Input, ProgressBar, Static

from sgbrowser.credentials import S3Credentials, TenantSession
from sgbrowser.deleter import DeleteProgress
from sgbrowser.mgmt_api import BucketUsage
from sgbrowser.ui.buckets import BucketsScreen
from sgbrowser.ui.delete_bucket import DeleteBucketScreen
from sgbrowser.ui.modals import ConfirmModal

BUCKET = "mybucket"
CALC = datetime(2026, 11, 17, 8, 30, tzinfo=timezone.utc)


def _client_error(code, op="op"):
    return ClientError({"Error": {"Code": code, "Message": f"{code} message"}}, op)


@pytest.fixture
def moto_s3():
    with mock_aws():
        client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y"
        )
        client.create_bucket(Bucket=BUCKET)
        client.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        backend = s3_backends[DEFAULT_ACCOUNT_ID]["aws"]
        for i in range(300):
            backend.put_object(BUCKET, f"obj/{i:04d}", b"x")
        yield client


class FakeS3:
    """Paged in-memory bucket. Each listing pass snapshots the remaining keys."""

    def __init__(
        self,
        n_keys=30,
        *,
        page=10,
        delay=0.0,
        error_codes=None,
        list_error_on_page=None,
        lock_error=None,
        lock_enabled=False,
    ):
        self.remaining = [f"k{i:05d}" for i in range(n_keys)]
        self.page = page
        self.delay = delay
        self.error_codes = error_codes or {}
        self.list_error_on_page = list_error_on_page
        self.lock_error = lock_error
        self.lock_enabled = lock_enabled
        self.delete_calls: list[dict] = []
        self.delete_bucket_calls = 0
        self.gate = threading.Event()  # delete_objects blocks until set
        self.gate.set()
        self._snapshot: list[str] = []
        self._lock = threading.Lock()

    def get_bucket_versioning(self, *, Bucket):
        return {"Status": "Enabled"}

    def get_object_lock_configuration(self, *, Bucket):
        if self.lock_error:
            raise _client_error(self.lock_error)
        if not self.lock_enabled:
            raise _client_error("ObjectLockConfigurationNotFoundError")
        return {
            "ObjectLockConfiguration": {
                "ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 3}},
            }
        }

    def list_object_versions(self, *, Bucket, MaxKeys=1000, KeyMarker=None, VersionIdMarker=None, Prefix=None):
        if KeyMarker is None:
            with self._lock:
                self._snapshot = list(self.remaining)
            page_no = 0
        else:
            page_no = int(KeyMarker)
        if self.list_error_on_page is not None and page_no == self.list_error_on_page:
            raise _client_error("AccessDenied", "ListObjectVersions")
        chunk = self._snapshot[page_no * self.page : (page_no + 1) * self.page]
        truncated = (page_no + 1) * self.page < len(self._snapshot)
        resp = {"Versions": [{"Key": k, "VersionId": f"v-{k}"} for k in chunk], "IsTruncated": truncated}
        if truncated:
            resp["NextKeyMarker"] = str(page_no + 1)
            resp["NextVersionIdMarker"] = "x"
        return resp

    def delete_objects(self, **kwargs):
        with self._lock:
            self.delete_calls.append(kwargs)
        self.gate.wait(5)
        if self.delay:
            time.sleep(self.delay)
        errors = []
        with self._lock:
            for o in kwargs["Delete"]["Objects"]:
                code = self.error_codes.get(o["Key"])
                if code:
                    errors.append({"Key": o["Key"], "VersionId": o["VersionId"], "Code": code, "Message": "no"})
                elif o["Key"] in self.remaining:
                    self.remaining.remove(o["Key"])
        return {"Errors": errors} if errors else {}

    def delete_bucket(self, *, Bucket):
        self.delete_bucket_calls += 1
        return {}


def session_for(client):
    return TenantSession("1", FakeMgmt(), S3Credentials("a", "b"), None, client)


def summary(screen):
    return text_of(screen.query_one("#delete-summary", Static))


def result_text(screen):
    return text_of(screen.query_one("#delete-result", Static))


def progress_status(screen):
    return text_of(screen.query_one("#progress-status", Static))


def delete_button(screen):
    return screen.query_one("#delete-button", Button)


async def open_delete(app, pilot, s3, count=300, size=3000, workers=4, verify=True):
    await pilot.pause()
    app.grid = grid(verify=verify)
    app.push_screen(DeleteBucketScreen(session_for(s3), BucketUsage(BUCKET, count, size), CALC, workers))
    await wait_for(pilot, lambda: isinstance(app.screen, DeleteBucketScreen))
    screen = app.screen
    await wait_for(pilot, lambda: "Versioning: …" not in summary(screen))
    return screen


async def start_delete(pilot, screen, name=BUCKET):
    screen.query_one("#confirm-name", Input).focus()
    await pilot.press(*name, "enter")


async def wait_done(pilot, screen, tries=250):
    await wait_for(pilot, lambda: bool(result_text(screen)), tries)


# ----------------------------------------------------------------------- summary


async def test_summary_shows_bucket_metadata(moto_s3, tmp_path):
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, moto_s3, count=300, size=3000)
        text = summary(screen)
        assert "Bucket: mybucket" in text
        assert "Objekte (ca.): 300" in text
        assert "Grösse (ca.): 3.00 KB" in text
        assert "Stand: 2026-11-17 08:30:00" in text
        assert "Versioning: Enabled" in text
        assert "Object-Lock: aus" in text
        assert "Gesperrte Objekte werden übersprungen und am Ende aufgelistet." in text


async def test_lock_config_failure_shows_unknown_and_delete_still_possible(tmp_path):
    fake = FakeS3(lock_error="AccessDenied")
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=30)
        assert "Object-Lock: ?" in summary(screen)
        assert "aus" not in summary(screen)
        assert "unbekannt" in str(screen.query_one(Checkbox).label)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert "Bucket gelöscht ✔" in result_text(screen)
        assert fake.delete_bucket_calls == 1


# ------------------------------------------------------------------ confirmation


async def test_delete_button_disabled_until_exact_name(moto_s3, tmp_path):
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, moto_s3)
        name = screen.query_one("#confirm-name", Input)
        name.focus()
        assert delete_button(screen).disabled
        await pilot.press(*"mybucke")
        assert delete_button(screen).disabled
        await pilot.press("enter")  # no match: nothing starts
        await pilot.pause()
        assert not result_text(screen) and screen.query_one("#delete-form").display
        await pilot.press("t")
        assert not delete_button(screen).disabled
        name.value = "MYBUCKET"
        await pilot.pause()
        assert delete_button(screen).disabled
        name.value = " mybucket"  # whitespace is not stripped
        await pilot.pause()
        assert delete_button(screen).disabled
        assert moto_s3.head_bucket(Bucket=BUCKET)


async def test_full_delete_shows_success(moto_s3, tmp_path):
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, moto_s3, count=100)  # usage below the real count
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert "Bucket gelöscht ✔" in result_text(screen)
        progress = text_of(screen.query_one("#progress-text", Static))
        assert "Gelöscht: 300" in progress and "Gelistet: 300" in progress
        assert "Fehler: 0" in progress and "Obj/s" in progress
        bar = screen.query_one(ProgressBar)
        assert bar.total == 100 and bar.progress == 100  # clamped, never above 100 %
        with pytest.raises(ClientError):
            moto_s3.head_bucket(Bucket=BUCKET)
        assert app.active_delete is None


async def test_indeterminate_bar_stops_when_done(moto_s3, tmp_path):
    # Usage reports 0 objects (StorageGRID computes usage with a delay): the bar starts
    # indeterminate (bouncing) and must settle at 100 % once the bucket is deleted.
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, moto_s3, count=0)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert "Bucket gelöscht ✔" in result_text(screen)
        bar = screen.query_one(ProgressBar)
        assert bar.total is not None  # no longer bouncing
        assert bar.progress == bar.total


async def test_bar_full_on_success_when_usage_overestimates(moto_s3, tmp_path):
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, moto_s3, count=1000)  # real count is 300
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert "Bucket gelöscht ✔" in result_text(screen)
        bar = screen.query_one(ProgressBar)
        assert bar.progress == bar.total


async def test_governance_checkbox_requires_second_confirm(tmp_path):
    fake = FakeS3(lock_enabled=True)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=30)
        assert "Object-Lock: an (Default GOVERNANCE 3d)" in summary(screen)
        box = screen.query_one(Checkbox)
        assert box.value is False
        box.focus()
        await pilot.press("space")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        assert "Governance-geschützte Objekte werden unwiderruflich gelöscht. Fortfahren?" in text_of(
            app.screen.query_one("#confirm-text", Static)
        )
        await pilot.press("n")
        await wait_for(pilot, lambda: app.screen is screen)
        await pilot.pause()
        assert box.value is False
        await pilot.press("space")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("y")
        await wait_for(pilot, lambda: app.screen is screen)
        await pilot.pause()
        assert box.value is True
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert fake.delete_calls
        assert all(c.get("BypassGovernanceRetention") is True for c in fake.delete_calls)


async def test_start_while_governance_confirmation_pending_is_refused(tmp_path):
    fake = FakeS3(lock_enabled=True)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=30)
        screen.query_one("#confirm-name", Input).value = BUCKET
        await pilot.pause()
        screen.query_one(Checkbox).focus()
        await pilot.pause()
        # Typeahead: check the box, move to the input and press Enter in one tick,
        # before the confirmation dialog was answered.
        for key, char in (("space", " "), ("tab", None), ("enter", None)):
            app.post_message(events.Key(key, char))
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.pause()
        await pilot.pause()
        assert screen.phase == "form"  # not started
        assert fake.delete_calls == []
        await pilot.press("n")
        await wait_for(pilot, lambda: app.screen is screen)
        await pilot.pause()
        assert screen.query_one(Checkbox).value is False
        await start_delete(pilot, screen, name="")  # name is already typed
        await wait_done(pilot, screen)
        assert fake.delete_calls
        assert not any("BypassGovernanceRetention" in c for c in fake.delete_calls)


async def test_older_progress_snapshot_is_ignored(tmp_path):
    fake = FakeS3()
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=30)
        # from a thread, like the deleter's worker threads
        await asyncio.to_thread(screen._on_progress, app, DeleteProgress(20, 20, 0, 1.0))
        await asyncio.to_thread(screen._on_progress, app, DeleteProgress(10, 10, 0, 0.5))  # late
        assert screen._progress.deleted == 20


async def test_without_governance_bypass_flag_not_sent(tmp_path):
    fake = FakeS3()
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=30)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert fake.delete_calls
        assert not any("BypassGovernanceRetention" in c for c in fake.delete_calls)


# ---------------------------------------------------------------- run / result


async def test_cancel_during_delete(tmp_path):
    fake = FakeS3(n_keys=500, page=10)
    fake.gate.clear()
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=500, workers=1)
        await start_delete(pilot, screen)
        await wait_for(pilot, lambda: bool(fake.delete_calls))
        await pilot.press("escape")  # during the run: cancel, not back
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        assert "Abbrechen?" in text_of(app.screen.query_one("#confirm-text", Static))
        await pilot.press("y")
        await wait_for(pilot, lambda: app.screen is screen)
        assert "Breche ab, laufende Batches werden fertig gestellt…" in progress_status(screen)
        await pilot.press("escape")  # still running: no second dialog, no "back"
        await pilot.pause()
        assert app.screen is screen
        fake.gate.set()
        await wait_done(pilot, screen)
        assert "abgebrochen" in result_text(screen)
        assert "Bucket gelöscht" not in result_text(screen)
        assert fake.delete_bucket_calls == 0
        assert len(fake.remaining) > 0  # bucket still has objects
        await pilot.press("escape")  # now: back
        await wait_for(pilot, lambda: not isinstance(app.screen, DeleteBucketScreen))


async def test_indeterminate_bar_stops_after_cancel(tmp_path):
    fake = FakeS3(n_keys=500, page=10)
    fake.gate.clear()
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=0, workers=1)
        await start_delete(pilot, screen)
        await wait_for(pilot, lambda: bool(fake.delete_calls))
        assert screen.query_one(ProgressBar).total is None  # bouncing while it runs
        await pilot.press("escape")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("y")
        await wait_for(pilot, lambda: app.screen is screen)
        fake.gate.set()
        await wait_done(pilot, screen)
        assert "abgebrochen" in result_text(screen)
        bar = screen.query_one(ProgressBar)
        assert bar.total is not None  # stopped bouncing
        assert bar.progress < bar.total  # not shown as complete


async def test_cancel_declined_keeps_running(tmp_path):
    fake = FakeS3(n_keys=60, page=10, delay=0.05)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=60, workers=1)
        await start_delete(pilot, screen)
        await wait_for(pilot, lambda: bool(fake.delete_calls))
        await pilot.press("c")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("n")
        await wait_for(pilot, lambda: app.screen is screen)
        await wait_done(pilot, screen)
        assert "Bucket gelöscht ✔" in result_text(screen)


async def test_skipped_objects_listed(tmp_path):
    fake = FakeS3(n_keys=30, error_codes={"k00003": "AccessDenied", "k00017": "AccessDenied"})
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=30)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert "2 übersprungen" in result_text(screen)
        assert "Bucket gelöscht ✔" not in result_text(screen)
        table = screen.query_one("#skipped-table", DataTable)
        rows = sorted([str(c) for c in table.get_row_at(i)] for i in range(table.row_count))
        assert rows == [
            ["k00003", "v-k00003", "AccessDenied"],
            ["k00017", "v-k00017", "AccessDenied"],
        ]
        assert fake.delete_bucket_calls == 0
        assert "Erneut ausführen" not in result_text(screen)


async def test_skipped_table_capped_at_1000(tmp_path):
    fake = FakeS3(n_keys=1005, page=1000, error_codes={f"k{i:05d}": "AccessDenied" for i in range(1005)})
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=1005)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert screen.query_one("#skipped-table", DataTable).row_count == 1000
        assert "… und 5 weitere" in text_of(screen.query_one("#skipped-more", Static))


async def test_transient_errors_suggest_rerun(tmp_path):
    fake = FakeS3(n_keys=30, error_codes={"k00004": "SlowDown"})
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=30)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        assert "Erneut ausführen kann die restlichen Objekte löschen" in result_text(screen)


async def test_listing_error_shows_code_and_counts(tmp_path):
    fake = FakeS3(n_keys=50, page=10, list_error_on_page=3)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=50)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        text = result_text(screen)
        assert "AccessDenied" in text
        assert "Bucket gelöscht ✔" not in text
        assert "Gelöscht: " in text and "Gelistet: " in text
        assert app.active_delete is None
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(app.screen, DeleteBucketScreen))


async def test_escape_before_start_goes_back(moto_s3, tmp_path):
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        await open_delete(app, pilot, moto_s3)
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(app.screen, DeleteBucketScreen))
        assert moto_s3.head_bucket(Bucket=BUCKET)


# --------------------------------------------------------------------- app quit


async def test_quit_during_delete_asks_cancels_then_exits(tmp_path):
    fake = FakeS3(n_keys=500, page=10)
    fake.gate.clear()
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=500, workers=1)
        await start_delete(pilot, screen)
        await wait_for(pilot, lambda: bool(fake.delete_calls))
        await pilot.press("ctrl+q")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        assert "Löschen läuft — abbrechen und beenden?" in text_of(
            app.screen.query_one("#confirm-text", Static)
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: app.screen is screen)
        assert "Breche ab" in progress_status(screen)
        await pilot.pause()
        assert app.is_running  # waits for the in-flight batch
        fake.gate.set()
        for _ in range(200):
            if not app.is_running:
                break
            await asyncio.sleep(0.02)
    assert not app.is_running
    assert app.active_delete is None  # the worker finished before the exit
    assert fake.delete_bucket_calls == 0
    assert len(fake.remaining) > 0


async def test_quit_declined_keeps_running(tmp_path):
    fake = FakeS3(n_keys=60, page=10, delay=0.05)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=60, workers=1)
        await start_delete(pilot, screen)
        await wait_for(pilot, lambda: bool(fake.delete_calls))
        await pilot.press("ctrl+q")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("n")
        await wait_for(pilot, lambda: app.screen is screen)
        await wait_done(pilot, screen)
        assert "Bucket gelöscht ✔" in result_text(screen)
        assert app.is_running


# --------------------------------------------------------- from the bucket list


async def test_x_opens_delete_screen_and_reloads_after(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)  # "finance": reports (12), logs (5)
        await pilot.press("down")
        await pilot.press("x")
        await pilot.pause()
        await pilot.press(*"tuser", "enter", *"secret", "enter")
        await wait_for(pilot, lambda: isinstance(h.app.screen, DeleteBucketScreen))
        screen = h.app.screen
        assert "Bucket: logs" in summary(screen)
        assert "Objekte (ca.): 5" in summary(screen)
        assert "Stand: 2026-11-17 08:30:00" in summary(screen)
        await wait_for(pilot, lambda: "Object-Lock: ?" in summary(screen))  # fake S3 client
        calls = len(h.grid_fake.usage_calls)
        await pilot.press("escape")
        await wait_for(pilot, lambda: isinstance(h.app.screen, BucketsScreen))
        await wait_for(pilot, lambda: len(h.grid_fake.usage_calls) == calls + 1)  # reloaded
        assert "1" in h.app.tenant_sessions  # the session stays open


async def test_skipped_markup_keys_listed_raw(tmp_path):
    fake = FakeS3(n_keys=0)
    fake.remaining = ["x[/b]", "[red]a[/red]-keep", "plain"]
    fake.error_codes = {"x[/b]": "AccessDenied", "[red]a[/red]-keep": "AccessDenied"}
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=3)
        await start_delete(pilot, screen)
        await wait_done(pilot, screen)
        await pilot.pause()
        assert app.is_running
        table = screen.query_one("#skipped-table", DataTable)
        rows = sorted([str(c) for c in table.get_row_at(i)] for i in range(table.row_count))
        assert rows == [
            ["[red]a[/red]-keep", "v-[red]a[/red]-keep", "AccessDenied"],
            ["x[/b]", "v-x[/b]", "AccessDenied"],
        ]


async def test_tls_warning_shown_on_delete_screen(tmp_path):
    fake = FakeS3(n_keys=0)
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        screen = await open_delete(app, pilot, fake, count=0, verify=False)
        warning = screen.query_one("#tls-warning", Static)
        assert "TLS-Prüfung deaktiviert" in text_of(warning)
        assert warning.display


def test_network_errors_count_as_transient():
    from botocore.exceptions import (
        ConnectionClosedError,
        ConnectTimeoutError,
        EndpointConnectionError,
        ReadTimeoutError,
    )

    from sgbrowser.deleter import _error_code
    from sgbrowser.ui.delete_bucket import TRANSIENT_CODES

    for exc in (
        EndpointConnectionError(endpoint_url="https://s3"),
        ReadTimeoutError(endpoint_url="https://s3"),
        ConnectionClosedError(endpoint_url="https://s3"),
        ConnectTimeoutError(endpoint_url="https://s3"),
    ):
        # A failed DeleteObjects batch is recorded under the exception's class name.
        assert _error_code(exc)[0] in TRANSIENT_CODES, type(exc).__name__
