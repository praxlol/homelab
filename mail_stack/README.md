# mail-mcp: Surgical Devices mail bridge for Claude

Lets Claude read your @surgicaldevices.co.za mail (including PDF attachments as
page images) and prepare reply drafts with Google Drive attachments. **Nothing
is ever sent by this service.** Drafts land in your mailbox's Drafts folder, and
you review and press Send from your phone or Betterbird.

| Tool | What it does |
|---|---|
| `search_emails` / `read_email` | Find and read mail (never marks it as read) |
| `get_attachment` | PDFs as page images + text, images, Word/Excel as text |
| `list_drive_files` | Files in the work Drive folder |
| `create_draft` | Saves a draft (optionally a reply) with Drive files attached |

**Security**
- Google sign-in, and only `ALLOWED_EMAIL` may use any tool (it fails closed).
- The mail password and Google keys are Docker secrets, never in git.
- Drive is read-only. The service account sees only the folder you share with it, and each file is also checked to be inside that folder.
- Mail is opened read-only. The only write is adding drafts, capped per hour, and every draft is logged.

---

## 1. Google Cloud setup (one-off, ~15 min)

Do this at <https://console.cloud.google.com>, signed in with the Google account you will use to connect Claude.

1. **Create a project**, e.g. `mail-mcp`.
2. **OAuth consent screen**: choose **External**, add yourself as a **Test user**, and add the scopes `openid` and `.../auth/userinfo.email`.
3. **Credentials → Create credentials → OAuth client ID** (type *Web application*):
   - Authorised redirect URI: `https://mail-mcp.praxplace.com/auth/callback`
   - Copy the **Client ID** into `.env` (`GOOGLE_CLIENT_ID`) and save the **Client secret** in `secrets/google_client_secret`.
4. **APIs & Services → Library**: enable the **Google Drive API**.
5. **IAM → Service accounts → Create**, e.g. `mail-mcp-drive`. It needs no roles. Open it, go to **Keys → Add key → JSON**, and save the file as `secrets/drive_service_account.json`.
6. In Google Drive, **share the work folder** with the service account's email (`…@…iam.gserviceaccount.com`) as **Viewer**.

## 2. Secrets and settings (on the Docker host that runs proxy_stack)

```bash
mkdir -p "$APPDATA/mail-mcp/secrets" && cd "$APPDATA/mail-mcp/secrets"
printf '%s' 'YOUR-MAIL-PASSWORD' > imap_password
printf '%s' 'GOOGLE-CLIENT-SECRET' > google_client_secret
cp ~/Downloads/<key>.json drive_service_account.json
chown 10001 * && chmod 400 *      # the container runs as uid 10001
```

In Komodo's environment for this stack, set `APPDATA` (same as your other stacks), `GOOGLE_CLIENT_ID` and `ALLOWED_EMAIL` (your Google address). Everything else has sensible defaults in `compose.yaml`.

## 3. Network

- **Traefik:** `proxy_stack/dynamic/services.yml` already has a `mail-mcp` router and service. Traefik reaches the container by name over the `starr` network, so deploy this stack on the **same Docker host as proxy_stack**. The certificate comes from the same Cloudflare DNS challenge as `jelly.praxplace.com`.
- **DNS:** create `mail-mcp.praxplace.com` in Cloudflare the same way as `jelly.praxplace.com`, pointing at the VPS.
- **VPS HAProxy / WireGuard:** if HAProxy picks the route by hostname (SNI), add `mail-mcp.praxplace.com` next to `jelly.praxplace.com`, so it's forwarded down the tunnel to Traefik on 443.

## 4. Deploy

Add `mail_stack` in Komodo like your other stacks (it builds the image from this folder), then check it:

```bash
curl https://mail-mcp.praxplace.com/health      # -> ok
```

## 5. Connect Claude

claude.ai → **Settings → Connectors → Add custom connector**
- URL: `https://mail-mcp.praxplace.com/mcp`
- Sign in with the Google account set in `ALLOWED_EMAIL` when asked.

## 6. Phone

Add the work mailbox to your phone's mail app with the same details as Betterbird (IMAP `mail.surgicaldevices.co.za:993`, SMTP `:465`, SSL). Drafts Claude makes show up in its **Drafts** folder, ready to check and send.

---

## Troubleshooting

- **"This Google account is not allowed"**: you signed in with a different Google account, or `ALLOWED_EMAIL` is wrong.
- **Claude asks you to reconnect after a restart or about a week later**: client registrations are kept in memory, and Google refresh tokens for apps in *Testing* mode last 7 days. Reconnecting fixes it. Publishing the consent screen (still only usable by you) removes the 7-day limit.
- **"Could not find the Drafts folder"**: set `IMAP_DRAFTS_FOLDER` (often `INBOX.Drafts` on cPanel).
- **Logs**: `docker logs mail-mcp`. Each draft is logged with recipients, subject and attachment names; email bodies are never logged.

## Development

```bash
pip install -r requirements.txt pytest
pytest -q tests
```
