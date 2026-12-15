#!/usr/bin/env python3
"""
slickdeals_hot_deals.py

Scrapes the Slickdeals.net frontpage for "Hot Deals" (deals marked with the
flame/fire icon) and prints out the free & cheap ones in a formatted table.

Requirements:
    uv sync

Usage:
    uv run deals.py                  # default: show deals <= $15 or Free
    uv run deals.py --max-price 25   # custom price threshold
    uv run deals.py --all-hot        # show ALL hot deals (no price filter)
    uv run deals.py --most-commented # show homepage deals with > 5 comments
    uv run deals.py --query laptop   # filter deals by title
    uv run deals.py --keyword-mode --profile home
                                     # deals matching a keywords.yaml profile
"""

import argparse
import os
import re
import shutil
import sys
import textwrap
from pathlib import Path
from urllib.parse import quote

import requests
import yaml
from bs4 import BeautifulSoup

try:
    from tabulate import tabulate
    HAVE_TABULATE = True
except ImportError:
    HAVE_TABULATE = False

URL = "https://slickdeals.net/"
DEFAULT_CONFIG = Path(__file__).with_name("keywords.yaml")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


def fetch_html(url: str) -> str:
    """Download the raw HTML of the page."""
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    return resp.text


def parse_price(price_str: str):
    """
    Try to pull a numeric value out of a price string like:
    '$40', 'from $18', '2 for $9.15', 'Free', '75% Off', etc.
    Returns float or None if not parseable / not a plain price.
    """
    if not price_str:
        return None
    price_str = price_str.strip()
    if price_str.lower() == "free":
        return 0.0
    match = re.search(r"\$([\d,]+\.?\d*)", price_str)
    if match:
        return float(match.group(1).replace(",", ""))
    return None


def is_cheap_or_free(price_str: str, max_price: float) -> bool:
    """Decide whether a deal counts as 'free or cheap'."""
    if not price_str:
        return False
    if "free" in price_str.lower():
        return True
    value = parse_price(price_str)
    if value is None:
        return False
    return value <= max_price


def scrape_deals(html: str):
    """Parse every deal card on the homepage."""
    soup = BeautifulSoup(html, "html.parser")
    deals = []
    seen_titles = set()

    for card in soup.select(".dealCardGridV2"):
        title_el = card.select_one(".dealCardGridV2__title")
        price_el = card.select_one(".dealCardGridV2__finalPrice")
        orig_price_el = card.select_one(".dealCardGridV2__listPrice")
        comments_el = card.select_one(".dealCardComments__count")
        link_el = title_el

        title = title_el.get_text(strip=True) if title_el else "N/A"
        price = price_el.get_text(strip=True) if price_el else ""
        orig_price = orig_price_el.get_text(strip=True) if orig_price_el else ""
        comments_text = comments_el.get_text(strip=True) if comments_el else ""
        comments_digits = re.sub(r"[^\d]", "", comments_text)
        comments = int(comments_digits) if comments_digits else 0
        link = link_el.get("href", "") if link_el else ""
        if link and link.startswith("/"):
            link = "https://slickdeals.net" + link

        if title in seen_titles:
            continue
        seen_titles.add(title)

        deals.append({
            "title": title,
            "price": price,
            "original_price": orig_price,
            "link": link,
            "comments": comments,
            "is_hot": card.select_one(".dealCardGridV2__fireIcon") is not None,
        })

    return deals


def scrape_hot_deals(html: str):
    """Parse the page and return deals that have the fire/flame icon."""
    return [deal for deal in scrape_deals(html) if deal["is_hot"]]


def select_most_commented(deals, minimum=5):
    """Return deals above the comment threshold, most commented first."""
    return sorted(
        (deal for deal in deals if deal["comments"] > minimum),
        key=lambda deal: deal["comments"],
        reverse=True,
    )


def filter_by_query(deals, query):
    """Return deals whose title contains query, ignoring case."""
    normalized_query = query.casefold()
    if not normalized_query:
        return deals
    return [
        deal for deal in deals
        if normalized_query in deal["title"].casefold()
    ]


