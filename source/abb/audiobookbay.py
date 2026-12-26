"""Search AudiobookBay through a configured Jackett indexer."""
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

import requests

from .constants import JACKETT_API_KEY, JACKETT_API_URL
from .jackett_urls import with_apikey
from .utils import custom_logger

logger = custom_logger(__name__)

# (connect, read) budgets for outbound calls.
#
# Searching AudiobookBay is inherently slow: Jackett's indexer fetches a detail
# page per result, and when the site is behind a Cloudflare challenge Jackett
# solves it through FlareSolverr first. Ten-plus seconds is normal, so the read
# budget is deliberately generous.
#
# It must still exist, though. Without a timeout an unresponsive Jackett or
# FlareSolverr pins the worker thread handling the request forever, and the
# caller waits on a response that will never arrive.
REQUEST_TIMEOUT: Tuple[int, int] = (5, 120)
MAGNET_TIMEOUT: Tuple[int, int] = (5, 30)


def get_jackett_magnet(url: str) -> str:
    """Resolve a Jackett download link to the magnet URI it redirects to.

    Returns the input unchanged if it is already a magnet, or if resolution
    fails -- callers hand the result straight to a torrent client, which will
    surface the failure more usefully than an exception here would.
    """
    try:
        if url.startswith("magnet:"):
            return url
        # The browser is given a keyless URL (see jackett_urls); restore the
        # API key so Jackett accepts the request.
        url = with_apikey(url)
        response = requests.get(url, allow_redirects=False, timeout=MAGNET_TIMEOUT)
        if response.status_code in [301, 302]:
            return response.headers.get("Location", url)
    except Exception as e:
        logger.error(f"Error fetching magnet URL: {e}")
        return url
    return url


def get_jackett_indexers(api_url: Optional[str] = None, api_key: Optional[str] = None) -> List[str]:
    """Return list of configured Jackett indexer names."""
    url = api_url or JACKETT_API_URL
    key = api_key or JACKETT_API_KEY
    # Derive Jackett base URL regardless of which indexer path is configured
    base = re.sub(r'/api/v2\.0/indexers/.*', '', str(url).rstrip('/'))
    torznab_url = base + "/api/v2.0/indexers/all/results/torznab/api"
    params = {"apikey": key, "t": "indexers", "configured": "true"}
    try:
        response = requests.get(torznab_url, params=params, timeout=MAGNET_TIMEOUT)
        if response.status_code != 200:
            logger.error(f"Error fetching indexers from Jackett: {response.text}")
            return []
        root = ET.fromstring(response.text)
        indexers = []
        for indexer in root.findall(".//indexer"):
            # Use the id attribute (slug used in Jackett URLs) not the display title
            idx_id = indexer.get("id")
            if idx_id:
                indexers.append(idx_id)
        logger.info(f"Found {len(indexers)} configured indexers")
        return sorted(indexers)
    except Exception as e:
        logger.error(f"Failed to fetch indexers: {e}")
        return []


def search_ebook(query: str, indexer: str, api_url: Optional[str] = None, api_key: Optional[str] = None) -> List[dict]:
    """Search a specific Jackett ebook indexer (e.g. ebookbay) for an ebook."""
    base = (api_url or JACKETT_API_URL)
    key = api_key or JACKETT_API_KEY
    indexer_url = str(base).rsplit('/api/v2.0/indexers/', 1)[0] + f'/api/v2.0/indexers/{indexer}/results'
    params = {"apikey": key, "Query": query}
    logger.info(f"Searching ebook indexer '{indexer}' for: {query}")
    try:
        response = requests.get(indexer_url, params=params, timeout=REQUEST_TIMEOUT)
        if response.status_code != 200:
            logger.error(f"Ebook search error from Jackett: {response.text}")
            return []
        results = response.json().get("Results", [])
        logger.info(f"Ebook search: {len(results)} results for '{query}' on '{indexer}'")
        return results
    except Exception as e:
        logger.error(f"Ebook search failed: {e}")
        return []


def _jackett_base_url(api_url: Optional[str] = None) -> str:
    """Return the Jackett base URL (strips /indexers/... suffix)."""
    url = api_url or JACKETT_API_URL
    return re.sub(r'/api/v2\.0/indexers/.*', '', str(url).rstrip('/'))


def _search_one_indexer(
    indexer_id: str,
    query: str,
    base: str,
    key: str,
) -> List[Dict[str, Any]]:
    """Search a single Jackett indexer by its id slug and return Results list."""
    url = f"{base}/api/v2.0/indexers/{indexer_id}/results"
    params = {"apikey": key, "Query": query}
    try:
        response = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
    except requests.exceptions.Timeout:
        logger.error(f"Jackett search timed out for indexer {indexer_id!r}")
        return []
    except Exception as e:
        logger.error(f"Search failed for indexer {indexer_id!r}: {e}")
        return []
    if response.status_code != 200:
        logger.error(f"Jackett {indexer_id!r} returned {response.status_code}")
        return []
    return response.json().get("Results", [])


def search_audiobook(
    query: str,
    api_url: Optional[str] = None,
    api_key: Optional[str] = None,
    trackers: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Run a search against Jackett, returning its raw result dicts.

    When specific tracker ids are supplied the search hits only those
    indexers directly (concurrent requests) rather than the meta 'all'
    indexer — this is significantly faster and avoids waking up trackers
    the user didn't ask for.

    Results are returned exactly as Jackett provides them, so callers see the
    full torznab field set (Title, Size, Seeders, Details, Poster, Link, ...).
    """
    key = api_key or JACKETT_API_KEY
    base = _jackett_base_url(api_url)

    logger.info(f"Searching for {query!r}" + (f" (trackers: {trackers})" if trackers else "") + "...")
    started = time.monotonic()

    if trackers:
        # Hit each selected indexer directly, in parallel.
        all_results: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=len(trackers)) as pool:
            futures = {
                pool.submit(_search_one_indexer, t, query, base, key): t
                for t in trackers
            }
            for fut in as_completed(futures):
                all_results.extend(fut.result())
    else:
        # No filter — use the meta 'all' indexer as before.
        url = api_url or JACKETT_API_URL
        params = {"apikey": key, "Query": query}
        try:
            response = requests.get(str(url), params=params, timeout=REQUEST_TIMEOUT)
        except requests.exceptions.Timeout:
            logger.error(f"Jackett search timed out for {query!r}")
            return []
        except Exception as e:
            logger.error(f"Search failed: {e}")
            return []
        if response.status_code != 200:
            logger.error(f"Error fetching results from Jackett: {response.text}")
            return []
        all_results = response.json().get("Results", [])

    elapsed = time.monotonic() - started
    logger.info(f"Found {len(all_results)} results for {query!r} in {elapsed:.1f}s")
    return all_results
