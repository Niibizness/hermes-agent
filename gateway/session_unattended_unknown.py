"""An ``unknown`` turn that settles itself as interrupted (#134889 GW-10, #139532, #164405).

A turn lost across an owner restart is fenced ``unknown``: it is never replayed, because its side
effects are unknown. An automation delivery has nobody to ask: a cron run (``CRON_PRINCIPAL_ID``),
a process completion or heartbeat (``automation:<route>``, ``local_automation_v1``, a native
envelope's ``automation`` block) or a webhook delivery (``webhook_delivery``) or a Kanban card
attempt (``kanban_card_v1``, set by the dispatcher). Pausing on it stalls every message queued
behind it until an operator notices (a Bot Chat sat ten hours behind one).

A person's own chat message (a native messaging envelope: Telegram, Discord, Slack, WeChat, ...)
settles the same way, and that chat is told in place that the turn was stopped and not re-run. A
paused FIFO there only looked dead: the one way out (``/discard``) was a command most chat users
never learn, while every later message was saved and never answered (#164405, #166028). The person
keeps the decision the fence protected: nothing re-runs, and they can send the request again.
Desktop, TUI and API turns keep the pause, where Retry / Discard live beside the lost turn.

A hosted-room member turn (:func:`is_room_member_turn`) settles too: the room shows the lost turn and
goes on, while its paused hidden session refused every later turn of that member (#155688, #157046).
It is NOT ``is_unattended``: a room member is waiting for the result, so ``run_plugin_injection``'s
wake heuristic must keep yielding to it. Only the settle paths treat it like the automation it is.

Such a row settles through the same fenced resolution a person's Discard uses
(``admissions.resolve_unknown``): terminal ``interrupted``, never requeued or replayed, with a
Hermes transcript notice committed in the same transaction. No second recovery store.
"""
from __future__ import annotations

import logging
import threading
from functools import partial
from typing import Any

from persistence.authority.vocabulary import CRON_PRINCIPAL_ID

logger = logging.getLogger(__name__)

# Sentinel claims whose prior-unclean-exit settlement already ran in this process. A second
# in-process authority init under the SAME sentinel claim is a cleanly rotated authority, not a
# dead prior life, so it must not settle unknowns the current life owns.
_SETTLED_UNCLEAN_CLAIMS: dict[str, Any] = {}
_UNCLEAN_CLAIMS_LOCK = threading.Lock()


def is_unattended(row) -> bool:
    """True for an admission no person submitted (so nobody can be asked to resend it)."""
    principal = row.get('principal_id') or ''
    if principal == CRON_PRINCIPAL_ID or principal.startswith('automation:'):
        return True
    payload = row.get('payload') or {}
    native = payload.get('native_text_v1') or {}
    # A webhook delivery: the provider already got its 202 and nobody can be asked to resend it.
    # A Kanban card attempt (#134889 KB-8): the dispatcher's marker, committed only by
    # ``SessionAuthority.submit(_kanban_card=...)``; a card row main minted without it still pauses.
    return ('local_automation_v1' in payload or 'kanban_card_v1' in payload
            or 'automation' in native or 'webhook_delivery' in native)


def is_chat_message(row) -> bool:
    """True for a person's message a messaging adapter admitted (a native envelope, not a hosted
    room's dispatch): its chat can be told the turn was lost, so it never needs to pause."""
    payload = row.get('payload') or {}
    return 'native_text_v1' in payload and not str(row.get('request_id') or '').startswith('hosted:')


def is_room_member_turn(row) -> bool:
    """A hosted-room member turn, submitted by a room driver on the member's behalf: this gateway's own
    (``request_id`` ``hosted:<task,generation>``, committed only by ``HostedRoomAuthorityRPC.submit``) or
    another gateway's, admitted under a verified room grant (``api_turn_v1`` with a ``room_dispatch``)."""
    if str(row.get('request_id') or '').startswith('hosted:'):
        return True
    settings = ((row.get('payload') or {}).get('api_turn_v1') or {}).get('settings') or {}
    return row.get('principal_id') == 'api' and isinstance(settings.get('room_dispatch'), dict)


