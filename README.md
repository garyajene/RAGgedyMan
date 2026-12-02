# RAGgedyMan

RAGgedyMan provides one owner’s shared PostgreSQL memory store over Streamable HTTP MCP. The endpoint remains `https://web-production-05204.up.railway.app/mcp`. The existing `server_status`, `save_memory`, `search_memories`, `get_memory`, `list_memories`, and `delete_memory` tools keep their names and parameters. Memory contents, IDs, and the existing PostgreSQL connection stay in place. Startup creates a separate table for OAuth grant fingerprints and expiry metadata in the same database.

ChatGPT uses authorization-code OAuth with S256 PKCE, a pre-registered client, and one owner approval. Access tokens last 15 minutes and ChatGPT can refresh them automatically. Refresh tokens rotate and expire after 90 days of inactivity. Revocation removes the token family, and changing the OAuth client secret invalidates prior grants. Trusted applications send their individual bearer credential on every MCP request. All credentials grant access to the same owner's memory store, so only enroll applications you trust with the full store.

## One-time configuration

These instructions are for an approved release. Keep the current ChatGPT connection and Railway configuration in place until review and the compatibility check below are complete.

1. On ChatGPT web, open **Plugins**, select the existing RAGgedyMan entry, and open its management or connection settings. Copy the exact OAuth redirect URI shown there. Use the same plugin definition and URL when editing is available. If its authentication mode cannot be edited, prepare an OAuth-enabled plugin definition in the same account or workspace for the same MCP URL and use that definition's callback. Leave the existing connection in place until the approved cutover. [OpenAI callback and OAuth setup](https://developers.openai.com/plugins/build/auth)
2. Generate four independent secrets in your password manager, or run this command four times on your own computer and store each result there. Use one for the RAGgedyMan owner approval, one for ChatGPT’s OAuth client secret, one for Agent Command’s service bearer token, and one for Agent Command’s dashboard password.

   ```sh
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
   ```

3. In Railway, open **RAGgedyMan → production → RAGgedyMan service → Variables**. Keep the existing `DATABASE_URL` unchanged. Prepare these variables and seal the secret-bearing values where Railway permits it. Apply them with the reviewed RAGgedyMan release during the approved cutover.

   | Variable | Value |
   | --- | --- |
   | `RAGGEDYMAN_PUBLIC_ORIGIN` | `https://web-production-05204.up.railway.app` (already the default) |
   | `RAGGEDYMAN_CHATGPT_REDIRECT_URI` | Exact redirect URI copied from the ChatGPT plugin |
   | `RAGGEDYMAN_CHATGPT_CLIENT_ID` | `raggedyman-chatgpt` (already the default) |
   | `RAGGEDYMAN_CHATGPT_CLIENT_SECRET` | Generated OAuth client secret |
   | `RAGGEDYMAN_OWNER_CODE` | Generated RAGgedyMan owner approval code |
   | `RAGGEDYMAN_APP_TOKENS` | JSON object such as `{"agent-command":"<generated service bearer token>"}` |

4. In the ChatGPT RAGgedyMan connection settings choose **OAuth**, enter `https://web-production-05204.up.railway.app/mcp`, and enter the static client ID `raggedyman-chatgpt` and the matching OAuth client secret. If the UI asks for the client authentication method, select `client_secret_post`. If it asks for a scope, use `memory`. Endpoint discovery is automatic. After the approved cutover, select **Connect**, verify the approval page is on your RAGgedyMan Railway domain, enter your RAGgedyMan owner code there, and approve once. ChatGPT manages access-token refresh. Its own tool approval policies can still prompt for writes. [OpenAI custom MCP connection instructions](https://developers.openai.com/api/docs/guides/custom-mcp-server)
5. Review and approve [Agent Command PR #12](https://github.com/garyajene/AgentCommand/pull/12) separately. In Railway, open **Agent Command → production → Agent Command application service → Variables**. Set `RAGGEDYMAN_BEARER_TOKEN` to the same value as the `agent-command` entry in RAGgedyMan and `ACC_OWNER_PASSWORD` to the separate dashboard password. With the approved Agent Command release running, sign in to its dashboard as `owner`. The browser may ask again if its login state is cleared. Background jobs and agents authenticate to RAGgedyMan automatically using the server-side bearer token.
6. For future applications, add a named entry with an independent random token to `RAGGEDYMAN_APP_TOKENS` and configure that application to send `Authorization: Bearer <its token>` over HTTPS to the same MCP endpoint. Remove or replace an entry to revoke or rotate that application's credential. Agent Command does not need ChatGPT’s client secret or owner code.

## Compatibility check and cutover

Before changing the production connector, complete a real ChatGPT OAuth sign-in against an approved HTTPS test endpoint using disposable PostgreSQL data, if an existing approved test endpoint is available. Configure its exact callback, verify OAuth discovery and sign-in, refresh the tools, and run `server_status`, `save_memory`, `search_memories`, and `get_memory` on a harmless fixture. Local protocol testing verifies the documented contract but cannot verify a particular ChatGPT workspace's connector settings or policies. If no approved test endpoint is available, the actual ChatGPT sign-in is an outstanding cutover risk that needs explicit approval before the production authentication switch.

After approval and cutover, confirm an unauthenticated request to `/mcp` gets HTTP 401, and use ChatGPT to retrieve a known existing ID. Save a harmless marker through ChatGPT and retrieve the same ID from Agent Command. Save through Agent Command and retrieve it in a new ChatGPT conversation. After an approved restart, repeat the lookup of the same ID from both clients. There is no anonymous fallback. If ChatGPT cannot link, keep the endpoint authenticated and correct the callback, OAuth client settings, or workspace policy before retrying.

## Run tests

Install `requirements.txt`. Run the tests with a disposable local PostgreSQL database. The tests create the application tables, issue and revoke OAuth grants, and write fixture memories.

```sh
RAGGEDYMAN_TEST_DATABASE_URL='postgresql://…' python -m unittest discover -s tests -v
```
