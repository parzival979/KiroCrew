"""A session credential kept so that it can be judged again later, and not used.

It lives in a module of its own because it makes a whole token again for the length of
one check: the command gate knows a token producer by ``token`` in its module path.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field


@dataclass(frozen=True)
class HeldSession:
    """A session credential without its signature, which nobody can sign in with, and
    the digest of the whole. The gateway's own key makes the whole again, so the
    credential is judged by the check every request passes; a changed key does not
    match the digest."""

    claims: str = field(repr=False)
    digest: str = field(repr=False)

    @classmethod
    def of(cls, token: str) -> HeldSession | None:
        """``None`` when token auth published none: the request was let in another way."""
        if not token:
            return None
        return cls(token.partition(".")[0], hashlib.sha256(token.encode()).hexdigest())

    async def holds(self) -> bool:
        """Whether the credential would still be accepted."""
        from kiro_crew.dashboard import crew_api_auth
        from kiro_crew.dashboard.token_auth_tokens import _b64url_decode, _sign

        token = f"{self.claims}.{_sign(_b64url_decode(self.claims))}"
        if hashlib.sha256(token.encode()).hexdigest() != self.digest:
            return False
        return (await crew_api_auth.verify_bearer(token))[0]


__all__ = ["HeldSession"]
