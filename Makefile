.PHONY: build run

build:
	docker compose build --no-cache

run:
	docker compose down
	docker compose up -d