def _untold(row) -> bool:
    """No chat to tell: an automation, or a room turn whose room shows the outcome itself."""
    return is_unattended(row) or is_room_member_turn(row)


def _settles_itself(row) -> bool:
    return _untold(row) or is_chat_message(row)


def _notice(group):
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE, LOST_CHAT_TURN_NOTICE
    return AUTOMATION_INTERRUPTED_NOTICE if all(map(_untold, group)) else LOST_CHAT_TURN_NOTICE


def _prior_life_unclean(store) -> bool:
    """Ledger-confirmed unclean prior gateway exit for the ledger covering this store's profile."""
    return _prior_life_scope(store) is not None


def _served_profile_root(profile_dir):
    """The shared Hermes root whose process-level ledger covers a served named profile, or None.

    A served profile lives at ``<root>/profiles/<name>`` and shares the gateway process (and its
    one root lifecycle sentinel); only the profile home itself is accepted here, not any named
    profile ancestor a scratch/test directory may happen to sit under.
    """
    from pathlib import Path
    from hermes_constants import named_profile_home
    home = Path(profile_dir)
    named = named_profile_home(home)
    if named is None or named != home:
        return None
    return named.parent.parent


def _prior_life_scope(store):
    """The dead prior life's scope from the ledger covering this store's profile, else ``None``.

    A per-profile sentinel is authoritative when it exists: a profile-owned gateway must not
    settle from another profile's process-level ledger. When it is absent, a served named
    profile shares the gateway process and its single root sentinel, so the root ledger is read;
    settlement is still restricted to this store's own admissions and owner epochs.
    """
    from gateway.lifecycle_ledger import get_lifecycle_sentinel_path, prior_life_exit_scope
    try:
        home = getattr(getattr(store, 'scope', None), 'profile_dir', None)
        if home is None:
            return prior_life_exit_scope()
        if get_lifecycle_sentinel_path(home).exists():
            return prior_life_exit_scope(home)
        root = _served_profile_root(home)
        if root is not None:
            return prior_life_exit_scope(root)
        return None
    except Exception:  # health: allow BLE001 -- a ledger read failure preserves uncertainty (no settle)
        logger.warning('Could not read lifecycle ledger to confirm prior unclean exit', exc_info=True)
        return None


def _first_unclean_settlement_for_claim(store, scope) -> bool:
    """Whether this sentinel claim has not yet had its prior-unclean settlement in this process."""
    home = getattr(getattr(store, 'scope', None), 'profile_dir', None)
    key = str(home) if home is not None else '<process>'
    token = scope.get('claim_token')
    with _UNCLEAN_CLAIMS_LOCK:
        if _SETTLED_UNCLEAN_CLAIMS.get(key) == token:
            return False
        _SETTLED_UNCLEAN_CLAIMS[key] = token
        return True


def _self_settling_unknown(records):
    """``(head row, notice)`` per lost execution that settles itself."""
    from gateway.session_authority import admission_row
    # Resolution settles the whole execution. Even a single Desktop/TUI/API message in a batch
    # requires an explicit decision, regardless of which item came first.
    groups = {}
    for record in records:
        if record.status == 'unknown':
            key = record.target_session_id, record.owner_epoch, record.generation
            groups.setdefault(key, []).append(admission_row(record))
    return [(group[0], _notice(group)) for group in groups.values() if all(map(_settles_itself, group))]


