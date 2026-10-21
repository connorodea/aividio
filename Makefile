.PHONY: help install dev up down test lint format clean

help:
	@echo "Video Studio development commands:"
	@echo "  make install    Install dependencies"
	@echo "  make dev        Start API with hot reload"
	@echo "  make worker     Start Celery worker"
	@echo "  make beat       Start Celery beat scheduler"
	@echo "  make up         Start all services (Docker Compose)"
	@echo "  make down       Stop all services"
	@echo "  make test       Run test suite"
	@echo "  make lint       Check code with ruff"
	@echo "  make format     Format code with black and isort"
	@echo "  make clean      Remove temp files and caches"
	@echo "  make db-init    Initialize database schema"

install:
	pip install -r requirements.txt

dev:
	python -m uvicorn src.video_studio.main:app --reload --host 0.0.0.0 --port 8080

worker:
	celery -A src.video_studio.tasks celery_app worker --loglevel=info

beat:
	celery -A src.video_studio.tasks celery_app beat --loglevel=info

up:
	docker compose up --build

down:
	docker compose down

test:
	pytest tests/ -v --cov=src/video_studio

lint:
	ruff check src/ tests/

format:
	black src/ tests/
	isort src/ tests/

clean:
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -type d -name .pytest_cache -exec rm -rf {} +
	find . -type d -name .ruff_cache -exec rm -rf {} +
	rm -rf htmlcov/ .coverage

db-init:
	python -c "from src.video_studio.database import init_db; init_db(); print('Database initialized')"

db-reset:
	python -c "from src.video_studio.database import engine, Base; Base.metadata.drop_all(bind=engine); init_db(); print('Database reset')"
