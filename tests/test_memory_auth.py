import base64
import hashlib
import importlib
import json
import os
import secrets
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from memory_auth import MemoryAuth

ORIGIN = "https://raggedyman.test"
CALLBACK = "https://chatgpt.com/connector/oauth/test-connector"
CLIENT = "raggedyman-chatgpt"
OWNER_CODE = secrets.token_urlsafe(32)
CLIENT_SECRET = secrets.token_urlsafe(32)
APP_TOKEN = secrets.token_urlsafe(32)
DATABASE = os.environ.get("RAGGEDYMAN_TEST_DATABASE_URL")
ENV = {
    "RAGGEDYMAN_PUBLIC_ORIGIN": ORIGIN,
    "RAGGEDYMAN_CHATGPT_REDIRECT_URI": CALLBACK,
    "RAGGEDYMAN_OWNER_CODE": OWNER_CODE,
    "RAGGEDYMAN_CHATGPT_CLIENT_SECRET": CLIENT_SECRET,
    "RAGGEDYMAN_APP_TOKENS": json.dumps({"agent-command": APP_TOKEN}),
}


class SettingsTests(unittest.TestCase):
    def test_missing_credentials_and_untrusted_redirect_fail_closed(self):
        with self.assertRaises(ValueError):
            MemoryAuth({})
        with self.assertRaises(ValueError):
            MemoryAuth({**ENV, "RAGGEDYMAN_CHATGPT_REDIRECT_URI": CALLBACK + ".example.org"})


@unittest.skipUnless(DATABASE, "Set RAGGEDYMAN_TEST_DATABASE_URL to a disposable PostgreSQL database")
class SharedMemoryTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.dict(os.environ, {**ENV, "DATABASE_URL": DATABASE})
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.module = importlib.import_module("app")
        self.module.initialize_db()
        self.headers = {"Accept": "application/json, text/event-stream"}

    def client(self):
        return TestClient(self.module.mcp.http_app(path="/mcp", stateless_http=True, json_response=True),
                          base_url=ORIGIN, follow_redirects=False)

    def call(self, client, token, method, params=None):
        headers = dict(self.headers)
        if token:
            headers["Authorization"] = "Bearer " + token
        return client.post("/mcp", headers=headers,
                           json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def tool(self, client, token, name, **arguments):
        response = self.call(client, token, "tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertFalse(result.get("isError"), result)
        if "structuredContent" in result:
            value = result["structuredContent"]
            return value.get("result", value)
        text = result["content"][0]["text"]
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

    def test_auth_discovery_and_rejection(self):
        with self.client() as client:
            denied = self.call(client, None, "initialize")
            self.assertEqual(denied.status_code, 401)
            self.assertIn("oauth-protected-resource/mcp", denied.headers["WWW-Authenticate"])
            resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
            oauth = client.get("/.well-known/oauth-authorization-server").json()
            self.assertEqual(resource["resource"], ORIGIN + "/mcp")
            self.assertEqual(resource["authorization_servers"], [oauth["issuer"]])
            self.assertIn("S256", oauth["code_challenge_methods_supported"])
            self.assertIn("client_secret_post", oauth["token_endpoint_auth_methods_supported"])
            self.assertNotIn("registration_endpoint", oauth)
            for method in ("GET", "DELETE"):
                self.assertIn(client.request(method, "/mcp", headers=self.headers).status_code, (401, 405))
            self.assertEqual(self.call(client, secrets.token_urlsafe(32), "tools/list").status_code, 401)
            result = self.call(client, APP_TOKEN, "tools/list")
            self.assertEqual({item["name"] for item in result.json()["result"]["tools"]}, {
                "server_status", "save_memory", "search_memories", "get_memory", "list_memories", "delete_memory",
            })

    def test_oauth_and_machine_clients_share_records_across_app_restart(self):
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        credentials = {"client_id": CLIENT, "client_secret": CLIENT_SECRET}
        with self.client() as client:
            params = {"client_id": CLIENT, "redirect_uri": CALLBACK, "response_type": "code",
                      "code_challenge": challenge, "code_challenge_method": "S256",
                      "scope": "memory", "state": "matching-state", "resource": ORIGIN + "/mcp"}
            self.assertEqual(client.get("/authorize", params={**params, "redirect_uri": "https://other.test/"}).status_code, 400)
            initiation = client.get("/authorize", params=params)
            ticket = parse_qs(urlsplit(initiation.headers["location"]).query)["request"][0]
            form = {"request": ticket, "owner_code": OWNER_CODE}
            self.assertEqual(client.get(initiation.headers["location"]).status_code, 200)
            self.assertEqual(client.post("/oauth/approve", data=form).status_code, 403)
            self.assertEqual(client.post("/oauth/approve", data={**form, "owner_code": "wrong"},
                                         headers={"Origin": ORIGIN}).status_code, 403)
            done = client.post("/oauth/approve", data=form, headers={"Origin": ORIGIN})
            self.assertEqual(done.status_code, 303)
            callback = urlsplit(done.headers["location"])
            self.assertEqual(callback.netloc, "chatgpt.com")
            query = parse_qs(callback.query)
            self.assertEqual(query["state"], ["matching-state"])
            self.assertEqual(client.post("/oauth/approve", data=form, headers={"Origin": ORIGIN}).status_code, 400)
            exchange = {**credentials, "grant_type": "authorization_code", "code": query["code"][0],
                        "redirect_uri": CALLBACK, "code_verifier": verifier}
            self.assertEqual(client.post("/token", data={**exchange, "client_secret": "wrong"}).status_code, 401)
            self.assertEqual(client.post("/token", data={**exchange, "code_verifier": "x" * 43}).status_code, 401)
            response = client.post("/token", data=exchange)
            self.assertEqual(response.status_code, 200, response.text)
            tokens = response.json()
            self.assertEqual(client.post("/token", data=exchange).status_code, 401)
            marker = "RAGgedyMan integration fixture " + secrets.token_hex(16)
            saved = self.tool(client, APP_TOKEN, "save_memory", content=marker)
            memory_id = int(saved.rsplit(" ", 1)[1])
            self.assertEqual(self.tool(client, tokens["access_token"], "get_memory", memory_id=memory_id)["content"], marker)
        self.module = importlib.reload(self.module)
        self.module.initialize_db()
        with self.client() as client:
            refresh = {**credentials, "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
            response = client.post("/token", data=refresh)
            self.assertEqual(response.status_code, 200, response.text)
            renewed = response.json()
            self.assertEqual(client.post("/token", data=refresh).status_code, 401)
            result = self.tool(client, renewed["access_token"], "search_memories", query=marker)
            self.assertEqual(result, [{"id": memory_id, "content": marker}])
            self.tool(client, renewed["access_token"], "delete_memory", memory_id=memory_id)
            self.assertEqual(client.post("/revoke", data={**credentials, "token": renewed["refresh_token"]}).status_code, 200)
            self.assertEqual(self.call(client, renewed["access_token"], "tools/list").status_code, 401)
            self.assertEqual(self.call(client, tokens["access_token"], "tools/list").status_code, 401)
