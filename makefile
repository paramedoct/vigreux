SHELL := /bin/bash
.SHELLFLAGS := -eu -c
.ONESHELL:
.DEFAULT_GOAL := all

ROOT_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))

override app_dir := /usr/local/lib/vigreux
venv_dir := $(app_dir)/venv
service := vigreux.service
unit_path := /etc/systemd/system/$(service)
command_path := /usr/local/bin/vigreux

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
	systemctl daemon-reload
	systemctl enable $(service)
	systemctl restart $(service)

clean:
	@if [ "$$(id -u)" -ne 0 ]; then
		exec sudo -- make --no-print-directory -C "$(ROOT_DIR)" clean
	fi
	if [ -e "$(unit_path)" ]; then
		systemctl disable --now $(service)
	fi
	rm -f -- "$(unit_path)" "$(command_path)"
	rm -rf -- "$(app_dir)"
	systemctl daemon-reload

# Opt in separately because this changes logging for the entire host.
.PHONY: volatile-journal
volatile-journal:
	@if [ "$$(id -u)" -ne 0 ]; then
		exec sudo -- make --no-print-directory -C "$(ROOT_DIR)" volatile-journal
	fi
	install -D -m 0644 -- "$(ROOT_DIR)/systemd/90-vigreux-volatile.conf" \
		/etc/systemd/journald.conf.d/90-vigreux-volatile.conf
	systemctl restart systemd-journald.service
