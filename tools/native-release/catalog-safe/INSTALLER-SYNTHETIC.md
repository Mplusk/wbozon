# Synthetic installer and release sequence

`installer.py` **only** prepares a marked disposable Linux `/tmp` fixture. It
does not write host configuration, invoke systemd, contact providers, access
the vault, or install a production service. All parent directories must exist;
the root must be private, root-owned, and contain a root-owned 0600 marker
`.synthetic-catalog-root` containing `synthetic-catalog-root-v1` plus a newline.
The script requires `GITHUB_ACTIONS=true`, `RUNNER_ENVIRONMENT=github-hosted`,
and `CATALOG_INSTALLER_SYNTHETIC=1`. These flags are not proof that the machine
is disposable; independently confirm it is a GitHub-hosted ephemeral runner.
The fixture must be an immediate child of the literal `/tmp` directory;
`TMPDIR` does not change the allowed location.
The installer generates a random token internally, stores only its SHA-256 in
the companion digest file, and never emits either value. It verifies the exact
template SHA-256 values embedded in source.

The five target paths are fixed relative to the fixture root: the two files in
`etc/3dprinta-model-catalog`, the Python trigger in `usr/local/libexec`, and the service
and timer in `etc/systemd/system`. Files are created via a private O_EXCL staged
inode, fsynced, linked into place without overwriting, and the directory is
fsynced. A partial run or staged leftover prevents another run; it is never
silently cleaned up or treated as complete. Five-file installation is not a
single atomic transaction: until every file is verified, activation is unsafe.

Before any separate production change, independently review the exact portal
release and helper, the installation artifacts and permissions; test fresh,
partial, interrupted, concurrent, and faulted installs on a disposable host;
verify that the unit names and paths do not collide with existing services;
verify controller and restore compatibility, key handling, budget and rollback.
Stage and verify the portal route and root-owned credential pair before enabling
the timer; verify token/digest correspondence without printing either value.
Use an independently reviewed, authenticated and audited release procedure with
owner authorization. Enable only the intended timer after validation, then
verify the actual service state, schedule, isolated provider handling, portal
health and other project health. If activation or health is uncertain, reconcile
the actual state before retrying. This synthetic script supplies none of those
production operations or their required evidence.
