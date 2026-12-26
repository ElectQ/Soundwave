from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .core.config import ConfigManager
from .core.logger import Logger, LogFlow
from .core.types import CrawlResult
from .crawler import create_crawler
from .storage.bundle_store import BundleStore, beijing_date, to_item
from .storage.json_store import JsonStore


logger = Logger()


def crawl(
    list_name: str | None = None,
    hours: int = 30,
    max_retries: int = 4,
) -> dict[str, Any]:
    """Crawl tweets from configured Twitter Lists.

    Returns:
        {
            "started_at": "...",
            "finished_at": "...",
            "duration": 72.5,
            "window_hours": 24,
            "total": 108,
            "results": [CrawlResult, ...],
        }
    """
    async def _run():
        config_manager = ConfigManager()
        settings = config_manager.load_settings()
        credentials = config_manager.load_twitter_credentials()
        store = JsonStore(settings.output_dir)

        all_lists = config_manager.load_lists()
        if list_name:
            targets = [l for l in all_lists if l.name == list_name and l.enabled]
        else:
            targets = [l for l in all_lists if l.enabled]

        started_at = datetime.now(timezone.utc)

        if not targets:
            logger.info(LogFlow.SOURCE, "twitter", "No lists to crawl")
            return {
                "started_at": started_at.isoformat(),
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "duration": 0.0,
                "window_hours": hours,
                "total": 0,
                "results": [],
            }

        logger.info(LogFlow.SOURCE, "twitter", "=" * 50)
        logger.info(LogFlow.SOURCE, "twitter", "Soundwave Crawl Started")
        logger.info(LogFlow.SOURCE, "twitter", f"  Time: {started_at.strftime('%Y-%m-%d %H:%M:%S')} UTC")
        logger.info(LogFlow.SOURCE, "twitter", f"  Window: {hours}h")
        logger.info(LogFlow.SOURCE, "twitter", f"  Lists: {', '.join(l.name for l in targets)}")
        logger.info(LogFlow.SOURCE, "twitter", "=" * 50)

        results: list[CrawlResult] = []

        for list_config in targets:
            logger.info(LogFlow.SOURCE, "twitter",
                f"Crawling {list_config.name} ({list_config.alias or list_config.list_id})...")

            crawler = create_crawler(list_config, credentials, settings)
            try:
                result = await crawler.fetch(window_hours=hours, max_retries=max_retries)
            except Exception as e:
                from .crawler.crawler import diagnose_error
                error_type, error_msg = diagnose_error(e)
                result = CrawlResult(
                    list_name=list_config.name,
                    list_id=list_config.list_id,
                    error_type=error_type,
                    error_msg=error_msg,
                )
                logger.error(LogFlow.SOURCE, "twitter", error_msg)

            results.append(result)
            await crawler.close()

        finished_at = datetime.now(timezone.utc)
        duration = (finished_at - started_at).total_seconds()
        total = sum(r.collected for r in results)

        window_start = started_at - timedelta(hours=hours)
        date = beijing_date(started_at)
        failed_lists = [r.list_name for r in results if not r.success]
        crawl_meta = {
            "collect_date": date,
            "started_at": started_at.isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": started_at.isoformat(),
            "window_hours": hours,
            "failed_lists": failed_lists,
        }
        for r in results:
            if r.records:
                path = store.save(r.records, r.list_id, r.list_name, crawl_meta=crawl_meta)
                r.output_path = str(path)
                logger.info(LogFlow.STORAGE, "json",
                    f"Saved {r.collected} tweets to {path}")
            elif r.success:
                logger.info(LogFlow.SOURCE, "twitter",
                    f"No tweets collected from {r.list_name}")

        bundle_store = BundleStore(settings.bundle_dir)
        items = [
            to_item(record, r.list_name)
            for r in results
            for record in r.records
        ]
        bundle_path = bundle_store.write(
            date=date,
            items=items,
            window_start=window_start,
            window_end=started_at,
            window_hours=hours,
            failed_lists=failed_lists,
        )
        bundle_store.rebuild_index()
        logger.info(LogFlow.STORAGE, "bundle",
            f"Wrote {len(items)} items to {bundle_path}")

        logger.info(LogFlow.SOURCE, "twitter", "=" * 50)
        logger.info(LogFlow.SOURCE, "twitter", "Soundwave Crawl Finished")
        logger.info(LogFlow.SOURCE, "twitter", f"  Duration: {duration:.0f}s")
        logger.info(LogFlow.SOURCE, "twitter", f"  Total: {total} tweets")
        for r in results:
            status = f"{r.collected} tweets" if r.success else f"FAILED ({r.error_type})"
            logger.info(LogFlow.SOURCE, "twitter",
                f"  {r.list_name}: {status}")
        logger.info(LogFlow.SOURCE, "twitter", "=" * 50)

        return {
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "duration": duration,
            "window_hours": hours,
            "total": total,
            "bundle": str(bundle_path),
            "collect_date": date,
            "results": results,
        }

    return asyncio.run(_run())


