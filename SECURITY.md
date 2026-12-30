# Security Policy

## Supported versions

Security fixes are developed against the latest version on the main branch.
Unless a release explicitly says otherwise, older releases may not receive
security updates. Update to the latest supported version before reporting
an issue.

## Reporting a vulnerability

**Do not report exploitable vulnerabilities in public GitHub issues,
discussions, pull requests or social media.**

Repository maintainers should enable private vulnerability reporting
under **Settings → Code security and analysis → Private vulnerability
reporting**. Once enabled, use [GitHub's private vulnerability reporting](https://github.com/MrTech59/Prism/security/advisories/new)
to submit a report. If private reporting is unavailable, contact the
maintainer through the email address listed on the GitHub profile and ask
for a private disclosure channel.

Include, where possible:

- affected version, commit and deployment type;
- a concise description of the impact and preconditions;
- reproducible steps or a minimal proof of concept;
- logs, screenshots or requests with credentials and personal data removed;
- any suggested mitigation.

Do not include live API keys, passwords, session tokens, private user data
or unredacted production databases.

## Coordinated disclosure

Please allow the maintainer reasonable time to investigate, reproduce,
prepare a fix and coordinate a release before public disclosure. We will
acknowledge reports when practical, keep the reporter informed as the
investigation progresses, and credit reporters who request attribution
when a fix is published.

We cannot promise a particular response or remediation time. Do not access,
modify, delete or exfiltrate data that does not belong to you; do not
disrupt services; and test only systems for which you have explicit
permission.

## Scope

The Prism source code, official installation scripts, Android companion
application, and maintained project infrastructure are in scope.
Third-party services (including NVIDIA, GitHub, Telegram, hosting
providers and user-configured MCP servers) are not operated by Prism;
report vulnerabilities in those services to their respective owners.
