from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.core.database import Base, engine
from app.api.v1.api import api_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.core.config import find_insecure_production_settings
    problems = find_insecure_production_settings(settings)
    if problems:
        raise RuntimeError("Insecure production configuration: " + "; ".join(problems))

    # Initialize database tables gracefully on startup
    try:
        Base.metadata.create_all(bind=engine)
    except Exception:
        pass
    yield

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan
)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router, prefix=settings.API_V1_STR)


@app.exception_handler(RequestValidationError)
async def readable_validation_error(request: Request, exc: RequestValidationError):
    problems = "; ".join(
        f"{'.'.join(str(p) for p in e.get('loc', [])[1:]) or 'request'}: {e.get('msg')}" for e in exc.errors()
    )
    return JSONResponse(status_code=422, content={"detail": f"Please check what you entered. {problems}"})


@app.exception_handler(Exception)
async def readable_server_error(request: Request, exc: Exception):
    import logging
    import uuid
    reference = uuid.uuid4().hex[:8]
    logging.getLogger(__name__).exception(f"Unhandled error {reference} on {request.method} {request.url.path}")
    # This response bypasses the CORS middleware, so the header is added here;
    # without it the browser shows only "Failed to fetch".
    origin = request.headers.get("origin")
    headers = {}
    if origin and origin in settings.get_cors_origins():
        headers = {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true"}
    return JSONResponse(
        status_code=500,
        headers=headers,
        content={"detail": "Something went wrong inside the app, and the action may not have completed. "
                           f"Check before repeating it. Tell your administrator this code: {reference}."},
    )

@app.get("/health", tags=["System Health"])
def health_check():
    return {
        "status": "healthy",
        "service": "سync Admin API",
        "environment": settings.ENVIRONMENT
    }

@app.get("/", tags=["Root"])
def root():
    return {
        "message": "Welcome to سync Dropshipping & Inventory Synchronization Platform API",
        "docs": "/docs"
    }
