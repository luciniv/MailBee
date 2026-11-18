"""
Minimal async Google Sheets client.

Authenticates as a Google Cloud service account and talks to the Sheets v4
REST API directly, so no Google client library is needed: the JWT is signed
with `cryptography` and requests go through `aiohttp` (both already installed).

The target spreadsheet must be shared (Editor) with the service account's
client_email, or every call returns 403.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Dict, List, Optional

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

TOKEN_URL = "https://oauth2.googleapis.com/token"
SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class SheetsError(Exception):
    pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _quote_title(title: str) -> str:
    """A tab title as an A1 range prefix, e.g. 'My Tab'."""
    return "'" + title.replace("'", "''") + "'"


class SheetsClient:
    def __init__(self, service_account_file: str, spreadsheet_id: str):
        with open(service_account_file, "r") as f:
            info = json.load(f)

        self.client_email: str = info["client_email"]
        self._private_key = serialization.load_pem_private_key(
            info["private_key"].encode(), password=None
        )
        self.spreadsheet_id = spreadsheet_id
        self._token: Optional[str] = None
        self._token_expiry = 0.0

    # ------------------------------------------------------------------ auth

    def _signed_jwt(self) -> str:
        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT"}
        claims = {
            "iss": self.client_email,
            "scope": SCOPE,
            "aud": TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
        }
        signing_input = (
            _b64url(json.dumps(header, separators=(",", ":")).encode())
            + "."
            + _b64url(json.dumps(claims, separators=(",", ":")).encode())
        )
        signature = self._private_key.sign(
            signing_input.encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        return signing_input + "." + _b64url(signature)

    async def _access_token(self, session: aiohttp.ClientSession) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token

        data = {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": self._signed_jwt(),
        }
        async with session.post(TOKEN_URL, data=data) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200:
                raise SheetsError(f"Google token request failed ({resp.status}): {body}")

        self._token = body["access_token"]
        self._token_expiry = time.time() + int(body.get("expires_in", 3600))
        return self._token

    # --------------------------------------------------------------- requests

    async def _request(
        self,
        session: aiohttp.ClientSession,
        method: str,
        path: str,
        payload: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> dict:
        token = await self._access_token(session)
        url = f"{SHEETS_URL}/{self.spreadsheet_id}{path}"
        headers = {"Authorization": f"Bearer {token}"}

        async with session.request(
            method, url, json=payload, params=params, headers=headers
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200:
                raise SheetsError(f"Sheets API {method} {path} failed ({resp.status}): {body}")
            return body

    async def replace_tabs(self, tabs: Dict[str, List[list]]) -> None:
        """
        Overwrite each named tab with the given rows, creating missing tabs.

        Values are written with USER_ENTERED, so strings starting with '=' are
        treated as formulas (used for HYPERLINK) and a leading apostrophe
        forces plain text.
        """
        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            meta = await self._request(
                session, "GET", "", params={"fields": "sheets.properties.title"}
            )
            existing = {s["properties"]["title"] for s in meta.get("sheets", [])}

            missing = [title for title in tabs if title not in existing]
            if missing:
                await self._request(
                    session,
                    "POST",
                    ":batchUpdate",
                    {"requests": [{"addSheet": {"properties": {"title": t}}} for t in missing]},
                )

            ranges = [_quote_title(title) for title in tabs]
            await self._request(
                session, "POST", "/values:batchClear", {"ranges": ranges}
            )

            await self._request(
                session,
                "POST",
                "/values:batchUpdate",
                {
                    "valueInputOption": "USER_ENTERED",
                    "data": [
                        {"range": f"{_quote_title(title)}!A1", "values": rows}
                        for title, rows in tabs.items()
                    ],
                },
            )
