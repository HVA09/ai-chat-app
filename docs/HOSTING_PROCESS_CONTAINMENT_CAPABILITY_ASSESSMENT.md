# Hosting containment capability assessment (repository evidence only)

Status: static repository inspection on 2026-11-30. This is not a live Render inspection and does not establish the capabilities of the deployed host.

## Evidence

The repository's root `render.yaml` describes the backend as a Render Docker web service on the free plan. It also documents that free services have ephemeral local filesystems and that persistent files must use configured object storage.

The backend image (`ai-backend/Dockerfile`) currently:

- uses a Debian Trixie slim runtime image;
- installs `libpq5` as its runtime OS package;
- creates and runs as the unprivileged `appuser`;
- does not install a cgroup management utility or a dedicated sandbox/controller;
- does not declare cgroup mounts, delegation, privileged mode, or a per-job container runtime.

The Dockerfile alone cannot prove whether the Render host exposes delegated cgroup v2 controls. Absence of a userspace utility is not proof that kernel interfaces are unavailable; conversely, running on Linux is not proof that a service can create/manage child cgroups.

The root Blueprint is a repository deployment description, not authoritative evidence of the current live service configuration. No live service settings were read or changed as part of this assessment.

## Result

**cgroup-based process-tree containment is unverified and must be treated as unavailable for design acceptance until a controlled capability probe proves otherwise.**

Do not implement a release protocol that assumes cgroup delegation, and do not enable parser workers on the basis of this repository inspection.

## Safe next experiment

Use a disposable, non-production Linux environment under our control to validate the proposed controller independently of Render:

1. Confirm cgroup v2 is mounted and delegated to the service identity.
2. Create a uniquely named child cgroup without elevated privileges.
3. Move a test process into it before it opens a fixture source.
4. Start a deliberate descendant and verify it remains inside the same cgroup.
5. Terminate the cgroup using the supported kernel interface and verify `cgroup.events` reports `populated 0`.
6. Repeat after controller death, process crash, permission loss, and host reboot.
7. Record the host/boot/cgroup identity and ensure any uncertain result leaves the durable source hold unreleased.

Only after that proof should we decide whether the target hosting environment supports the same contract. A local proof-of-concept does not certify Render.

## Explicit restrictions

No live Render inspection or mutation, no deployment, no environment changes, no hosted migrations, and no worker, dispatcher, scheduler, reconciler, parser, or cleanup runtime activation.
