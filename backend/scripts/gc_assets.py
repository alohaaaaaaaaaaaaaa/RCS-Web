"""Delete unreferenced basemap assets older than a safety window.

Usage:
    python scripts/gc_assets.py --dry-run
    python scripts/gc_assets.py --older-than-hours 168
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.application.assets.gc import gc_orphan_assets  # noqa: E402
from app.core.asset_store import get_asset_store  # noqa: E402
from app.core.db import SessionLocal  # noqa: E402

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("gc_assets")


async def main(args: argparse.Namespace) -> None:
    async with SessionLocal() as session:
        assets, deleted = await gc_orphan_assets(
            session,
            get_asset_store(),
            older_than_hours=args.older_than_hours,
            limit=args.limit,
            dry_run=args.dry_run,
        )
    if args.dry_run:
        for asset in assets:
            log.info("would delete %s (%s)", asset.id, asset.storage_key)
        log.info("dry-run: %s candidates", len(assets))
    else:
        log.info("deleted %s of %s candidates", deleted, len(assets))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--older-than-hours", type=int, default=168)
    parser.add_argument("--limit", type=int, default=200)
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
