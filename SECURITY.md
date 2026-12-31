# Security reporting

This software is pre-release and must not store customer data yet. What protects it, and what is still
missing, is in the [security principles](docs/architecture/security-principles.md).

Report suspected vulnerabilities privately to the repository owner through your existing
private NavisLabs contact. If GitHub private reporting is enabled, use
[Report a vulnerability](https://github.com/navis-labs/navis/security/advisories/new).
Do not put vulnerability details, credentials or customer data in public issues, pull requests
or discussions. If no private channel is available, request one from a maintainer without
including the vulnerability details.

Include affected revisions, impact, minimal reproduction steps and sanitized evidence. Test
only systems and disposable data you are authorized to use. Rotate any exposed credentials.

Before a public release, maintainers must confirm a working private reporting channel and
define supported releases. This policy does not claim that GitHub reporting is already enabled.

## Supported versions and disclosure

While the project is pre-release there is no supported production release, security SLA,
or independent security certification. Use isolated test infrastructure with invented data.
Where a fix is accepted, maintainers will coordinate disclosure and record the affected and
fixed revisions. Do not publicly disclose details before maintainers can assess and remediate them.

Do not test NavisLabs-managed services or other users' deployments without specific
authorization. This policy is not authorization to test those systems.
