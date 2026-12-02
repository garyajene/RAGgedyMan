"""Owner OAuth for ChatGPT and scoped bearer credentials for trusted applications."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import psycopg
from fastmcp.server.auth import OAuthProvider
from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
    RefreshToken, TokenError, construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route

SCOPE = "memory"
ACCESS_TTL = 900
REFRESH_TTL = 90 * 24 * 3600
OPAQUE = re.compile(r"[A-Za-z0-9_-]{43,128}")
CALLBACK = re.compile(
    r"https://chatgpt\.com/(?:connector/oauth/[A-Za-z0-9_-]+|connector_platform_oauth_redirect)"
)
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def required_secret(env, name):
    value = env.get(name, "")
    if not OPAQUE.fullmatch(value):
        raise ValueError(f"{name} must be a randomly generated URL-safe secret of at least 43 characters.")
    return value


def initialize_auth_db(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS raggedyman_oauth_grants (
            fingerprint BYTEA PRIMARY KEY,
            kind TEXT NOT NULL,
            family TEXT NOT NULL,
            expires_at BIGINT NOT NULL,
            payload JSONB NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS raggedyman_oauth_grants_family
        ON raggedyman_oauth_grants (family)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS raggedyman_oauth_grants_expiry
        ON raggedyman_oauth_grants (expires_at)
    """)


