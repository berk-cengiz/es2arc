# Security policy

es2arc stores and searches archived logs, which often contain personal data. Please report
vulnerabilities privately.

## Reporting

Use GitHub's **private vulnerability reporting**: open the repository's *Security* tab and choose
*Report a vulnerability*. Please do not open public issues for security problems.

Include the affected version or commit, how to reproduce, and the impact you expect. We aim to
acknowledge reports within a week.

## Supported versions

Only the latest release and the `main` branch receive security fixes.

## Hardening checklist for deployments

- Serve the web UI over HTTPS only and set `ES2ARC_COOKIE_SECURE=1`.
- Give es2arc a read-only Elasticsearch user; add `delete_index` only if you use index maintenance.
- Keep secrets in environment variables or a secret store, never in config files.
- Do not expose the test stack (`docker-compose.yml`): it disables Elasticsearch security and uses
  trivial passwords.
- Enable S3 Object Lock (WORM) for archives that must not be altered.
