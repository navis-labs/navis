# 0001: Greenfield modular monolith

**Status:** accepted, December 2026

## Context

NavisLabs is rebuilding its backend. The product needs several closely related capabilities:
identity, organizations, incoming signals, memory, reasoning and actions. A small team builds
them one layer at a time, and the system must keep working after each layer is merged.

An audit of the previous backend found that its modules had grown into import cycles, one of
which joined nine domains. Boundaries existed in the documentation but were mostly unenforced.

## Decision

1. **Start from an empty codebase.** No source code, models, migrations, tests or API
   implementations are copied from the previous backend. Lessons from it may inform design.
2. **Build a modular monolith:** one codebase and one database. Later phases may run the same
   code as separate API and worker processes.
3. **Enforce module boundaries in CI** from the first commit.
4. **Add a module only when it is implemented.** There are no placeholders.

## Alternatives

- **Microservices.** Independent scaling and deployment are not needed yet. The cost would be
  network failures between modules, distributed transactions and more infrastructure.
- **Port the previous modules.** Faster at first, but it would carry over the coupling this
  rebuild is meant to remove.
- **A monolith with boundaries by convention only.** This is what failed before.

## Consequences

- Refactoring across modules is cheap, and one transaction can protect related changes.
- All modules are deployed together and share a database, so one bad query can affect
  everything. Timeouts and pool limits reduce this risk.
- Features that worked before must be built and proven again. This is the main cost.
- A module can later become a service if measurements justify it, because others use only its
  public interface.
