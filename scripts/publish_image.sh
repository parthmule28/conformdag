#!/usr/bin/env bash
# publish_image.sh <OCI archive in this directory> <repository> <tag> [--latest]
# Push an image that is already built, with its SBOM and provenance, without changing its digest.
# With --latest, a full release such as v1.2.3 moves the tag "latest" too. A pre-release never does.
set -euo pipefail

archive=$1 repository=$2 release=$3 latest=${4:-}
tags=("$release")
if [[ "$latest" == --latest && "$release" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  tags+=(latest)
fi

# skopeo 1.14 to 1.22 cannot copy an image with zstd layers that are marked as gzip, as in the official Airflow
# 3.4.1 image, without changing its digest. GitHub's runner has one of those versions, so this pins one that can.
skopeo_image=quay.io/skopeo/stable:v1.25.1@sha256:631d526ea5e168a763adff31971de589544ead80185075fdd23e0bf460ca43f0
credentials=${DOCKER_CONFIG:-$HOME/.docker}/config.json
skopeo() {
  docker run --rm --volume "$PWD:/work:ro" --workdir /work \
    --volume "$credentials:/auth.json:ro" --env REGISTRY_AUTH_FILE=/auth.json "$skopeo_image" "$@"
}

digest=$(skopeo inspect --raw "oci-archive:$archive" | sha256sum | cut -d" " -f1)
for tag in "${tags[@]}"; do
  skopeo copy --all --preserve-digests "oci-archive:$archive" "docker://$repository:$tag"
  published=$(skopeo inspect --raw "docker://$repository:$tag" | sha256sum | cut -d" " -f1)
  if [[ "$published" != "$digest" ]]; then
    echo "$repository:$tag has digest $published, expected $digest" >&2
    exit 1
  fi
  echo "published $repository:$tag@sha256:$digest"
done
