DEFAULT_SOURCE = '''from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()


@app.get("/health-check")
def health_check():
    return JSONResponse(content={"status": "healthy"}, status_code=200)


@app.get("/api/data")
def get_data():
    return {
        "message": "Hello from version 1",
        "version": "1.0",
        "environment": "blue",
    }
'''