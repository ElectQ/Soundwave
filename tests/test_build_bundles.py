import json

import pytest

from soundwave import api
from soundwave.core.config import Settings


def _tweet(tid: str = "1") -> dict:
    return {
        "id": tid,
        "content": "hello",
        "published_at": "2026-07-12 20:00:00+00:00",
        "collected_at": "2026-07-12 22:08:00+00:00",
    }


def _write(data_dir, dir_name, crawled_at, tweets, filename="1.json"):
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
    (day / filename).write_text(json.dumps(payload))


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
    "crawled_at, expected_date",
    [
        ("2026-07-12T15:59:59+00:00", "2026-07-12"),
        ("2026-07-12T16:00:00+00:00", "2026-07-13"),
        ("2026-07-12T22:09:09+00:00", "2026-07-13"),
        ("2026-09-07T16:24:43+00:00", "2026-09-08"),
    ],
)
def test_beijing_date_crosses_utc_midnight(env, capsys, crawled_at, expected_date):
    data_dir, bundle_dir = env
    utc_date = crawled_at[:10]
    _write(data_dir, utc_date, crawled_at, [_tweet()])

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    out = capsys.readouterr().out
    assert f"{expected_date}.json" in out
    if expected_date != utc_date:
        assert f"{utc_date}.json" not in out


def test_new_bundle_refuses_guessed_window(env, capsys):
    data_dir, bundle_dir = env
    _write(data_dir, "2026-07-11", "2026-07-11T09:00:00+00:00", [_tweet()])

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    out = capsys.readouterr().out
    assert "cannot prove collect_window" in out
    assert "refusing to write a guessed window" in out


def test_missing_crawled_at_refuses_to_guess(env, capsys):
    data_dir, bundle_dir = env
    _write(data_dir, "2026-07-12", None, [_tweet()])

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    out = capsys.readouterr().out
    assert "missing crawled_at" in out
    assert "refusing to guess" in out


def test_missing_crawled_at_in_one_file_refuses_whole_day(env, capsys):
    data_dir, bundle_dir = env
    _write(data_dir, "2026-07-12", "2026-07-12T22:09:09+00:00", [_tweet("1")], "1.json")
    _write(data_dir, "2026-07-12", None, [_tweet("2")], "2.json")

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    assert "refusing to guess" in capsys.readouterr().out


def test_existing_correct_bundle_is_not_overwritten(env, capsys):
    data_dir, bundle_dir = env
    _write(data_dir, "2026-07-12", "2026-07-12T22:09:09+00:00", [_tweet()])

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
    _write(data_dir, "2026-12-03", "2026-12-03T21:02:12+00:00", [_tweet("1")])
    _write(data_dir, "2026-12-04", "2026-12-04T10:41:59+00:00", [_tweet("2")])

    built = api.build_bundles()

    assert built == []
    assert list(bundle_dir.iterdir()) == []
    out = capsys.readouterr().out
    assert "Beijing date 2026-12-04 conflict" in out
    assert "data/2026-12-03" in out and "data/2026-12-04" in out
    assert "cannot prove collect_window" not in out
