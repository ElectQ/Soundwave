import json

import pytest
from click.testing import CliRunner

from soundwave import api
from soundwave.core.config import Settings
from soundwave.run import cli
from soundwave.storage.json_store import JsonStore


def _tweet(tid: str = "1") -> dict:
    return {
        "id": tid,
        "content": "hello",
        "published_at": "2026-07-12 20:00:00+00:00",
        "collected_at": "2026-07-12 22:08:00+00:00",
    }


def _write(data_dir, dir_name, crawled_at, tweets, meta=None, filename="1.json"):
    day = data_dir / dir_name
    day.mkdir(parents=True, exist_ok=True)
    payload = {
        "date": dir_name,
        "list_id": "1",
        "list_name": "sec_list",
        "count": len(tweets),
        "tweets": tweets,
    }
    if crawled_at is not None:
        payload["crawled_at"] = crawled_at
    if meta:
        payload.update(meta)
    (day / filename).write_text(json.dumps(payload))


def _meta(collect_date, end, hours=30, start=None, failed_lists=None):
    from datetime import datetime, timedelta

    end_dt = datetime.fromisoformat(end)
    start_dt = (
        datetime.fromisoformat(start)
        if start
        else end_dt - timedelta(hours=hours)
    )
    return {
        "collect_date": collect_date,
        "started_at": end,
        "window_start": start_dt.isoformat(),
        "window_end": end,
        "window_hours": hours,
        "failed_lists": failed_lists or [],
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    bundle_dir = tmp_path / "bundles"
    data_dir.mkdir()
    bundle_dir.mkdir()
    settings = Settings(output_dir=str(data_dir), bundle_dir=str(bundle_dir))

    class _Config:
        def load_settings(self):
            return settings

    monkeypatch.setattr(api, "ConfigManager", _Config)
    return data_dir, bundle_dir


@pytest.mark.parametrize(
    "end, expected_date",
    [
        ("2026-07-12T15:59:59+00:00", "2026-07-12"),
        ("2026-07-12T16:00:00+00:00", "2026-07-13"),
        ("2026-07-12T22:09:09+00:00", "2026-07-13"),
        ("2026-09-07T16:24:43+00:00", "2026-09-08"),
    ],
)
def test_rebuild_uses_beijing_date_across_utc_midnight(env, end, expected_date):
    data_dir, bundle_dir = env
    utc_date = end[:10]
    meta = _meta(expected_date, end)
    _write(data_dir, utc_date, end, [_tweet()], meta=meta)

    built = api.build_bundles(window_hours=24)

    assert [b["date"] for b in built] == [expected_date]
    target = bundle_dir / f"{expected_date}.json"
    assert target.exists()
    if expected_date != utc_date:
        assert not (bundle_dir / f"{utc_date}.json").exists()
    bundle = json.loads(target.read_text())
    assert bundle["collect_date"] == expected_date
    assert bundle["collect_window"] == {
        "start": meta["window_start"],
        "end": meta["window_end"],
        "hours": meta["window_hours"],
    }
    assert (bundle_dir / "index.json").exists()


def test_rebuild_preserves_failed_lists_and_exact_window(env):
    data_dir, bundle_dir = env
    end = "2026-07-12T09:00:00+00:00"
    meta = _meta("2026-07-12", end, hours=30, failed_lists=["backup_list"])
    _write(data_dir, "2026-07-12", end, [_tweet()], meta=meta)

    built = api.build_bundles()

    assert len(built) == 1
    bundle = json.loads((bundle_dir / "2026-07-12.json").read_text())
    assert bundle["stats"]["failed_lists"] == ["backup_list"]
    assert bundle["collect_window"]["start"] == meta["window_start"]


def test_legacy_archive_without_metadata_is_refused(env, capsys):
    data_dir, bundle_dir = env
    _write(data_dir, "2026-07-12", "2026-07-12T22:09:09+00:00", [_tweet()])

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    out = capsys.readouterr().out
    assert "missing crawl metadata" in out
    assert "refusing to build" in out


def test_partially_missing_metadata_refuses_whole_day(env, capsys):
    data_dir, bundle_dir = env
    end = "2026-07-12T09:00:00+00:00"
    _write(data_dir, "2026-07-12", end, [_tweet("1")], meta=_meta("2026-07-12", end), filename="1.json")
    _write(data_dir, "2026-07-12", end, [_tweet("2")], meta=None, filename="2.json")

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    assert "missing crawl metadata" in capsys.readouterr().out


def test_inconsistent_metadata_within_day_is_refused(env, capsys):
    data_dir, bundle_dir = env
    end = "2026-07-12T09:00:00+00:00"
    _write(data_dir, "2026-07-12", end, [_tweet("1")], meta=_meta("2026-07-12", end), filename="1.json")
    _write(data_dir, "2026-07-12", end, [_tweet("2")], meta=_meta("2026-07-12", "2026-07-12T10:00:00+00:00"), filename="2.json")

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    assert "inconsistent crawl metadata" in capsys.readouterr().out


def test_invalid_metadata_is_refused(env, capsys):
    data_dir, bundle_dir = env
    end = "2026-07-12T09:00:00+00:00"
    meta = _meta("2026-07-12", end)
    meta["window_hours"] = 24  # start + 24h != end
    _write(data_dir, "2026-07-12", end, [_tweet()], meta=meta)

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    assert "invalid crawl metadata" in capsys.readouterr().out


def test_existing_correct_bundle_is_not_overwritten(env, capsys):
    data_dir, bundle_dir = env
    end = "2026-07-12T22:09:09+00:00"
    _write(data_dir, "2026-07-12", end, [_tweet()], meta=_meta("2026-07-13", end))

    original = {
        "schema_version": 1,
        "source_id": "twitter_security_list",
        "collect_date": "2026-07-13",
        "collect_window": {
            "start": "2026-07-11T16:08:01+00:00",
            "end": "2026-07-12T22:08:01+00:00",
            "hours": 30,
        },
        "producer": {"name": "soundwave"},
        "stats": {"total": 1, "by_list": {"sec_list": 1}, "failed_lists": []},
        "items": [],
    }
    target = bundle_dir / "2026-07-13.json"
    target.write_text(json.dumps(original, indent=2))
    before = target.read_text()

    built = api.build_bundles()

    assert built == []
    assert target.read_text() == before
    assert not (bundle_dir / "2026-07-12.json").exists()
    assert "refusing to overwrite" in capsys.readouterr().out


def test_same_beijing_date_from_two_utc_dirs_refused_as_conflict(env, capsys):
    data_dir, bundle_dir = env
    _write(
        data_dir,
        "2026-12-03",
        "2026-12-03T21:02:12+00:00",
        [_tweet("1")],
        meta=_meta("2026-12-04", "2026-12-03T21:02:12+00:00"),
    )
    _write(
        data_dir,
        "2026-12-04",
        "2026-12-04T10:41:59+00:00",
        [_tweet("2")],
        meta=_meta("2026-12-04", "2026-12-04T10:41:59+00:00"),
    )

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    out = capsys.readouterr().out
    assert "Beijing date 2026-12-04 conflict" in out
    assert "data/2026-12-03" in out and "data/2026-12-04" in out


def test_cli_date_refusal_returns_nonzero(env, capsys):
    data_dir, bundle_dir = env
    _write(data_dir, "2026-07-12", "2026-07-12T22:09:09+00:00", [_tweet()])

    result = CliRunner().invoke(cli, ["build-bundle", "--date", "2026-07-12"])

    assert result.exit_code != 0
    assert "No bundle built from data/2026-07-12" in result.output
    assert "refused" in result.output


def test_json_store_saves_crawl_metadata(tmp_path):
    store = JsonStore(str(tmp_path))
    meta = _meta("2026-07-13", "2026-07-12T22:09:09+00:00", hours=30, failed_lists=["x"])
    path = store.save([], "1", "sec_list", crawl_meta=meta)

    payload = json.loads(path.read_text())
    for key in ("collect_date", "started_at", "window_start", "window_end", "window_hours", "failed_lists"):
        assert payload[key] == meta[key]
