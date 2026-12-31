# navis-sdk

Python client for a NavisLabs server. The server's address is always yours to give: nothing here
knows a hosted service.

```python
import os

from navis_sdk import AuthenticationError, Navis

with Navis("https://navis.example.com", os.environ["MY_NAVIS_CREDENTIAL"]) as navis:
    me = navis.identity()  # a human or an agent, and what the credential allows now
    company = navis.organization()  # the one organization that the credential opens
```

- Every call asks the server again. Nothing about permissions is kept, so a revoked credential
  fails at the next call with `AuthenticationError`.
- Every failure is a `NavisError`. `ApiError` carries the server's `code` and `request_id`, and no
  message contains the credential.
- The credential goes only to the address you gave. Redirects are errors, and `http` works only for
  a server on the same computer.
- `navis.request(method, path, body)` reaches endpoints that have no method here yet. Their contract
  is the server's OpenAPI document, which is independent of Python.

A client can be shared between threads. Close it, or use `with`.

A runnable example that reads the server and credential from the environment, shows whether
the credential belongs to a human or an agent, and handles refusals without printing the
credential is in [`examples/identity.py`](examples/identity.py). Reading the organization
there needs the `organization:read` permission.