def build_bundles(date: str | None = None, window_hours: int = 24) -> list[dict[str, Any]]:
    """Rebuild bundles from data/ when archives carry real crawl metadata.

    data/ directories are named by UTC date while bundles are named by Beijing
    date. A bundle is rebuilt only when every archive file in the source has
    consistent, verifiable metadata (collect_date, window start/end/hours);
    legacy archives without it, conflicts, and existing bundles are refused.
    `window_hours` is kept for API compatibility and ignored.
    """
    settings = ConfigManager().load_settings()
    data_dir = Path(settings.output_dir)
    bundle_store = BundleStore(settings.bundle_dir)

    date_dirs = [data_dir / date] if date else sorted(
        d for d in data_dir.iterdir() if d.is_dir()
    )

    candidates: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for date_dir in date_dirs:
        if not date_dir.is_dir():
            logger.warning(LogFlow.STORAGE, "bundle", f"No data for {date_dir.name}")
            continue

        count = 0
        missing: list[str] = []
        invalid: list[str] = []
        mismatch: list[str] = []
        meta: dict[str, Any] | None = None

        for file in sorted(date_dir.glob("*.json")):
            data = json.loads(file.read_text())
            count += len(data.get("tweets", []))
            collect_date = data.get("collect_date")
            raw_start = data.get("window_start")
            raw_end = data.get("window_end")
            raw_hours = data.get("window_hours")
            if not collect_date or not raw_start or not raw_end or raw_hours is None:
                missing.append(file.name)
                continue
            try:
                start = datetime.fromisoformat(raw_start).astimezone(timezone.utc)
                end = datetime.fromisoformat(raw_end).astimezone(timezone.utc)
                hours = int(raw_hours)
                started = data.get("started_at")
                if started and datetime.fromisoformat(started).astimezone(timezone.utc) != end:
                    invalid.append(file.name)
                    continue
            except (TypeError, ValueError):
                invalid.append(file.name)
                continue
            if (
                hours <= 0
                or beijing_date(end) != collect_date
                or start + timedelta(hours=hours) != end
            ):
                invalid.append(file.name)
                continue
            file_meta = {
                "collect_date": collect_date,
                "start": start,
                "end": end,
                "hours": hours,
                "failed_lists": list(data.get("failed_lists") or []),
            }
            if meta is None:
                meta = file_meta
            elif file_meta != meta:
                mismatch.append(file.name)

        if missing:
            logger.warning(LogFlow.STORAGE, "bundle",
                f"{date_dir.name}: missing crawl metadata in {', '.join(missing)}; "
                "refusing to build")
            continue
        if invalid:
            logger.warning(LogFlow.STORAGE, "bundle",
                f"{date_dir.name}: invalid crawl metadata in {', '.join(invalid)}; "
                "refusing to build")
            continue
        if mismatch:
            logger.warning(LogFlow.STORAGE, "bundle",
                f"{date_dir.name}: inconsistent crawl metadata in {', '.join(mismatch)}; "
                "refusing to build")
            continue
        if not count or meta is None:
            continue
        candidates.setdefault(meta["collect_date"], []).append((date_dir.name, meta))

    built = []
    for collect_date, sources in sorted(candidates.items()):
        if len(sources) > 1:
            dirs = ", ".join(f"data/{name}" for name, _ in sources)
            logger.warning(LogFlow.STORAGE, "bundle",
                f"Beijing date {collect_date} conflict: {dirs} all map to it; "
                "refusing to write incomplete data")
            continue
        dir_name, meta = sources[0]
        if bundle_store.path_for(collect_date).exists():
            logger.warning(LogFlow.STORAGE, "bundle",
                f"data/{dir_name}: bundle {collect_date}.json already exists; "
                "refusing to overwrite")
            continue

        items: list[dict[str, Any]] = []
        for file in sorted((data_dir / dir_name).glob("*.json")):
            data = json.loads(file.read_text())
            list_name = data.get("list_name", "")
            items.extend(to_item(t, list_name) for t in data.get("tweets", []))

        path = bundle_store.write(
            date=collect_date,
            items=items,
            window_start=meta["start"],
            window_end=meta["end"],
            window_hours=meta["hours"],
            failed_lists=meta["failed_lists"],
        )
        built.append({"date": collect_date, "count": len(items), "path": str(path)})

    if built:
        bundle_store.rebuild_index()
    return built


def get_stats() -> dict[str, Any]:
    """Get crawl statistics."""
    config_manager = ConfigManager()
    store = JsonStore(config_manager.load_settings().output_dir)
    return {"days": store.get_stats()}


__all__ = ["crawl", "build_bundles", "get_stats"]
