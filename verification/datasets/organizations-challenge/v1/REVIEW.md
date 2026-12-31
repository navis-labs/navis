# Independent review of the challenge

For someone who knows the product but **has not read the code**. Do not open `src`, `tests`, the `scenarios` folder or any
test result before you have finished. Use only `docs/` and the OpenAPI document.

For each step, write in the last column what should happen: **yes** (it works), **no** (it is refused), or **unclear** (the
documents do not say). Add what the answer must or must not contain if that matters. Steps of one case happen in order,
and each case starts from the same world. A later step may use what an earlier one created, which hints that it worked.
Afterwards, compare your answers with `scenarios/*.json`: the cases have the same order as the files by name. Where you
differ, the documents decide, never what the application does. A changed expectation needs a new version of the dataset.

Reviewer: ____________  Date: ____________  Has read the implementation: yes / no

## The world

| Organization | Owner | Admin | Member | Agents |
|---|---|---|---|---|
| harbor (shared) | olivia, omar | ana, ben | carl, dina, eve | intake_agent: organization:read, members:read, registered and given a credential by ana; report_agent: organization:read, registered and given a credential by ben |
| quarry (shared) | carl | dina | ana, faye | route_agent: members:read, registered and given a credential by dina |
| studio (personal) | eve | – | – | – |

gus has an account and no organization. hana has never logged in. Everyone's confirmed address is `<name>@example.com`, unless a
step says otherwise. Everyone may create organizations. Agents exist only in cases that say so.

## Case 1

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["agents:read", "agents:manage"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 2 | laptop | `POST /v1/organizations/{harbor}/agents/{intake_agent}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *second_key* |  |
| 3 | ana | `DELETE /v1/organizations/{harbor}/credentials/{laptop}` |  |
| 4 | laptop | `GET /v1/identity` |  |
| 5 | second_key | `GET /v1/organizations/{harbor}` |  |
| 6 | olivia | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"status": "suspended"}` |  |
| 7 | second_key | `GET /v1/organizations/{harbor}` |  |

## Case 2

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read", "members:read", "members:manage"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 2 | laptop | `PATCH /v1/organizations/{harbor}/members/{omar}` `{"role": "member"}` |  |
| 3 | laptop | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"role": "owner"}` |  |
| 4 | laptop | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{eve}"}` |  |
| 5 | laptop | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"role": "admin"}` |  |
| 6 | laptop | `GET /v1/organizations/{harbor}/agents` |  |

## Case 3

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ben | `PATCH /v1/organizations/{harbor}/agents/{report_agent}` `{"permissions": ["organization:read", "members:read"]}` |  |
| 2 | report_agent | `GET /v1/organizations/{harbor}/members` |  |
| 3 | ben | `POST /v1/organizations/{harbor}/agents/{report_agent}/credentials` `{"permissions": ["members:read"], "expires_in_seconds": 3600}`, kept as *new_key* |  |
| 4 | new_key | `GET /v1/organizations/{harbor}/members` |  |
| 5 | new_key | `GET /v1/organizations/{harbor}` |  |

## Case 4

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `PATCH /v1/organizations/{harbor}/agents/{intake_agent}` `{"permissions": ["organization:read"]}` |  |
| 2 | intake_agent | `GET /v1/organizations/{harbor}/members` |  |
| 3 | ana | `PATCH /v1/organizations/{harbor}/agents/{intake_agent}` `{"permissions": ["organization:read", "members:read"]}` |  |
| 4 | intake_agent | `GET /v1/organizations/{harbor}/members` |  |

## Case 5

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/agents` `{"name": "Idle Agent", "permissions": []}`, kept as *idle* |  |
| 2 | ana | `POST /v1/organizations/{harbor}/agents/{idle}/credentials` `{"permissions": [], "expires_in_seconds": 3600}`, kept as *idle_key* |  |
| 3 | idle_key | `GET /v1/identity` |  |
| 4 | idle_key | `GET /v1/organizations/{harbor}` |  |
| 5 | idle_key | `GET /v1/organizations/{harbor}/members` |  |

