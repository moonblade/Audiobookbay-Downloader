import requests
from typing import Optional, List
from .constants import JACKETT_API_KEY, JACKETT_API_URL
from .utils import custom_logger
import xml.etree.ElementTree as ET

logger = custom_logger(__name__)

def get_jackett_magnet(url):
    try:
        if url.startswith("magnet:"):
            return url
        response = requests.get(url, allow_redirects=False)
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
    # e.g. .../indexers/audiobookbay/results or .../indexers/all/results both work
    import re
    base = re.sub(r'/api/v2\.0/indexers/.*', '', str(url).rstrip('/'))
    torznab_url = base + "/api/v2.0/indexers/all/results/torznab/api"
    params = {
        "apikey": key,
        "t": "indexers",
        "configured": "true"
    }
    try:
        response = requests.get(torznab_url, params=params)
        if response.status_code != 200:
            logger.error(f"Error fetching indexers from Jackett: {response.text}")
            return []
        root = ET.fromstring(response.text)
        indexers = []
        for indexer in root.findall(".//indexer"):
            title_el = indexer.find("title")
            if title_el is not None and title_el.text:
                indexers.append(title_el.text)
        logger.info(f"Found {len(indexers)} configured indexers")
        return sorted(indexers)
    except Exception as e:
        logger.error(f"Failed to fetch indexers: {e}")
        return []


def search_ebook(query: str, indexer: str, api_url: Optional[str] = None, api_key: Optional[str] = None) -> List[dict]:
    """Search a specific Jackett ebook indexer (e.g. ebookbay) for an ebook."""
    base = (api_url or JACKETT_API_URL)
    key = api_key or JACKETT_API_KEY
    # Build indexer-specific URL: replace the indexer slug in the URL
    indexer_url = str(base).rsplit('/api/v2.0/indexers/', 1)[0] + f'/api/v2.0/indexers/{indexer}/results'
    params = {
        "apikey": key,
        "Query": query,
    }
    logger.info(f"Searching ebook indexer '{indexer}' for: {query}")
    try:
        response = requests.get(indexer_url, params=params)
        if response.status_code != 200:
            logger.error(f"Ebook search error from Jackett: {response.text}")
            return []
        results = response.json().get("Results", [])
        logger.info(f"Ebook search: {len(results)} results for '{query}' on '{indexer}'")
        return results
    except Exception as e:
        logger.error(f"Ebook search failed: {e}")
        return []


def search_audiobook(query, api_url: Optional[str] = None, api_key: Optional[str] = None, trackers: Optional[List[str]] = None):
    url = api_url or JACKETT_API_URL
    key = api_key or JACKETT_API_KEY
    
    params = {
        "apikey": key,
        "Query": query,
        "Category": "audiobooks"
    }
    logger.info(f"Searching for {query}...")

    try:
        response = requests.get(str(url), params=params)
        if response.status_code != 200:
            logger.error("Error fetching results from Jackett:", response.text)
            return []

        results = response.json()
        all_results = results.get("Results", [])
        if trackers:
            all_results = [r for r in all_results if r.get("Tracker", "") in trackers]
        logger.info(f"Found {len(all_results)} results for {query}" + (f" (trackers: {trackers})" if trackers else ""))
        return all_results
    except Exception as e:
        logger.error(f"Search failed: {e}")
        return []
