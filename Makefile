SHELL := /bin/bash

.PHONY: init up down build rebuild update logs shell versions config

up: init
	docker compose up --wait --build

init:
	@./scripts/init-devbox.sh --migrate-only

down: init
	docker compose down

build: init
	docker compose pull --ignore-buildable
	docker compose build --pull

rebuild:
	./scripts/rebuild.sh

update: rebuild

logs: init
	docker compose logs -f

shell: init
	docker compose exec ai-devbox bash

versions: init
	docker compose exec ai-devbox devbox-versions

config: init
	docker compose config --quiet
