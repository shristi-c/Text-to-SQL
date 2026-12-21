from backend.app.schema_service import get_domain_schema
from backend.app.llm_service import format_schema, request_sql_completion


def correct_sql(
    question: str,
    domain: str,
    failed_sql: str,
    error_message: str,
    schema_override=None,
):
    schema = schema_override or get_domain_schema(domain)
    schema_text = format_schema(schema)

    prompt = f"""
You are a PostgreSQL Text-to-SQL correction system.

The original user question was:

{question}

SELECTED DATABASE DOMAIN:
{domain}

DATABASE SCHEMA:
{schema_text}

The previously generated SQL query failed.

FAILED SQL:
{failed_sql}

DATABASE ERROR:
{error_message}

Generate a corrected PostgreSQL SQL query that answers the original user question.

RULES:
- Generate only SELECT queries.
- Do not generate INSERT, UPDATE, DELETE, DROP, ALTER, CREATE, TRUNCATE, GRANT, REVOKE, EXECUTE, or CALL.
- Use only tables and columns that exist in the provided schema.
- Always use the correct schema-qualified table names.
- Never query information_schema, pg_catalog, or any other system catalog.
- For uploaded datasets, use only the explicitly provided dataset schema.
- Do not invent tables or columns.
- Fix the SQL based on the database error.
- Do not use markdown code fences.
- Return only the corrected SQL query.
- Do not include explanations.

USER QUESTION:
{question}
"""

    return request_sql_completion(prompt)