def _unclean_exit_unknown(records, epoch, scope) -> list:
    """``(head row, notice)`` per Desktop/TUI/API lost execution the ledger proves was killed
    with its owner (unclean exit). Chat messages stay on their later drain settlement so the
    connected adapter can tell the chat; automations/rooms already settle themselves.

    Only rows owned by a dead prior life settle: any owner epoch before this live epoch whose
    admission timestamp falls inside the dead life's window (so an older cleanly-paused unknown
    and one admitted by this live process are excluded; an intervening startup that bumped the
    epoch before dying does not hide the dead life's own unknowns).
    """
    from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE
    from gateway.session_authority import admission_row
    dead_start = scope.get('dead_start') if isinstance(scope, dict) else None
    claimed_start = scope.get('claimed_start') if isinstance(scope, dict) else None

    def belongs(row) -> bool:
        owner_epoch = row.get('owner_epoch')
        if type(owner_epoch) is not int or owner_epoch >= epoch:
            return False
        started = row.get('started_at')
        if type(started) not in (int, float):
            return False
        if dead_start is not None and started < dead_start:
            return False
        if claimed_start is not None and started >= claimed_start:
            return False
        return True

    groups = {}
    for record in records:
        if record.status == 'unknown':
            key = record.target_session_id, record.owner_epoch, record.generation
            groups.setdefault(key, []).append(admission_row(record))
    found = []
    for group in groups.values():
        if any(map(_settles_itself, group)):
            continue
        if not all(belongs(row) for row in group):
            continue
        found.append((group[0], LOST_CHAT_TURN_NOTICE))
    return found


def _end_cron_run_session(store, session_id: str, outcome: str | None) -> None:
    """Close a cron run's own session once its lost admission settles terminal, so Inbox
    does not leave a finished or interrupted run badged as running (#171478). Best effort: the settlement
    already committed and the Inbox reads it, so a store error here must not stop the recovery it runs in."""
    try:
        record = store.sessions.get(session_id)
        if record is None or (record.user_id != CRON_PRINCIPAL_ID and record.created_source != 'cron'):
            return
        tip = store.lineage.tip(session_id) or session_id
        store.sessions.end(tip, 'cron_complete' if outcome == 'completed' else 'cron_incomplete_no_output')
    except Exception:
        logger.warning('Interrupted cron run session %s was not closed', session_id, exc_info=True)


