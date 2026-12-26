from abc import abstractmethod, ABC
import json
import requests
import time
from typing import List, Dict, Any, Optional
from .models import User, TorrentClientType
from .constants import (
    ADMIN_USER_DICT, BEETS_COMPLETE_LABEL, BEETS_ERROR_LABEL, 
    DELETE_AFTER_DAYS, STRICTLY_DELETE_AFTER_DAYS, PAUSE_STALE_AFTER_DAYS, LABEL,
    TRANSMISSION_PASS, TRANSMISSION_URL, TRANSMISSION_USER, USE_BEETS_IMPORT,
    QBITTORRENT_URL, QBITTORRENT_USERNAME, QBITTORRENT_PASSWORD, QBITTORRENT_CATEGORY,
    AUDIOBOOK_DOWNLOAD_DIR
)
from .db import get_candidates
from .jackett_urls import with_apikey
from .utils import custom_logger

# (connect, read). Every outbound call needs one -- an unresponsive torrent
# client would otherwise hang the request thread indefinitely, which on the
# status page means a poll that never completes and a spinner that never stops.
CLIENT_TIMEOUT = (5, 30)

logger = custom_logger(__name__)


class TorrentClientInterface(ABC):
    """Abstract base class for torrent clients"""

    @abstractmethod
    def get_torrents(self, user: User) -> List[Dict[str, Any]]:
        """Get list of torrents for a user"""
        pass

    @abstractmethod
    def add_torrent(self, torrent_url: str, user: User, label: str = None, category: str = None, download_dir: str = None) -> bool:
        """Add a torrent from URL/magnet link. Category is optional (qBittorrent only). download_dir overrides destination (Transmission only)."""
        pass

    @abstractmethod
    def delete_torrent(self, torrent_id: str, user: User, delete_data: bool = True) -> bool:
        """Delete a torrent"""
        pass

    @abstractmethod
    def pause_torrent(self, torrent_id: str, user: User) -> bool:
        """Pause a torrent"""
        pass

    @abstractmethod
    def resume_torrent(self, torrent_id: str, user: User) -> bool:
        """Resume/start a torrent"""
        pass

    @abstractmethod
    def add_label_to_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Add label to torrent"""
        pass

    @abstractmethod
    def remove_label_from_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Remove label from torrent"""
        pass

    @abstractmethod
    def set_category(self, torrent_id: str, user: User, category: str) -> bool:
        """Set category for a torrent (qBittorrent only, no-op for others)"""
        pass

    def delete_old_torrents(self) -> None:
        """Delete old completed torrents - optional implementation"""
        pass

    def pause_stale_torrents(self) -> None:
        """Pause torrents with no activity for configured days - optional implementation"""
        pass


