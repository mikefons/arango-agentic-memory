# Security Policy

## Supported Versions

Security fixes are shipped on the latest `0.x` release line:

| Version | Supported |
| --- | --- |
| Latest `0.x` | Yes |
| Older `0.x` releases | No (please upgrade) |

## Reporting a Vulnerability

Please report security vulnerabilities privately through
[GitHub Security Advisories](https://github.com/mikefons/arango-agentic-memory/security/advisories/new).
Do not open a public GitHub issue for security reports.

Include as much detail as possible to help reproduce and assess the issue:
- Affected component (`arango-memory` core, `@arango-memory/client`, `@arango-memory/vercel`, container image, or example app)
- Version or commit SHA
- Reproduction steps or proof of concept
- Potential impact

We aim to acknowledge new reports within 72 hours and provide a triage update once reproduced.

## Security Posture

The core service includes optional and built-in controls documented in [docs/ops.md](docs/ops.md):
- **Authentication & authorization:** bearer `API_KEYS` or OIDC/JWT verification, ordered scopes (`read`, `write`, `consolidate`), and per-tenant / per-agent ABAC isolation.
- **PII redaction:** regex-based secret and PII redaction at ingestion (plus optional name redaction in full mode).
- **Rate limiting & request caps:** configurable `RATE_LIMIT_PER_MINUTE` (in-process or Redis-backed) and `MAX_REQUEST_BYTES`.
- **Supply chain & secret scanning:** `gitleaks` pre-commit and CI scanning, CycloneDX SBOM generation, `pip-audit` / `npm audit`, and Grype container-image vulnerability gating on release tags.
