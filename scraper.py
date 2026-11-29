import argparse
import hashlib
import json
import random
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

RESULT_COLUMNS = ["term", "title", "url", "description", "date", "source"]


def safe_filename(query):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", query).strip("_")
    return name or "duckduckgo_news"


def cache_key(query, max_results, timelimit, region, safesearch):
    payload = {
        # Versioned so results cached by the old CloakBrowser scraper are not reused.
        "engine": "ddgs-news-v1",
        "query": query,
        "max_results": max_results,
        "timelimit": timelimit,
        "region": region,
        "safesearch": safesearch,
    }
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def read_cache(cache_dir, key, cache_ttl_hours):
    cache_path = cache_dir / f"{key}.json"
    if not cache_path.exists():
        return None

    with cache_path.open("r", encoding="utf-8") as file:
        payload = json.load(file)

    fetched_at = datetime.fromisoformat(payload["fetched_at"])
    expires_at = fetched_at + timedelta(hours=cache_ttl_hours)
    if datetime.now(timezone.utc) > expires_at:
        return None

    return payload["results"]


def write_cache(cache_dir, key, results):
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{key}.json"
    payload = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }
    with cache_path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2, default=str)


def normalize_result(item):
    """Map a ddgs news result onto the CSV columns."""
    title = (item.get("title") or "").strip()
    url = (item.get("url") or "").strip()
    if not title or not url:
        return None

    source = (item.get("source") or "").strip()
    if not source:
        match = re.match(r"https?://([^/]+)", url)
        source = match.group(1).removeprefix("www.") if match else ""

    return {
        "title": title,
        "url": url,
        "description": " ".join((item.get("body") or "").split()),
        "date": item.get("date") or "",
        "source": source,
    }


def normalize_results(items, max_results):
    results = []
    seen_urls = set()
    for item in items:
        result = normalize_result(item)
        if not result or result["url"] in seen_urls:
            continue
        seen_urls.add(result["url"])
        results.append(result)
        if len(results) >= max_results:
            break
    return results


def search_news(client, query, max_results, timelimit, region, safesearch):
    items = client.news(
        query,
        region=region,
        safesearch=safesearch,
        timelimit=timelimit or None,
        max_results=max_results,
    )
    results = normalize_results(items or [], max_results)
    if not results:
        raise RuntimeError("No DuckDuckGo News results were found.")
    return results


def search_news_with_retries(
    client,
    query,
    max_results,
    timelimit,
    region,
    safesearch,
    retries,
    retry_wait_seconds,
):
    for attempt in range(1, retries + 2):
        try:
            return search_news(
                client=client,
                query=query,
                max_results=max_results,
                timelimit=timelimit,
                region=region,
                safesearch=safesearch,
            )
        except Exception as error:
            if attempt > retries:
                raise

            wait_seconds = retry_wait_seconds * (2 ** (attempt - 1))
            wait_seconds += random.uniform(0, min(10, retry_wait_seconds))
            print(
                f"Search failed for {query!r}: {error}. "
                f"Retrying in {wait_seconds:.0f} seconds...",
                file=sys.stderr,
            )
            time.sleep(wait_seconds)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Search DuckDuckGo News with ddgs and write one combined CSV."
    )
    parser.add_argument(
        "queries",
        nargs="+",
        help="Search queries. Wrap multi-word queries in quotes.",
    )
    parser.add_argument("--max-results", type=int, default=25)
    parser.add_argument("--timelimit", default="m", help="DuckDuckGo time limit: d, w, m, or y.")
    parser.add_argument("--region", default="us-en")
    parser.add_argument("--safesearch", default="off", choices=["on", "moderate", "off"])
    parser.add_argument(
        "--sleep-seconds",
        type=float,
        default=15,
        help="Base seconds to wait between successful searches.",
    )
    parser.add_argument(
        "--sleep-jitter-seconds",
        type=float,
        default=15,
        help="Random extra seconds to wait after each successful search.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Number of times to retry a failed search.",
    )
    parser.add_argument(
        "--retry-wait-seconds",
        type=float,
        default=60,
        help="Initial seconds to wait before retrying. Later retries wait longer.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Skip failed searches after retries instead of stopping the whole run.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(".search_cache"),
        help="Directory for cached search responses.",
    )
    parser.add_argument(
        "--cache-ttl-hours",
        type=float,
        default=24,
        help="Hours to reuse cached responses before searching again.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable reading and writing cached responses.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Ignore cached responses but write new successful responses.",
    )
    parser.add_argument(
        "--shuffle-queries",
        action="store_true",
        help="Search queries in random order.",
    )
    parser.add_argument(
        "--proxy",
        default=None,
        help="Optional proxy for ddgs, e.g. socks5h://127.0.0.1:9150 or http://user:pass@host:port.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=10,
        help="Seconds to wait for each ddgs request.",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    import pandas as pd
    from ddgs import DDGS

    queries = list(args.queries)
    if args.shuffle_queries:
        random.shuffle(queries)

    client = DDGS(proxy=args.proxy, timeout=args.timeout)
    all_results = []
    for index, query in enumerate(queries):
        print(f"Searching: {query}")
        key = cache_key(
            query=query,
            max_results=args.max_results,
            timelimit=args.timelimit,
            region=args.region,
            safesearch=args.safesearch,
        )

        results = None
        made_request = False
        if not args.no_cache and not args.refresh:
            results = read_cache(args.cache_dir, key, args.cache_ttl_hours)
            if results is not None:
                print(f"Using cached results for: {query}")

        try:
            if results is None:
                results = search_news_with_retries(
                    client=client,
                    query=query,
                    max_results=args.max_results,
                    timelimit=args.timelimit,
                    region=args.region,
                    safesearch=args.safesearch,
                    retries=args.retries,
                    retry_wait_seconds=args.retry_wait_seconds,
                )
                made_request = True
                if not args.no_cache:
                    write_cache(args.cache_dir, key, results)
        except Exception as error:
            if not args.continue_on_error:
                raise
            print(f"Skipping {query!r} after retries: {error}", file=sys.stderr)
            continue

        all_results.extend({"term": query, **result} for result in results)

        if made_request and index < len(queries) - 1:
            wait_seconds = args.sleep_seconds + random.uniform(
                0, args.sleep_jitter_seconds
            )
            time.sleep(wait_seconds)

    filename = f"{date.today().strftime('%Y-%m')}_news.csv"
    pd.DataFrame(all_results, columns=RESULT_COLUMNS).to_csv(filename, index=False)
    print(f"Wrote: {filename}")


if __name__ == "__main__":
    main()
