# PDF_Dataset_v3 Dolphin-v2 parsing

This directory contains the isolated, resumable parser for the 166-document
`PDF_Dataset_v3` corpus. It deliberately does not consume any v2 parser output,
old run state, topic labels, or manually recorded document relationships.

GPU jobs are charged to `hk-project-p0021977`; storage remains in the existing
`hk-project-p0025545` project path. B200 nodes are aarch64, so parsing runs in
the NVIDIA PyTorch 25.11 ARM container. The smoke job installs the pinned
Python dependencies into its ignored run directory; production jobs reuse
that ARM-native runtime instead of either x86 host venv. `accelerate` is
installed without dependency resolution so it cannot replace the container's
CUDA-matched PyTorch.

## Fixed locations

- Input: `datasets/PDF_Dataset_v3/`
- Model: `parsing/experiments/dolphin_v2_pilot/models/Dolphin-v2/`
- Vendor code: `parsing/experiments/dolphin_v2_pilot/vendor/Dolphin/`
- Production run: `parsing/runs/pdf_dataset_v3_dolphin_v2_20261204/`
- Smoke run: `parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/`

Generated data and run directories are ignored by Git. Existing datasets and
historical experiments are never overwritten or deleted.

## Workflow

1. Copy only `pdfs/` and the four requested metadata files with
   `migrate_from_drive.sh`.
2. Build a sanitized parsing manifest and verify every PDF SHA-256/page count:

   ```bash
   parsing/.venv_docparse/bin/python parsing/v3_dolphin/prepare_manifest.py
   ```

3. Submit the smoke test:

   ```bash
   sbatch parsing/v3_dolphin/smoke.sbatch
   ```

4. The smoke job installs/checks the ARM runtime, parses three pages, and
   validates its output. Only after it succeeds, submit the full array:

   ```bash
   SMOKE_JOB_ID=<job-id> bash parsing/v3_dolphin/submit_full.sh
   ```

   `submit_full.sh` requires the successful smoke job ID and adds an
   `afterok` dependency, preventing a failed environment probe from launching
   the production array.

5. Query status or print failed array indices for retry:

   ```bash
   EvidenceNet/.venv_qwen/bin/python parsing/v3_dolphin/status.py
   EvidenceNet/.venv_qwen/bin/python parsing/v3_dolphin/status.py --retry-array
   ```

Successful pages are skipped only when their page checkpoint matches the
current run metadata, source SHA-256, parser configuration, model fingerprint,
and expected output files. This provides in-run resume without accepting any
historical cache.

The association has `MaxSubmit=100`, so `submit_full.sh` submits array indices
0–82 and schedules a small dependent dispatcher that submits 83–165 after the
first half leaves the queue. Both halves use at most eight concurrent B200
tasks; the exact GPU identity is recorded for every completed page.
