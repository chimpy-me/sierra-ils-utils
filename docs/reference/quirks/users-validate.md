# Staff user validation (`users/validate`)

How `POST users/validate` — the **staff-account** counterpart to
[patron validation](patron-validate.md) — names its fields, and why getting the names wrong looks
exactly like getting the password wrong.

## `users/validate` takes lowercase `username`/`password`; camelCase reads as a *missing* field

**Behavior:** `POST /v6/users/validate` authenticates a **staff** account, and its two body fields
are lowercase: `username` and `password`. In an otherwise camelCase API that is the trap. Sending
`userName` is rejected with `400` `code 115` — *"JSON object missing field"* — a **missing** field,
not an unknown one. That is the misleading part: having failed to find a field it recognises, Sierra
reports absence, and a `400` on an auth endpoint reads at a glance as *wrong credentials*. The
signal that separates the two cases is the **code**, not the status: correct field names carrying
bad credentials return `400` `code 108` *"Invalid username or password"* — which means Sierra parsed
the body and got as far as rejecting the credentials.

**Type:** Bug-or-quirk. The lowercase field names break the surrounding camelCase convention, and
the error misdirects rather than naming the offending field.

**How to handle:** Send lowercase. Then branch on the **code**, never on the bare fact of a `400` —
otherwise a typo in your own client becomes an auth failure you cannot tell from a real one, and you
will go looking for the problem in the account instead of the payload.

```python
resp = client.request(
    "POST", "users/validate",
    json={"username": username, "password": password},   # lowercase — `userName` is NOT accepted
)

if resp.status_code == 400:
    code = resp.json().get("code")
    # 108 -> body understood; the credentials were rejected
    # 115 -> Sierra saw no `username`/`password` at all: your FIELD NAMES are wrong
```

!!! note "The success status is not recorded here"
    Every probe behind this card used a deliberately nonexistent account, so a **successful**
    validation was never observed and this page does not claim what it returns. Don't assume it
    matches `patrons/validate`'s `204` without checking on your own deployment.

!!! tip "Check the permission before blaming the credentials"
    Calling this endpoint needs the **`Users_Validate`** permission (role `Users_Write`).
    `GET info/token` lists the roles your key actually holds — check there before concluding that a
    key is failing on the password.

**How we know:** *Tested against API `v6` · sierra-test · 2026-08-26*, read-only. Eight body shapes
were sent. `{"userName", "password"}` returned `400` `code 115` *"JSON object missing field"*;
`{"username", "password"}` returned `400` `code 108` *"Invalid username or password"* — the
parse-then-reject path, which is what identifies the field names as correct. The six other shapes
returned `115`. A **control** on a nonsense path (`POST /zzz/definitely-not-real`) returned `404`
with a servlet listing, visibly different from either `400`, so "the endpoint exists" was falsifiable
rather than inferred from a blanket refusal. `GET info/token` returned `200` and
listed role `Users_Write` with permission `Users_Validate`, independently confirming the key was
permitted to make the call at all. **No real account was used:** every probe sent the deliberately
nonexistent username `zzz-probe-does-not-exist`, so nothing accrued a failed login or a lockout.

Re-verify after a Sierra upgrade, and re-verify it the same way: send both field shapes against a
username you know does not exist and compare the codes. The finding is the **115-vs-108 split**, not
either code on its own — a run that returns `115` for both shapes tells you the endpoint moved, not
that the casing changed.
