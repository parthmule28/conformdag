#!/usr/bin/env bash
# publish_image.sh <OCI archive> <repository> <release tag> [--latest]
# Push an image that is already built, with its SBOM and provenance, without changing its digest.
# With --latest, a full release such as v1.2.3 moves the tag "latest" too. A pre-release never does.
set -euo pipefail

archive=$1 repository=$2 release=$3 latest=${4:-}
tags=("$release")
if [[ "$latest" == --latest && "$release" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  tags+=(latest)
fi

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