def settle_recovered_unattended(store, epoch) -> int:
    """Boot recovery, right after ``admissions.recover`` fenced lost turns ``unknown`` and before
    any FIFO is scheduled: settle every unattended one and warn about each person's lost turn that
    stays a barrier. A chat message settles later, in its drain, once its adapter is connected to
    tell the chat (``settle_unattended_unknown``). Synchronous; runs off the owner loop. *store* is
    the profile's storage interface handle."""
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    from gateway.session_ingress_media import release_admission_media
    from persistence.core.errors import AuthorityRefusal
    records = store.admissions.list_unknown()
    # A detached worker this owner could not verify keeps its execution out of every settlement: the
    # owner's re-check names that session and its remedy, and /discard is refused for it.
    held = {hold['admission_id'] for hold in store.worker_executions.detached_holds(epoch=epoch)}
    held_executions = {(r.target_session_id, r.owner_epoch, r.generation) for r in records if r.admission_id in held}
    records = [r for r in records if (r.target_session_id, r.owner_epoch, r.generation) not in held_executions]
    found = _self_settling_unknown(records)
    to_settle = [(row, AUTOMATION_INTERRUPTED_NOTICE) for row, notice in found
                 if notice == AUTOMATION_INTERRUPTED_NOTICE]
    scope = _prior_life_scope(store)
    if scope is not None and _first_unclean_settlement_for_claim(store, scope):
        # The lifecycle ledger proves the dead owner's exit path never ran (kill/OOM/VM death):
        # Desktop/TUI/API turns it owned are unfinished, never replayable, so settle them
        # interrupted with the Hermes transcript notice instead of a silent pause. Clean exits and
        # a missing ledger keep their uncertainty (the explicit pause / Discard path). Chat messages
        # stay on the drain settlement so the connected adapter can tell the chat.
        to_settle += _unclean_exit_unknown(records, epoch, scope)
    executions = {(row['target_session_id'], row['owner_epoch'], row['generation'])
                  for row, _n in found + to_settle}
    for record in records:
        if (record.target_session_id, record.owner_epoch, record.generation) not in executions:
            logger.warning('Session %s admission %s (profile=%s) remains unknown_execution; queued input is '
                           'blocked, not replayed. Use /discard (Slack: /hermes discard) to acknowledge the '
                           'lost turn, or /reset', record.target_session_id, record.admission_id,
                           store.scope.hermes_home_key)
    settled = 0
    for row, notice in to_settle:
        try:
            resolved = store.admissions.resolve_unknown(
                epoch=epoch, admission_id=row['admission_id'],
                generation=row['generation'], notice=notice,
            )
        except AuthorityRefusal as exc:
            logger.warning('Lost admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        if row.get('principal_id') == CRON_PRINCIPAL_ID:
            _end_cron_run_session(store, row['target_session_id'], resolved.outcome)
        release_admission_media(store, row['admission_id'])
        settled += 1
        if notice == AUTOMATION_INTERRUPTED_NOTICE:
            logger.info('Lost automation admission %s on session %s settled interrupted (not replayed)',
                        row['admission_id'], row['target_session_id'])
        else:
            logger.info('Lost turn admission %s on session %s settled interrupted after an unclean gateway exit '
                        '(not replayed)', row['admission_id'], row['target_session_id'])
    return settled


# A notice send is bounded and runs beside recovery, never inside it: a slow or stalled adapter must
# not hold up the next chat's queue (boot recovery walks every session in one pass).
_NOTICE_SEND_TIMEOUT_S = 60.0


async def _tell_chat(authority, ref, row, notice):
    """Send *notice* to the chat the lost message came from. Best effort: the settlement already
    committed (and its transcript says the same), so a failed send only costs the reminder."""
    from gateway.platforms.event import MessageEvent
    from gateway.session_envelope import restore_native_source
    from gateway.session_ingress import _adapter_turn, _execution_scope, deliver_response
    from gateway.session_private_reply import bind_later_lane
    live = authority.sessions.get(ref.session_id)
    try:
        source = restore_native_source(row['payload'], authority.runner)
        adapter = authority.runner._adapter_for_source(source)
        if adapter is None or live is None:
            logger.warning('Lost chat turn %s settled, but no connected adapter could tell its chat',
                           row['admission_id'])
            return
        event = MessageEvent(text='', source=source)
        if not bind_later_lane(adapter, row['payload'], event):
            return
        with await _execution_scope(authority, None), _adapter_turn(adapter, event):
            await deliver_response(adapter, event, live.route, f'⚠️ {notice}')
    except Exception:
        logger.warning('Lost chat turn %s settled, but telling its chat failed', row['admission_id'], exc_info=True)


def _dispatch_notice(authority, ref, row, notice):
    """Tell the chat on a tracked task of its own, bounded by ``_NOTICE_SEND_TIMEOUT_S``."""
    import asyncio
    tasks = getattr(authority, 'lost_turn_notices', None)
    if tasks is None:
        tasks = authority.lost_turn_notices = set()
    task = asyncio.get_running_loop().create_task(
        asyncio.wait_for(_tell_chat(authority, ref, row, notice), _NOTICE_SEND_TIMEOUT_S),
        name=f"lost-turn-notice:{row['admission_id']}")
    tasks.add(task)

    def finished(done):
        tasks.discard(done)
        # Consumes every outcome: an overdue send cancelled at shutdown is never joined (drain_lost_turn_notices).
        if not done.cancelled() and isinstance(done.exception(), TimeoutError):
            logger.warning('Lost chat turn %s settled, but its chat notice timed out after %.0fs',
                           row['admission_id'], _NOTICE_SEND_TIMEOUT_S)
    task.add_done_callback(finished)


#: How long a retiring owner waits for its pending lost-turn notices before its adapters go away.
NOTICE_SHUTDOWN_GRACE_S = 5.0


async def drain_lost_turn_notices(authority, grace: float = NOTICE_SHUTDOWN_GRACE_S) -> int:
    """Give the pending notice sends one absolute deadline (shutdown / unserve, before adapter
    teardown); at it, cancel the overdue ones and log each one, WITHOUT joining them: a send whose
    cancellation blocks (a rate-limit sleep, a cleanup waiting for disconnect) must not hold up the
    teardown. Their tracked done-callbacks consume the results. Returns how many were cancelled."""
    import asyncio
    pending = [task for task in getattr(authority, 'lost_turn_notices', ()) if not task.done()]
    if not pending:
        return 0
    _, late = await asyncio.wait(pending, timeout=grace)
    for task in late:
        task.cancel()
        logger.warning('Lost chat turn notice %s cancelled at shutdown after %.0fs: the chat was not told',
                       task.get_name().removeprefix('lost-turn-notice:'), grace)
    return len(late)


def _notify_committed(authority, ref, row, notice, record) -> None:
    """The winning resolution's commit callback (shielded with its write): tell the chat once."""
    if getattr(record, 'outcome', None) != 'interrupted':
        logger.info('Lost chat turn %s on session %s settled %s without a notice',
                    row['admission_id'], ref.session_id, getattr(record, 'outcome', None))
        return
    logger.info('Lost chat turn %s on session %s settled interrupted (not replayed); telling the chat',
                row['admission_id'], ref.session_id)
    _dispatch_notice(authority, ref, row, notice)


async def unknown_refusal_cleared(authority, ref, rechecked) -> tuple[bool, bool]:
    """A drain refused ``unknown_execution``: ``(retry the claim, rechecked)``. True when a lost turn
    settled here, or when the refusal is already stale (boot or a redelivery settled the turn between
    the claim and this read: no admission is ``unknown`` any more), retried once. A real current hold
    (an unknown row, or an unknown worker, which refuses the retry again) keeps the pause."""
    live = authority.sessions[ref.session_id]
    live.rescan = False
    if await settle_unattended_unknown(authority, ref):
        return True, rechecked
    if rechecked:
        return False, True
    if not await unknown_admission_current(authority, ref):
        return True, True
    # That read ran off the loop. A /discard that committed meanwhile only set ``rescan`` on this
    # running drain, so a wake gets one last read on the loop, with nothing between it and the pause.
    if live.rescan and not _any_unknown(authority, ref):
        return True, True
    return False, False


def _any_unknown(authority, ref) -> bool:
    from gateway.session_persistence import authority_persistence
    return any(record.status == 'unknown'
               for record in authority_persistence(authority).admissions.list(session_id=ref.session_id))


async def unknown_admission_current(authority, ref) -> bool:
    """Whether an admission on *ref* is still ``unknown`` right now (re-read before a drain pauses on
    an ``unknown_execution`` refusal that a concurrent settlement may already have made stale)."""
    import asyncio
    return await asyncio.to_thread(_any_unknown, authority, ref)


async def settle_unattended_unknown(authority, ref) -> bool:
    """An ``unknown`` head (a turn lost across a restart, or fenced in this owner, e.g. a lost managed
    worker): settle the self-settling ones through the owner's resolution. True when any settled (here
    or by a concurrent caller), so the drain re-reads its FIFO instead of pausing; a Desktop/TUI/API
    turn's ``unknown`` row still pauses it.

    A chat message settles with ``owner_settle``: exactly one caller wins the transition (a concurrent
    recovery, drain or redelivered message gets ``stale_generation``), and only the winner tells the
    chat: the turn was stopped, may have partly run and is not run again; the chat is not paused
    (#164405, #166028)."""
    import asyncio

    from gateway.session_persistence import authority_persistence
    from persistence.core.errors import AuthorityRefusal
    store = authority_persistence(authority)
    rows = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id)
    settled = False
    for row, notice in _self_settling_unknown(rows):
        chat = not _untold(row)
        try:
            # The single notice is scheduled from the shielded commit callback, with the committed
            # record, so cancelling this caller can never leave a settled turn with no notice.
            resolved = await authority.resolve_unknown_as_owner(
                ref, row['admission_id'], row['generation'], notice=notice, owner_settle=chat,
                on_commit=partial(_notify_committed, authority, ref, row, notice) if chat else None)
        except AuthorityRefusal as exc:
            if chat and exc.reason == 'stale_generation':
                settled = True  # another caller won this exact transition and owns its notice
                continue
            logger.warning('Lost admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        if row.get('principal_id') == CRON_PRINCIPAL_ID:
            await asyncio.to_thread(_end_cron_run_session, store, row['target_session_id'], resolved.outcome)
        settled = True
    return settled
