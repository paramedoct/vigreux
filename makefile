SHELL := /bin/bash
.SHELLFLAGS := -eu -c
.ONESHELL:
.DEFAULT_GOAL := all

ROOT_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))

override app_dir := /usr/local/lib/vigreux
venv_dir := $(app_dir)/venv
service := vigreux.service
unit_dir := /etc/systemd/system
unit_path := $(unit_dir)/$(service)
slice := system-vigreux.slice
ollama_dropin := $(unit_dir)/ollama.service.d/90-vigreux-slice.conf
command_path := /usr/local/bin/vigreux
journal_conf := 90-vigreux-volatile.conf
journal_path := /etc/systemd/journald.conf.d/$(journal_conf)

.PHONY: all clean

all:
	@if [ "$$(id -u)" -ne 0 ]; then
		exec sudo -- make --no-print-directory -C "$(ROOT_DIR)" all
	fi
	build_dir=$$(mktemp -d)
	trap 'rm -rf -- "$$build_dir"' EXIT
	cp -R -- "$(ROOT_DIR)/pyproject.toml" "$(ROOT_DIR)/README.md" "$(ROOT_DIR)/src" "$$build_dir/"
	python3 -m venv "$(venv_dir)"
	"$(venv_dir)/bin/python" -m pip install \
		--disable-pip-version-check --force-reinstall "$$build_dir"
	printf '%s\n' \
		'#!/bin/sh' \
		'exec "$(venv_dir)/bin/python" -B -m commands "$$@"' \
		> "$$build_dir/vigreux"
	install -D -m 0755 -- "$$build_dir/vigreux" "$(command_path)"
	install -D -m 0644 -- "$(ROOT_DIR)/systemd/$(service)" "$(unit_path)"
	# CPUQuota is relative to one CPU. Share half the host across both services.
	cpus=$$(getconf _NPROCESSORS_ONLN)
	printf '%s\n' \
		'[Unit]' \
		'Description=Shared CPU budget for vigreux and Ollama' \
		'StopWhenUnneeded=yes' \
		'' \
		'[Slice]' \
		"CPUQuota=$$((cpus * 50))%" \
		'CPUQuotaPeriodSec=20ms' \
		> "$$build_dir/$(slice)"
	printf '[Service]\nSlice=%s\n' "$(slice)" > "$$build_dir/ollama.conf"
	install -D -m 0644 -- "$$build_dir/$(slice)" "$(unit_dir)/$(slice)"
	install -D -m 0644 -- "$$build_dir/ollama.conf" "$(ollama_dropin)"
	systemctl daemon-reload
	printf '%s\n' \
		'[Journal]' \
		'Storage=volatile' \
		'RuntimeMaxUse=64M' \
		> "$$build_dir/$(journal_conf)"
	if ! cmp -s -- "$$build_dir/$(journal_conf)" "$(journal_path)"; then
		install -D -m 0644 -- "$$build_dir/$(journal_conf)" "$(journal_path)"
		systemctl restart systemd-journald.service
	fi
	systemctl enable $(service)
	# A running Ollama only needs a restart when moving into the slice.
	if systemctl is-active --quiet ollama.service && \
		[[ $$(systemctl show --value -p ControlGroup ollama.service) != */$(slice)/ollama.service ]]; then
		systemctl restart ollama.service $(service)
	else
		systemctl restart $(service)
	fi

clean:
	@if [ "$$(id -u)" -ne 0 ]; then
		exec sudo -- make --no-print-directory -C "$(ROOT_DIR)" clean
	fi
	if [ -e "$(unit_path)" ]; then
		systemctl disable --now $(service)
	fi
	rm -f -- "$(unit_path)" "$(command_path)"
	rm -rf -- "$(app_dir)"
	if [ -e "$(ollama_dropin)" ]; then
		rm -f -- "$(ollama_dropin)"
		systemctl daemon-reload
		if systemctl is-active --quiet ollama.service; then
			systemctl try-restart ollama.service
		fi
	fi
	rm -f -- "$(unit_dir)/$(slice)"
	systemctl daemon-reload