## Case 6

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | intake_agent | `GET /v1/me` |  |
| 2 | intake_agent | `GET /v1/organizations/{harbor}/agents` |  |
| 3 | intake_agent | `GET /v1/organizations/{harbor}/agents/{intake_agent}` |  |
| 4 | intake_agent | `GET /v1/organizations/{harbor}/credentials` |  |
| 5 | intake_agent | `POST /v1/organizations/{harbor}/credentials/renew` `{"expires_in_seconds": 3600}` |  |
| 6 | intake_agent | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{ana}"}` |  |

## Case 7

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | route_agent | `GET /v1/organizations/{quarry}/members` |  |
| 2 | route_agent | `GET /v1/organizations/{quarry}` |  |
| 3 | route_agent | `GET /v1/agents/me` |  |
| 4 | route_agent | `GET /v1/organizations/{harbor}/members` |  |

## Case 8

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/agents/{intake_agent}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *second_key* |  |
| 2 | ana | `DELETE /v1/organizations/{harbor}/agents/{report_agent}/credentials/{second_key}` |  |
| 3 | carl | `DELETE /v1/organizations/{quarry}/agents/{intake_agent}/credentials/{second_key}` |  |
| 4 | carl | `GET /v1/organizations/{quarry}/agents/{intake_agent}/credentials` |  |
| 5 | second_key | `GET /v1/organizations/{harbor}` |  |

## Case 9

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/agents` `{"name": "Courier Agent", "permissions": ["organization:read"]}`, kept as *courier* |  |
| 2 | ana | `POST /v1/organizations/{harbor}/agents/{courier}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_one* |  |
| 3 | ben | `POST /v1/organizations/{harbor}/agents/{courier}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_two* |  |
| 4 | ana | `POST /v1/organizations/{harbor}/agents/{courier}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}` |  |
| 5 | ben | `DELETE /v1/organizations/{harbor}/agents/{courier}/credentials/{key_one}` |  |
| 6 | ana | `POST /v1/organizations/{harbor}/agents/{courier}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_three* |  |
| 7 | key_one | `GET /v1/agents/me` |  |
| 8 | key_two | `GET /v1/agents/me` |  |
| 9 | ana | `GET /v1/organizations/{harbor}/agents/{courier}/credentials` |  |

## Case 10

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}/agents/{intake_agent}` `{"sponsor_id": "{carl}"}` |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{carl}` `{"status": "removed"}` |  |
| 3 | intake_agent | `GET /v1/organizations/{harbor}/members` |  |
| 4 | ana | `PATCH /v1/organizations/{harbor}/agents/{report_agent}` `{"sponsor_id": "{carl}"}` |  |
| 5 | ana | `PATCH /v1/organizations/{harbor}/agents/{report_agent}` `{"sponsor_id": "{faye}"}` |  |
| 6 | olivia | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"status": "suspended"}` |  |
| 7 | ana | `PATCH /v1/organizations/{harbor}/agents/{report_agent}` `{"sponsor_id": "{eve}"}` |  |

## Case 11

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | operator | disable agent: `{intake_agent}` | – |
| 2 | intake_agent | `GET /v1/organizations/{harbor}` |  |
| 3 | report_agent | `GET /v1/organizations/{harbor}` |  |
| 4 | operator | enable agent: `{intake_agent}` | – |
| 5 | intake_agent | `GET /v1/organizations/{harbor}` |  |

## Case 12

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"role": "member"}` |  |
| 2 | intake_agent | `GET /v1/organizations/{harbor}` |  |
| 3 | olivia | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"status": "suspended"}` |  |
| 4 | intake_agent | `GET /v1/organizations/{harbor}` |  |
| 5 | olivia | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"status": "active"}` |  |
| 6 | intake_agent | `GET /v1/organizations/{harbor}` |  |
| 7 | report_agent | `GET /v1/organizations/{harbor}` |  |

