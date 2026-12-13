COMPOSE ?= docker compose

-include .env

LOCAL_DB ?= 1
LOCAL_OLLAMA ?= 1
LOCAL_BACKEND ?= 1

PROFILES :=

ifeq ($(LOCAL_BACKEND),1)
PROFILES += --profile local-backend --profile local-db --profile local-ollama
endif

ifeq ($(LOCAL_DB),1)
PROFILES += --profile local-db
endif

ifeq ($(LOCAL_OLLAMA),1)
PROFILES += --profile local-ollama
endif

DATA_DIR := $(MEMORY_DATA_DIR)
INGEST_DIR := $(MEMORY_INGEST_DIR)
OBSIDIAN_DIR := $(MEMORY_OBSIDIAN_DIR)
DEFAULTS_DIR := $(CURDIR)/defaults
MEMORY_NETWORK ?= $(if $(MEMORY_NETWORK_NAME),$(MEMORY_NETWORK_NAME),memory-internal)
KOPIA_IGNORE_FILE := $(CURDIR)/kopia/appdata.kopiaignore
KOPIA_SOURCE_ROOT ?= $(abspath $(DATA_DIR)/..)
KOPIA_IGNORE_TARGET := $(KOPIA_SOURCE_ROOT)/.kopiaignore

.PHONY: init up down logs ps rebuild

init:
	@test -n "$(DATA_DIR)" || { echo "Set MEMORY_DATA_DIR in .env"; exit 1; }
	@test -n "$(INGEST_DIR)" || { echo "Set MEMORY_INGEST_DIR in .env"; exit 1; }
	@test -n "$(OBSIDIAN_DIR)" || { echo "Set MEMORY_OBSIDIAN_DIR in .env"; exit 1; }
	@docker network inspect "$(MEMORY_NETWORK)" >/dev/null 2>&1 || docker network create "$(MEMORY_NETWORK)" >/dev/null
	@DATA_DIR="$(DATA_DIR)" \
		INGEST_DIR="$(INGEST_DIR)" \
		OBSIDIAN_DIR="$(OBSIDIAN_DIR)" \
		DEFAULTS_DIR="$(DEFAULTS_DIR)" \
		KOPIA_IGNORE_FILE="$(KOPIA_IGNORE_FILE)" \
		KOPIA_SOURCE_ROOT="$(KOPIA_SOURCE_ROOT)" \
		SYNC_KOPIA_IGNORE=1 \
		sh "$(CURDIR)/scripts/sync-runtime-defaults.sh"

up: init
	$(COMPOSE) $(PROFILES) up -d --build

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=200

ps:
	$(COMPOSE) ps

rebuild:
	$(COMPOSE) $(PROFILES) build --no-cache
