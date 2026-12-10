# Prompt-speed lane kit (scratch, not for main)

ptxemu.py: a small PTX interpreter for checking std.gpu PTX kernels without a GPU (ldmatrix, mma.sync m16n8k8/k16).
test_*.py: how the earlier lanes drove it. *-notes.md: what each earlier lane did (2026-12-09). Install ptxas from the
CUDA toolkit (apt nvidia-cuda-toolkit or the NVIDIA redist tarball) to assemble generated PTX for sm_86 and sm_75.
