# Security policy

## Supported versions

Only the latest [release](https://github.com/yukinmax/motu-bridge/releases) is supported. Security fixes ship in a new release, and the `latest` image tag follows it.

## Reporting a vulnerability

Please report vulnerabilities privately through [GitHub private vulnerability reporting](https://github.com/yukinmax/motu-bridge/security/advisories/new), not in public issues or pull requests.

A useful report has:

- The version or image digest it applies to
- What the problem is and what an attacker could do with it
- Steps to reproduce it, or a proof of concept
- Anything about the setup that matters, such as how the API is exposed

motu-bridge is maintained by one person. The aim is to acknowledge a report within a week and to agree on a fix and its disclosure with you in the advisory.

## Scope

In scope are the bridge code in this repository and the image published at `ghcr.io/yukinmax/motu-bridge`, including its dependencies and base image.

The firmware of the MOTU interface and the SKAARHOJ panel is out of scope. Report problems in it to MOTU or SKAARHOJ.

motu-bridge is built for a trusted local network. The REST API has no authentication, so bind it to one address with `MOTU_BRIDGE_API_HOST` and publish its port only where it is needed. By default the API listens on localhost (`127.0.0.1`), while the Docker image listens on all interfaces (`0.0.0.0`).

## Verifying images

Release images are built by the release workflow with build provenance and an SBOM. The notes of each release list the image digest and the command that verifies it:

```sh
gh attestation verify oci://ghcr.io/yukinmax/motu-bridge:<version> --owner yukinmax
```

To verify the signed SBOM of the image instead, add the SPDX predicate type:

```sh
gh attestation verify oci://ghcr.io/yukinmax/motu-bridge:<version> --owner yukinmax --predicate-type https://spdx.dev/Document/v2.3
```
