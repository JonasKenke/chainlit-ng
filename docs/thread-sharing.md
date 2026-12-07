# Sharing a thread with a named user

`[features] thread_grants` lets the owner of a thread grant read access to one
other named user. The grantee opens the existing share URL and reads the thread
without receiving the owner's identity, the owner's settings, or a write-capable
session. The flag is off by default; with it off, thread access is exactly the
owner plus the `is_shared` link. The share link is anonymous only when login is
not required; when login is required, opening it needs a valid session.

```toml
[features]
thread_grants = true
```

The setting only takes effect when all of these are true:

- the flag is `true`,
- login is required (`[project] user_env` / `require_login()`), and
- the data layer reports `thread_grants_supported = True`.

`/project/settings` reports the result as `threadGrants`. With the flag on but
no capable layer, the grant routes return `501` and `threadGrants` is `false`,
so the UI hides the feature.

## What the owner can do

| Request                                                          | Effect                                                                                                            |
| ---------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `POST /project/thread/{id}/grants` `{"grantee": "<identifier>"}` | Grant read access. Idempotent. `400` for the owner, `409` at the cap, `404` for a thread the caller does not own. |
| `GET /project/thread/{id}/grants`                                | List the grants (identifier, generation, timestamp).                                                              |
| `DELETE /project/thread/{id}/grants/{grantee_user_id}`           | Revoke. Idempotent.                                                                                               |

Creation is deliberately generic: an identifier that has never signed in
returns the same `200` body as a duplicate grant but stores no row, so the
endpoint is not a one-request existence oracle. The owner sees the truth in the
list. A thread has at most 100 grants; a duplicate does not count against it.

Grant routes are owner-only and return `404` for both a missing thread and a
thread owned by somebody else. A cross-origin `Origin` header is rejected with
`403`. All grant and share responses carry `Cache-Control: private, no-store`.

## What the grantee can do

`GET /project/share/{id}` and, on `SQLAlchemyDataLayer`, the thread list. The
share response is the same payload as a share link read: no `userId`, no
`userIdentifier`, no Dynamo keys, and no `chat_settings`. The
owner-only `GET /project/thread/{id}` route stays owner-only. `POST
/project/threads` returns the threads the caller owns or was granted on
`SQLAlchemyDataLayer`; `DynamoDBDataLayer` keeps its list owner-only (see
below). List rows for a thread the caller does not own are stripped the same way
as the share payload. Feedback mutations stay owner-only, and the grantee never
gets a websocket session, so a read grant cannot write messages or steps.

A grant is authorized on the persisted user id **and** the user generation
(`createdAt`). A grant whose generation is missing or does not match, whose id
does not match, or whose `role` is not `read` is denied. Deleting and recreating
a user therefore invalidates old grants.

Revoking a grant takes effect on the next request; nothing is cached. A grant
does not revoke a storage URL that was already handed out (for example a
presigned element URL), and neither does the share link. Keep storage TTLs
short if that matters.

## SQLAlchemyDataLayer

`SQLAlchemyDataLayer` supports grants. The table is created lazily on the first
grant operation:

```sql
CREATE TABLE IF NOT EXISTS thread_grants (
  "threadId"               TEXT NOT NULL,
  "granteeUserId"          TEXT NOT NULL,
  "granteeUserCreatedAt"   TEXT NOT NULL,
  "granteeIdentifier"      TEXT NOT NULL,
  "grantedByUserId"        TEXT NOT NULL,
  "grantedAt"              TEXT NOT NULL,
  "role"                   TEXT NOT NULL DEFAULT 'read',
  PRIMARY KEY ("threadId", "granteeUserId")
);
CREATE INDEX IF NOT EXISTS thread_grants_grantee
  ON thread_grants ("granteeUserId", "threadId");
```

`threadId` is `TEXT` on purpose: the base `threads.id` type is operator-defined
and may be `UUID` or `TEXT`. If the application's database user cannot create
tables, create both objects by hand with the DDL above; until then grant lookup
denies, creation fails, and thread deletion keeps working.

Deleting a thread deletes its grants. Deleting all of a user's threads deletes
the grants on those threads. Calling `update_thread` without an owner (the
normal step-write path) leaves grants alone; changing the owner of a thread
deletes them.

