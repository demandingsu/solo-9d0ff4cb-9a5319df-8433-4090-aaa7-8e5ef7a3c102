.PHONY: install run test compose-up compose-down logs clean

install:
	python3 -m pip install -r requirements.txt

run:
	python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

test:
	python3 tests/e2e_check.py

test-against-compose:
	BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_check.py

seed:
	python3 scripts/seed_demo.py

compose-up:
	docker compose up --build

compose-down:
	docker compose down -v

logs:
	docker compose logs -f card-return

clean:
	rm -rf data __pycache__ app/__pycache__ tests/__pycache__
