#!/bin/bash
#SBATCH --job-name=v3-b200-probe
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=2
#SBATCH --mem=4G
#SBATCH --time=00:10:00
#SBATCH --output=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/logs/b200-probe-%j.out
#SBATCH --error=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/logs/b200-probe-%j.err

set -u
echo "architecture=$(uname -m)"
echo "path=${PATH}"
command -v python || true
command -v python3 || true
python3 --version 2>&1 || true
command -v apptainer || true
apptainer --version 2>&1 || true
command -v enroot || true
enroot version 2>&1 || true
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

module purge
module use /software/easybuild/aarch64/modules/all
echo "aarch64_python_modules:"
module -t avail Python/ 2>&1 || true
echo "aarch64_pytorch_modules:"
module -t avail PyTorch/ 2>&1 || true

echo "cached_enroot_images:"
enroot list 2>&1 || true
echo "cached_apptainer_images:"
find /software /scratch -maxdepth 4 -type f -name '*.sif' -print 2>/dev/null | head -100
