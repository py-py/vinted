from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import UTC
from datetime import datetime
from statistics import median

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table
from rich.text import Text

from ..storage import FirestoreStore
from .api import MEMBER_URL
from .models import ItemState
from .models import MemberState
from .sync import sync_wardrobe

load_dotenv()


async def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m vinted.wardrobe")
    parser.add_argument(
        "user_id",
        nargs="?",
        help="Member id (from /member/{id}), ALL for every tracked member; omit to list them",
    )
    parser.add_argument(
        "--sales",
        action="store_true",
        help="show sold items (of one member, or all when no id / ALL) instead of syncing",
    )
    args = parser.parse_args()

    if args.sales:
        list_sales(FirestoreStore(), args.user_id)
        return

    if args.user_id is None:
        list_members(FirestoreStore())
        return

    store = FirestoreStore()
    if args.user_id.upper() == "ALL":
        members = store.load_wardrobe_members()
        for user_id, doc in sorted(members.items()):
            login = (doc.get("api") or {}).get("login", "")
            print(f"=> {login} [{user_id}]")
            await sync_member(user_id, store)
    else:
        await sync_member(args.user_id, store)


async def sync_member(user_id: str, store: FirestoreStore) -> None:
    result = await sync_wardrobe(user_id, store)
    if result.member_state != MemberState.ACTIVE:
        print(f"-> Member state: {result.member_state}")
        return
    print(f"-> New: {len(result.new)}")
    for item_id in result.new:
        print(f"   + {item_id}")
    print(f"-> State changes: {len(result.changes)}")
    for item_id, (old, new) in result.changes.items():
        print(f"   {item_id}: {old} -> {new}")


def list_members(store: FirestoreStore) -> None:
    table = Table("ID", "Username")
    for state in (ItemState.ACTIVE, ItemState.SOLD, ItemState.DELETED):
        table.add_column(state.capitalize(), justify="right")
    table.add_column("Days", justify="right")  # median days to sell
    for user_id, doc in sorted(store.load_wardrobe_members().items()):
        login = (doc.get("api") or {}).get("login", "")
        items = store.load_wardrobe_items(user_id).values()
        counts = Counter(item.get("state") for item in items)
        days = [d for item in items if (d := days_to_sell(item)) is not None]
        sold = counts[ItemState.SOLD]
        total = sum(counts[s] for s in (ItemState.ACTIVE, ItemState.SOLD, ItemState.DELETED))
        table.add_row(
            Text(user_id, style=f"link {MEMBER_URL.format(user_id=user_id)}"),
            login,
            str(counts[ItemState.ACTIVE]),
            f"{sold} ({sold / total:.0%})" if total else "0",
            str(counts[ItemState.DELETED]),
            f"{median(days):.1f}" if days else "",
        )
    Console().print(table)


def list_sales(store: FirestoreStore, user_id: str | None) -> None:
    members = store.load_wardrobe_members()
    user_ids = sorted(members) if user_id is None or user_id.upper() == "ALL" else [user_id]

    sold = [
        (uid, item_id, doc)
        for uid in user_ids
        for item_id, doc in store.load_wardrobe_items(uid).items()
        if doc.get("state") == ItemState.SOLD
    ]
    sold.sort(key=lambda row: row[2].get("gone_at") or datetime.min.replace(tzinfo=UTC))

    # One line per row: fixed columns never wrap, the title is cut to fit.
    console = Console()
    table = Table("ID", "Username", "Sold", "Days", "Price", "Title")
    for column in table.columns:
        column.no_wrap = True
    for column in table.columns[3:5]:
        column.justify = "right"
    table.columns[-1].overflow = "ellipsis"
    rows = []
    for uid, item_id, doc in sold:
        login = ((members.get(uid) or {}).get("api") or {}).get("login", "")
        gone_at = doc.get("gone_at")
        sold_at = gone_at.strftime("%Y-%m-%d") if gone_at else ""
        api = doc.get("api") or {}
        price = api.get("price") or {}
        amount = price.get("amount")
        price_str = f"{float(amount):.2f} {price.get('currency_code', '')}" if amount else ""
        title = api.get("title", "")
        days = days_to_sell(doc)
        days_str = f"{days:.1f}" if days is not None else ""
        item_link = Text(str(item_id), style=f"link {api['url']}" if api.get("url") else "")
        rows.append((item_link, login, sold_at, days_str, price_str, Text(title)))

    fixed = sum(max(len(str(row[i])) for row in rows) for i in range(5)) if rows else 0
    # 3 chars of border/padding per column + the closing border.
    table.columns[-1].max_width = max(10, console.width - fixed - 3 * len(table.columns) - 1)
    for row in rows:
        table.add_row(*row)
    console.print(table)


def days_to_sell(doc: dict) -> float | None:
    """Days from `listed_at` to `gone_at` for a sold item, else None.

    Upper bound: `gone_at` is the first sync that saw it gone (reserved or
    sold), so it lags the sale by up to one sync interval.
    """
    if doc.get("state") != ItemState.SOLD:
        return None
    listed, gone = doc.get("listed_at"), doc.get("gone_at")
    if not listed or not gone:
        return None
    return (gone - listed).total_seconds() / 86400


if __name__ == "__main__":
    asyncio.run(main())
