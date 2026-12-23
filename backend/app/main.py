import re
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, Depends, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from sqlalchemy import text

from backend.app.database import engine, get_query_history
from backend.app.schema_service import get_database_schema
from backend.app.sql_validator import validate_sql
from backend.app.sql_service import execute_sql
from backend.app.query_service import process_question
from backend.app.dataset_service import (
    create_dataset,
    dashboard_configuration,
    dataset_schema,
    delete_dataset,
    get_dataset,
    list_datasets,
)
from backend.app.auth_service import (
    authenticate_user, create_session, end_session, get_current_user,
    register_user, set_session_cookie, SESSION_COOKIE,
)
from pydantic import BaseModel


app = FastAPI(
    title="Text-to-SQL API",
    version="1.0.0",
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "https://text-to-sql-liart.vercel.app",
        "https://text-to-sql-loginshristi-6476.vercel.app",
        "https://text-to-sql-git-main-loginshristi-6476.vercel.app",
    ],
    # Vercel's generated deployment URLs use the short project slug `text-to`
    # (for example, text-to-<hash>-loginshristi-6476.vercel.app), while branch
    # aliases use `text-to-sql-*`. Permit both URL families for this project.
    allow_origin_regex=(
        r"https://(?:text-to-sql(?:-[a-z0-9-]+)?|"
        r"text-to-[a-z0-9]+-loginshristi-6476)\.vercel\.app"
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AuthPayload(BaseModel):
    email: str
    password: str


def validate_origin(request: Request):
    origin = request.headers.get("origin")
    allowed = {
        "http://localhost:5173", "http://127.0.0.1:5173",
        "http://localhost:5174", "http://127.0.0.1:5174",
        "https://text-to-sql-liart.vercel.app",
        "https://text-to-sql-git-main-loginshristi-6476.vercel.app",
        "https://text-to-sql-loginshristi-6476.vercel.app",
    }
    vercel_project_origin = (
        r"https://(?:text-to-sql(?:-[a-z0-9-]+)?|"
        r"text-to-[a-z0-9]+-loginshristi-6476)\.vercel\.app"
    )
    if origin and origin not in allowed and not re.fullmatch(vercel_project_origin, origin):
        raise HTTPException(status_code=403, detail="This app origin is not allowed.")


def signed_in_user(request: Request):
    validate_origin(request)
    return get_current_user(request)


def optional_user(request: Request):
    return get_current_user(request, required=False)


@app.post("/auth/register")
def auth_register(payload: AuthPayload, request: Request, response: Response):
    validate_origin(request)
    try:
        user = register_user(payload.email, payload.password)
        set_session_cookie(response, request, create_session(user["id"]))
        return {"user": user}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/auth/login")
def auth_login(payload: AuthPayload, request: Request, response: Response):
    validate_origin(request)
    user = authenticate_user(payload.email, payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    set_session_cookie(response, request, create_session(user["id"]))
    return {"user": user}


@app.get("/auth/me")
def auth_me(user=Depends(signed_in_user)):
    return {"user": user}


@app.post("/auth/logout")
def auth_logout(request: Request, response: Response):
    validate_origin(request)
    end_session(request)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"success": True}


@app.get("/")
def root():
    return {
        "message": "Text-to-SQL Backend Running"
    }


@app.get("/health")
def health_check():
    try:
        with engine.connect() as connection:
            result = connection.execute(text("SELECT 1"))
            result.scalar()

        return {
            "status": "healthy",
            "database": "connected"
        }

    except Exception as e:
        return {
            "status": "unhealthy",
            "database": "disconnected",
            "error": str(e)
        }


@app.get("/schema")
def database_schema():
    return get_database_schema()


@app.post("/validate-sql")
def validate_sql_query(sql: str):
    return validate_sql(sql)


@app.post("/execute-sql")
def execute_sql_query(sql: str):
    validation = validate_sql(sql)

    if not validation["valid"]:
        return {
            "success": False,
            "error": validation["reason"],
        }

    try:
        result = execute_sql(sql)

        return {
            "success": True,
            "data": result,
        }

    except Exception as e:
        return {
            "success": False,
            "error": str(e),
        }


@app.post("/query")
def query_database(
    question: str,
    domain: str,
    session_id: str = None,
    dataset_id: str = None,
    user=Depends(optional_user),
):
    if dataset_id and not user:
        raise HTTPException(status_code=401, detail="Sign in to query an uploaded dataset.")
    return process_question(
        question=question,
        domain=domain,
        session_id=session_id,
        dataset_id=dataset_id,
        owner_id=user["id"] if user else None,
    )


@app.get("/history")
def query_history(limit: int = 50, domain: str = None, user=Depends(optional_user)):
    if limit < 1:
        limit = 1

    if limit > 100:
        limit = 100

    if domain and domain not in {"it", "retail", "airline"} and not user:
        raise HTTPException(status_code=401, detail="Sign in to access uploaded dataset history.")
    if domain and domain not in {"it", "retail", "airline"} and not get_dataset(domain, user["id"]):
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return {
        "success": True,
        "history": get_query_history(limit, domain=domain),
    }


@app.post("/datasets/upload")
async def upload_dataset(
    name: str = Form(...),
    file: UploadFile = File(...),
    user=Depends(signed_in_user),
):
    try:
        return await run_in_threadpool(
            create_dataset,
            name,
            file.filename or "dataset",
            file.file,
            user["id"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Dataset processing failed.") from exc
    finally:
        await file.close()


@app.get("/datasets")
def datasets(user=Depends(signed_in_user)):
    return list_datasets(user["id"])


@app.get("/datasets/{dataset_id}")
def dataset_details(dataset_id: str, user=Depends(signed_in_user)):
    dataset = get_dataset(dataset_id, user["id"])
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return dataset


@app.get("/datasets/{dataset_id}/schema")
def dataset_schema_endpoint(dataset_id: str, user=Depends(signed_in_user)):
    dataset = get_dataset(dataset_id, user["id"])
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return dataset_schema(dataset)


@app.get("/datasets/{dataset_id}/dashboard")
def dataset_dashboard(dataset_id: str, user=Depends(signed_in_user)):
    config = dashboard_configuration(dataset_id, user["id"])
    if not config:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return config


@app.get("/datasets/{dataset_id}/preview")
def dataset_preview(dataset_id: str, table: str = None, limit: int = 20, user=Depends(signed_in_user)):
    dataset = get_dataset(dataset_id, user["id"])
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    limit = max(1, min(limit, 100))
    schema_name = dataset["schema_name"]
    table = table or dataset["table_names"][0]
    if table not in dataset["table_names"]:
        raise HTTPException(status_code=404, detail="Table not found.")
    with engine.connect() as connection:
        result = connection.execute(text(
            f'SELECT * FROM "{schema_name}"."{table}" LIMIT :limit'
        ), {"limit": limit})
        rows = result.mappings().all()
    return {"columns": list(rows[0].keys()) if rows else [], "rows": [dict(row) for row in rows]}


@app.delete("/datasets/{dataset_id}")
def remove_dataset(dataset_id: str, user=Depends(signed_in_user)):
    if not delete_dataset(dataset_id, user["id"]):
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return {"success": True}