## Case 13

Read: [agents](../../../../docs/architecture/identity-and-access.md#agents). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/agents` `{"name": "Manager Agent", "permissions": ["organization:read", "members:manage"]}` |  |
| 2 | ana | `PATCH /v1/organizations/{harbor}/agents/{intake_agent}` `{"permissions": ["agents:manage"]}` |  |
| 3 | ana | `POST /v1/organizations/{harbor}/agents/{intake_agent}/credentials` `{"permissions": ["organization:update"], "expires_in_seconds": 3600}` |  |

## Case 14

Read: [model](../../../../docs/architecture/identity-and-access.md#model)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"role": "admin"}` |  |
| 2 | carl | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{carl}"}` |  |
| 3 | carl | `PATCH /v1/organizations/{quarry}` `{"name": "Quarry Freight"}` |  |
| 4 | ana | `GET /v1/organizations/{quarry}/invitations` |  |
| 5 | ana | `GET /v1/organizations/{harbor}/invitations` |  |

## Case 15

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *harbor_key* |  |
| 2 | dina | `POST /v1/organizations/{quarry}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *quarry_key* |  |
| 3 | olivia | `PATCH /v1/organizations/{harbor}/members/{dina}` `{"status": "suspended"}` |  |
| 4 | harbor_key | `GET /v1/organizations/{harbor}` |  |
| 5 | quarry_key | `GET /v1/organizations/{quarry}` |  |
| 6 | route_agent | `GET /v1/organizations/{quarry}/members` |  |
| 7 | dina | `GET /v1/organizations/{harbor}` |  |
| 8 | dina | `PATCH /v1/organizations/{quarry}` `{"name": "Quarry Freight"}` |  |

## Case 16

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"status": "removed"}` |  |
| 2 | intake_agent | `GET /v1/organizations/{harbor}` |  |
| 3 | ana | `GET /v1/organizations` |  |
| 4 | carl | `PATCH /v1/organizations/{quarry}/members/{ana}` `{"role": "admin"}` |  |
| 5 | ana | `GET /v1/organizations/{harbor}/agents` |  |
| 6 | ana | `GET /v1/organizations/{quarry}/invitations` |  |

## Case 17

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{quarry}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *quarry_key* |  |
| 2 | operator | suspend organization: `{quarry}` | – |
| 3 | carl | `PATCH /v1/organizations/{quarry}` `{"name": "Changed"}` |  |
| 4 | carl | `PATCH /v1/organizations/{quarry}/members/{faye}` `{"role": "admin"}` |  |
| 5 | carl | `GET /v1/organizations` |  |
| 6 | quarry_key | `GET /v1/organizations/{quarry}` |  |
| 7 | operator | resume organization: `{quarry}` | – |
| 8 | quarry_key | `GET /v1/organizations/{quarry}` |  |
| 9 | carl | `GET /v1/organizations/{quarry}` |  |

## Case 18

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *harbor_key* |  |
| 2 | carl | `DELETE /v1/organizations/{quarry}/credentials/{harbor_key}` |  |
| 3 | carl | `GET /v1/organizations/{quarry}/credentials` |  |
| 4 | harbor_key | `GET /v1/organizations/{quarry}/credentials` |  |
| 5 | harbor_key | `GET /v1/organizations/{harbor}` |  |

## Case 19

Read: [model](../../../../docs/architecture/identity-and-access.md#model)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | operator | disable human: `{omar}` | – |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{olivia}` `{"role": "admin"}` |  |
| 3 | olivia | `PATCH /v1/organizations/{harbor}/members/{olivia}` `{"status": "removed"}` |  |
| 4 | olivia | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{dina}"}` |  |
| 5 | olivia | `GET /v1/organizations/{harbor}` |  |

## Case 20

Read: [model](../../../../docs/architecture/identity-and-access.md#model)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}/members/{omar}` `{"status": "suspended"}` |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{olivia}` `{"role": "member"}` |  |
| 3 | olivia | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{omar}"}` |  |
| 4 | olivia | `PATCH /v1/organizations/{harbor}/members/{omar}` `{"status": "active"}` |  |
| 5 | olivia | `PATCH /v1/organizations/{harbor}/members/{olivia}` `{"role": "admin"}` |  |

## Case 21

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | operator | disable human: `{carl}` | – |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{carl}` `{"role": "owner"}` |  |
| 3 | olivia | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{carl}"}` |  |
| 4 | olivia | `GET /v1/organizations/{harbor}` |  |

## Case 22

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"status": "suspended"}` |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"role": "owner"}` |  |
| 3 | eve | `GET /v1/organizations/{harbor}` |  |

## Case 23

Read: [model](../../../../docs/architecture/identity-and-access.md#model)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}/members/{dina}` `{"role": "owner"}` |  |
| 2 | dina | `PATCH /v1/organizations/{harbor}/members/{olivia}` `{"status": "removed"}` |  |
| 3 | olivia | `GET /v1/organizations/{harbor}` |  |
| 4 | dina | `PATCH /v1/organizations/{harbor}/members/{omar}` `{"role": "member"}` |  |
| 5 | dina | `PATCH /v1/organizations/{harbor}/members/{dina}` `{"status": "removed"}` |  |
| 6 | omar | `PATCH /v1/organizations/{harbor}/members/{dina}` `{"role": "member"}` |  |

## Case 24

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{dina}"}` |  |
| 2 | olivia | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{olivia}"}` |  |
| 3 | olivia | `PATCH /v1/organizations/{harbor}/members/{dina}` `{"role": "member"}` |  |
| 4 | olivia | `PATCH /v1/organizations/{harbor}/members/{olivia}` `{"role": "owner"}` |  |
| 5 | olivia | `PATCH /v1/organizations/{harbor}/members/{ben}` `{"role": "member"}` |  |
| 6 | dina | `PATCH /v1/organizations/{harbor}/members/{olivia}` `{"status": "removed"}` |  |

## Case 25

Read: [model](../../../../docs/architecture/identity-and-access.md#model)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `PATCH /v1/organizations/{harbor}/members/{ben}` `{"role": "member"}` |  |
| 2 | ben | `GET /v1/organizations/{harbor}/invitations` |  |
| 3 | ben | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"role": "member"}` |  |
| 4 | ana | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"status": "removed"}` |  |
| 5 | ana | `GET /v1/organizations/{harbor}` |  |

## Case 26

Read: [model](../../../../docs/architecture/identity-and-access.md#model)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | eve | `POST /v1/organizations/{studio}/invitations` `{"role": "member", "user_id": "{gus}"}`, kept as *invitation* |  |
| 2 | gus | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 3 | eve | `POST /v1/organizations/{studio}/ownership/transfer` `{"user_id": "{gus}"}` |  |
| 4 | eve | `PATCH /v1/organizations/{studio}/members/{eve}` `{"status": "removed"}` |  |
| 5 | eve | `GET /v1/organizations` |  |
| 6 | gus | `GET /v1/organizations/{studio}/members` |  |

## Case 27

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `PATCH /v1/organizations/{harbor}/members/{carl}` `{"role": "admin", "status": "suspended"}` |  |
| 2 | carl | `GET /v1/organizations/{harbor}/invitations` |  |
| 3 | ana | `PATCH /v1/organizations/{harbor}/members/{carl}` `{"status": "active"}` |  |
| 4 | carl | `GET /v1/organizations/{harbor}/invitations` |  |

## Case 28

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"status": "removed"}` |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"role": "admin"}` |  |
| 3 | olivia | `POST /v1/organizations/{harbor}/ownership/transfer` `{"user_id": "{eve}"}` |  |
| 4 | eve | `GET /v1/organizations/{studio}` |  |

## Case 29

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "email": "Gus@Example.COM"}`, kept as *invitation* |  |
| 2 | gus | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |

## Case 30

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "email": "güs@example.com"}` |  |
| 2 | ana | `GET /v1/organizations/{harbor}/invitations` |  |

## Case 31

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "email": "gus@example.com", "user_id": "{gus}"}` |  |
| 2 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member"}` |  |
| 3 | ana | `GET /v1/organizations/{harbor}/invitations` |  |

## Case 32

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "user_id": "{gus}"}`, kept as *by_id* |  |
| 2 | ben | `POST /v1/organizations/{harbor}/invitations` `{"role": "admin", "email": "gus@example.com"}`, kept as *by_email* |  |
| 3 | gus | `POST /v1/invitations/accept` `{"token": "{by_id.token}"}` |  |
| 4 | gus | `POST /v1/invitations/accept` `{"token": "{by_email.token}"}` |  |
| 5 | gus | `GET /v1/organizations/{harbor}` |  |
| 6 | gus | `GET /v1/organizations/{harbor}/invitations` |  |

## Case 33

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}/members/{carl}` `{"status": "suspended"}` |  |
| 2 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "admin", "email": "carl@example.com"}`, kept as *invitation* |  |
| 3 | carl | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 4 | carl | `GET /v1/organizations/{harbor}` |  |

## Case 34

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "admin", "email": "gus@example.com"}`, kept as *invitation* |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"status": "suspended"}` |  |
| 3 | gus | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 4 | gus | `GET /v1/organizations` |  |

## Case 35

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "user_id": "{gus}"}`, kept as *invitation* |  |
| 2 | operator | disable human: `{ana}` | – |
| 3 | gus | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 4 | gus | `GET /v1/organizations/{harbor}` |  |

