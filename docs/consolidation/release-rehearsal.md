# Release rehearsal

A complete run of the release steps on 2026-12-28, from a fresh clone and without publishing anything. The images went to
local storage and to a registry on the same machine. The machine runs Fedora with Podman; GitHub uses Ubuntu with Docker.

| Step | Result |
| --- | --- |
| `mise run setup` and `mise run build` in a fresh clone | Wheel of 382 kB and sdist of 313 kB, both with the dashboard; the checksums match |
| Install the wheel and the sdist, each into an empty environment | `init`, `scan` with a project pack and with `community`, SARIF output, `fix` and `fix --apply` work |
| `serve` and `worker` from both installed packages | A queued scan succeeds; the dashboard and deep links load; an unknown API path or file gives 404, no token gives 401, an unknown host gives 400 |
| Build the platform image from the released wheel, with SBOM and provenance | Passes; the scan finds no high or critical vulnerability with a fix |
| Start `deploy/docker-compose.yml` with that image and PostgreSQL | All three services run; loading the workspace and scanning work |
| `scripts/publish_image.sh` against a local registry | The digest, SBOM and provenance stay the same; a pre-release does not move `latest` |
| Build the Airflow 3.3.0 image and load DAGs in it | 223 shipped DAG files and 150 files changed by `fix --apply` load |
| Scan the Airflow 3.3.0 image | **Fails: 81 high or critical vulnerabilities with a fix** |

## The Airflow image

The packages in the Airflow 3.3.0 image are pinned and have aged. Some of the findings are in Airflow 3.3.0 itself or need a
newer Airflow. In the former release workflow this result stopped the publication to PyPI as well.

A release could not use the image it built, because the package contains the digest of an image that is already published.
The image now has its own workflow with the same tests and the same scan. A release checks that the pinned image was
reviewed for it ([release steps](../release.md#airflow-runtime-image)).

The published image that `scan --runtime` uses is older: the same scan finds 179, and 90 of them are in Debian packages. The
container runs without network, read-only, without capabilities and as a normal user
([security model](../security.md#runtime-analysis)). An image with a newer Airflow is the way to remove the findings.

## Not covered

- The workflows on GitHub, the publication to GHCR and PyPI, and the attestation of the Python packages.
- The MariaDB mirror chosen for this machine did not answer. The image was built with the package server of MariaDB instead.
- SELinux blocks the mounts of the runtime container under Podman. The DAG loading ran with SELinux labels turned off.
