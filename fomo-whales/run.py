import uvicorn

from whale import config
from whale.api import create_app

if __name__ == "__main__":
    print(f"Dashboard: http://{config.HOST}:{config.PORT}")
    uvicorn.run(create_app(), host=config.HOST, port=config.PORT)
