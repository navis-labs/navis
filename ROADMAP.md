# NavisLabs roadmap

NavisLabs is building organizational intelligence infrastructure for humans, applications and
AI agents. This is a directional roadmap, not a delivery-date commitment or a description of
features already implemented. Design decisions and scope may change as we learn from users.

## Developer preview — available today

| Capability | Status | Scope |
| --- | --- | --- |
| Platform | Available in preview | Configuration, database access, migrations, HTTP, health and logging |
| Identity & Organization (IAM) | Available in preview | Human and agent identity, organizations, membership, invitations and credentials |
| Clients | Available in preview | HTTP API, Python SDK, CLI and local read-only MCP |
| Verification | Available in preview | Architecture and unit checks; versioned benchmark scenarios and reproducible test tooling |

The current preview is for evaluation with invented data, not customer workloads or production
use. See [release gates](docs/development/open-source-release.md) and [security principles](docs/architecture/security-principles.md)
for the limitations. Verification remains a shared engineering capability, not a product layer.

## Next: Signals

**Goal:** bring organizational information into a common, permission-aware ingestion layer.
The first phase will focus on designing and verifying the ingestion contract before building
many integrations.

Proposed work:

- A versioned event envelope with source identity, provenance, event time and ingestion time.
- Tenant-aware source registration and authorization using existing IAM.
- Idempotent ingestion, explicit validation and safe handling of retries, duplicates and late events.
- A connector boundary for applications and external systems, with a small reference integration.
- A durable record of received signals, clear failure states and reproducible tests with invented data.

The exact API, storage design, source authorization model and connector selection are not final.
No vendor integration, credential-sharing workflow or delivery date is promised. Signals should not
perform semantic memory, decide which assertion is true, or execute external actions.

## Beyond Signals

| Planned layer | Intended responsibility |
| --- | --- |
| Memory | Preserve retrievable organizational evidence with provenance and access controls |
| State | Represent current and historical state, including changes and uncertainty |
| Context | Assemble relevant, permission-aware evidence for people and agents |
| Reasoning | Evaluate evidence, constraints and possible decisions without claiming unsupported certainty |
| Execution and observation | Carry out authorized actions, record outcomes and support feedback |

Each layer should extend the existing architecture and verification contracts. The order and
scope after Signals are provisional; we will not treat a planned layer as shipped or a benchmark
pass as proof of production accuracy.

## Where contributions help now

Start with [good first issues](https://github.com/navis-labs/navis/labels/good%20first%20issue)
or [help wanted](https://github.com/navis-labs/navis/labels/help%20wanted).

- Reproduce the developer quick start using an isolated environment and invented data.
- Improve SDK, CLI, testing and self-hosting documentation.
- Propose concrete Signals use cases and edge cases, especially replay, duplicates and provenance.
- Discuss large changes with maintainers before writing implementation code.

The self-hostable core is MIT-licensed. Managed hosting, operational services and support may be
developed separately; this roadmap does not promise that hosted features are part of the core.
See the [contribution guide](CONTRIBUTING.md) for the review process.
