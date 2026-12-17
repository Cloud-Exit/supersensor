# nvidia-gpu-sensors

This directory contains a modified copy of Philip Langdale's
[nvidia-gpu-sensors](https://github.com/philipl/nvidia-gpu-sensors/tree/54b39ac1fa669401bf5a65270ab776310abe4026)
under the included MIT license.

The Linux changes match full RM GPU IDs to device minors, register the
correct descriptors, isolate setup failures and add `--mapping` on stderr.
Table labels are Linux minors. Bare queries keep RM probe order and fail
with empty stdout if setup is incomplete. See the SuperSensor README for
installation and release build instructions.

The release bundles a static musl build per architecture. The corresponding
musl notices are distributed with the binaries.
