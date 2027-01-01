SHELL := /bin/bash
.SHELLFLAGS := -eu -c
.ONESHELL:

ROOT_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))

override app_dir := /usr/local/lib/vigreux
venv_dir := $(app_dir)/venv
unit_dir := /etc/systemd/system
command_path := /usr/local/bin/vigreux

service := vigreux.service
recovery_socket := vigreux-recovery.socket
recovery_service := vigreux-recovery@.service
slice := system-vigreux.slice
dropin_path := /etc/systemd/system/ollama.service.d/90-vigreux-slice.conf
conf_path := /etc/systemd/journald.conf.d/90-vigreux-volatile.conf

.PHONY: all clean

define require_root
if [ "$$(id -u)" -ne 0 ]; then
	exec sudo -- make --no-print-directory -C "$(ROOT_DIR)" $@
fi
endef

all:
	@$(require_root)
	cd "$(ROOT_DIR)"
	build_dir=$$(mktemp -d)
	trap 'rm -rf -- "$$build_dir"' EXIT
	cp -R pyproject.toml README.md src "$$build_dir/"
	python3 -m venv "$(venv_dir)"
	"$(venv_dir)/bin/python" -m pip install \
		--disable-pip-version-check --force-reinstall "$$build_dir"

	printf '%s\n' '#!/bin/sh' 'exec "$(venv_dir)/bin/python" -B -m commands "$$@"' \
		> "$$build_dir/vigreux"
	install -Dm755 "$$build_dir/vigreux" "$(command_path)"

	cpus=$$(getconf _NPROCESSORS_ONLN)
	printf '%s\n' '[Unit]' \
		'Description=Shared CPU budget for vigreux and Ollama' \
		'StopWhenUnneeded=yes' '' \
		'[Slice]' \
		"CPUQuota=$$((cpus * 50))%" 'CPUQuotaPeriodSec=20ms' > "$$build_dir/$(slice)"
	printf '[Service]\nSlice=%s\n' "$(slice)" > "$$build_dir/ollama.conf"
	install -Dm644 -t "$(unit_dir)" "systemd/$(service)" \
		"systemd/$(recovery_socket)" "systemd/$(recovery_service)" "$$build_dir/$(slice)"
	install -Dm644 "$$build_dir/ollama.conf" "$(dropin_path)"
	systemctl daemon-reload

	printf '[Journal]\nStorage=volatile\nRuntimeMaxUse=64M\n' > "$$build_dir/journald.conf"
	if ! cmp -s "$$build_dir/journald.conf" "$(conf_path)"; then
		install -Dm644 "$$build_dir/journald.conf" "$(conf_path)"
		systemctl restart systemd-journald.service
	fi

	systemctl enable $(service)
	if systemctl is-active --quiet ollama.service && \
		[[ $$(systemctl show --value -p ControlGroup ollama.service) != */$(slice)/ollama.service ]]; then
		systemctl restart ollama.service $(service)
	else
		systemctl restart $(service)
	fi

clean:
	@$(require_root)
	if [ -e "$(unit_dir)/$(service)" ]; then
		systemctl disable --now $(service)
	fi
	if [ -e "$(unit_dir)/$(recovery_socket)" ]; then
		systemctl stop $(recovery_socket)
	fi
	rm -f -- "$(unit_dir)/$(service)" "$(command_path)" \
		"$(unit_dir)/$(recovery_socket)" "$(unit_dir)/$(recovery_service)"
	rm -rf -- "$(app_dir)"

	if [ -e "$(dropin_path)" ]; then
		rm -f -- "$(dropin_path)"
		systemctl daemon-reload
		if systemctl is-active --quiet ollama.service; then
			systemctl try-restart ollama.service
		fi
	fi
	rm -f -- "$(unit_dir)/$(slice)"
	systemctl daemon-reload
