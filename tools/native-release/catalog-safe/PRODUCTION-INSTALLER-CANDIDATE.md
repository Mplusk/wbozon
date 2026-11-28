# Review candidate: inert catalog artifacts

`production_installer.py` is unreviewed candidate code and has not been run on
the server. It does not run `systemctl`, start services, reload systemd, publish
content or call providers. Its five fixed destinations are the token and digest
inside `/etc/3dprinta-model-catalog`, the trigger under `/usr/local/libexec`,
and the refresh service and timer in `/etc/systemd/system`. It creates the new
root-owned credential directory with mode 0755; the existing
`/etc/3dprinta-portal` is not used. The token is 0600 and its SHA-256 is 0644.

The candidate takes the existing root-owned `deploy.lock` nonblockingly,
refuses a pending release, any prior installer journal, existing destinations,
matching runtime/vendor unit files or enablement links. It creates an exclusive
root-only metadata journal before changes; it contains fixed paths and template
hashes, never a token or token digest. Each file is written to an exclusive
staging inode, fsynced and published by no-overwrite hard link; directories are
fsynced. A failed or interrupted operation intentionally leaves journal/files
for manual state reconciliation. It cannot atomically publish all five files
as one transaction and must not be retried blindly.

This path-based preflight cannot prove whether systemd already has an active or
transient copy loaded, whether the old direct-vault catalogue worker is active,
or whether another privileged process will issue a competing systemd operation.
Those conditions and the release/restore controller's exact compatibility must
be verified independently while the release boundary remains controlled. A
successful artifact copy does not constitute permission to enable the timer.
File preflight additionally refuses the marketplace cutover hold, legacy
catalogue unit names, per-unit and type-wide drop-ins, and known systemd
system.control, transient, generator and vendor search directories. Unknown
global drop-ins are deliberately refused rather than assumed safe. These file
checks are not an effective systemd state check and cannot freeze independent
privileged systemd operations.
The same preflight follows bounded symlink chains for arbitrary aliases and
dependency names, refusing references to either new or legacy unit; cyclic or
ambiguous paths fail closed. The deployment lock inode and permissions are
checked both before and after the nonblocking flock.
After independent review, green isolated tests, and verified portal release, a
separate explicitly reviewed activation step must inspect the actual unit state,
credential access and rollback path, then reload/enable only the intended timer
and verify health of the portal and other projects. If state is ambiguous, stop
and reconcile before taking any further action.

The production CLI has no configurable destination: it requires root, a
root-owned non-writable source path, and exactly `--install-inert`. Do not invoke
it during development. `PRODUCTION_GATES_IMPLEMENTED` is deliberately false, so
the production entry refuses to execute while release/provenance and effective
systemd checks remain unimplemented. Source ownership alone is not provenance: before any
future invocation, independently verify the exact approved commit and SHA-256
of the installer and templates, use the fixed `/usr/bin/python3 -I -B` with a
cleaned environment, and verify the exact active portal release/controller.
The candidate does not itself enforce those release or provenance checks; this
is a blocker to production use, not an implicit approval. The redirected
`install_fixture()` path accepts only a
private, marked `/tmp/cf-catalog-prod-test-*` directory and explicit disposable
GitHub runner flags; those flags themselves do not prove the host is disposable.
