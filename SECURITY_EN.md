# Security reports

[中文](SECURITY.md)

mosswork is an independently maintained derivative of mosswork. Report security issues related to this project to the project maintainers.

## Private reports

Do not post keys, exploit details, real employee data or identifiable business data in public issues.

If the [repository security page](https://github.com/sudoprivacy/mosswork/security) offers **Report a vulnerability**, submit privately there. If it is unavailable, request a private channel through an existing maintainer contact, or open an issue in [this repository](https://github.com/sudoprivacy/mosswork/issues) that only asks for contact; send details after receiving a private channel.

This project sets no fixed response or fix deadline; supported versions and maintenance scope follow the project release notes.

## Deployment boundaries

- The enterprise control plane holds model credentials and Docker management capability; it is for trusted administrators only.
- Employee local terminal and Python use the system account's permissions; the working folder is not a sandbox.
- Protect administrator passwords, session credentials, database passwords and communication signing keys; use HTTPS for production entry points.
- Backups may contain credentials, sessions and business files; require access control and encryption off-host.
- Self-hosting does not mean all inference is on the intranet; models and external services are configured by the deployer.
- The credential vault (user/department/company credentials) stores its Fernet master key alongside the ciphertext in the application database (the `credential_fernet` key in the `secrets` table, separate from the connector `connector_fernet`). This boundary prevents disclosure through ordinary APIs, UI and logs, but cannot defend against an attacker who obtains the full database plus its backups; the deployment owner must accept this boundary, and backup files themselves require access control and off-host encryption.
- Before using OAuth2 credentials, register the callback URL `{server origin}/api/credentials/oauth2/callback` with the OAuth provider.

See [Enterprise deployment](docker/enterprise/README_EN.md) and [Employee and expert isolation](docs/employee-isolation.md).
