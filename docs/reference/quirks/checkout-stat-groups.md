# Checkout & checkin: stat groups

Which **statistics group** ("stat group") Sierra records when a checkout or checkin is made through
the REST API. A stat group is the number Sierra attaches to each circulation transaction to say
*where* it happened, and it is what branch circulation counts are built from. Self-service kiosks,
pickup lockers and other machines that circulate through the API need it to be right, or their
activity is counted under stat group `0` — nowhere.

!!! tip "Bottom line"
    **Send `username`, and only `username`.** Create one Sierra login for each place you want
    counted separately, set that login's default stat group, and have the device send the login
    name on every checkout and checkin.

    - It is the only way to get the right stat group in **both** the transaction log and the item
      record.
    - Don't send `statgroup` with it. It is ignored.
    - Never use a login whose default stat group is `0`. The `0` wins, and the transaction is
      counted nowhere.
    - If the device can't send a login, `statgroup` on its own still gets the transaction counted
      in the log — but the item record will say `0`.

Two fields affect it: `username` (a Sierra staff login) and `statgroup` (a stat group number). On
checkout they go in the JSON body of `POST /v6/patrons/checkout`. On checkin they go in the **query
string** of `DELETE /v6/items/checkouts/{barcode}`.

Sierra records the stat group in **two places**. They disagree when you send `statgroup` without
`username`:

- the **transaction log** (`sierra_view.circ_trans.stat_group_code_num`), which circulation reports
  count from;
- the **item record** (the item's "checkout stat group" and "checkin stat group" fixed fields,
  `checkout_statistic_group_code_num` and `checkin_statistics_group_code_num` in
  `sierra_view.item_view`), which shows where the item was last checked out or in.

## What each combination records

| You send | Transaction log | Item record |
|---|---|---|
| neither field | `0` | set to `0` |
| `statgroup` only | the group you sent | set to `0` |
| `username` only | that login's default stat group | that login's default stat group |
| both | that login's default stat group | that login's default stat group |
| a `username` Sierra doesn't know | rejected (`401`, `code 113`) | not changed |

The three cards below explain the surprises in that table.

## What was tested

Five runs on one test server, all on 2027-01-01, using one item and dummy patrons. Each run sent the
four field combinations twice — eight checkouts and eight checkins.

| Run | Item before checkout | Login sent as `username` | Rule held? |
|---|---|---|---|
| 1 | on the shelf, no hold | self-check login | yes, 16 of 16 |
| 2 | on the shelf, no hold | staff login with circulation permissions | yes, 16 of 16 |
| 3 | on the shelf, no hold | login whose default stat group is `0` | yes, 16 of 16 |
| 4 | on the holdshelf, branch pickup | self-check login | yes, 16 of 16 |
| 5 | on the holdshelf, pickup-locker pickup | self-check login | yes, 16 of 16 |

Runs 1–3 also sent a made-up login twice each: rejected 6 of 6.

Three safeguards applied to every run:

- **Distinct values.** The stat groups sent differed from `0`, from each other and from the login's
  default, so each recorded value pointed to one source. (Run 3 is the planned exception: its
  default *is* `0`.)
- **Two rounds.** The second round ran in reverse order with a different stat group, so a value left
  over from an earlier call could not pass as a result.
- **Both places read.** After each call the transaction log and the item record were read from the
  database, not from the API's reply.

## `username` decides the stat group; `statgroup` is ignored when both are sent

**Behavior:** Every Sierra login has a default stat group. When a checkout or checkin carries
`username`, Sierra records **that login's default** in both the transaction log and the item record.
A `statgroup` sent alongside it has no effect. This holds even when the login's default is `0`: the
`0` is recorded and the group you sent is dropped.

**Type:** Bug-or-quirk. The API accepts both fields together without complaint, then silently
discards one.

**How to handle:** Treat `username` as the way to set the stat group. Create one Sierra login per
place you want counted separately (one per locker bank, say), set its default stat group, and send
that login as `username`. Don't send `statgroup` with it: it does nothing, and it hides which value
you are relying on. Never send the `username` of a login whose default is `0` — that loses the stat
group that `statgroup` alone would have put in the log.

```python
resp = client.request(
    "POST", "patrons/checkout",
    json={
        "patronBarcode": patron_barcode,
        "itemBarcode": item_barcode,
        "username": "lockeruser",      # its default stat group is what gets recorded
    },
)

# Checkin: same fields, but in the query string
resp = client.request("DELETE", f"items/checkouts/{item_barcode}", params={"username": "lockeruser"})
```

