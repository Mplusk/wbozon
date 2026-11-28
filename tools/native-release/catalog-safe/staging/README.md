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
