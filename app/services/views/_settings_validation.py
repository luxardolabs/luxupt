"""The message a settings form's result partial shows when its schema refuses the form.

The settings forms are validated by their schemas in app/schemas/settings_form_schema.py before
anything is saved; this turns the first refusal into one line naming the field. Pydantic's message
never echoes the submitted value, so a refused credential is not repeated back.
"""

from pydantic import ValidationError


def validation_message(error: ValidationError) -> str:
    """'Not saved: <field>: <why>' for the first problem the schema found, in plain words."""
    first = error.errors()[0]
    why = (
        first["msg"].removeprefix("Value error, ").replace("Input should be", "must be")
    )
    field = " ".join(str(part) for part in first["loc"]).replace("_", " ")
    if not field:  # about the form as a whole: the message says which fields
        return f"Not saved: {why}."
    return f"Not saved: {field}: {why}."
