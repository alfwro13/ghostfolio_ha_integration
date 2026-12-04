"""API client for Ghostfolio."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

from .const import (
    API_MAX_RETRIES,
    API_TIMEOUT,
    GHOSTFOLIO_ASSET_PATH,
    GHOSTFOLIO_ASSET_PROFILE_PATH,
)

_LOGGER = logging.getLogger(__name__)


class GhostfolioAPIError(Exception):
    """Exception to indicate a general API error."""


class GhostfolioForbiddenError(GhostfolioAPIError):
    """Exception to indicate the token lacks permission for an endpoint (HTTP 403)."""


class GhostfolioAuthError(Exception):
    """Exception to indicate an authentication error."""


class GhostfolioAPI:
    """API client for Ghostfolio."""

    def __init__(self, base_url: str, access_token: str, verify_ssl: bool = True) -> None:
        """Initialize the API client."""
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token
        self.verify_ssl = verify_ssl
        self.auth_token: str | None = None
        self._session: aiohttp.ClientSession | None = None
        self._auth_lock = asyncio.Lock()
        # Set after the first 403 from /asset-profiles (non-admin token); all
        # later market data requests then go straight to /asset. Resets on reload.
        self._asset_profiles_forbidden = False

    async def authenticate(self) -> str | None:
        """Authenticate with Ghostfolio and get auth token."""
        async with self._auth_lock:
            # Re-check inside the lock: another coroutine may have already refreshed
            if self.auth_token:
                return self.auth_token

            url = f"{self.base_url}/api/v1/auth/anonymous"
            payload = {"accessToken": self.access_token}

            ssl_context = False if not self.verify_ssl else None
            try:
                async with self._get_session().post(url, json=payload, ssl=ssl_context) as response:
                    if response.status in [200, 201]:
                        try:
                            data = await response.json()
                        except ValueError as err:
                            raise GhostfolioAPIError("Invalid JSON in authentication response") from err
                        self.auth_token = data.get("authToken")
                        return self.auth_token
                    else:
                        _LOGGER.error("Authentication failed with status %s", response.status)
                        response_text = await response.text()
                        _LOGGER.debug("Response: %s", response_text)
                        raise GhostfolioAuthError(f"Authentication failed: {response.status}")
            except aiohttp.ClientError as err:
                _LOGGER.error("HTTP error during authentication: %s", err)
                raise GhostfolioAPIError(f"Connection error: {err}") from err

    async def get_portfolio_performance(self, range_param: str = "max", account_id: str | None = None) -> dict[str, Any]:
        """Get portfolio performance data, optionally filtered by account."""
        params = {"range": range_param}
        if account_id:
            params["accounts"] = account_id

        return await self._make_authenticated_request(
            f"{self.base_url}/api/v2/portfolio/performance",
            params=params
        )

    async def get_accounts(self) -> dict[str, Any]:
        """Get list of all accounts."""
        return await self._make_authenticated_request(
            f"{self.base_url}/api/v1/account"
        )

    async def get_holdings(self, account_id: str | None = None) -> dict[str, Any]:
        """Get holdings, optionally filtered by account."""
        params = {}
        if account_id:
            params["accounts"] = account_id
            
        return await self._make_authenticated_request(
            f"{self.base_url}/api/v1/portfolio/holdings",
            params=params
        )

    async def get_watchlist(self) -> list[dict[str, Any]]:
        """Get watchlist items."""
        return await self._make_authenticated_request(
            f"{self.base_url}/api/v1/watchlist"
        )

    async def get_activities(self) -> dict[str, Any]:
        """Get all activities/transactions to calculate dividends."""
        return await self._make_authenticated_request(
            f"{self.base_url}/api/v1/activities"
        )

    async def get_market_data(self, data_source: str, symbol: str) -> dict[str, Any]:
        """Get market data (price history and profile) for a specific symbol.

        Tries the admin-only /asset-profiles endpoint first (full profile incl.
        assetClass). If the token is not allowed to use it (403, non-admin user),
        falls back to /asset and remembers that for the rest of the session.
        """
        if not self._asset_profiles_forbidden:
            try:
                return await self._make_authenticated_request(
                    self.base_url
                    + GHOSTFOLIO_ASSET_PROFILE_PATH.format(data_source=data_source, symbol=symbol),
                    log_forbidden=False,
                )
            except GhostfolioForbiddenError:
                if not self._asset_profiles_forbidden:
                    self._asset_profiles_forbidden = True
                    _LOGGER.info(
                        "Access token lacks permission for /asset-profiles (non-admin user); "
                        "using /asset endpoint for market data"
                    )

        return await self.get_asset(data_source, symbol)

    async def get_asset(self, data_source: str, symbol: str) -> dict[str, Any]:
        """Get market data and a reduced asset profile; works for non-admin users."""
        return await self._make_authenticated_request(
            self.base_url + GHOSTFOLIO_ASSET_PATH.format(data_source=data_source, symbol=symbol)
        )

    async def get_provider_health(self, provider_code: str) -> dict[str, Any]:
        """Check the health status of a data provider."""
        url = f"{self.base_url}/api/v1/health/data-provider/{provider_code}"
        
        if not self.auth_token:
            await self.authenticate()
            
        headers = {"Authorization": f"Bearer {self.auth_token}"}
        ssl_context = False if not self.verify_ssl else None

        try:
            async with self._get_session().get(url, headers=headers, ssl=ssl_context) as response:
                return {
                    "code": provider_code,
                    "status_code": response.status,
                    "is_active": response.status == 200
                }
        except Exception as e:
            _LOGGER.debug("Health check failed for %s: %s", provider_code, e)
            return {
                "code": provider_code,
                "status_code": 0,
                "is_active": False
            }

    async def _make_authenticated_request(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        log_forbidden: bool = True,
    ) -> dict[str, Any]:
        """Helper to make authenticated requests with retry logic.

        Raises GhostfolioForbiddenError on HTTP 403. Pass log_forbidden=False when
        the caller handles a 403 itself (it is then logged at debug level only).
        """
        if not self.auth_token:
            await self.authenticate()

        headers = {"Authorization": f"Bearer {self.auth_token}"}
        ssl_context = False if not self.verify_ssl else None

        for attempt in range(API_MAX_RETRIES):
            try:
                async with self._get_session().get(url, params=params, headers=headers, ssl=ssl_context) as response:
                    if response.status == 200:
                        try:
                            return await response.json()
                        except ValueError as err:
                            raise GhostfolioAPIError(f"Invalid JSON response from {url}") from err
                    elif response.status == 401:
                        _LOGGER.info("Token expired, re-authenticating...")
                        self.auth_token = None
                        await self.authenticate()
                        if not self.auth_token:
                            raise GhostfolioAPIError("Re-authentication did not return a valid token")
                        headers = {"Authorization": f"Bearer {self.auth_token}"}

                        async with self._get_session().get(url, params=params, headers=headers, ssl=ssl_context) as retry_response:
                            if retry_response.status == 200:
                                try:
                                    return await retry_response.json()
                                except ValueError as err:
                                    raise GhostfolioAPIError(f"Invalid JSON response from {url} after re-auth") from err
                            else:
                                raise GhostfolioAPIError(f"API request failed after re-auth: {retry_response.status}")
                    elif response.status == 403:
                        response_text = await response.text()
                        if log_forbidden:
                            _LOGGER.error("Failed to fetch data from %s: %s", url, response_text[:500])
                        else:
                            _LOGGER.debug("Forbidden (403) from %s: %s", url, response_text[:500])
                        raise GhostfolioForbiddenError(f"API request forbidden: {url}")
                    else:
                        response_text = await response.text()
                        _LOGGER.error("Failed to fetch data from %s: %s", url, response_text[:500])
                        raise GhostfolioAPIError(f"API request failed: {response.status}")
            except aiohttp.ClientError as err:
                if attempt < API_MAX_RETRIES - 1:
                    _LOGGER.debug("Request to %s failed, retrying (attempt %d/%d): %s", url, attempt + 1, API_MAX_RETRIES, err)
                    await asyncio.sleep(2 ** attempt)
                    continue
                raise GhostfolioAPIError(f"Connection error after {API_MAX_RETRIES} attempts: {err}") from err

    def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session."""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        """Close the aiohttp session."""
        if self._session and not self._session.closed:
            await self._session.close()

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.close()
