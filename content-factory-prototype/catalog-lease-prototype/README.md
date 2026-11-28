# Synthetic catalog lease experiment

This is test-only code. It is not connected to the site, n8n or the actual
credential vault. Successful unit tests do not authorize deployment.

The synthetic database uses generations to prevent an old cache reappearing
after A→B→A or a key removal. The actual vault and cache still need a common
fence, a fresh vault-version check protected by that fence, safe rollback and
restore handling, file ownership/permissions and integrity checks. A stale
writer can otherwise reactivate an old generation. The `secret` passed to the
prototype is not bound to a real vault version; passing the wrong value or
partial/encoded echoes can bypass its synthetic filtering. No guarantee of
secret redaction or runtime deadline follows from these tests.
