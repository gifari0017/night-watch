import json
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.schemas import InvalidDelivery, validate
from app.sessions import Sessions

app = FastAPI(title="Night Watch")
sessions = Sessions()


@app.get("/health")
async def health():
    return {"status": "ok"}


def invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


@app.post("/decide")
async def decide(request: Request):
    try:
        event = json.loads(
            await request.body(), parse_constant=invalid_constant
        )
    except (ValueError, RecursionError):
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    try:
        validate(event)
    except InvalidDelivery as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    status, body = await sessions.accept(event)
    return JSONResponse(body, status_code=status)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8000")), workers=1)
