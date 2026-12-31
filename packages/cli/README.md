# navis-cli

`navis`, the command line for a NavisLabs server, and a local MCP server for AI tools.

```bash
navis login --server https://navis.example.com   # asks for your credential
navis whoami
navis mcp                                        # started by an MCP client, not by hand
```

MCP clients start `navis mcp` themselves and talk to it over standard input and output. It offers
two read-only tools, `whoami` and `get_organization`. It uses the credential of `navis login`, or the
one in the environment, which is how an agent gets one of its own:

```json
{
  "mcpServers": {
    "navis": {
      "command": "navis",
      "args": ["mcp"],
      "env": {
        "NAVISLABS_SERVER": "https://navis.example.com",
        "NAVISLABS_CREDENTIAL": "${NAVISLABS_CREDENTIAL}"
      }
    }
  }
}
```

Whether `${…}` is replaced depends on the client. Prefer that, or `navis login`, to writing a
credential into a file. Set both variables or neither.
