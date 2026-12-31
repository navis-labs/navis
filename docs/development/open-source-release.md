# Developer preview release gate

This source-only preview covers Platform and Identity & Organization (IAM). Signals and later
layers are not implemented. Do not use this preview for production or customer data.

## Before public release

- Confirm rights to distribute the code, contributor rights, third-party notices and dependency
  licenses; generate and review a release SBOM.
- Complete a fresh secret scan, privacy and disclosure review of the exact source and its new
  Git history. Do not publish inherited private logs, artifacts, customer data or credentials.
- Review the compact Amazon-derived dataset and its [attribution and transformation notice](../../verification/datasets/amazon-access/NOTICE.md).
  Original files are excluded. If the derived data is not approved, prepare a coherent alternative
  test configuration rather than deleting required fixtures.
- Validate the quick start independently using invented data. Confirm a functioning private
  vulnerability reporting channel and identify a second reviewer.
- Verify branch protections, restrict bypass and write access, and review workflow approval
  settings. No repository or organization Neon or production secrets should be accessible
  to this repository.
- Run the contributor checks and trusted full verification of the exact release tree. Keep
  integration evidence private and release only intentionally approved summaries.
- Confirm names and permissions before any future package-index publication. This is a source
  preview, not a PyPI release.
- Obtain owner approval for visibility, release tag and public release notes.

## Verification scope

The active contributor CI has no database credentials and checks quality, packaging and
security. Full tests, including the synthetic benchmark, require a separate private Neon test
project. The full CI references and evidence tools are included to support reproducibility,
not as a claim that private CI ran on this new snapshot. See [testing](testing.md).

The synthetic benchmark measures conformance to specified rules. The challenge dataset is
provisional pending independent review. The external benchmark contains a compact
source-derived directory and invented policies. None measures customer or production
accuracy. Real identity providers, load, concurrent access, time-based expiry, rate limits,
recovery drills and an independent security review remain production-readiness work.

## Commercial boundary

The MIT core is intended to remain usable for self-hosting. Hosted operations, billing,
managed deployment and support may be separately developed commercial services.
Production credentials, private customer and operational data and managed control-plane
code belong outside the public core. Existing MIT-granted rights are not undone by
making later code private. License changes require separate owner and legal review.
