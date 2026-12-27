class RingError(Exception):
    """Base error."""


class NoBaseStationError(RingError):
    """The location has no Ring Alarm base station."""


class AuthError(RingError):
    """Invalid credentials or refresh token."""


class Requires2FA(AuthError):
    """Account needs a 2FA code; retry fetch_token with otp."""