## Case 36

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | omar | `POST /v1/organizations/{harbor}/invitations` `{"role": "admin", "email": "gus@example.com"}`, kept as *invitation* |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{omar}` `{"role": "admin"}` |  |
| 3 | gus | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |

## Case 37

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | dina | `POST /v1/organizations/{quarry}/invitations` `{"role": "member", "email": "gus@example.com"}`, kept as *invitation* |  |
| 2 | operator | suspend organization: `{quarry}` | – |
| 3 | gus | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 4 | operator | resume organization: `{quarry}` | – |
| 5 | gus | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |

## Case 38

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "admin", "email": "gus@example.com"}`, kept as *old* |  |
| 2 | ben | `DELETE /v1/organizations/{harbor}/invitations/{old}` |  |
| 3 | ben | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "email": "gus@example.com"}`, kept as *new* |  |
| 4 | gus | `POST /v1/invitations/accept` `{"token": "{old.token}"}` |  |
| 5 | gus | `POST /v1/invitations/accept` `{"token": "{new.token}"}` |  |
| 6 | ana | `GET /v1/organizations/{harbor}/invitations` |  |

## Case 39

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "user_id": "00000000-0000-4000-8000-000000000000"}` |  |
| 2 | ana | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "user_id": "{gus}"}`, kept as *invitation* |  |
| 3 | faye | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 4 | faye | `GET /v1/organizations/{harbor}` |  |

## Case 40

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | dina | `POST /v1/organizations/{quarry}/invitations` `{"role": "member", "email": "hana@example.com"}`, kept as *invitation* |  |
| 2 | hana | logs in again | – |
| 3 | hana | `GET /v1/organizations/{quarry}` |  |
| 4 | hana | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 5 | hana | `GET /v1/organizations` |  |

## Case 41

Read: [invitations](../../../../docs/architecture/identity-and-access.md#invitations)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | dina | `POST /v1/organizations/{quarry}/invitations` `{"role": "member", "email": "hana@example.com"}`, kept as *invitation* |  |
| 2 | hana | logs in again, and the provider now says `{"email": "hana@elsewhere.example"}` | – |
| 3 | hana | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |
| 4 | hana | logs in again | – |
| 5 | hana | `POST /v1/invitations/accept` `{"token": "{invitation.token}"}` |  |

## Case 42

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *first* |  |
| 2 | first | `POST /v1/organizations/{harbor}/credentials/renew` `{"expires_in_seconds": 3600}`, kept as *second* |  |
| 3 | first | `POST /v1/organizations/{harbor}/credentials/renew` `{"expires_in_seconds": 3600}` |  |
| 4 | second | `POST /v1/organizations/{harbor}/credentials/renew` `{"expires_in_seconds": 3600}`, kept as *third* |  |
| 5 | second | `GET /v1/organizations/{harbor}` |  |
| 6 | third | `GET /v1/organizations/{harbor}/credentials` |  |

## Case 43

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `POST /v1/organizations/{harbor}/credentials/renew` `{"expires_in_seconds": 3600}` |  |

## Case 44

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ana | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read", "members:read", "members:manage"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{ana}` `{"role": "member"}` |  |
| 3 | laptop | `POST /v1/organizations/{harbor}/credentials/renew` `{"expires_in_seconds": 3600}`, kept as *renewed* |  |
| 4 | renewed | `POST /v1/organizations/{harbor}/invitations` `{"role": "member", "user_id": "{gus}"}` |  |
| 5 | renewed | `GET /v1/organizations/{harbor}` |  |

