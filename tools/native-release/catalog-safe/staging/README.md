# Disposable systemd staging — prototype, not an installer

This fixture has **not been reviewed or run**. Run only after independent review
on a disposable GitHub-hosted Linux VM. It must never run on a shared host or
production server. The environment flags are safeguards, not proof of isolation.

The first phase copies the real catalog fetch/helper/atomic modules into a
private temporary directory, substitutes a synthetic provider module that blocks,
and starts an unrelated uniquely named runtime systemd unit. It checks that
the actual helper is killed when its actual parent service is stopped and that
the service's InvocationID changes on a fresh start. It uses a fake provider,
not HTTPS, and does not exercise the real portal, timer, credentials, vault,
restore controller or the network isolation required for the final E2E test.
Because KillMode=mixed can itself kill the helper, this test does not isolate or
prove the PR_SET_PDEATHSIG mechanism.

The fixture deliberately leaves the temporary directory and runtime unit in
place if it cannot prove unit ownership, stop it, and verify an empty cgroup.
`daemon-reload` is appropriate only on the disposable runner. Do not weaken
these checks or run this script on a persistent/shared runner.

`mock_https_provider.py` is an unreviewed building block for a second phase.
It expects synthetic certificate material and a mode file in a private
root-owned directory and refuses to start in PID 1's network namespace. A full
harness must still enforce loopback-only networking and no external egress,
generate a synthetic CA and certificate with both provider DNS names, bind a
synthetic hosts file and CA bundle only into fixture units, construct an
isolated vault and real portal, exercise the timer and restore, and clean up
only verified owned resources. Namespace separation and environment flags do
not prove that a runner is disposable. This provider is not executed or reviewed.

`run_mock_https_fixture.py` is an unreviewed standalone experiment for the mock
only. It creates a private synthetic CA and a loopback-only network namespace;
it does not exercise portal code or provider DNS from that code. Do not add it
to CI until namespace identity, no-egress checks and fail-closed cleanup have
been independently reviewed. It has not been run.

`run_portal_e2e_fixture.py` is another **unrun, unreviewed synthetic prototype**.
It builds the service and all executable fixtures from `git archive` of the
exact `GITHUB_SHA` into a root-owned checkout; do not invoke the script itself
from a runner-writable checkout under sudo. A future reviewed CI must feed its
exact committed contents directly from `git show "$GITHUB_SHA:<path>"` to an
isolated Python process or use an equivalently verified root-owned copy. The
mock provider is loopback-only with a synthetic CA and per-unit host/CA binds.
The actual portal, timer trigger, vault and HTML are exercised only with
synthetic keys and a synthetic, deliberately short-lived session. The real
`restore_controller.recover`, `restore_files.snapshot/rollback`, systemd stop
and portal cgroup-empty check are exercised, but the Transaction/Host facade,
gate lock and nft admission barrier are synthetic stubs. The harness does not
prove production release provenance, real restore admission, real provider
behavior or an in-flight-helper/controller combination. Unit and network
cleanup is fail-closed; state, synthetic credentials and other fixture files
are deliberately left for disposal of the disposable runner. Do not run it on
the production server or on any persistent/shared host.
