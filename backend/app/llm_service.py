
import os
import json

from dotenv import load_dotenv
from groq import Groq

from backend.app.schema_service import get_domain_schema


load_dotenv("backend/.env")


api_key = os.getenv("GROQ_API_KEY")
model = os.getenv(
    "GROQ_MODEL",
    "openai/gpt-oss-120b",
)


if not api_key:
    raise RuntimeError("GROQ_API_KEY is not set")


client = Groq(api_key=api_key)


def request_sql_completion(prompt):
    options = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_completion_tokens": 2048,
    }
    # GPT-OSS defaults to high reasoning effort. SQL generation and repair
    # need only low effort, which avoids spending time on an oversized chain.
    if model.startswith("openai/gpt-oss-"):
        options["reasoning_effort"] = "low"
    response = client.chat.completions.create(**options)
    return response.choices[0].message.content.strip()


def _format_result_context(result):
    """Keep follow-up context useful without resending up to 100 full rows."""
    if not isinstance(result, dict):
        return str(result)[:4500]
    columns = result.get("columns", [])[:12]
    rows = result.get("rows", [])[:5]
    sample_rows = []
    for row in rows:
        values = row[:len(columns)] if isinstance(row, (list, tuple)) else [row]
        sample_rows.append([str(value)[:160] if value is not None else None for value in values])
    return json.dumps({
        "columns": columns,
        "sample_rows": sample_rows,
        "row_count": result.get("row_count", len(result.get("rows", []))),
        "sample_truncated": len(result.get("rows", [])) > len(sample_rows)
            or len(result.get("columns", [])) > len(columns),
    }, ensure_ascii=False, default=str)[:4500]


def format_schema(schema):
    lines = []

    for schema_name, tables in schema.items():
        lines.append(f"SCHEMA: {schema_name}")

        for table_name, table_data in tables.items():
            columns = table_data["columns"]

            column_names = ", ".join(
                column["name"] for column in columns
            )

            lines.append(
                f"TABLE: {schema_name}.{table_name} "
                f"({column_names})"
            )

            relationships = table_data.get(
                "relationships",
                [],
            )

            for relationship in relationships:
                lines.append(
                    f"RELATIONSHIP: "
                    f"{schema_name}.{table_name}."
                    f"{relationship['column']} -> "
                    f"{relationship['references_schema']}."
                    f"{relationship['references_table']}."
                    f"{relationship['references_column']}"
                )

    return "\n".join(lines)


def generate_sql(
    question: str,
    domain: str,
    conversation_context=None,
    schema_override=None,
):
    schema = schema_override or get_domain_schema(domain)

    schema_text = format_schema(schema)

    context_text = ""

    if conversation_context:
        previous_question = conversation_context.get(
            "question"
        )

        previous_sql = conversation_context.get(
            "sql"
        )

        previous_result = conversation_context.get(
            "result"
        )

        if previous_question:
            context_text += f"""
PREVIOUS USER QUESTION:
{previous_question}
"""

        if previous_sql:
            context_text += f"""
PREVIOUS SQL:
{previous_sql}
"""

        if previous_result:
            context_text += f"""
PREVIOUS QUERY RESULT:
{_format_result_context(previous_result)}
"""

    prompt = f"""
You are a Text-to-SQL system.

Convert the user's natural-language question into a PostgreSQL SQL query.

SELECTED DATABASE DOMAIN:
{domain}

DATABASE SCHEMA:
{schema_text}

{context_text}

FOLLOW-UP QUESTION HANDLING:
- If previous conversation context is provided, determine whether the current question refers to the previous question or result.
- Resolve references such as "their", "those", "that", "only those", "now show", "top 10", "what about 2025", and similar follow-up wording using the previous context.
- If the current question is independent, answer it normally using the database schema.
- The current user question always has priority over the previous context.
- Do not blindly reuse the previous SQL if the current question requires a different query.

RULES:
- Generate only SELECT queries.
- Do not generate INSERT, UPDATE, DELETE, DROP, ALTER, CREATE, TRUNCATE, GRANT, REVOKE, EXECUTE, or CALL.
- Use only tables and columns that exist in the provided schema.
- Always use the correct schema-qualified table name.
- Never query information_schema, pg_catalog, or any other system catalog.
- For uploaded datasets, use only the explicitly provided dataset schema.
- If the question asks about columns, use the schema shown above; do not inspect database metadata.
- Use the provided relationship information when joins are required.
- Do not invent tables or columns.
- Do not use markdown code fences.
- Return only the SQL query.
- Do not include explanations.

CURRENT USER QUESTION:
{question}
"""

    return request_sql_completion(prompt)

