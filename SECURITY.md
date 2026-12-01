# Security policy

OptPilot executes project-defined code and can connect to model providers, containers and remote workers. Run only projects you trust. Native execution is not a sandbox; choose an appropriately isolated environment for code or data that requires it.

## Reporting a possible vulnerability

**Do not disclose exploit details, credentials, private data or proof-of-concept payloads in a public issue.**

Use [GitHub's private vulnerability report form](https://github.com/MINDS-THU/OptPilot/security/advisories/new). Private vulnerability reporting is enabled for this repository, verified on December 1, 2026. Reports are shared privately with repository security maintainers rather than posted as public issues.

Useful information includes the affected version and component, impact, minimal reproduction, environment and any proposed fix. Do not access other users' systems or data to demonstrate a problem. If you cannot access the form, open a public issue requesting a private contact route without including vulnerability details or identifying the affected code.

## Scope and updates

Reports can concern public Core or a distributed Desktop installer; identify which component and version is involved. Desktop source is maintained privately, and its Apache-licensed Core dependency does not make the Desktop client open source.

The project does not currently promise security backports for older releases or a response deadline. Check the [release notes](https://github.com/MINDS-THU/OptPilot/releases) for available updates. Never include credentials or confidential evaluation evidence in public bug reports.
