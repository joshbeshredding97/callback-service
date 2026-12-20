.PHONY: install test web run collect backtest
install:
	pip install -r backend/requirements.txt && cd frontend && npm install
test:
	cd backend && python -m pytest -q
web:
	cd frontend && npm run build
run:
	cd backend && python -m sniper.main
collect:
	cd backend && python -m sniper.collect --windows 400
