import re


FORBIDDEN_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "TRUNCATE",
    "CREATE",
    "GRANT",
    "REVOKE",
    "EXECUTE",
    "CALL",
}


ALLOWED_SCHEMAS = {
    "it",
    "retail",
    "airline",
}


def validate_sql(sql: str, allowed_schemas=None):
    if not sql or not sql.strip():
        return {
            "valid": False,
            "reason": "SQL query is empty.",
        }

    sql = sql.strip()

    if sql.endswith(";"):
        sql = sql[:-1].strip()

    if ";" in sql:
        return {
            "valid": False,
            "reason": "Multiple SQL statements are not allowed.",
        }

    if not re.match(r"^SELECT\b", sql, re.IGNORECASE):
        return {
            "valid": False,
            "reason": "Only SELECT queries are allowed.",
        }

    words = set(
        re.findall(r"\b[A-Z_]+\b", sql.upper())
    )

    forbidden_found = words.intersection(FORBIDDEN_KEYWORDS)

    if forbidden_found:
        return {
            "valid": False,
            "reason": (
                "Forbidden SQL operation detected: "
                + ", ".join(sorted(forbidden_found))
            ),
        }

    # Check schema-qualified table references that appear
    # after FROM or JOIN.
    #
    # This allows table aliases such as:
    #   SELECT p.name FROM retail.products p
    #
    # while still rejecting unauthorized schemas such as:
    #   SELECT * FROM public.users
    schema_references = re.findall(
        r"\b(FROM|JOIN)\s+"
        r"([a-zA-Z_][a-zA-Z0-9_]*)\."
        r"([a-zA-Z_][a-zA-Z0-9_]*)",
        sql,
        re.IGNORECASE,
    )

    permitted_schemas = (
        {item.lower() for item in allowed_schemas}
        if allowed_schemas is not None
        else ALLOWED_SCHEMAS
    )

    for _, schema_name, table_name in schema_references:
        if schema_name.lower() not in permitted_schemas:
            return {
                "valid": False,
                "reason": (
                    f"Schema '{schema_name}' is not allowed."
                ),
            }

    if allowed_schemas is not None:
        ctes = {
            item.lower()
            for item in re.findall(
                r"(?:\bWITH\s+|,\s*)([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(",
                sql,
                re.IGNORECASE,
            )
        }
        table_references = re.findall(
            r"\b(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_]*)(?:\.([a-zA-Z_][a-zA-Z0-9_]*))?",
            sql,
            re.IGNORECASE,
        )
        for first, second in table_references:
            if not second and first.lower() not in ctes:
                return {
                    "valid": False,
                    "reason": "Uploaded dataset queries must use the selected dataset's schema-qualified tables.",
                }

    return {
        "valid": True,
        "reason": "SQL query passed validation.",
    }