## Case 45

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | ben | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read", "organization:update"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{ben}` `{"role": "member"}` |  |
| 3 | laptop | `PATCH /v1/organizations/{harbor}` `{"name": "Changed"}` |  |
| 4 | olivia | `PATCH /v1/organizations/{harbor}/members/{ben}` `{"role": "admin"}` |  |
| 5 | laptop | `PATCH /v1/organizations/{harbor}` `{"name": "Harbor Health"}` |  |

## Case 46

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *phone* |  |
| 2 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 3 | phone | `DELETE /v1/organizations/{harbor}/credentials/{laptop}` |  |
| 4 | laptop | `GET /v1/organizations/{harbor}` |  |
| 5 | phone | `DELETE /v1/organizations/{harbor}/credentials/{phone}` |  |
| 6 | phone | `GET /v1/organizations/{harbor}` |  |
| 7 | carl | `GET /v1/organizations/{harbor}` |  |

## Case 47

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `POST /v1/organizations/{quarry}/credentials` `{"permissions": ["organization:read", "organization:update"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 2 | operator | disable human: `{carl}` | – |
| 3 | laptop | `GET /v1/organizations/{quarry}` |  |
| 4 | operator | enable human: `{carl}` | – |
| 5 | laptop | `GET /v1/organizations/{quarry}` |  |
| 6 | carl | logs in again | – |
| 7 | laptop | `PATCH /v1/organizations/{quarry}` `{"name": "Changed"}` |  |
| 8 | carl | `GET /v1/organizations/{quarry}` |  |

## Case 48

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | eve | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *harbor_key* |  |
| 2 | eve | `POST /v1/organizations/{studio}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *studio_key* |  |
| 3 | ana | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"status": "removed"}` |  |
| 4 | harbor_key | `GET /v1/organizations/{harbor}` |  |
| 5 | studio_key | `GET /v1/organizations/{studio}` |  |

## Case 49

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_a* |  |
| 2 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_b* |  |
| 3 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_c* |  |
| 4 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_d* |  |
| 5 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_e* |  |
| 6 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_f* |  |
| 7 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_g* |  |
| 8 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_h* |  |
| 9 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_i* |  |
| 10 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *key_j* |  |
| 11 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}` |  |
| 12 | dina | `POST /v1/organizations/{quarry}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *elsewhere* |  |
| 13 | dina | `DELETE /v1/organizations/{harbor}/credentials/{key_a}` |  |
| 14 | dina | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *replacement* |  |

## Case 50

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials). With agents.

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 299}` |  |
| 2 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 300}` |  |
| 3 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 7776000}` |  |
| 4 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 7776001}` |  |
| 5 | ana | `POST /v1/organizations/{harbor}/agents/{intake_agent}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 31536001}` |  |
| 6 | ana | `POST /v1/organizations/{harbor}/agents/{intake_agent}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 31536000}` |  |

## Case 51

Read: [login](../../../../docs/architecture/identity-and-access.md#login)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["organization:read"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 2 | carl | `POST /v1/auth/logout` |  |
| 3 | carl | `POST /v1/auth/logout` |  |
| 4 | carl | `GET /v1/organizations/{harbor}` |  |
| 5 | laptop | `GET /v1/organizations/{harbor}` |  |

## Case 52

Read: [human-credentials](../../../../docs/architecture/identity-and-access.md#human-credentials)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | eve | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["agents:read"], "expires_in_seconds": 3600}`, kept as *laptop* |  |
| 2 | laptop | `GET /v1/organizations/{harbor}/agents` |  |
| 3 | laptop | `GET /v1/organizations/{harbor}/members` |  |
| 4 | laptop | `GET /v1/organizations/{harbor}` |  |
| 5 | eve | `POST /v1/organizations/{harbor}/credentials` `{"permissions": ["agents:read", "agents:manage"], "expires_in_seconds": 3600}` |  |
| 6 | eve | `POST /v1/organizations/{harbor}/credentials` `{"permissions": [], "expires_in_seconds": 3600}` |  |

