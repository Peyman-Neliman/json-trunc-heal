# Security Policy

## Threat Model & Safety Guarantees

`json-trunc-heal` is designed as an offline, strictly read-only JSON repair CLI and library:

1. **Zero Network Calls:** `json-trunc-heal` never contacts external APIs, never downloads assets, and never phones home.
2. **Strictly Read-Only:** Never overwrites or modifies input files on disk; repaired output is emitted solely to stdout unless redirected by the caller.
3. **Zero Command Execution:** Never spawns subprocesses or executes user-supplied input.
4. **Bounded Reads, Depth Guards & Redaction:** File and stdin reads are capped at 5 MiB and container nesting depth is bounded to prevent stack exhaustion. Absolute user home paths (`C:\Users\<name>`, `/home/<name>`, `/Users/<name>`) and sensitive secret patterns (`KEY`, `TOKEN`, `SECRET`, `PASS`, `AUTH`, `CREDENTIAL`, `BEARER`, `PRIVATE`, `DSN`, `WEBHOOK`, `COOKIE`, and provider token formats) are scrubbed from diagnostic reports, tables, and stderr messages, enforced by automated canary tests. Optional `--redact-secrets` also scrubs sensitive values in the emitted JSON payload.
5. **Zero Runtime Dependencies:** Python standard library only.

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `0.2.x` | Yes |
| `0.1.x` | Security fixes |

## Reporting a Vulnerability

Please report security issues privately via GitHub Private Vulnerability Reporting:
`https://github.com/Peyman-Neliman/json-trunc-heal/security/advisories/new`
