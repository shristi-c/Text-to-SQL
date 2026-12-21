import logging
import time

from backend.app.database import save_query_history
from backend.app.llm_service import generate_sql
from backend.app.sql_correction_service import correct_sql
from backend.app.sql_validator import validate_sql
from backend.app.sql_service import execute_sql
from backend.app.answer_service import generate_answer
from backend.app.conversation_service import (
    get_conversation_for_domain,
    update_conversation,
)


ALLOWED_DOMAINS = {
    "it",
    "retail",
    "airline",
}

logger = logging.getLogger(__name__)


def _save_history_without_masking_answer(**entry):
    try:
        save_query_history(**entry)
    except Exception:
        # Query history is secondary to returning a valid answer. In
        # particular, a history schema issue must not trigger SQL correction.
        logger.exception("Could not save query history")


def process_question(
    question: str,
    domain: str,
    session_id: str = None,
    dataset_id: str = None,
    owner_id: str = None,
):
    if not question or not question.strip():
        return {
            "success": False,
            "error": "Question cannot be empty.",
        }

    request_started = time.perf_counter()
    domain = domain.lower().strip()
    selected_schema = None
    allowed_schemas = None

    if dataset_id:
        from backend.app.dataset_service import dataset_schema, get_dataset

        dataset = get_dataset(dataset_id, owner_id=owner_id)
        if not dataset:
            return {
                "success": False,
                "question": question,
                "domain": domain,
                "error": "Selected dataset was not found.",
            }
        domain = dataset_id
        selected_schema = dataset_schema(dataset)
        allowed_schemas = {dataset["schema_name"]}

    if not dataset_id and domain not in ALLOWED_DOMAINS:
        return {
            "success": False,
            "question": question,
            "domain": domain,
            "error": (
                f"Invalid domain '{domain}'. "
                "Choose it, retail, or airline."
            ),
        }

    # STEP 1: Get previous conversation context
    conversation_context = get_conversation_for_domain(
        session_id=session_id,
        domain=domain,
    )

    # STEP 2: Generate SQL
    generation_started = time.perf_counter()
    try:
        if selected_schema is None:
            sql = generate_sql(
                question=question,
                domain=domain,
                conversation_context=conversation_context,
            )
        else:
            sql = generate_sql(
                question=question,
                domain=domain,
                conversation_context=conversation_context,
                schema_override=selected_schema,
            )
    except Exception as e:
        return {
            "success": False,
            "question": question,
            "domain": domain,
            "error": f"SQL generation failed: {str(e)}",
        }
    generation_time_ms = (time.perf_counter() - generation_started) * 1000

    # STEP 3: Validate generated SQL
    validation = validate_sql(sql, allowed_schemas=allowed_schemas)

    if not validation["valid"]:
        rejected_sql = sql
        try:
            correction_arguments = {
                "question": question,
                "domain": domain,
                "failed_sql": sql,
                "error_message": f"Safety validation rejected the SQL: {validation['reason']}",
            }
            if selected_schema is not None:
                correction_arguments["schema_override"] = selected_schema
            sql = correct_sql(**correction_arguments)
            validation = validate_sql(sql, allowed_schemas=allowed_schemas)
        except Exception:
            logger.exception("Could not repair SQL rejected by safety validation")
            return {
                "success": False,
                "question": question,
                "domain": domain,
                "error": "The generated SQL tried to access database metadata outside the selected data. Please rephrase the question and try again.",
            }
        if not validation["valid"]:
            return {
                "success": False,
                "question": question,
                "domain": domain,
                "error": "The generated SQL did not pass the read-only query safety checks. Please rephrase the question and try again.",
                "original_sql": rejected_sql,
            }

    # STEP 4: Execute SQL
    try:
        start_time = time.perf_counter()

        result = execute_sql(sql)

        execution_time_ms = (
            time.perf_counter() - start_time
        ) * 1000

        answer = generate_answer(
            question,
            result,
        )

        # Save permanent query history
        _save_history_without_masking_answer(
            question=question,
            domain=domain,
            sql=sql,
            answer=answer,
            result=result,
            row_count=result["row_count"],
            execution_time_ms=execution_time_ms,
        )

        # Update active conversation context
        update_conversation(
            session_id=session_id,
            question=question,
            sql=sql,
            result=result,
            domain=domain,
        )

        logger.info(
            "query_timing dataset=%s generation_ms=%.1f sql_ms=%.1f total_ms=%.1f corrected=false",
            bool(dataset_id),
            generation_time_ms,
            execution_time_ms,
            (time.perf_counter() - request_started) * 1000,
        )

        return {
            "success": True,
            "question": question,
            "domain": domain,
            "sql": sql,
            "answer": answer,
            "data": result,
            "execution_time_ms": execution_time_ms,
            "corrected": False,
        }

    # STEP 5: SQL failed → attempt automatic correction
    except Exception as original_error:

        original_error_message = str(original_error)

        try:
            correction_arguments = {
                "question": question,
                "domain": domain,
                "failed_sql": sql,
                "error_message": original_error_message,
            }
            if selected_schema is not None:
                correction_arguments["schema_override"] = selected_schema
            corrected_sql = correct_sql(**correction_arguments)
        except Exception as correction_error:
            return {
                "success": False,
                "question": question,
                "domain": domain,
                "sql": sql,
                "error": (
                    f"SQL execution failed: "
                    f"{original_error_message}. "
                    f"Automatic SQL correction also failed: "
                    f"{str(correction_error)}"
                ),
            }

        # STEP 6: Validate corrected SQL
        corrected_validation = validate_sql(
            corrected_sql,
            allowed_schemas=allowed_schemas,
        )

        if not corrected_validation["valid"]:
            return {
                "success": False,
                "question": question,
                "domain": domain,
                "sql": corrected_sql,
                "error": (
                    "Corrected SQL failed validation: "
                    f"{corrected_validation['reason']}"
                ),
                "original_sql": sql,
                "original_error": original_error_message,
            }

        # STEP 7: Execute corrected SQL
        try:
            correction_start_time = time.perf_counter()

            corrected_result = execute_sql(
                corrected_sql
            )

            corrected_execution_time_ms = (
                time.perf_counter() - correction_start_time
            ) * 1000

            corrected_answer = generate_answer(
                question,
                corrected_result,
            )

            # Save corrected query to permanent history
            _save_history_without_masking_answer(
                question=question,
                domain=domain,
                sql=corrected_sql,
                answer=corrected_answer,
                result=corrected_result,
                row_count=corrected_result["row_count"],
                execution_time_ms=corrected_execution_time_ms,
                original_sql=sql,
                original_error=original_error_message,
                corrected=True,
            )

            # Update active conversation with corrected query
            update_conversation(
                session_id=session_id,
                question=question,
                sql=corrected_sql,
                result=corrected_result,
                domain=domain,
            )

            logger.info(
                "query_timing dataset=%s generation_ms=%.1f sql_ms=%.1f total_ms=%.1f corrected=true",
                bool(dataset_id),
                generation_time_ms,
                corrected_execution_time_ms,
                (time.perf_counter() - request_started) * 1000,
            )

            return {
                "success": True,
                "question": question,
                "domain": domain,
                "sql": corrected_sql,
                "answer": corrected_answer,
                "data": corrected_result,
                "execution_time_ms": corrected_execution_time_ms,
                "corrected": True,
                "original_sql": sql,
                "original_error": original_error_message,
            }

        except Exception as corrected_error:
            return {
                "success": False,
                "question": question,
                "domain": domain,
                "sql": corrected_sql,
                "error": (
                    "Original SQL failed: "
                    f"{original_error_message}. "
                    "Corrected SQL also failed: "
                    f"{str(corrected_error)}"
                ),
                "original_sql": sql,
                "original_error": original_error_message,
            }
