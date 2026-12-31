# Dependency boundaries

## Rules today

Imports may only point downwards:

```
navis.app                      composition root
└─ navis.iam                   others import only navis.iam.api
└─ navis.platform
     health
     middleware
     errors
     database
     logging
     config

navis_cli                      on people's computers: the command line and MCP
└─ navis_sdk                   others import only the package itself
```

1. `platform` never imports `app` or any product module.
2. Inside `platform`, a package may import only those listed below it.
3. There are no import cycles at any level, including imports inside functions.
4. Every package must have a declared place. A new, undeclared one fails CI.
5. Code imports only dependencies declared in the `pyproject.toml` of its package, not packages that happen to
   be installed by something else. Starlette is the one exception, because it is FastAPI's
   public foundation.
6. Other modules import `navis.iam.api`, never its internals.
7. The server and its [clients](clients.md) share no code, only the HTTP API. Of the clients, the command line
   uses the SDK, and the SDK nothing.

Rules 1 to 4, 6 and 7 are import-linter contracts in `pyproject.toml`. Rule 5 is a test. The tests in
`tests/architecture` also break each contract on purpose, in a copy of the source, to prove
that a violation is detected.

Run only these checks with `uv run pytest tests/architecture`, or `uv run lint-imports` for a
detailed report.

## Adding a product module

1. Create `src/navis/<module>/` with real functionality. Do not add placeholders.
2. Give it a public interface, `api.py`. Other modules import only this file.
3. Add the module to the `modules` contract in `pyproject.toml`, between `app` and
   `platform`, above everything it depends on.
4. Add a contract that stops other modules from importing its internals.
5. Include its router in `navis/app/factory.py`.

## Rules for product modules

These apply from the first module onwards:

- A module calls a lower module only through its `api.py`.
- A lower module never calls a higher one. It publishes an event instead. The event
  mechanism arrives with the first module that needs it.
- A module never reads or writes another module's tables.
- Foreign keys point in the same direction as imports.
