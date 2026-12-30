# Deployment, secrets, backups and recovery

This guide is operational guidance, not a guarantee that a deployment is
secure. Review [SECURITY.md](../SECURITY.md) and [the security guide](security.md)
before exposing an instance to other people or the public internet.

## Network exposure

- Keep the dashboard on a trusted network until initial administrator
  registration and configuration are complete.
- Put public deployments behind a maintained HTTPS reverse proxy such as
  Caddy or nginx. Redirect HTTP to HTTPS and set
  CORS_ALLOWED_ORIGINS to the exact dashboard origin. Set ALLOWED_HOSTS
  to the expected hostnames.
- Do not expose SQLite, SSH, Docker, MCP stdio endpoints, debug consoles,
  or the Android emulator's VNC port to the internet.
- Keep the Android emulator bound to loopback where possible. For remote
  Docker hosts, use a private interface and firewall TCP 6080 to the Prism
  server and trusted administrators; prefer an SSH tunnel or authenticated
  TLS reverse proxy for access across untrusted networks.
- Restrict inbound ports at both the host firewall and cloud/network
  firewall. A reverse proxy does not replace host-level access controls.

## Secrets

- Treat .env, database files, MCP OAuth tokens, MCP environment/header
  values, Telegram tokens, provider API keys, audit webhook secrets and
  Android VNC password files as credentials.
- Keep .env and secret files readable only by the service account and
  administrators (the systemd installer uses restrictive permissions).
  Never commit them, paste them into issues, or include them in logs.
- Use a dedicated least-privilege account for remote Docker execution.
  Membership in the Docker group is effectively root-equivalent on that
  Docker host. Do not give ordinary Prism users Docker or SSH credentials.
- Rotate credentials after suspected exposure and revoke old sessions,
  OAuth grants and webhook secrets where applicable.
- Use a secrets manager or root-owned files for production deployments;
  do not put secrets in command-line arguments or public environment
  dumps.

## Backups

Prism stores important state in its configured SQLite database, upload
directory, .env, and any operator-managed integration/configuration
files. Exact paths depend on .env; common defaults are data/ai_server.db
and data/uploads/.

1. Schedule backups and define a recovery-point objective and retention
   period appropriate to the data.
2. For a consistent SQLite backup, use SQLite's online backup API while
   the application is running, or stop the Prism service before copying
   the database. Example while running:

   ```bash
   mkdir -p /secure-backups/prism
   sqlite3 /opt/prism/data/ai_server.db \
     ".backup '/secure-backups/prism/ai_server.db'"
   ```

3. Copy the matching upload directory and required configuration files.
   Back up .env only into encrypted, access-controlled storage; it contains
   credentials. Include custom systemd/reverse-proxy configuration and
   operator-managed MCP/browser configuration if needed.
4. Encrypt backups at rest and in transit. Restrict access, keep at least
   one off-host copy, and protect backups from deletion by the Prism
   service account.
5. Record backup time, database version, application commit and
   encryption-key recovery procedure. Do not store the only decryption
   key alongside the backup.
6. Test restores regularly in an isolated environment. A backup is not
   proven until a restore has been completed and verified.

The install.sh --update command makes a convenience copy of .env and
top-level SQLite database files before updating. That copy is not a
complete disaster-recovery backup: it does not replace a tested, encrypted
backup of uploads, integration files, proxy configuration and all
configured storage paths. A plain file copy of a live SQLite database may
not be transactionally consistent; use the SQLite backup API or stop the
service for a manual copy.

## Restore

1. Stop Prism and prevent user traffic.
2. Restore the matching application version/commit and compatible
   configuration.
3. Restore the database using the SQLite backup file, then restore uploads
   and other required storage to their configured paths.
4. Restore secrets from protected backup or rotate them if confidentiality
   is uncertain. Re-check ownership and restrictive permissions for the
   service user.
5. Start Prism, inspect logs and health, verify login, conversation history,
   uploads and integrations, then reopen traffic.
6. Document the recovery result and any data loss relative to the target
   recovery point.

## Updates and maintenance

- Apply operating-system, Python, Android/Gradle, container and reverse
  proxy security updates.
- Review Dependabot alerts and CI dependency audit results.
- Keep a release-specific CycloneDX SBOM with each release artifact.
- Review provider terms, privacy notices, model licences and integration
  permissions whenever providers or features change.
