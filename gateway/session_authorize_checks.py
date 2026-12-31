"""Caller checks shared by ``SessionAuthority.authorize`` and async cold-restore preparation."""
from persistence.core.errors import AuthorityRefusal


def check_authorize_actor(authority, actor, ref, capability):
    """The caller checks ``authorize`` makes before any live publication or cold restore."""
    from gateway.session_authorities import require_serving
    require_serving(authority)
    if actor.profile_id != authority.profile_id or ref.profile_id != authority.profile_id:
        raise AuthorityRefusal('profile_mismatch')
    if capability not in actor.capabilities:
        raise AuthorityRefusal('permission_denied')
