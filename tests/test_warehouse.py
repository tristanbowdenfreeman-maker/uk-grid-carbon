from datetime import date, datetime

from grid_carbon import pipeline
from grid_carbon.warehouse import connect, run_scripts


def make(tmp_path):
    conn = connect(tmp_path / "t.duckdb")
    run_scripts(conn)
    return conn


def test_scripts_are_rerunnable_and_build_dimensions(tmp_path):
    conn = make(tmp_path)
    run_scripts(conn)
    assert conn.execute("SELECT COUNT(*) FROM dim.region").fetchone()[0] == 18
    assert conn.execute("SELECT COUNT(*) FROM dim.fuel").fetchone()[0] == 10


def test_uk_time_macros_follow_british_summer_time(tmp_path):
    conn = make(tmp_path)
    key, half_hour = conn.execute(
        "SELECT etl.uk_date_key(TIMESTAMP '2024-03-31 23:30:00'), etl.uk_half_hour(TIMESTAMP '2024-03-31 23:30:00')"
    ).fetchone()
    assert (key, half_hour) == (20240401, 1)


def test_settled_windows_are_not_fetched_again_but_early_ones_are(tmp_path):
    conn = make(tmp_path)
    now = datetime(2026, 10, 20, 12)
    old = next(w for w in pipeline.windows_to_fetch(conn, now) if w.source == "national")
    # downloaded a week after it ended: final
    conn.execute("INSERT INTO stg.api_raw VALUES (?, ?, ?, 1, ?, NULL)", [old.source, old.start, old.end, datetime(2026, 10, 19)])
    assert old not in pipeline.windows_to_fetch(conn, now)
    # downloaded the day it ended: not settled, so fetched again
    conn.execute("UPDATE stg.api_raw SET fetched_at = ?", [datetime.combine(old.end, datetime.min.time())])
    assert old in pipeline.windows_to_fetch(conn, now)


class FlakyDownloader:
    """Fails the first window with a 410 and writes an empty file for the rest."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.calls = 0

    def fetch(self, window):
        import requests

        self.calls += 1
        if self.calls == 1:
            raise requests.HTTPError("410 Client Error: Gone")
        path = self.tmp_path / f"{window.source}-{window.start}.json"
        path.write_text("{}")
        return path


def test_a_failed_window_is_skipped_and_fetched_again_next_run(tmp_path):
    conn = make(tmp_path)
    downloader = FlakyDownloader(tmp_path)
    first = pipeline.windows_to_fetch(conn)[0]
    assert pipeline.fetch(conn, downloader, limit=3) == 2
    assert conn.execute("SELECT COUNT(*) FROM stg.api_raw").fetchone()[0] == 2
    assert first in pipeline.windows_to_fetch(conn)


def test_fetch_fails_when_every_window_fails(tmp_path):
    import pytest

    conn = make(tmp_path)
    downloader = FlakyDownloader(tmp_path)
    with pytest.raises(RuntimeError):
        pipeline.fetch(conn, downloader, limit=1)