class MemoryAuth(OAuthProvider):
    def __init__(self, env):
        origin = env.get("RAGGEDYMAN_PUBLIC_ORIGIN", "https://web-production-05204.up.railway.app")
        parts = urlsplit(origin)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.path or parts.query or parts.fragment):
            raise ValueError("RAGGEDYMAN_PUBLIC_ORIGIN must be an HTTPS origin without a trailing slash.")
        callback = env.get("RAGGEDYMAN_CHATGPT_REDIRECT_URI", "")
        if not CALLBACK.fullmatch(callback):
            raise ValueError("Set RAGGEDYMAN_CHATGPT_REDIRECT_URI to the exact URL shown by ChatGPT.")
        self.origin = origin
        self.resource = origin + "/mcp"
        self.database_url = env["DATABASE_URL"]
        self.owner_code = required_secret(env, "RAGGEDYMAN_OWNER_CODE").encode()
        self.client_secret = required_secret(env, "RAGGEDYMAN_CHATGPT_CLIENT_SECRET")
        if hmac.compare_digest(self.owner_code, self.client_secret.encode()):
            raise ValueError("The owner code and OAuth client secret must be different.")
        self.client_id = env.get("RAGGEDYMAN_CHATGPT_CLIENT_ID", "raggedyman-chatgpt")
        if not re.fullmatch(r"[A-Za-z0-9_-]{5,80}", self.client_id):
            raise ValueError("Invalid RAGGEDYMAN_CHATGPT_CLIENT_ID.")
        self.client = OAuthClientInformationFull(
            client_id=self.client_id,
            client_secret=self.client_secret,
            token_endpoint_auth_method="client_secret_post",
            redirect_uris=[callback],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=SCOPE,
        )
        applications = json.loads(env.get("RAGGEDYMAN_APP_TOKENS", "{}"))
        if not isinstance(applications, dict):
            raise ValueError("RAGGEDYMAN_APP_TOKENS must be a JSON object of application names and secrets.")
        self.applications = {}
        for name, token in applications.items():
            if (not re.fullmatch(r"[a-z][a-z0-9-]{1,63}", name) or not isinstance(token, str)
                    or not OPAQUE.fullmatch(token) or token in (self.client_secret, self.owner_code.decode())):
                raise ValueError("Invalid application name or secret in RAGGEDYMAN_APP_TOKENS.")
            fingerprint = hashlib.sha256(token.encode()).digest()
            if fingerprint in self.applications:
                raise ValueError("Application secrets must be distinct.")
            self.applications[fingerprint] = "app:" + name
        self.generation = hashlib.sha256(
            (self.client_id + "\n" + self.client_secret + "\n" + self.resource + "\n" + callback).encode()
        ).digest()
        super().__init__(
            base_url=origin,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(enabled=False, valid_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
        )

    async def get_client(self, client_id):
        return self.client if client_id == self.client_id else None

    def fingerprint(self, token):
        return hmac.digest(self.generation, token.encode(), "sha256")

    async def authorize(self, client, params):
        if params.resource not in (None, self.resource):
            raise AuthorizeError("invalid_target", "The requested resource is unavailable.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "A valid S256 PKCE challenge is required.")
        payload = params.model_dump(mode="json")
        payload["expires"] = int(time.time()) + 600
        payload["nonce"] = secrets.token_urlsafe(24)
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
        if len(encoded) > 4096:
            raise AuthorizeError("invalid_request", "Authorization request is too large.")
        signature = hmac.digest(self.owner_code, b"consent:" + encoded.encode(), "sha256").hex()
        return self.origin + "/oauth/approve?" + urlencode({"request": encoded + "." + signature})

    def approval(self, ticket):
        if (not isinstance(ticket, str) or
                not re.fullmatch(r"[A-Za-z0-9_=-]{1,4096}\.[a-f0-9]{64}", ticket)):
            return None
        encoded, signature = ticket.split(".")
        expected = hmac.digest(self.owner_code, b"consent:" + encoded.encode(), "sha256").hex()
        if not hmac.compare_digest(expected, signature):
            return None
        payload = json.loads(base64.urlsafe_b64decode(encoded))
        if payload["expires"] < time.time() or str(self.client.redirect_uris[0]) != payload["redirect_uri"]:
            return None
        return payload

    async def approve(self, request: Request):
        if request.method == "GET":
            ticket = request.query_params.get("request")
            if self.approval(ticket) is None:
                return HTMLResponse("Authorization request expired or invalid.", 400, PAGE_HEADERS)
            return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8">
                <title>Link RAGgedyMan to ChatGPT</title><h1>Link RAGgedyMan to ChatGPT</h1>
                <p>Approve only a connection you started. ChatGPT will be able to read and change shared memories.</p>
                <form method="post" action="/oauth/approve">
                  <input type="hidden" name="request" value="{ticket}">
                  <label>RAGgedyMan owner code <input type="password" name="owner_code" required></label>
                  <button type="submit">Approve connection</button>
                </form></html>""", headers=PAGE_HEADERS)
        if request.headers.get("origin") != self.origin:
            return HTMLResponse("Invalid approval origin.", 403, PAGE_HEADERS)
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            return HTMLResponse("Invalid approval form.", 415, PAGE_HEADERS)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 8192:
                return HTMLResponse("Approval form too large.", 413, PAGE_HEADERS)
            body.extend(chunk)
        try:
            form = parse_qs(body.decode("utf-8"), max_num_fields=2)
        except ValueError:
            return HTMLResponse("Invalid approval form.", 400, PAGE_HEADERS)
        ticket = form.get("request", [""])[0]
        owner_code = form.get("owner_code", [""])[0]
        payload = self.approval(ticket)
        if payload is None or not hmac.compare_digest(self.owner_code, owner_code.encode()):
            return HTMLResponse("Approval failed. Check the owner code and try again.", 403, PAGE_HEADERS)
        params = AuthorizationParams.model_validate(payload)
        code = secrets.token_urlsafe(32)
        family = secrets.token_urlsafe(24)
        async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
            await conn.execute("DELETE FROM raggedyman_oauth_grants WHERE expires_at <= %s", (int(time.time()),))
            used = await conn.execute("""
                INSERT INTO raggedyman_oauth_grants (fingerprint, kind, family, expires_at, payload)
                VALUES (%s, 'approval', %s, %s, '{}'::jsonb)
                ON CONFLICT DO NOTHING
            """, (self.fingerprint(payload["nonce"]), family, payload["expires"]))
            if used.rowcount != 1:
                return HTMLResponse("Authorization was already approved.", 400, PAGE_HEADERS)
            await self.store(conn, "code", family, AuthorizationCode(
                code=code, client_id=self.client_id, scopes=[SCOPE], expires_at=int(time.time()) + 120,
                redirect_uri=params.redirect_uri, redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                code_challenge=params.code_challenge, resource=params.resource, subject="owner",
            ), "code")
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                                status_code=303, headers=PAGE_HEADERS)

    def get_routes(self, mcp_path=None):
        return [*super().get_routes(mcp_path), Route("/oauth/approve", self.approve, methods=["GET", "POST"])]

    async def store(self, conn, kind, family, grant, field="token"):
        await conn.execute("""
            INSERT INTO raggedyman_oauth_grants (fingerprint, kind, family, expires_at, payload)
            VALUES (%s, %s, %s, %s, %s)
        """, (self.fingerprint(getattr(grant, field)), kind, family, int(grant.expires_at),
              Jsonb(grant.model_dump(mode="json", exclude={field}))))

    async def load(self, kind, value, model, field="token"):
        if not OPAQUE.fullmatch(value):
            return None
        async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
            cursor = await conn.execute("""
                SELECT payload FROM raggedyman_oauth_grants
                WHERE fingerprint = %s AND kind = %s AND expires_at > %s
            """, (self.fingerprint(value), kind, int(time.time())))
            row = await cursor.fetchone()
        return model(**row[0], **{field: value}) if row else None

    async def load_authorization_code(self, client, authorization_code):
        return await self.load("code", authorization_code, AuthorizationCode, "code")

    async def load_refresh_token(self, client, refresh_token):
        return await self.load("refresh", refresh_token, RefreshToken)

    async def load_access_token(self, token):
        if not OPAQUE.fullmatch(token):
            return None
        application = self.applications.get(hashlib.sha256(token.encode()).digest())
        if application:
            return AccessToken(token=token, client_id=application, scopes=[SCOPE],
                               resource=self.resource, subject="owner")
        return await self.load("access", token, AccessToken)

    async def exchange(self, kind, credential):
        now = int(time.time())
        fingerprint = self.fingerprint(credential)
        async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
            family = await self.lock_family(conn, fingerprint)
            if not family:
                raise TokenError("invalid_grant", "Grant expired or already used.")
            cursor = await conn.execute("""
                DELETE FROM raggedyman_oauth_grants
                WHERE fingerprint = %s AND kind = %s AND expires_at > %s
                RETURNING family
            """, (fingerprint, kind, now))
            row = await cursor.fetchone()
            if not row:
                raise TokenError("invalid_grant", "Grant expired or already used.")
            fields = dict(client_id=self.client_id, scopes=[SCOPE], resource=self.resource, subject="owner")
            access = AccessToken(token=secrets.token_urlsafe(32), expires_at=now + ACCESS_TTL, **fields)
            refresh = RefreshToken(token=secrets.token_urlsafe(32), expires_at=now + REFRESH_TTL, **fields)
            await self.store(conn, "access", row[0], access)
            await self.store(conn, "refresh", row[0], refresh)
            await conn.execute("DELETE FROM raggedyman_oauth_grants WHERE expires_at <= %s", (now,))
        return OAuthToken(access_token=access.token, expires_in=ACCESS_TTL, refresh_token=refresh.token,
                          scope=SCOPE, token_type="Bearer")

    async def exchange_authorization_code(self, client, authorization_code):
        return await self.exchange("code", authorization_code.code)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return await self.exchange("refresh", refresh_token.token)

    async def lock_family(self, conn, fingerprint):
        cursor = await conn.execute(
            "SELECT family FROM raggedyman_oauth_grants WHERE fingerprint = %s", (fingerprint,)
        )
        row = await cursor.fetchone()
        if row:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (row[0],))
            return row[0]
        return None

    async def revoke_token(self, token):
        async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
            family = await self.lock_family(conn, self.fingerprint(token.token))
            if family:
                await conn.execute("DELETE FROM raggedyman_oauth_grants WHERE family = %s", (family,))