def load_keywords(path, profile):
    """
    Read the keyword list for `profile` from a YAML config like:

        profiles:
          home: [vacuum, mattress]
          tech: [laptop, ssd]

    Raises ValueError with a readable message on any config problem.
    """
    try:
        with open(path, encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except OSError as exc:
        raise ValueError(f"cannot read config {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML in {path}: {exc}") from exc

    profiles = config.get("profiles") if isinstance(config, dict) else None
    if not isinstance(profiles, dict):
        raise ValueError(f"{path}: missing top-level 'profiles' mapping")
    if profile not in profiles:
        available = ", ".join(sorted(map(str, profiles))) or "none"
        raise ValueError(
            f"profile '{profile}' not found in {path} "
            f"(available: {available})"
        )

    keywords = profiles[profile]
    if not isinstance(keywords, list):
        raise ValueError(f"profile '{profile}' must be a list of keywords")
    # Drop blanks so an empty string can't match every deal.
    cleaned = [str(k).strip() for k in keywords if str(k).strip()]
    if not cleaned:
        raise ValueError(f"profile '{profile}' has no keywords")
    return cleaned


def filter_by_keywords(deals, keywords):
    """
    Return deals whose title contains any keyword, ignoring case.

    The special keyword "free" also matches on price, so deals priced
    Free are caught even when "free" isn't in the title.
    """
    folded = [k.casefold() for k in keywords]
    match_free = "free" in folded

    def is_match(deal):
        title = deal["title"].casefold()
        if any(k in title for k in folded):
            return True
        # Price-based match for the "free" keyword.
        return match_free and "free" in (deal.get("price") or "").lower()

    return [deal for deal in deals if is_match(deal)]


def supports_terminal_hyperlinks():
    """Check for known OSC 8 support on the terminal receiving stdout."""
    term = os.environ.get("TERM", "")
    if not sys.stdout.isatty() or term == "dumb":
        return False

    # Multiplexers can inherit variables from a terminal and still drop links.
    if (
        term.startswith(("screen", "tmux"))
        or os.environ.get("TMUX")
        or os.environ.get("ZELLIJ")
    ):
        return False

    program = os.environ.get("TERM_PROGRAM", "")
    if (
        os.environ.get("WT_SESSION")
        or program in {"ghostty", "WezTerm"}
        or term in {"alacritty", "foot", "foot-extra", "wezterm", "xterm-ghostty", "xterm-kitty"}
    ):
        return True

    minimum_version = {"iTerm.app": (3, 1), "vscode": (1, 72)}.get(program)
    if minimum_version:
        version = os.environ.get("TERM_PROGRAM_VERSION", "")
        match = re.match(r"([0-9]+)\.([0-9]+)", version)
        return match is not None and tuple(map(int, match.groups())) >= minimum_version

    try:
        return int(os.environ.get("VTE_VERSION", "0")) >= 5001
    except ValueError:
        return False


def print_table(deals, headers=None, include_comments=False):
    show_link_column = not supports_terminal_hyperlinks()
    title_column = 2 + include_comments + show_link_column
    column_count = title_column + 1
    if headers is None:
        headers = ["Price", "Original Price"]
        if include_comments:
            headers.append("Comments")
        if show_link_column:
            headers.append("Link")
        headers.append("Title")
    elif not show_link_column and not isinstance(headers, str):
        headers = list(headers)
        if len(headers) > column_count:
            del headers[title_column]
        headers = headers[:column_count]

    term_width = shutil.get_terminal_size(fallback=(100, 20)).columns

    # Give Title the remaining space and share it with Link when shown.
    price_w, orig_w, comments_w = 8, 14, 8
    title_max = 35
    link_min = 30 if show_link_column else 0
    borders = 3 * (column_count - 1) + column_count
    fixed_width = price_w + orig_w + (comments_w if include_comments else 0)
    remaining = max(term_width - fixed_width - borders, len("Title") + link_min)
    link_w = max(link_min, remaining - title_max) if show_link_column else 0
    title_w = remaining - link_w

    def wrap(text, width):
        return "\n".join(textwrap.wrap(str(text), width=width)) or ""

    rows = []
    for deal in deals:
        title = wrap(deal["title"], title_w)
        link = deal["link"]
        if not show_link_column and link:
            uri = quote(link, safe=":/?#[]@!$&'()*+,;=%")
            start_link = f"\x1b]8;;{uri}\x1b\\"
            end_link = "\x1b]8;;\x1b\\"
            # Pad the plain renderer by visible width, outside the hyperlink.
            title = "\n".join(
                f"{start_link}{line}{end_link}"
                + ("" if HAVE_TABULATE else " " * (title_w - len(line)))
                for line in title.splitlines()
            )
        row = [
            wrap(deal["price"] or "-", price_w),
            wrap(deal["original_price"] or "-", orig_w),
        ]
        if include_comments:
            row.append(wrap(deal["comments"], comments_w))
        if show_link_column:
            row.append(wrap(link, link_w))
        row.append(title)
        rows.append(row)

    if HAVE_TABULATE:
        print(tabulate(
            rows, headers=headers, tablefmt="grid" if show_link_column else "outline",
            disable_numparse=False if show_link_column else [title_column],
        ))
    else:
        col_widths = [price_w, orig_w]
        if include_comments:
            col_widths.append(comments_w)
        if show_link_column:
            col_widths.append(link_w)
        col_widths.append(title_w)

        def fmt_row(row):
            cell_lines = [str(cell).split("\n") for cell in row]
            height = max(len(lines) for lines in cell_lines)
            out_lines = []
            for i in range(height):
                cells = [
                    (lines[i] if i < len(lines) else "").ljust(col_widths[j])
                    for j, lines in enumerate(cell_lines)
                ]
                out_lines.append(" | ".join(cells))
            return "\n".join(out_lines)

        separator = "-+-".join("-" * w for w in col_widths)
        print(fmt_row(list(headers)))
        print(separator)
        for row in rows:
            print(fmt_row(row))
            if show_link_column:
                print(separator)


def build_parser():
    parser = argparse.ArgumentParser(description="Fetch Slickdeals hot deals.")
    parser.add_argument(
        "--max-price", type=float, default=15.0,
        help="Max price (in $) to count as 'cheap'. Default: 15",
    )
    parser.add_argument(
        "--query", default="",
        help="Only show deals whose title contains this text (case-insensitive).",
    )
    parser.add_argument(
        "--profile", default=None,
        help="Keyword profile name from the config (needs --keyword-mode).",
    )
    parser.add_argument(
        "--config", default=str(DEFAULT_CONFIG),
        help="YAML keyword config file. Default: keywords.yaml next to "
             "this script.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--all-hot", action="store_true",
        help="Show ALL hot deals (skip free/cheap filtering).",
    )
    mode.add_argument(
        "--most-commented", action="store_true",
        help="Show homepage deals with more than 5 comments.",
    )
    mode.add_argument(
        "--keyword-mode", action="store_true",
        help="Show homepage deals matching any keyword in --profile.",
    )
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    keywords = []
    if args.keyword_mode:
        if not args.profile:
            parser.error("--keyword-mode requires --profile")
        try:
            keywords = load_keywords(args.config, args.profile)
        except ValueError as exc:
            parser.error(str(exc))
    elif args.profile:
        parser.error("--profile requires --keyword-mode")

    print(f"Fetching {URL} ...", file=sys.stderr)
    html = fetch_html(URL)

    all_deals = scrape_deals(html)
    if args.keyword_mode:
        selected = filter_by_keywords(all_deals, keywords)
        title = f"Keyword Matches: profile '{args.profile}'"
        print(f"Found {len(all_deals)} homepage deals total.\n", file=sys.stderr)
    elif args.most_commented:
        selected = select_most_commented(all_deals)
        title = "Most-Commented Homepage Deals (> 5 comments)"
        print(f"Found {len(all_deals)} homepage deals total.\n", file=sys.stderr)
    else:
        all_hot_deals = [deal for deal in all_deals if deal["is_hot"]]
        print(f"Found {len(all_hot_deals)} hot deals total.\n", file=sys.stderr)

    if args.all_hot:
        selected = all_hot_deals
        title = "ALL Hot Deals (flame icon)"
    elif not (args.most_commented or args.keyword_mode):
        selected = [d for d in all_hot_deals if is_cheap_or_free(d["price"], args.max_price)]
        title = f"Free & Cheap Hot Deals (<= ${args.max_price:.2f} or Free)"

    selected = filter_by_query(selected, args.query)

    print(f"=== {title} ({len(selected)} results) ===\n")
    if selected:
        print_table(selected, include_comments=args.most_commented)
    else:
        print("No matching deals found.")


if __name__ == "__main__":
    main()
