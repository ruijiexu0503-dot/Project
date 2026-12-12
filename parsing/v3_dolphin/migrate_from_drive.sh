#!/bin/bash
set -euo pipefail

PROJECT_ROOT="${PROJECT_ROOT:-/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project}"
RCLONE_CONFIG="${RCLONE_CONFIG:?Set RCLONE_CONFIG to the authorized rclone config file}"
REMOTE="${RCLONE_REMOTE:-gdrive_v3}"
SOURCE="${REMOTE}:ColabProjects/PDF_Dataset_v3"
DESTINATION="${PROJECT_ROOT}/datasets/PDF_Dataset_v3"

mkdir -p "${DESTINATION}/pdfs"

# Copy the allowed PDF tree and requested audit artifacts explicitly. Do not
# copy the dataset root recursively: excluded folders and v2 data must never be
# staged by this workflow.
rclone --config "${RCLONE_CONFIG}" copy "${SOURCE}/pdfs" "${DESTINATION}/pdfs" \
  --create-empty-src-dirs --checksum --transfers 8 --checkers 16 --progress

for name in \
  source_manifest.jsonl \
  source_manifest_downloaded.jsonl \
  corpus_inventory.csv \
  corpus_quality_report.md
do
  rclone --config "${RCLONE_CONFIG}" copyto "${SOURCE}/${name}" "${DESTINATION}/${name}" \
    --checksum --progress
done

rclone --config "${RCLONE_CONFIG}" check "${SOURCE}/pdfs" "${DESTINATION}/pdfs" \
  --one-way --download --combined "${DESTINATION}/rclone_check.txt"

printf 'Migration complete: %s\n' "${DESTINATION}"