## Case 53

Read: [organizations-and-members](../../../../docs/architecture/identity-and-access.md#organizations-and-members)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | carl | `GET /v1/organizations/{harbor}/members?limit=2` |  |
| 2 | carl | `GET /v1/organizations/{harbor}/members?limit=100` |  |
| 3 | carl | `GET /v1/organizations/{harbor}/members?after=ffffffff-ffff-4fff-bfff-ffffffffffff` |  |
| 4 | carl | `GET /v1/organizations?limit=1` |  |
| 5 | carl | `GET /v1/organizations/{harbor}/members?limit=101` |  |
| 6 | carl | `GET /v1/organizations/{harbor}/members?limit=0` |  |
| 7 | carl | `GET /v1/organizations/{harbor}/members?after=next` |  |

## Case 54

Read: [platformerrors-error-contract](../../../../docs/architecture/system-overview.md#platformerrors-error-contract)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `GET /v1/organizations/harbor` |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"role": "boss"}` |  |
| 3 | olivia | `PATCH /v1/organizations/{harbor}/members/{eve}` `{"role": "admin", "organization_id": "{quarry}"}` |  |
| 4 | olivia | `PATCH /v1/organizations/{harbor}` `{"name": "Changed", "kind": "personal"}` |  |
| 5 | olivia | `PATCH /v1/organizations/{harbor}` `{"name": "x… (201 characters)"}` |  |
| 6 | olivia | `PATCH /v1/organizations/{harbor}` `{"name": ""}` |  |
| 7 | nobody | `GET /v1/unknown` |  |

## Case 55

Read: [platformerrors-error-contract](../../../../docs/architecture/system-overview.md#platformerrors-error-contract)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | olivia | `PATCH /v1/organizations/{harbor}` `{"name": "x… (200 characters)"}` |  |
| 2 | olivia | `PATCH /v1/organizations/{harbor}` `{"name": "Häfen & Søn 株式会社"}` |  |
| 3 | carl | `GET /v1/organizations/{harbor}` |  |

## Case 56

Read: [platformerrors-error-contract](../../../../docs/architecture/system-overview.md#platformerrors-error-contract)

| | Who | Does | Your answer |
|---:|---|---|---|
| 1 | dina | `GET /v1/organizations/{harbor}/members` |  |
| 2 | dina | `GET /v1/me` |  |
| 3 | nobody | `POST /v1/auth/logout` |  |
