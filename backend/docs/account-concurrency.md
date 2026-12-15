# Account write-path inventory + lock ordering

## Lock protocol
1. Acquire resource row lock `FOR UPDATE` first where relevant (payout, receipt, offer, user).
2. `pg_advisory_xact_lock(hashtext('account:<user_id>'))` (`src.common.account_lock.lock_account`).
   - `request_payout` acquires `payout:<user>` THEN `account:<user>`.
   - payout complete/cancel: payout row `FOR UPDATE` THEN `account:<payout.user_id>`.
3. Then per-resource advisory (e.g. `account:` used by referral inviter+invitee in stable order user-id order; referral currently user→inviter order — see remaining risks).
4. Re-check account `deleted_at` and operation-specific state under the lock before mutation; re-check `deletion_blockers` for `delete_account`.
5. Consistent ordering avoids deadlocks; `Payout`+`account`, `Receipt`+`account`.

## Inventory of user-associated writes
| Module / op | Writes | `account:` lock | re-check `deleted_at` | Notes |
|---|---|---|---|---|
| auth.register_user | users,user_roles,sessions | (pre-auth) | n/a | case-insensitive email unique + `IntegrityError→409`; concurrent tested |
| auth.login/refresh/logout/revoke | sessions | no | `deleted_at`,`revoked_at`,`expires_at` | session revocation |
| auth.password reset/confirm | password_reset_tokens,users | no | `deleted_at`,`used_at`,`expires_at`,revoke sessions | single-use |
| users.update_profile | users | **not yet** | `get_current_user` rejects deleted | concurrent delete vs profile not fully serialized |
| users.deactivate/reactivate | users | **not yet** | … | self; not financial blocker recheck |
| users.delete_account | delete todos/saved/notif/push/support/sessions/REJECTED receipts + anonymize | **yes** `account:` + `FOR UPDATE user` | recheck `deleted_at`,blockers inside txn | `db.query().delete`; financial tables preserved |
| users.save_avatar/delete_avatar | users | **not yet** | … | file + db |
| claims.submit_receipt | receipts,wallet_ledger,notifications,rate_limit_events,offers(spent) | **yes** | re-fetch active | `Offer FOR UPDATE`,fingerprint,`uq`,`account`,`payout`-safe |
| admin.decide_review | receipts,wallet_ledger,offers,audit_log | (receipt `FOR UPDATE`) | `get_current_user` admin | **not** `account:` on receipt.user_id |
| admin.reverse_receipt_credit | receipts,wallet_ledger(REVERSAL),offers,audit_log | receipt `FOR UPDATE` | … | **not** `account:` |
| wallet.request_payout | payouts,payout_entries | **yes** `payout:`+`account:` | re-fetch active | advisory + `uq` |
| admin.complete_payout | payouts,audit_log | **yes** `account:` + payout `FOR UPDATE` | payout recheck | admin; no check deleted payout.user (user can't delete with open payout) |
| admin.cancel_payout | payouts,payout_entries,audit_log | **yes** `account:` + `FOR UPDATE` | recheck `REQUESTED` | no `wallet_ledger` edit |
| offers.activate_offer | offer_activations | **yes** `account:` | `_available` | `uq` race-safe |
| saved-offers.save_offer | saved_offers | **yes** `account:` | `_available` | `uq` race-safe |
| saved-offers.unsave | saved_offers | **not yet** | … | delete own |
| referrals.redeem | referral_bonuses,wallet_ledger,users.referred_by | **yes** `account:` (inviter+invitee) | `inviter.deleted_at`,`uq`,`AlreadyRedeemed` | lock order user→inviter (not sorted; residual deadlock risk) |
| notifications.mark_read | notifications | **not yet** | `notification.user_id` | own |
| notifications.register_push | push_subscriptions | **not yet** | `endpoint` unique,**no reassign other user** | own |
| notifications.delete_push | push_subscriptions | **not yet** | own | |
| support.create_request | support_requests | **yes** `account:` | (not rechecked under lock) | `delete_account` serialized |
| todos.create/update/delete | todos | **partial** `account:` on create only | own | harmless (not financial blocker) |
| admin POST customers/retailers | users,user_roles,password_reset,audit_log | (super) | `Conflict`,`extra=forbid` | not shopper-delete race |

## Remaining honest exceptions (NOT proven race-safe)
- `update_profile`,`deactivate`,`reactivate`,`save_avatar`,`delete_avatar`,`mark_read`,`register_push`,`delete_push`,`unsave_offer`,`update_todo`,`delete_todo`,`admin.decide_review`,`reverse_receipt_credit`,`unsave`,`support` doesn't recheck `deleted_at`, todo update/delete don't lock `account:`.
- These insert/update rows for a user but don't touch `wallet_ledger`/`payouts`/`receipts` financial blockers; `delete_account` wouldn't see concurrent inserts committed after its recheck. `get_current_user` rejects already-deleted at request start, not after acquiring `account:`.
- Referral inviter+invitee lock order `user→inviter` (not globally sorted); `request_payout` `payout→account` consistent. 
- `wallet_ledger` concurrent insert vs `deletion_blockers` `has_ledger` relies on `account:` lock shared with `submit_receipt` + FK; `delete_account` vs `admin.decide_review` inserting `wallet_ledger` NOT `account:`-locked → possible residual.
- **Not claimed fully race-safe.**
