#!/bin/bash
#SBATCH --job-name=v3-dolphin-dispatch
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=cpu
#SBATCH --cpus-per-task=1
#SBATCH --mem=1G
#SBATCH --time=00:10:00
#SBATCH --output=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204/logs/dispatch-%j.out
#SBATCH --error=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204/logs/dispatch-%j.err

set -euo pipefail
PROJECT_ROOT=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
cd "${PROJECT_ROOT}"

# The association allows at most 100 submitted tasks. The first 83-task array
# has completed before this dispatcher runs, so the second 83-task array stays
# below that limit.
sbatch --array="${SECOND_ARRAY:-83-165%8}" parsing/v3_dolphin/full.sbatch
