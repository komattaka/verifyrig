# Review Lens: Security

Focus on security defects reachable through the changed code (emit only `CONFIRMED` findings backed by a reproduction):

- **AuthN / AuthZ**: missing permission, tenant, or ownership checks on modified endpoints, commands, or state mutations.
- **Injection & untrusted input**: shell/SQL/path traversal, unsafe deserialization, SSRF, XSS, or unescaped template/CLI interpolation.
- **Secrets & sensitive data**: hardcoded tokens, credentials leaked into logs, error messages, client payloads, or git-tracked artifacts.
- **Fail-closed defaults**: errors, timeouts, missing config, or partial parsing must deny/abort rather than silently succeed or fall back to permissive state.
