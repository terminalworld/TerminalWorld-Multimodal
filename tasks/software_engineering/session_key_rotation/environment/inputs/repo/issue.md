# Rotating session signing keys

Production rotates its signing key while active sessions may still carry a
signature from any configured historical key. Verification must try the
primary key followed by every fallback. Creation must remain primary-only.
Invalid framing and tampering must continue to raise `BadSignature`.
