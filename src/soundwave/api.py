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

            if result.records:
                path = store.save(result.records, list_config.list_id, list_config.name)
                result.output_path = str(path)
                logger.info(LogFlow.STORAGE, "json",
                    f"Saved {result.collected} tweets to {path}")
            elif result.success:
                logger.info(LogFlow.SOURCE, "twitter",
                    f"No tweets collected from {list_config.name}")

            results.append(result)
            await crawler.close()

        finished_at = datetime.now(timezone.utc)
        duration = (finished_at - started_at).total_seconds()
        total = sum(r.collected for r in results)

        bundle_store = BundleStore(settings.bundle_dir)
        date = beijing_date(started_at)
        items = [
            to_item(record, r.list_name)
            for r in results
            for record in r.records
        ]
        bundle_path = bundle_store.write(
            date=date,
            items=items,
            window_start=started_at - timedelta(hours=hours),
            window_end=started_at,
            window_hours=hours,
            failed_lists=[r.list_name for r in results if not r.success],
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
    """Rebuild bundles from the archived data/ files (backfill).

    data/ directories are named by UTC date, while bundles are named by Beijing
    date. data/ only records `crawled_at` (save time), not the crawl window, so a
    bundle that already exists carries authoritative metadata and is never
    overwritten from data/. Dates whose metadata cannot be derived without
    guessing are refused and reported.
    """
    settings = ConfigManager().load_settings()
    data_dir = Path(settings.output_dir)
    bundle_store = BundleStore(settings.bundle_dir)

    date_dirs = [data_dir / date] if date else sorted(
        d for d in data_dir.iterdir() if d.is_dir()
    )

    built = []
    claimed: dict[str, str] = {}
    for date_dir in date_dirs:
        if not date_dir.is_dir():
            logger.warning(LogFlow.STORAGE, "bundle", f"No data for {date_dir.name}")
            continue

        items: list[dict[str, Any]] = []
        window_end: datetime | None = None
        missing: list[str] = []
        collect_dates: set[str] = set()

        for file in sorted(date_dir.glob("*.json")):
            data = json.loads(file.read_text())
            list_name = data.get("list_name", "")
            items.extend(to_item(t, list_name) for t in data.get("tweets", []))
            crawled = data.get("crawled_at")
            if not crawled:
                missing.append(file.name)
                continue
            crawled_at = datetime.fromisoformat(crawled).astimezone(timezone.utc)
            collect_dates.add(beijing_date(crawled_at))
            window_end = crawled_at if window_end is None else max(window_end, crawled_at)

        if missing:
            logger.warning(LogFlow.STORAGE, "bundle",
                f"{date_dir.name}: missing crawled_at in {', '.join(missing)}; "
                "cannot determine Beijing date or window, refusing to write")
            continue
        if not items:
            continue
        if len(collect_dates) != 1:
            logger.warning(LogFlow.STORAGE, "bundle",
                f"{date_dir.name}: files span multiple Beijing dates "
                f"{sorted(collect_dates)}; refusing to guess")
            continue

        collect_date = collect_dates.pop()
        if collect_date in claimed:
            logger.warning(LogFlow.STORAGE, "bundle",
                f"{date_dir.name}: Beijing date {collect_date} already built from "
                f"data/{claimed[collect_date]}; refusing to merge")
            continue
        if bundle_store.path_for(collect_date).exists():
            logger.warning(LogFlow.STORAGE, "bundle",
                f"{date_dir.name}: bundle {collect_date}.json already exists; "
                "data/ cannot restore exact crawl window metadata, refusing to overwrite")
            continue

        path = bundle_store.write(
            date=collect_date,
            items=items,
            window_start=window_end - timedelta(hours=window_hours),
            window_end=window_end,
            window_hours=window_hours,
        )
        claimed[collect_date] = date_dir.name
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