class TransmissionClient(TorrentClientInterface):
    """Transmission torrent client implementation"""

    def __init__(self, url: str = None, username: str = None, password: str = None):
        self.url = url or TRANSMISSION_URL
        self.username = username or TRANSMISSION_USER
        self.password = password or TRANSMISSION_PASS

    def _get_session_id(self) -> Optional[str]:
        """Get Transmission session ID"""
        try:
            response = requests.get(
                self.url, auth=(self.username, self.password), timeout=CLIENT_TIMEOUT
            )
            return response.headers.get("X-Transmission-Session-Id")
        except Exception as e:
            logger.error(f"Failed to get Transmission session ID: {e}")
            return None

    def _make_request(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Make authenticated request to Transmission"""
        session_id = self._get_session_id()
        if not session_id:
            return None

        headers = {"X-Transmission-Session-Id": session_id}
        try:
            logger.debug(f"Making Transmission request with payload: {payload} and headers: {headers} to {self.url}")
            response = requests.post(
                self.url, 
                auth=(self.username, self.password), 
                json=payload,
                headers=headers,
                timeout=CLIENT_TIMEOUT
            )
            if response.status_code == 200:
                return response.json()
            else:
                logger.error(f"Transmission request failed: {response.status_code} - {response.text}")
                return None
        except Exception as e:
            logger.error(f"Transmission request error: {e}")
            return None

    def _check_user_access(self, user: User, torrent_id: str) -> bool:
        """Check if user has access to torrent"""
        if user.role == "admin":
            return True

        torrents = self.get_torrents(user)
        if torrents is None:
            return False

        torrent_ids = [str(t.get("id", "")) for t in torrents]
        if torrent_id not in torrent_ids:
            logger.warning(f"User {user.id} tried to access torrent {torrent_id} without permission.")
            return False
        return True

    def get_torrent_by_id(self, torrent_id: str) -> Optional[Dict[str, Any]]:
        """Get torrent details by ID"""
        payload = {
            "method": "torrent-get",
            "arguments": {
                "fields": [
                    "id", "name", "status", "labels", "totalSize", "percentDone",
                    "downloadedEver", "uploadedEver", "addedDate", "uploadRatio",
                    "files", "eta", "hashString"
                ],
                "ids": [int(torrent_id)]
            }
        }

        response_data = self._make_request(payload)
        if not response_data:
            return None

        torrents = response_data.get('arguments', {}).get('torrents', [])
        if torrents:
            return torrents[0]
        return None

    def get_torrents(self, user: User) -> List[Dict[str, Any]]:
        """Get torrents filtered by user permissions"""
        payload = {
            "method": "torrent-get",
            "arguments": {
                "fields": [
                    "id", "name", "status", "labels", "totalSize", "percentDone",
                    "downloadedEver", "uploadedEver", "addedDate", "activityDate", "uploadRatio",
                    "files", "eta", "hashString"
                ]
            }
        }

        response_data = self._make_request(payload)
        if not response_data:
            return []

        torrents = response_data.get('arguments', {}).get('torrents', [])
        filtered_torrents = []

        for torrent in torrents:
            # Filter by label and user permissions
            torrent_labels = torrent.get("labels", [])
            # Admins see all torrents regardless of label — existing torrents
            # added before the label system have no labels at all.
            if user.role != "admin":
                if LABEL not in torrent_labels or user.id not in torrent_labels:
                    continue

            # Process torrent data
            status = self._get_torrent_status(torrent["status"])
            name = torrent["name"].replace("_", " ").replace("+", " ").replace(".", " ").strip()
            percent_done = torrent["percentDone"] * 100
            hash_string = torrent.get("hashString", "")
            imported = BEETS_COMPLETE_LABEL in torrent_labels
            import_error = BEETS_ERROR_LABEL in torrent_labels

            # Get added_by info for admin users
            added_by = None
            if user.role == "admin":
                for label in torrent_labels:
                    if label.startswith("username:"):
                        added_by = label.split(":", 1)[1]
                        break

            candidates = []
            if import_error:
                candidates = get_candidates(hash_string)

            filtered_torrents.append({
                "id": torrent["id"],
                "labels": torrent_labels,
                "name": name,
                "status": status,
                "total_size": torrent["totalSize"],
                "percent_done": percent_done,
                "downloaded_ever": torrent["downloadedEver"],
                "uploaded_ever": torrent["uploadedEver"],
                "added_date": torrent["addedDate"],
                "activity_date": torrent.get("activityDate", 0),
                "files": torrent.get("files", []),
                "use_beets_import": USE_BEETS_IMPORT,
                "imported": imported,
                "importError": import_error,
                "eta": torrent.get("eta", -1),
                "candidates": candidates,
                "hash_string": hash_string,
                "added_by": added_by,
                "upload_ratio": round(torrent.get("uploadRatio", 0.0), 2)
            })

        # Sort by status and added date
        filtered_torrents.sort(key=lambda x: (x["status"] != "Stopped", x["added_date"]), reverse=True)
        return filtered_torrents

    def add_torrent(self, torrent_url: str, user: User, label: str = None, category: str = None, download_dir: str = None) -> bool:
        """Add torrent to Transmission (category parameter ignored - Transmission uses labels).
        If download_dir is provided, the torrent will download to that path instead of
        Transmission's global default."""
        if label is None:
            label = LABEL

        logger.debug(f"Adding torrent URL: {torrent_url}")
        import os
        if os.path.isfile(torrent_url):
            # Local .torrent file: encode as base64 metainfo for Transmission RPC
            import base64
            with open(torrent_url, 'rb') as f:
                metainfo = base64.b64encode(f.read()).decode('ascii')
            args: dict = {"metainfo": metainfo}
            if download_dir:
                args["download-dir"] = download_dir
                logger.info(f"Routing torrent to download-dir: {download_dir}")
            payload = {
                "method": "torrent-add",
                "arguments": args
            }
        else:
            torrent_url = self._get_jackett_magnet(torrent_url)
            args = {"filename": torrent_url}
            if download_dir:
                args["download-dir"] = download_dir
                logger.info(f"Routing torrent to download-dir: {download_dir}")
            payload = {
                "method": "torrent-add",
                "arguments": args
            }

        response_data = self._make_request(payload)
        if not response_data:
            return False

        try:
            logger.debug(f"Transmission add_torrent response: {response_data}")
            # torrent-add returns either 'torrent-added' or 'torrent-duplicate'
            args = response_data.get('arguments', {})
            added = args.get('torrent-added') or args.get('torrent-duplicate')
            if not added:
                logger.error(f"Unexpected torrent-add response: {response_data}")
                return False
            torrent_id = added['id']
            self.add_label_to_torrent(torrent_id, user, label)
            return True
        except (KeyError, TypeError) as e:
            logger.exception(f"Error adding torrent: {e}")
            return False

    def delete_torrent(self, torrent_id: str, user: User, delete_data: bool = True) -> bool:
        """Delete torrent from Transmission"""
        if not user:
            return False

        if not self._check_user_access(user, torrent_id):
            return False

        payload = {
            "method": "torrent-remove",
            "arguments": {
                "ids": [int(torrent_id)],
                "delete-local-data": delete_data
            }
        }

        response_data = self._make_request(payload)
        if response_data:
            logger.info(f"Torrent {torrent_id} {'and its data' if delete_data else ''} deleted successfully.")
            return True
        return False

    def pause_torrent(self, torrent_id: str, user: User) -> bool:
        """Pause torrent in Transmission"""
        if not self._check_user_access(user, torrent_id):
            return False

        payload = {
            "method": "torrent-stop",
            "arguments": {"ids": [int(torrent_id)]}
        }

        response_data = self._make_request(payload)
        logger.debug(f"Pause torrent response: {response_data}")
        if response_data:
            logger.info(f"Torrent {torrent_id} paused successfully.")
            return True
        return False

    def resume_torrent(self, torrent_id: str, user: User) -> bool:
        """Resume/start torrent in Transmission"""
        if not self._check_user_access(user, torrent_id):
            return False

        payload = {
            "method": "torrent-start",
            "arguments": {"ids": [int(torrent_id)]}
        }

        response_data = self._make_request(payload)
        if response_data:
            logger.info(f"Torrent {torrent_id} started successfully.")
            return True
        return False

    def add_label_to_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Add label to torrent"""
        torrent = self.get_torrent_by_id(torrent_id=torrent_id)
        if not torrent:
            logger.warning(f"Failed to retrieve torrent with ID {torrent_id}")
            return False

        current_labels = torrent.get("labels", [])
        logger.debug(f"Current labels for torrent {torrent_id}: {current_labels}")
        new_labels = list(set(current_labels + [label]))

        # Add user labels
        if user:
            new_labels.append(user.id)
            if user.username:
                new_labels.append(f"username:{user.username}")
            new_labels = list(set(new_labels))

        payload = {
            "method": "torrent-set",
            "arguments": {
                "ids": [int(torrent_id)],
                "labels": new_labels
            }
        }

        response_data = self._make_request(payload)
        return response_data is not None

    def remove_label_from_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Remove label from torrent"""
        torrent = self.get_torrent_by_id(torrent_id)
        if not torrent:
            logger.warning(f"Failed to retrieve torrent with ID {torrent_id}")
            return False

        current_labels = torrent.get("labels", [])
        new_labels = list(set(current_labels) - {label})

        if not new_labels:
            return True  # Nothing to do

        payload = {
            "method": "torrent-set",
            "arguments": {
                "ids": [int(torrent_id)],
                "labels": new_labels
            }
        }

        response_data = self._make_request(payload)
        return response_data is not None

    def delete_old_torrents(self) -> None:
        """Delete old completed torrents"""
        torrents = self.get_torrents(ADMIN_USER_DICT)
        torrents = [t for t in torrents if (
            "audiobook" in t.get("labels", []) and 
            BEETS_COMPLETE_LABEL in t.get("labels", []) and 
            BEETS_ERROR_LABEL not in t.get("labels", [])
        )]

        current_time = time.time()
        for torrent in torrents:
            time_difference_days = (current_time - torrent["added_date"]) / (60 * 60 * 24)

            if (time_difference_days > DELETE_AFTER_DAYS and 
                torrent["upload_ratio"] > 1.0):
                self.delete_torrent(torrent["id"], user=ADMIN_USER_DICT, delete_data=False)
                logger.info(f"DELETED: {torrent['name']}")

            if time_difference_days > STRICTLY_DELETE_AFTER_DAYS:
                self.delete_torrent(torrent["id"], user=ADMIN_USER_DICT, delete_data=True)
                logger.info(f"DELETED: {torrent['name']}")

    def pause_stale_torrents(self) -> None:
        torrents = self.get_torrents(ADMIN_USER_DICT)
        torrents = [t for t in torrents if (
            t.get("status") != "Stopped" and
            BEETS_COMPLETE_LABEL not in t.get("labels", [])
        )]

        current_time = time.time()
        for torrent in torrents:
            activity_date = torrent.get("activity_date", 0)
            if activity_date == 0:
                continue
            
            days_since_activity = (current_time - activity_date) / (60 * 60 * 24)
            
            if days_since_activity > PAUSE_STALE_AFTER_DAYS:
                self.pause_torrent(str(torrent["id"]), user=ADMIN_USER_DICT)
                logger.info(f"PAUSED STALE: {torrent['name']} (no activity for {int(days_since_activity)} days)")

    def _get_jackett_magnet(self, url: str) -> str:
        """Convert URL to magnet link if needed"""
        try:
            if url.startswith("magnet:"):
                return url
            # The browser was given a keyless URL; restore the key to fetch it.
            url = with_apikey(url)
            response = requests.get(url, allow_redirects=False, timeout=CLIENT_TIMEOUT)
            if response.status_code in [301, 302]:
                return response.headers.get("Location", url)
        except Exception as e:
            logger.error(f"Error fetching magnet URL: {e}")
            return url
        return url

    def _get_torrent_status(self, status_code: int) -> str:
        """Convert status code to readable status"""
        status_map = {
            0: "Stopped",
            1: "Queued to check",
            2: "Checking",
            3: "Queued to download",
            4: "Downloading",
            5: "Queued to seed",
            6: "Seeding"
        }
        return status_map.get(status_code, "Unknown")

    def set_category(self, torrent_id: str, user: User, category: str) -> bool:
        """Set category - not supported in Transmission (uses labels instead)"""
        logger.warning("Transmission does not support categories - use labels instead")
        return False

class DecypharrClient(TorrentClientInterface):
    """Decypharr torrent client implementation"""

    def __init__(self, url: str = "", api_key: str = ""):
        self.url = url.rstrip('/')
        self.api_key = api_key
        self.session = requests.Session()
        if api_key:
            # Set the API key in headers for authentication
            self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    def _make_request(self, method: str, endpoint: str, **kwargs) -> Optional[Dict[str, Any]]:
        """Make request to Decypharr API"""
        try:
            url = f"{self.url}{endpoint}"
            logger.debug(f"Making {method} request to {url} with kwargs: {kwargs}")
            kwargs.setdefault("timeout", CLIENT_TIMEOUT)
            response = self.session.request(method, url, **kwargs)
            
            if response.status_code == 404:
                logger.warning(f"Endpoint {endpoint} not found (404) - feature not implemented in Decypharr")
                return None
                
            response.raise_for_status()
            return response.json() if response.content else {}
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                logger.warning(f"Decypharr API endpoint {endpoint} not implemented")
            else:
                logger.error(f"Decypharr API HTTP error: {e}")
            return None
        except Exception as e:
            logger.error(f"Decypharr API request failed: {e}")
            return None

    def get_arrs(self) -> List[Dict[str, Any]]:
        """Get all configured Arrs from Decypharr"""
        response_data = self._make_request('GET', '/api/arrs')
        if not response_data:
            logger.warning("Decypharr /api/arrs endpoint not implemented - returning empty list")
            return []
        return response_data

    def add_content(self, magnet_url: str) -> Dict[str, Any]:
        """Add content to Decypharr using /api/add endpoint"""
        
        # Prepare multipart form data payload matching working sample
        files = {
            "urls": (None, magnet_url),
            "arr": (None, ""),
            "downloadFolder": (None, "/mnt"),
            "action": (None, "none"),
            "downloadUncached": (None, "true")
        }

        response_data = self._make_request('POST', '/api/add', files=files)
        if not response_data:
            logger.warning("Decypharr /api/add endpoint failed")
            return {"results": [], "errors": ["Add content feature failed"]}
        
        return response_data

    def get_torrents(self, user: User) -> List[Dict[str, Any]]:
        """Get torrents from Decypharr using /api/torrents endpoint"""
        response_data = self._make_request('GET', '/api/torrents')
        if not response_data:
            logger.warning("Decypharr /api/torrents endpoint not implemented - returning empty list")
            return []

        # Convert Decypharr format to our internal format
        filtered_torrents = []
        for torrent in response_data:
            # Map Decypharr fields to our internal format
            filtered_torrents.append({
                "id": torrent.get("hash", ""),  # Use hash as ID
                "labels": [torrent.get("category", "")] if torrent.get("category") else [],
                "name": torrent.get("name", "").replace("_", " ").replace("+", " ").replace(".", " ").strip(),
                "status": self._map_torrent_status(torrent.get("status", "unknown")),
                "total_size": torrent.get("size", 0),
                "percent_done": (torrent.get("progress", 0) * 100) if torrent.get("progress") else 0,
                "downloaded_ever": 0,  # Not available in Decypharr API
                "uploaded_ever": 0,    # Not available in Decypharr API
                "added_date": self._parse_date(torrent.get("addedOn", "")),
                "files": [],  # Not available in this endpoint
                "use_beets_import": False,  # Decypharr handles this differently
                "imported": False,
                "importError": False,
                "eta": -1,  # Not available in Decypharr API
                "candidates": [],
                "hash_string": torrent.get("hash", ""),
                "added_by": "",  # Decypharr is single-user
                "upload_ratio": 0.0  # Not available in Decypharr API
            })

        return filtered_torrents

    def delete_torrents(self, hashes: List[str], remove_from_debrid: bool = False) -> bool:
        """Delete multiple torrents using Decypharr API"""
        params = {
            'hashes': ','.join(hashes),
            'removeFromDebrid': str(remove_from_debrid).lower()
        }
        response_data = self._make_request('DELETE', '/api/torrents', params=params)
        if response_data is None:
            logger.warning("Decypharr batch torrent deletion not implemented")
            return False
        return True

    def delete_single_torrent(self, category: str, hash_id: str, remove_from_debrid: bool = False) -> bool:
        """Delete single torrent by category and hash"""
        params = {'removeFromDebrid': str(remove_from_debrid).lower()}
        response_data = self._make_request('DELETE', f'/api/torrents/{category}/{hash_id}', params=params)
        if response_data is None:
            logger.warning("Decypharr single torrent deletion not implemented")
            return False
        return True

    def add_torrent(self, torrent_url: str, user: User, label: str = None, category: str = None, download_dir: str = None) -> bool:
        """Add torrent to Decypharr using the /api/add endpoint (category and download_dir parameters ignored)"""
        # Use Decypharr's native add endpoint
        result = self.add_content(torrent_url)
        if result and (result.get("results") or result.get("success")):
            logger.info(f"Successfully added torrent to Decypharr: {torrent_url}")
            return True
        
        logger.error(f"Failed to add torrent using Decypharr add endpoint: {result}")
        return False

    def delete_torrent(self, torrent_id: str, user: User, delete_data: bool = True) -> bool:
        """Delete torrent from Decypharr"""
        # Try using the single torrent deletion endpoint first
        success = self.delete_single_torrent("", torrent_id, delete_data)
        if not success:
            # Fallback to batch deletion
            success = self.delete_torrents([torrent_id], delete_data)
        
        if success:
            logger.info(f"Torrent {torrent_id} {'and its data' if delete_data else ''} deleted successfully.")
        else:
            logger.warning(f"Failed to delete torrent {torrent_id} - feature may not be implemented")
        return success

    def pause_torrent(self, torrent_id: str, user: User) -> bool:
        """Pause torrent in Decypharr"""
        logger.warning("Decypharr pause torrent feature not implemented")
        return False

    def resume_torrent(self, torrent_id: str, user: User) -> bool:
        """Resume torrent in Decypharr"""
        logger.warning("Decypharr resume torrent feature not implemented")
        return False

    def add_label_to_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Add tag/label to torrent in Decypharr"""
        logger.warning("Decypharr add label feature not implemented")
        return False

    def remove_label_from_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Remove tag/label from torrent in Decypharr"""
        logger.warning("Decypharr remove label feature not implemented")
        return False

    def set_category(self, torrent_id: str, user: User, category: str) -> bool:
        """Set category - not supported in Decypharr"""
        logger.warning("Decypharr does not support categories")
        return False
    def delete_old_torrents(self) -> None:
        """Decypharr handles cleanup automatically via debrid services"""
        logger.info("Decypharr handles torrent cleanup automatically via debrid services")
        pass

    def pause_stale_torrents(self) -> None:
        logger.info("Decypharr handles stale torrent management via debrid services")
        pass

    def _map_torrent_status(self, status: str) -> str:
        """Map Decypharr status to internal status"""
        # Map common statuses
        status_map = {
            "downloading": "Downloading",
            "seeding": "Seeding", 
            "completed": "Complete",
            "paused": "Stopped",
            "error": "Error",
            "queued": "Queued"
        }
        return status_map.get(status.lower(), status)

    def _parse_date(self, date_str: str) -> int:
        """Parse date string to timestamp"""
        try:
            if date_str:
                from datetime import datetime
                dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
                return int(dt.timestamp())
        except:
            pass
        return 0


class QBittorrentClient(TorrentClientInterface):
    """qBittorrent torrent client implementation using Web API v2"""

    def __init__(self, url: str = "", username: str = "", password: str = ""):
        self.url = (url or QBITTORRENT_URL).rstrip('/')
        self.username = username or QBITTORRENT_USERNAME
        self.password = password or QBITTORRENT_PASSWORD
        self.session = requests.Session()
        self._logged_in = False

    def _login(self) -> bool:
        """Authenticate with qBittorrent and get session cookie"""
        if self._logged_in:
            return True

        try:
            response = self.session.post(
                f"{self.url}/api/v2/auth/login",
                data={"username": self.username, "password": self.password},
                headers={"Referer": self.url},
                timeout=CLIENT_TIMEOUT
            )
            if (response.status_code == 200 and response.text == "Ok.") or (
                response.status_code == 204
                and any(
                    cookie_name.startswith("QBT_SID")
                    for cookie_name in self.session.cookies.keys()
                )
            ):
                self._logged_in = True
                return True
            logger.error(f"qBittorrent login failed: {response.status_code} - {response.text}")
            return False
        except Exception as e:
            logger.error(f"qBittorrent login error: {e}")
            return False

    def _make_request(self, method: str, endpoint: str, **kwargs) -> Optional[requests.Response]:
        """Make authenticated request to qBittorrent API"""
        if not self._login():
            return None

        try:
            url = f"{self.url}/api/v2{endpoint}"
            logger.debug(f"Making {method} request to {url}")
            kwargs.setdefault("timeout", CLIENT_TIMEOUT)
            response = self.session.request(method, url, **kwargs)
            
            if response.status_code == 403:
                self._logged_in = False
                if self._login():
                    response = self.session.request(method, url, **kwargs)
                else:
                    return None
            
            return response
        except Exception as e:
            logger.error(f"qBittorrent API request failed: {e}")
            return None

    def _check_user_access(self, user: User, torrent_hash: str) -> bool:
        """Check if user has access to torrent"""
        if user.role == "admin":
            return True

        torrents = self.get_torrents(user)
        torrent_hashes = [t.get("hash_string", "") for t in torrents]
        if torrent_hash not in torrent_hashes:
            logger.warning(f"User {user.id} tried to access torrent {torrent_hash} without permission.")
            return False
        return True

    def _ensure_tags_exist(self, tags: List[str]) -> bool:
        """Ensure tags exist in qBittorrent (create if they don't)"""
        response = self._make_request('POST', '/torrents/createTags', data={"tags": ",".join(tags)})
        return response is not None and response.status_code == 200

    def _get_torrent_files(self, torrent_hash: str) -> List[Dict[str, Any]]:
        """Get files for a specific torrent"""
        response = self._make_request('GET', '/torrents/files', params={"hash": torrent_hash})
        if not response or response.status_code != 200:
            return []
        try:
            return response.json()
        except:
            return []


    def get_torrents(self, user: User) -> List[Dict[str, Any]]:
        """Get torrents filtered by user permissions"""
        response = self._make_request('GET', '/torrents/info')
        if not response or response.status_code != 200:
            return []

        try:
            torrents = response.json()
        except:
            return []

        filtered_torrents = []
        for torrent in torrents:
            tags = torrent.get("tags", "").split(", ") if torrent.get("tags") else []
            
            if LABEL not in tags or (user.id not in tags and user.role != "admin"):
                continue

            status = self._map_torrent_status(torrent.get("state", "unknown"))
            name = torrent.get("name", "").replace("_", " ").replace("+", " ").replace(".", " ").strip()
            percent_done = torrent.get("progress", 0) * 100
            hash_string = torrent.get("hash", "")
            imported = BEETS_COMPLETE_LABEL in tags
            import_error = BEETS_ERROR_LABEL in tags

            added_by = None
            if user.role == "admin":
                for tag in tags:
                    if tag.startswith("username:"):
                        added_by = tag.split(":", 1)[1]
                        break

            candidates = []
            if import_error:
                candidates = get_candidates(hash_string)


            # Fetch files for this torrent (for beets integration)
            files = self._get_torrent_files(hash_string)
            filtered_torrents.append({
                "id": hash_string,
                "labels": tags,
                "name": name,
                "status": status,
                "total_size": torrent.get("total_size", 0),
                "percent_done": percent_done,
                "downloaded_ever": torrent.get("downloaded", 0),
                "uploaded_ever": torrent.get("uploaded", 0),
                "added_date": torrent.get("added_on", 0),
                "files": files,
                "use_beets_import": USE_BEETS_IMPORT,
                "imported": imported,
                "importError": import_error,
                "eta": torrent.get("eta", -1),
                "candidates": candidates,
                "hash_string": hash_string,
                "added_by": added_by,
                "upload_ratio": round(torrent.get("ratio", 0.0), 2)
            })

        filtered_torrents.sort(key=lambda x: (x["status"] != "Stopped", x["added_date"]), reverse=True)
        return filtered_torrents

    def add_torrent(self, torrent_url: str, user: User, label: str = None, category: str = None, download_dir: str = None) -> bool:
        """Add torrent to qBittorrent (download_dir is ignored - use qBittorrent category save paths)"""
        if label is None:
            label = LABEL

        import os
        is_file = os.path.isfile(torrent_url)
        if not is_file:
            torrent_url = self._get_jackett_magnet(torrent_url)

        user_tags = [label, user.id]
        if user.username:
            user_tags.append(f"username:{user.username}")
        
        self._ensure_tags_exist(user_tags)

        effective_category = category or QBITTORRENT_CATEGORY

        if is_file:
            # Upload .torrent file directly
            with open(torrent_url, 'rb') as f:
                files = {'torrents': (os.path.basename(torrent_url), f, 'application/x-bittorrent')}
                form = {'tags': ','.join(user_tags)}
                if effective_category:
                    form['category'] = effective_category
                response = self._make_request('POST', '/torrents/add', files=files, data=form)
        else:
            data = {
                "urls": torrent_url,
                "tags": ",".join(user_tags)
            }
            if effective_category:
                data["category"] = effective_category
            response = self._make_request('POST', '/torrents/add', data=data)

        if response and response.status_code == 200 and response.text == "Ok.":
            logger.info(f"Successfully added torrent to qBittorrent: {torrent_url}")
            return True
        
        logger.error(f"Failed to add torrent to qBittorrent: {response.text if response else 'No response'}")
        return False

    def delete_torrent(self, torrent_id: str, user: User, delete_data: bool = True) -> bool:
        """Delete torrent from qBittorrent"""
        if not user:
            return False

        if not self._check_user_access(user, torrent_id):
            return False

        response = self._make_request(
            'POST',
            '/torrents/delete',
            data={
                "hashes": torrent_id,
                "deleteFiles": "true" if delete_data else "false"
            }
        )

        if response and response.status_code == 200:
            logger.info(f"Torrent {torrent_id} {'and its data' if delete_data else ''} deleted successfully.")
            return True
        return False

    def pause_torrent(self, torrent_id: str, user: User) -> bool:
        """Pause torrent in qBittorrent"""
        if not self._check_user_access(user, torrent_id):
            return False

        response = self._make_request('POST', '/torrents/pause', data={"hashes": torrent_id})
        if response and response.status_code == 200:
            logger.info(f"Torrent {torrent_id} paused successfully.")
            return True
        return False

    def resume_torrent(self, torrent_id: str, user: User) -> bool:
        """Resume/start torrent in qBittorrent"""
        if not self._check_user_access(user, torrent_id):
            return False

        response = self._make_request('POST', '/torrents/resume', data={"hashes": torrent_id})
        if response and response.status_code == 200:
            logger.info(f"Torrent {torrent_id} started successfully.")
            return True
        return False

    def add_label_to_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Add tag to torrent in qBittorrent"""
        self._ensure_tags_exist([label])
        
        tags_to_add = [label]
        if user:
            tags_to_add.append(user.id)
            if user.username:
                tags_to_add.append(f"username:{user.username}")
            self._ensure_tags_exist(tags_to_add)

        response = self._make_request(
            'POST', 
            '/torrents/addTags', 
            data={
                "hashes": torrent_id,
                "tags": ",".join(tags_to_add)
            }
        )
        return response is not None and response.status_code == 200

    def remove_label_from_torrent(self, torrent_id: str, user: User, label: str) -> bool:
        """Remove tag from torrent in qBittorrent"""
        response = self._make_request(
            'POST',
            '/torrents/removeTags',
            data={
                "hashes": torrent_id,
                "tags": label
            }
        )
        return response is not None and response.status_code == 200

    def set_category(self, torrent_id: str, user: User, category: str) -> bool:
        """Set category for a torrent in qBittorrent"""
        if not self._check_user_access(user, torrent_id):
            return False

        response = self._make_request(
            'POST',
            '/torrents/setCategory',
            data={
                "hashes": torrent_id,
                "category": category
            }
        )
        if response and response.status_code == 200:
            logger.info(f"Set category '{category}' for torrent {torrent_id}")
            return True
        logger.error(f"Failed to set category for torrent {torrent_id}: {response.text if response else 'No response'}")
        return False
    def delete_old_torrents(self) -> None:
        """Delete old completed torrents"""
        torrents = self.get_torrents(ADMIN_USER_DICT)
        torrents = [t for t in torrents if (
            LABEL in t.get("labels", []) and 
            BEETS_COMPLETE_LABEL in t.get("labels", []) and 
            BEETS_ERROR_LABEL not in t.get("labels", [])
        )]

        current_time = time.time()
        for torrent in torrents:
            time_difference_days = (current_time - torrent["added_date"]) / (60 * 60 * 24)

            if (time_difference_days > DELETE_AFTER_DAYS and 
                torrent["upload_ratio"] > 1.0):
                self.delete_torrent(torrent["id"], user=ADMIN_USER_DICT, delete_data=False)
                logger.info(f"DELETED: {torrent['name']}")

            if time_difference_days > STRICTLY_DELETE_AFTER_DAYS:
                self.delete_torrent(torrent["id"], user=ADMIN_USER_DICT, delete_data=True)
                logger.info(f"DELETED: {torrent['name']}")

    def pause_stale_torrents(self) -> None:
        torrents = self.get_torrents(ADMIN_USER_DICT)
        torrents = [t for t in torrents if (
            t.get("status") != "Stopped" and
            BEETS_COMPLETE_LABEL not in t.get("labels", [])
        )]

        current_time = time.time()
        for torrent in torrents:
            activity_date = torrent.get("activity_date", 0)
            if activity_date == 0:
                continue
            
            days_since_activity = (current_time - activity_date) / (60 * 60 * 24)
            
            if days_since_activity > PAUSE_STALE_AFTER_DAYS:
                self.pause_torrent(str(torrent["id"]), user=ADMIN_USER_DICT)
                logger.info(f"PAUSED STALE: {torrent['name']} (no activity for {int(days_since_activity)} days)")

    def _get_jackett_magnet(self, url: str) -> str:
        """Convert URL to magnet link if needed"""
        try:
            if url.startswith("magnet:"):
                return url
            # The browser was given a keyless URL; restore the key to fetch it.
            url = with_apikey(url)
            response = requests.get(url, allow_redirects=False, timeout=CLIENT_TIMEOUT)
            if response.status_code in [301, 302]:
                return response.headers.get("Location", url)
        except Exception as e:
            logger.error(f"Error fetching magnet URL: {e}")
            return url
        return url

    def _map_torrent_status(self, state: str) -> str:
        """Map qBittorrent state to readable status"""
        status_map = {
            "error": "Error",
            "missingFiles": "Missing Files",
            "uploading": "Seeding",
            "pausedUP": "Stopped",
            "queuedUP": "Queued to seed",
            "stalledUP": "Seeding",
            "checkingUP": "Checking",
            "forcedUP": "Seeding",
            "allocating": "Allocating",
            "downloading": "Downloading",
            "metaDL": "Downloading metadata",
            "pausedDL": "Stopped",
            "queuedDL": "Queued to download",
            "stalledDL": "Downloading",
            "checkingDL": "Checking",
            "forcedDL": "Downloading",
            "checkingResumeData": "Checking",
            "moving": "Moving",
            "unknown": "Unknown"
        }
        return status_map.get(state, state)


# Factory function to create appropriate client
def create_torrent_client(client_type: TorrentClientType, **kwargs) -> TorrentClientInterface:
    """Factory function to create torrent client instances"""
    if client_type == TorrentClientType.transmission:
        return TransmissionClient(**kwargs)
    elif client_type == TorrentClientType.decypharr:
        return DecypharrClient(**kwargs)
    elif client_type == TorrentClientType.qbittorrent:
        return QBittorrentClient(**kwargs)
    else:
        raise ValueError(f"Unsupported torrent client type: {client_type}")
