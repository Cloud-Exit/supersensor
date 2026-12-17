# supersensor — live terminal monitor (primary)  |  GPU stress test (secondary)

PREFIX   ?= /usr/local
BINDIR   ?= $(PREFIX)/bin

# Release archives include the helper. Git checkouts compile the vendored source.
GPU_SENSORS ?= auto
GPU_SENSORS_SRC ?=
INSTALL_ARGS = --bindir "$(DESTDIR)$(BINDIR)" --source "$(GPU_SENSORS_SRC)"

# GPU stress-test (Docker) settings.
IMAGE    ?= gpu-stress
TIMEOUT  ?= 300
GPUS     ?= all
ARGS     ?=

.PHONY: monitor install install-gpu-sensors uninstall test \
        build run monitor-docker clean

# ===== supersensor (primary): live GPU + CPU + coolant monitor =============
# Runs on the HOST (pure stdlib, no container). Every source degrades to n/a if
# unsupported. GPU cards from NVIDIA and AMD are autodetected. sudo unlocks CPU
# package power (turbostat/RAPL) and NVIDIA memory temps (nvidia-gpu-sensors);
# everything else works without it.
monitor:
	sudo python3 supersensor.py $(ARGS)

# Fixture checks for the AMD / NVIDIA-sysfs readers. Builds a fake sysfs tree, so
# an AMD card (R9700 included) is exercised even on an NVIDIA-only host.
test:
	python3 -m unittest test_install test_gpu_mapping
	python3 test_amd.py

# Install as the `supersensor` command in $(BINDIR).
install:
	python3 install.py $(INSTALL_ARGS) --gpu-sensors "$(GPU_SENSORS)"

# Force the helper even on a staging host without an NVIDIA GPU.
install-gpu-sensors:
	python3 install.py $(INSTALL_ARGS) --helper-only

uninstall:
	sudo rm -f $(DESTDIR)$(BINDIR)/supersensor

# ===== GPU stress test (secondary): Dockerized torch matmul burn-in ========
build:
	docker build -t $(IMAGE) .

run:
	docker run --rm -i --gpus $(GPUS) --ipc=host $(IMAGE) --timeout $(TIMEOUT) $(ARGS)

# Optional: run the monitor inside the image (GPU + hwmon only, no turbostat).
monitor-docker:
	docker run --rm -it --gpus $(GPUS) -v /sys:/sys:ro \
		--entrypoint python $(IMAGE) supersensor.py $(ARGS)

clean:
	docker rmi $(IMAGE)