**How we know:** *Tested against API `v6` · sierra-test · 2027-01-01* — all five runs in
[What was tested](#what-was-tested). With `username` present, the login's default was recorded in
the transaction log and on the item record on every call: for all three logins, for checkout and
checkin alike, and even when that default was `0`.

**An item on the holdshelf behaves the same.** A second test covered the pickup-locker case: before
each call the item was put on the holdshelf for a patron (item status `!`, hold ready for pickup),
then checked out to that patron. Eight checkouts, same four combinations, two rounds. The results
matched the table above, and the hold was filled each time. The "hold filled" row Sierra writes to
the transaction log (`op_code = 'f'`) always carried the same stat group as the checkout row.
The test was then repeated with the hold's pickup location set to a pickup locker, and the stat
group sent set to that locker's own. Same results.

!!! note "On checkin, `statgroup` also decides *where* the checkin happened"
    To get the item onto the locker's holdshelf, the test checked it in with `statgroup` set to the
    locker's stat group and no `username`. Sierra put it on the holdshelf there, ready for pickup,
    all eight times. So on checkin the field does more than label the log row: Sierra uses the stat
    group's location to decide whether an item with a hold has arrived or must go in transit. The
    opposite case — the same checkin without `statgroup` — was not run.

## `statgroup` alone reaches the transaction log, but sets the item record to `0`

**Behavior:** Sent without `username`, `statgroup` **is** recorded in the transaction log — so the
transaction is counted for that group. But the item record's stat group is **set to `0`**,
overwriting whatever was there. Sending neither field also writes `0` to the item record. So after
any API checkout or checkin without `username`, the item record says "stat group 0" regardless of
what the log says.

**Type:** Bug-or-quirk. The two places that record the same fact disagree.

**How to handle:** Decide which place you read from before judging whether "it worked". If you only
need transactions counted, `statgroup` alone is enough. If anything reads the item record — a staff
member looking at the item, or a report that uses the item's last checkout or checkin location — use
`username` instead, because it is the only way to get a non-zero value there.

!!! tip "This explains conflicting advice"
    "`statgroup` only works if you also send `username`" and "`statgroup` works fine on its own" are
    both things people report. Someone checking the **item record** sees the first; someone checking
    the **transaction log** or a circulation report sees the second.

**How we know:** The same five runs. In the `statgroup`-only calls the log row carried the group
sent on all twenty transactions (ten checkouts, ten checkins). The item record read `0` after each
one, and in the second round it was seen to *change* to `0` from a login's default left by the
previous call — so this is a write of `0`, not a field left untouched.

## A `username` Sierra doesn't know is rejected with `401`, `code 113`

**Behavior:** `username` is checked. A checkout sent with a login name that does not exist fails with
`401` `code 113` *"Unauthorized"* and nothing is recorded. No password is asked for: any existing
login name is accepted.

**Type:** By design, with a misleading status. A `401` normally means your API key or token is bad.
Here the key is fine and one field value is wrong.

**How to handle:** On a `401` from checkout or checkin, check the `username` value before
regenerating keys. A client that refreshes its token and retries on `401` will retry these pointlessly.
And note what the missing password means: anyone holding an API key with checkout permission can
attribute transactions to any login, so the stat group is a label, not proof of who acted.

**How we know:** Runs 1–3. The deliberately nonexistent login `zzz-probe-does-not-exist`, sent with
a valid `statgroup`, returned `401` `code 113` on all six attempts. The same key made every other
call in the test successfully, and no transaction row or item change followed the rejected calls.

!!! warning "Not yet tested"
    - Renewals.
    - A **checkin** with an unknown `username`. Only the checkout was sent with one.
    - Any Sierra deployment but one. Run the comparison on your own test server before you rely on it:
      see [Discover quirks yourself](../../explanation/discover-quirks-yourself.md).

!!! note "Also seen: every API transaction was logged as `selfcheck`"
    All 48 transaction-log rows from runs 1–3 had `application_name = 'selfcheck'`, whichever login
    was sent and when none was. If you separate self-service from staff-desk circulation by that
    column, API checkouts will land on the self-service side. We have only seen this with one API
    key, so it is recorded here as an observation, not a card.