Listing is part of the same feature: the layer adds the grant predicate to the
list query before pagination, so a grantee's page contains exactly the threads
they own or were granted and `hasNextPage`/cursors count only those rows. The
route fills `ThreadFilter.sharedWithUserId` and `sharedWithUserCreatedAt` from
the authenticated user only while the feature is active; a value sent by the
client is overwritten or cleared. If the `thread_grants` table cannot be created
at list time, the layer logs a warning and returns the owner-only list (fail
closed) instead of failing the request.

## DynamoDBDataLayer

`DynamoDBDataLayer` supports grants without a new table or index. A grant is one
item in the thread partition:

```
PK                   = THREAD#<thread_id>
SK                   = GRANT#<grantee_user_id>
granteeUserCreatedAt = <grantee PersistedUser.createdAt at grant time>
granteeIdentifier    = <identifier>
grantedByUserId      = <owner PersistedUser.id>
grantedAt            = <ISO-8601>
role                 = "read"
```

Lookup is one `GetItem` with `ConsistentRead=True`, so a revoke is visible on
the next request. A revoke is one `DeleteItem`, the grant list is one partition
query, and the feedback and step checks are point reads; nothing scans the
table. Grant items carry no `UserThreadPK`, so they never appear in a
`UserThread` list.

Deleting a thread deletes every item in its partition, grants included; deleting
all of a user's threads does the same for each owned thread. `update_thread`
without an owner (the normal step-write path) leaves grants alone; changing the
owner deletes them.

Shared threads are not listed: the Dynamo thread list is built from the
`UserThread` GSI and a grant adds no `UserThread` row. The
`sharedWithUserId`/`sharedWithUserCreatedAt` filter is ignored, so a crafted
value cannot add rows. A grantee reaches a shared thread only through
`/project/share/{id}`. A stale `SHARED#` item is ignored by both the list and
`get_thread`. Operator query for a thread's grants:

```bash
aws dynamodb query --table-name <table> \
  --key-condition-expression "PK = :pk AND begins_with(SK, :sk)" \
  --expression-attribute-values '{":pk":{"S":"THREAD#<thread_id>"},":sk":{"S":"GRANT#"}}' \
  --consistent-read
```

## Custom data layers

A custom `BaseDataLayer` can opt in by implementing and then advertising:

```python
class MyDataLayer(BaseDataLayer):
    thread_grants_supported = True
    feedback_authorization_supported = True

    async def get_thread_owner(self, thread_id: str) -> Optional[ThreadOwner]: ...
    async def get_thread_grant(
        self, thread_id, grantee_user_id
    ) -> Optional[ThreadGrant]: ...
    async def list_thread_grants(self, thread_id) -> List[ThreadGrant]: ...
    async def create_thread_grant(self, grant: ThreadGrant) -> None: ...
    async def delete_thread_grant(self, thread_id, grantee_user_id) -> bool: ...
    async def get_feedback_thread_id(self, feedback_id) -> FeedbackThreadLookup: ...
    async def step_belongs_to_thread(self, thread_id, step_id) -> bool: ...
```

Implementation rules:

- Override `get_thread_owner` to return the persisted user id when the layer
  knows it. The default only returns the identifier, which cannot protect
  against a recreated user.
- Return `FeedbackThreadLookup(status="error")` when the lookup itself fails;
  only `not_found` may let a feedback write insert a new row. A `found` row with
  no thread id is a legacy row and must be denied.
- `step_belongs_to_thread` must be a point check and must return `False` on any
  error.
- To list granted threads, honor `ThreadFilter.sharedWithUserId` and
  `sharedWithUserCreatedAt` inside `list_threads`, before pagination, and match
  both the grantee id and the stored generation. A layer that implements only
  the single-thread lookups is a supported partial implementation: reads work
  and shared threads are absent from the list. Never append grants to a page
  that was already paginated.
- Honor the cleanup rules above and set the capability flags only after every
  method is implemented. The chokepoint fails closed on a layer that reports the
  capability but raises.

Grant paths must not log grantee identifiers or user ids at `INFO` or
`WARNING`. Driver errors can render query parameters, so use a quiet/redacting
query path.

## Current limits

- `SQLAlchemyDataLayer` and `DynamoDBDataLayer` support grants; a custom layer
  can opt in as described above. `ChainlitDataLayer` (the hosted schema) does
  not yet, so the feature stays hidden for it.
- A grant is read-only. There is no write grant and no group or role-based
  sharing. `DynamoDBDataLayer` lists only owned threads; grantees there must
  open the share link.
- The cap is a resource bound, not a security boundary; concurrent creates can
  exceed it by the number of in-flight requests.
