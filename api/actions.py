"""Api actions."""

__license__ = """
SPDX-FileCopyrightText: 2025 Pierre Francois <https://github.com/Bachibouzouk> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 Christian Winger <https://github.com/wingechr> © Öko-Institut e.V.
SPDX-FileCopyrightText: 2025 Eike Broda <https://github.com/ebroda>
SPDX-FileCopyrightText: 2025 Johann Wagner <https://github.com/johannwagner>  © Otto-von-Guericke-Universität Magdeburg
SPDX-FileCopyrightText: 2025 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 Martin Glauer <https://github.com/MGlauer> © Otto-von-Guericke-Universität Magdeburg
SPDX-FileCopyrightText: 2025 Martin Glauer <https://github.com/MGlauer> © Otto-von-Guericke-Universität Magdeburg
SPDX-FileCopyrightText: 2025 Martin Glauer <https://github.com/MGlauer> © Otto-von-Guericke-Universität Magdeburg
SPDX-FileCopyrightText: 2025 Tom Heimbrodt <https://github.com/tom-heimbrodt>
SPDX-FileCopyrightText: 2025 Christian Winger <https://github.com/wingechr> © Öko-Institut e.V.
SPDX-FileCopyrightText: 2025 Christian Hofmann <https://github.com/christian-rli> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 chrwm <https://github.com/chrwm> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 henhuy <https://github.com/henhuy> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 user <https://github.com/Darynarli> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 Christian Winger <https://github.com/wingechr> © Öko-Institut e.V.

SPDX-License-Identifier: AGPL-3.0-or-later
"""  # noqa: 501

import csv
import gzip
import io
import json
import logging
import re
import time
import zlib
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

import geoalchemy2  # noqa: Although this import seems unused is has to be here
import psycopg2
from django.conf import settings as django_conf_settings
from django.db.models import Func, Value
from django.utils import timezone
from omi.base import MetadataError, get_metadata_version
from omi.conversion import convert_metadata
from omi.validation import ValidationError, parse_metadata, validate_metadata
from shapely import wkb
from sqlalchemy import (
    Column,
    ForeignKeyConstraint,
    PrimaryKeyConstraint,
    UniqueConstraint,
    exc,
    select,
    sql,
    text,
)
from sqlalchemy import types as sa_types
from sqlalchemy.exc import NoSuchTableError
from sqlalchemy.sql.expression import Executable, Select

import dataedit.metadata
from api.bulk_upload_guard import BulkUploadStalled, default_stall_detector
from api.error import APIError, reflectable_cause
from api.parser import (
    get_column_definition_query,
    is_pg_qual,
    parse_insert,
    parse_select,
    read_bool,
    read_pgid,
    read_pgvalue,
    set_meta_info,
)
from api.sessions import (
    SessionContext,
    load_cursor_from_context,
    load_session_from_context,
)
from api.utils import (
    check_if_oem_license_exists,
    get_or_403,
    table_or_404,
    table_or_404_from_dict,
)
from dataedit.models import BulkLoadEvent, Embargo, PeerReview, Table
from dataedit.publish_gate import is_publishable
from login.models import myuser as User
from login.permissions import DELETE_PERM, WRITE_PERM
from oedb.connection import (
    AbstractCursor,
    Connection,
    DBAPIConnection,
    Engine,
    ResultProxy,
    Session,
    _get_engine,
    oedb_session,
)
from oedb.utils import ID_COLUMN_NAME
from oeplatform.settings import SCHEMA_DATA, SCHEMA_DEFAULT_TEST_SANDBOX

if TYPE_CHECKING:
    from sqlalchemy import Table as SATable

logger = logging.getLogger("oeplatform")
pgsql_qualifier = re.compile(r"^[\w\d_\.]+$")


__INSERT = 0
__UPDATE = 1
__DELETE = 2


def get_columns_select(columns: list[str]) -> Select:
    return select(columns=columns)


def get_column_obj(sa_table: "SATable", column: str):
    """

    :param talbe: A sqla-table object
    :param column: A column name
    :return: Basically `getattr(table.c, column)` but throws an exception of the
        column does not exists
    """
    tc = sa_table.c
    try:
        return getattr(tc, column)
    except AttributeError:
        raise APIError("Column '%s' does not exist." % column)


def assert_permission(user, table: Table, permission: int) -> None:
    if user.is_anonymous or not isinstance(user, User):
        raise APIError("User is anonymous", 401)

    if user.get_table_permission_level(table) < permission:
        raise APIError("Permission denied", 403)


def assert_add_tag_permission(user, table_obj: Table, permission: int) -> None:
    """
    Tags can be added to tables. However,
    it is necessary to check whether the user has write permission
    to the table, since not every user should be able to add tags
    to every table.

    Args:
        user (_type_): _description_
        table (_type_): _description_
        permission (_type_): _description_

    Raises:
        PermissionDenied: _description_

    """
    if user.is_anonymous:
        raise APIError("User is anonymous", status=401)

    if user.get_table_permission_level(table_obj) < permission:
        raise APIError("Permission denied", status=403)


def translate_fetched_cell(cell):
    if isinstance(cell, geoalchemy2.WKBElement):
        return _execute(_get_engine(), cell.ST_AsText()).scalar()
    elif isinstance(cell, memoryview):
        return wkb.dumps(wkb.loads(cell.tobytes()), hex=True)
    else:
        return cell


def __response_success():
    return {"success": True}


def response_error(message: str):
    return {"success": False, "message": message}


def _translate_sqla_type(column):
    if column.data_type.lower() == "array":
        return column.element_type + "[]"
    if column.data_type.lower() == "user-defined":
        return column.udt_name
    else:
        return column.data_type


def try_parse_metadata(inp) -> tuple[dict | None, str | None]:
    """

    Args:
        inp: string or dict or OEPMetadata

    Returns:
        Tuple[OEPMetadata or None, string or None]:
        The first component is the result of the parsing procedure or `None` if
        the parsing failed. The second component is None, if the parsing failed,
        otherwise an error message.

    Examples:

        >>> from api.actions import try_parse_metadata
        >>> result, error = try_parse_metadata('{"id":"id"}')
        >>> error is None
        True

    """

    if isinstance(inp, dict):
        # already parsed but need to check if metaMetadata version exists

        result = check_if_oem_license_exists(inp)
        if result[1] is not None:
            return result

        # cleanup curser metadata

        return inp, None
    # TODO: is this even needed anymore?
    elif not isinstance(inp, (str, bytes)):
        # in order to use the omi parsers, input needs to be str (or bytes)
        try:
            inp = json.dumps(inp)
        except Exception:
            return None, "Could not serialize json"

    last_err = None

    try:
        parsed_meta = parse_metadata(inp)

        result = check_if_oem_license_exists(parsed_meta)
        if result[1] is not None:
            return result

        return parsed_meta, None
    except ValidationError as e:
        return None, str(e)
    except Exception as e:
        last_err = e
    raise APIError(f"Metadata could not be parsed: {last_err}")


def try_validate_metadata(inp: dict) -> tuple[dict | None, str | None]:
    """

    Args:
        inp: OEPMetadata

    Returns:
        Tuple[str or None, str or None]:
        The first part is the result of the validate procedure or `None` if
        the validation failed. The second part includes the exception message.
    """
    meta = deepcopy(inp)
    last_err = None

    try:
        meta.pop("connection_id", None)
        meta.pop("cursor_id", None)
        meta_str = json.dumps(meta)
        validate_metadata(meta_str, check_license=False)
        return inp, None
    except ValidationError as e:
        return None, str(e)
    except Exception as e:
        last_err = e

    raise APIError(f"Metadata validation failed: {last_err}")


def try_convert_metadata_to_v2(metadata: dict) -> dict:
    """Convert known older OEMetadata versions to v2.0.

    A version the platform does not know is refused: converting it as if it were
    an older one would silently drop the parts that do not match.
    """
    conversable_oemetadata_versions = ["OEP-1.5.2", "OEP-1.6.0"]
    current_oemetadata_version = "OEMetadata-2.0"
    try:
        version = get_metadata_version(metadata)
    except (MetadataError, TypeError):  # missing or not a string
        version = None

    if version in conversable_oemetadata_versions:
        return convert_metadata(metadata, current_oemetadata_version)
    if version != current_oemetadata_version:
        received = (metadata.get("metaMetadata") or {}).get("metadataVersion")
        accepted = [*conversable_oemetadata_versions, current_oemetadata_version]
        raise APIError(
            f"Unknown metadata version: {received}. "
            f"Accepted versions: {', '.join(accepted)}."
        )

    return metadata


def describe_columns(table_obj: Table):
    """
    Loads the description of all columns of the specified table and return their
    description as a dictionary. Each column is identified by its name and
    points to a dictionary containing the information specified
    in https://www.postgresql.org/docs/9.3/static/infoschema-columns.html:

    * ordinal_position
    * column_default
    * is_nullable
    * data_type
    * character_maximum_length
    * character_octet_length
    * numeric_precision
    * numeric_precision_radix
    * numeric_scale
    * datetime_precision
    * interval_type
    * interval_precision
    * dtd_identifier
    * is_updatable

    :param table: Table name

    :return: A dictionary of describing dictionaries representing the columns
    identified by their column names
    """

    with oedb_session() as session:
        query = (
            "select column_name, "
            "c.ordinal_position, c.column_default, c.is_nullable, c.data_type, "
            "c.character_maximum_length, c.character_octet_length, "
            "c.numeric_precision, c.numeric_precision_radix, c.numeric_scale, "
            "c.datetime_precision, c.interval_type, c.interval_precision, "
            "c.maximum_cardinality, c.dtd_identifier, c.udt_name, c.is_updatable, e.data_type as element_type "  # noqa
            "from INFORMATION_SCHEMA.COLUMNS  c "
            "LEFT JOIN information_schema.element_types e "
            "ON ((c.table_catalog, c.table_schema, c.table_name, 'TABLE', c.dtd_identifier) "  # noqa
            "= (e.object_catalog, e.object_schema, e.object_name, e.object_type, e.collection_type_identifier)) where table_name = "  # noqa
            "'{table}' and table_schema='{schema}' ORDER BY c.ordinal_position;".format(
                table=table_obj.name, schema=table_obj.oedb_schema
            )
        )
        response = _execute(session, query)

        return {
            column.column_name: {
                "ordinal_position": column.ordinal_position,
                "column_default": column.column_default,
                "is_nullable": column.is_nullable == "YES",
                "data_type": _translate_sqla_type(column),
                "character_maximum_length": column.character_maximum_length,
                "character_octet_length": column.character_octet_length,
                "numeric_precision": column.numeric_precision,
                "numeric_precision_radix": column.numeric_precision_radix,
                "numeric_scale": column.numeric_scale,
                "datetime_precision": column.datetime_precision,
                "interval_type": column.interval_type,
                "interval_precision": column.interval_precision,
                "maximum_cardinality": column.maximum_cardinality,
                "dtd_identifier": column.dtd_identifier,
                "is_updatable": column.is_updatable == "YES",
            }
            for column in response
        }


def describe_indexes(table_obj: Table):
    """
    Loads the description of all indexes of the specified table and return their
    description as a dictionary. Each index is identified by its name and
    points to a dictionary containing the following information:

    * indexname: The name of the index
    * indexdef: The SQL-Statement used to create this index

    :param table: Table name

    :return: A dictionary of describing dictionaries representing the indexed
    identified by their column names
    """
    with oedb_session() as session:
        query = (
            "select indexname, indexdef from pg_indexes where tablename = "
            "'{table}' and schemaname='{schema}';".format(
                table=table_obj.name, schema=table_obj.oedb_schema
            )
        )
        response = _execute(session, query)

        # Use a single-value dictionary to allow future extension with downward
        # compatibility
        return {column.indexname: {"indexdef": column.indexdef} for column in response}


def describe_constraints(table_obj: Table):
    """
    Loads the description of all constraints of the specified table and return their
    description as a dictionary. Each constraints is identified by its name and
    points to a dictionary containing the following information specified
    in https://www.postgresql.org/docs/9.3/static/infoschema-table-constraints.html:

    * constraint_typ
    * is_deferrable
    * initially_deferred
    * definition: This additional entry contains the SQL-query used to create
        this constraints

    :param table: Table name

    :return: A dictionary of describing dictionaries representing the columns
    identified by their column names
    """

    with oedb_session() as session:
        query = "select constraint_name, constraint_type, is_deferrable, initially_deferred, pg_get_constraintdef(c.oid) as definition from information_schema.table_constraints JOIN pg_constraint AS c  ON c.conname=constraint_name where table_name='{table}' AND constraint_schema='{schema}';".format(  # noqa
            table=table_obj.name, schema=table_obj.oedb_schema
        )
        response = _execute(session, query)
        return {
            column.constraint_name: {
                "constraint_type": column.constraint_type,
                "is_deferrable": column.is_deferrable,
                "initially_deferred": column.initially_deferred,
                "definition": column.definition,
            }
            for column in response
        }


def perform_sql(sql_statement, parameter: dict | None = None) -> dict:
    """
    Performs a sql command on standard database.
    :param sql_statement: SQL-Command
    :return: Dictionary with results
    """

    if not parameter:
        parameter = {}

    with oedb_session() as session:

        # Statement built and no changes required, so statement is empty.
        if not sql_statement or sql_statement.isspace():
            return get_response_dict(success=True)

        try:
            result = _execute(session, sql_statement, parameter)
        except Exception as e:
            logger.error("SQL Action failed. \n Error:\n" + str(e))
            session.rollback()
            raise APIError(str(e))
        else:
            # Why is commit() not part of close() ?
            # I have to commit the changes before closing session.
            # Otherwise the changes are not persistent.
            session.commit()

        return get_response_dict(success=True, result=result)


def remove_queued_column(id):
    """
    Remove a requested change.
    :param id: id of Change
    :return: Nothing
    """

    perform_sql("UPDATE api_columns SET reviewed=True WHERE id=:id", {"id": id})


def apply_queued_column(id):
    """
    Apply a requested change
    :param id: id of Change
    :return: Result of Database Operation
    """

    column_description = get_column_change(id)
    res = table_change_column(column_description)

    # The id is bound, never interpolated (#2490). The failure branch used to
    # write `exception=<text>` unquoted into a column the table does not have,
    # so it could never succeed; it now records only what the table can hold.
    if res.get("success") is True:
        sql = "UPDATE api_columns SET reviewed=True, changed=True WHERE id=:id"
    else:
        sql = "UPDATE api_columns SET reviewed=False, changed=False WHERE id=:id"

    perform_sql(sql, {"id": id})
    return res


def apply_queued_constraint(id):
    """
    Apply a requested change to constraints
    :param id: id of Change
    :return: Result of Database Operation
    """

    constraint_description = get_constraint_change(id)
    res = table_change_constraint(constraint_description)

    # Bound, and without the nonexistent `exception` column; see
    # apply_queued_column.
    if res.get("success") is True:
        sql = "UPDATE api_constraints SET reviewed=True, changed=True WHERE id=:id"
    else:
        sql = "UPDATE api_constraints SET reviewed=False, changed=False WHERE id=:id"
    perform_sql(sql, {"id": id})
    return res


def remove_queued_constraint(id):
    """
    Remove a requested change to constraints
    :param id:
    :return:
    """

    perform_sql("UPDATE api_constraints SET reviewed=True WHERE id=:id", {"id": id})


def get_response_dict(
    success: bool,
    http_status_code: int = 200,
    reason: str | None = None,
    exception=None,
    result=None,
) -> dict:
    """
    Unified error description
    :param success: Task was successful or unsuccessful
    :param http_status_code: HTTP status code for indication
    :param reason: reason, why task failed, humanreadable
    :param exception exception, if available
    :return: Dictionary with results
    """
    dict = {
        "success": success,
        "error": (
            str(reason).replace("\n", " ").replace("\r", " ")
            if reason is not None
            else None
        ),
        "http_status": http_status_code,
        "exception": exception,
        "result": result,
    }
    return dict


def queue_constraint_change(table_obj: Table, constraint_def: dict):
    """
    Queue a change to a constraint
    :param table: Table
    :param constraint_def: Dict with constraint definition
    :return: Result of database command
    """

    return perform_sql(
        "INSERT INTO public.api_constraints (action, constraint_type"
        ", constraint_name, constraint_parameter, reference_table, reference_column, c_schema, c_table) "  # noqa
        "VALUES (:action, :constraint_type, :constraint_name, :constraint_parameter"
        ", :reference_table, :reference_column, :c_schema, :c_table);",
        {
            "action": get_or_403(constraint_def, "action"),
            "constraint_type": get_or_403(constraint_def, "constraint_type"),
            "constraint_name": get_or_403(constraint_def, "constraint_name"),
            "constraint_parameter": get_or_403(constraint_def, "constraint_parameter"),
            "reference_table": get_or_403(constraint_def, "reference_table"),
            "reference_column": get_or_403(constraint_def, "reference_column"),
            "c_schema": table_obj.oedb_schema,
            "c_table": table_obj.name,
        },
    )


def queue_column_change(table_obj: Table, column_definition: dict) -> dict:
    """
    Quere a change to a column
    :param table: Table
    :param column_definition: Dict with column definition
    :return: Result of database command
    """

    return perform_sql(
        "INSERT INTO public.api_columns "
        "(column_name, not_null, data_type, new_name, c_schema, c_table) "
        "VALUES (:column_name, :not_null, :data_type, :new_name, :c_schema, :c_table);",
        {
            "column_name": get_or_403(column_definition, "column_name"),
            "not_null": get_or_403(column_definition, "not_null"),
            "data_type": get_or_403(column_definition, "data_type"),
            "new_name": get_or_403(column_definition, "new_name"),
            "c_schema": table_obj.oedb_schema,
            "c_table": table_obj.name,
        },
    )


def get_column_change(i_id):
    """
    Get one explicit change
    :param i_id: ID of Change
    :return: Change or None, if no change found
    """
    all_changes = get_column_changes()
    for change in all_changes:
        if int(change["id"]) == int(i_id):
            return change

    return None


def get_constraint_change(i_id):
    """
    Get one explicit change
    :param i_id: ID of Change
    :return: Change or None, if no change found
    """
    all_changes = get_constraints_changes()

    for change in all_changes:
        if int(change["id"]) == int(i_id):
            return change

    return None


def get_column_changes(reviewed=None, changed=None, table_obj: Table | None = None):
    """
    Get all column changes
    :param reviewed: Reviewed Changes
    :param changed: Applied Changes
    :return: List with Column Definitions
    """

    with oedb_session() as session:
        query = ["SELECT * FROM public.api_columns"]

        if reviewed is not None or changed is not None or table_obj is not None:
            query.append(" WHERE ")

            where = []

            if reviewed is not None:
                where.append("reviewed = " + str(reviewed))

            if changed is not None:
                where.append("changed = " + str(changed))

            if table_obj is not None:
                where.append("c_table = '{table}'".format(table=table_obj.name))

            query.append(" AND ".join(where))

        query.append(";")

        sql = "".join(query)

        response = _execute(session, sql)

        return [
            {
                "column_name": column.column_name,
                "not_null": column.not_null,
                "data_type": column.data_type,
                "new_name": column.new_name,
                "reviewed": column.reviewed,
                "changed": column.changed,
                "c_schema": column.c_schema,
                "c_table": column.c_table,
                "id": column.id,
                "exception": column.exception,
            }
            for column in response
        ]


def get_constraints_changes(
    reviewed=None, changed=None, table_obj: Table | None = None
):
    """
    Get all constraint changes
    :param reviewed: Reviewed Changes
    :param changed: Applied Changes
    :return: List with Column Definitons
    """

    with oedb_session() as session:
        query = ["SELECT * FROM public.api_constraints"]

        if reviewed is not None or changed is not None or table_obj is not None:
            query.append(" WHERE ")

            where = []

            if reviewed is not None:
                where.append("reviewed = " + str(reviewed))

            if changed is not None:
                where.append("changed = " + str(changed))

            if table_obj is not None:
                where.append("c_table = '{table}'".format(table=table_obj.name))

            query.append(" AND ".join(where))

        query.append(";")

        sql = "".join(query)

        response = _execute(session, sql)

        return [
            {
                "action": column.action,
                "constraint_type": column.constraint_type,
                "constraint_name": column.constraint_name,
                "constraint_parameter": column.constraint_parameter,
                "reference_table": column.reference_table,
                "reference_column": column.reference_column,
                "reviewed": column.reviewed,
                "changed": column.changed,
                "c_schema": column.c_schema,
                "c_table": column.c_table,
                "id": column.id,
                "exception": column.exception,
            }
            for column in response
        ]


def get_column(d):
    table_obj = table_or_404_from_dict(d)
    name = read_pgid(get_or_403(d, "column"))
    return Column("%s.%s" % (table_obj.name, name))


def column_alter(query, table_obj: Table, column):
    if column == "id":
        raise APIError("You cannot alter the id column")
    alter_preamble = 'ALTER TABLE "{schema}"."{table}" ALTER COLUMN "{column}" '.format(
        schema=table_obj.oedb_schema, table=table_obj.name, column=column
    )
    if "data_type" in query:
        sql = alter_preamble + "SET DATA TYPE " + read_pgid(query["data_type"])
        if "character_maximum_length" in query:
            sql += "(" + read_pgvalue(query["character_maximum_length"]) + ")"
        perform_sql(sql)
    if "is_nullable" in query:
        if read_bool(query["is_nullable"]):
            sql = alter_preamble + " DROP NOT NULL"
        else:
            sql = alter_preamble + " SET NOT NULL"
        perform_sql(sql)
    if "column_default" in query:
        value = read_pgvalue(query["column_default"])
        sql = alter_preamble + "SET DEFAULT " + value
        perform_sql(sql)
    if "name" in query:
        sql = (
            'ALTER TABLE "{schema}"."{table}" RENAME COLUMN "{column}" TO '
            + read_pgid(query["name"])
        ).format(schema=table_obj.oedb_schema, table=table_obj.name, column=column)
        perform_sql(sql)
    if {"data_type", "is_nullable", "column_default", "name"} & set(query):
        table_obj.stamp_data_modified()
    return get_response_dict(success=True)


def column_add(table_obj: Table, column, description):
    description["name"] = column
    settings = get_column_definition_query(description)
    name = settings.name
    # NOTE: we format schema/table with placeholders and format again later
    s = 'ALTER TABLE "{schema}"."{table}" ADD COLUMN "{name}" {type}'.format(
        schema="{schema}", table="{table}", name=name, type=str(settings.type)
    )

    # TODO:permission check is still done outside of this function,
    # so we pass user=None
    oedb_table = table_obj.get_oedb_table_proxy(user=None)

    edit_sa_table = oedb_table._edit_table.get_sa_table()
    insert_sa_table = oedb_table._insert_table.get_sa_table()

    perform_sql(s.format(schema=table_obj.oedb_schema, table=table_obj.name))
    # Do the same for update and insert tables.
    perform_sql(s.format(schema=edit_sa_table.schema, table=edit_sa_table.name))
    perform_sql(s.format(schema=insert_sa_table.schema, table=insert_sa_table.name))

    table_obj.stamp_data_modified()
    return get_response_dict(success=True)


def table_change_column(column_definition):
    """
    Changes a table column.
    :param table: table
    :param column_definition: column definition according to Issue #184
    :return: Dictionary with results
    """

    # Check if table exists
    table = get_or_403(column_definition, "c_table")
    table_obj = table_or_404(table)

    # Check if column exists
    existing_column_description = describe_columns(table_obj)

    if len(existing_column_description) <= 0:
        return get_response_dict(False, 400, "table is not defined.")

    sql = []

    start_name = get_or_403(column_definition, "column_name")
    current_name = get_or_403(column_definition, "column_name")

    if current_name in existing_column_description:
        # Column exists and want to be changed

        # Figure out, which column should be changed and constraint
        # or datatype or name should be changed

        if get_or_403(column_definition, "new_name") is not None:
            # Rename table
            sql.append(
                'ALTER TABLE "{schema}"."{table}" RENAME COLUMN "{name}" TO "{new_name}";'.format(  # noqa
                    schema=table_obj.oedb_schema,
                    table=table_obj.name,
                    name=current_name,
                    new_name=column_definition["new_name"],
                )
            )
            # All other operations should work with new name
            current_name = column_definition["new_name"]

        cdef_datatype = column_definition.get("data_type")
        # TODO: Fix rudimentary handling of datatypes
        if (
            cdef_datatype is not None
            and cdef_datatype
            != existing_column_description[column_definition["name"]]["data_type"]
        ):
            sql.append(
                'ALTER TABLE "{schema}"."{table}" ALTER COLUMN "{c_name}" TYPE {c_datatype};'.format(  # noqa
                    schema=table_obj.oedb_schema,
                    table=table_obj.name,
                    c_name=current_name,
                    c_datatype=column_definition["data_type"],
                )
            )

        c_null = "NO" in existing_column_description[start_name]["is_nullable"]
        cdef_null = column_definition.get("not_null")
        if cdef_null is not None and c_null != cdef_null:
            if c_null:
                # Change to nullable
                sql.append(
                    '"ALTER TABLE "{schema}"."{table}" ALTER COLUMN "{c_name}" DROP NOT NULL;'.format(  # noqa
                        schema=table_obj.oedb_schema,
                        table=table_obj.name,
                        c_name=current_name,
                    )
                )
            else:
                # Change to not null
                sql.append(
                    'ALTER TABLE "{schema}"."{table}" ALTER COLUMN "{c_name}" SET NOT NULL;'.format(  # noqa
                        schema=table_obj.oedb_schema,
                        table=table_obj.name,
                        c_name=current_name,
                    )
                )
    else:
        # Column does not exist and should be created
        # Request will end in 500, if an argument is missing.
        sql.append(
            'ALTER TABLE "{schema}"."{table}" ADD "{c_name}" {c_datatype} {c_notnull};'.format(  # noqa
                schema=table_obj.oedb_schema,
                table=table_obj.name,
                c_name=current_name,
                c_datatype=get_or_403(column_definition, "data_type"),
                c_notnull="NOT NULL" if column_definition.get("notnull", False) else "",
            )
        )

    sql_string = "".join(sql)

    result = perform_sql(sql_string)
    if sql:
        table_obj.stamp_data_modified()
    return result


def table_change_constraint(constraint_definition):
    """
    Changes constraint of table
    :param table: table
    :param constraint_definition: constraint definition according to Issue #184
    :return: Dictionary with results
    """

    table = get_or_403(constraint_definition, "c_table")
    table_obj = table_or_404(table)

    existing_column_description = describe_columns(table_obj)

    if len(existing_column_description) <= 0:
        raise APIError("Table does not exist")

    # There is a table named schema.table.
    sql = []
    changed = False

    if "ADD" in get_or_403(constraint_definition, "action"):
        ctype = get_or_403(constraint_definition, "constraint_type").lower()
        if ctype == "foreign key":
            columns = [
                get_column(c) for c in get_or_403(constraint_definition, "columns")
            ]

            refcolumns = [
                get_column(c) for c in get_or_403(constraint_definition, "refcolumns")
            ]

            constraint = ForeignKeyConstraint(columns, refcolumns)
        elif ctype == "primary key":
            columns = [
                get_column(c) for c in get_or_403(constraint_definition, "columns")
            ]
            constraint = PrimaryKeyConstraint(columns)
        elif ctype == "unique":
            columns = [
                get_column(c) for c in get_or_403(constraint_definition, "columns")
            ]
            constraint = UniqueConstraint(*columns)
            # FIXME: check permissions
        elif ctype == "check":
            raise APIError("Not supported")
        # FIXME: check permissions
        constraint.create(_get_engine())
        changed = True
    elif "DROP" in constraint_definition["action"]:
        sql.append(
            'ALTER TABLE "{schema}"."{table}" DROP CONSTRAINT "{constraint_name}"'.format(  # noqa
                schema=table_obj.oedb_schema,
                table=table_obj.name,
                constraint_name=constraint_definition["constraint_name"],
            )
        )

    sql_string = "".join(sql)

    result = perform_sql(sql_string)
    if changed or sql:
        table_obj.stamp_data_modified()
    return result


"""
ACTIONS FROM OLD API
"""


def __internal_select(query, context):
    context2 = dict(user=context.get("user"))
    # Opened and closed within this call, so it is not counted -- which also
    # matters because it runs beside the request's own connection, and a row
    # update would otherwise take two places in the limit for one request.
    context2.update(open_request_connection(context2))
    try:
        context2.update(open_cursor({}, context2))
        try:
            rows = data_search(query, context2)
            cursor = load_cursor_from_context(context2)
            rows["data"] = [x for x in cursor.fetchall()]
        finally:
            close_cursor({}, context2)
    finally:
        close_raw_connection({}, context2)
    return rows


def __change_rows(
    table_obj: Table, request, context, target_sa_table: "SATable", setter, fields=None
) -> dict:
    query: dict = {
        "from": {
            "type": "table",
            "schema": table_obj.oedb_schema,
            "table": table_obj.name,
        }
    }

    if "where" in request:
        query["where"] = request["where"]

    if fields:
        query["fields"] = [{"type": "column", "column": read_pgid(f)} for f in fields]

    user = context["user"].name

    rows = __internal_select(query, dict(context))

    message = request.get("message", None)
    meta_fields = list(set_meta_info("update", user, message).items())
    if fields is None:
        fields = [field[0] for field in rows["description"]]
    fields += [f[0] for f in meta_fields]

    sa_table = table_obj.get_oedb_table_proxy()._main_table.get_sa_table()

    pks = [c for c in sa_table.columns if c.primary_key]  # type: ignore

    inserts = []
    cursor = load_cursor_from_context(context)
    if rows["data"]:
        for row in rows["data"]:
            insert = []
            for key, value in list(zip(fields, row)) + meta_fields:
                if not is_pg_qual(key):
                    raise APIError("%s is not a PostgreSQL identifier" % key)
                if key in setter:
                    if not (key in pks and value != setter[key]):
                        value = setter[key]
                    else:
                        raise APIError("Primary keys must remain unchanged.")
                insert.append((key, value))

            inserts.append(dict(insert))
        # Add metadata for insertions
        query = target_sa_table.insert(values=inserts)
        execute_sqla(query, cursor)
    return {"rowcount": rows["rowcount"]}


def _drop_not_null_constraints_from_delete_meta_table(
    meta_table_delete: str, meta_schema: str
) -> None:
    # https://github.com/OpenEnergyPlatform/oeplatform/issues/1548
    # we only want id column (and meta colums, wich start with a "_")

    # find not nullable columns in meta tables
    query = f"""
    SELECT column_name
    FROM information_schema.columns
    WHERE table_name = '{meta_table_delete}'
    AND table_schema = '{meta_schema}'
    AND is_nullable = 'NO'
    """
    resp = _execute(_get_engine(), query).fetchall()
    column_names = [x[0] for x in resp] if resp else []
    # filter meta columns and id
    column_names = [
        c for c in column_names if c != ID_COLUMN_NAME and not c.startswith("_")
    ]

    if not column_names:
        # nothing to do
        return

    # drop not null from these columns
    col_drop = ", ".join(f'ALTER "{c}" DROP NOT NULL' for c in column_names)
    query = f'ALTER TABLE "{meta_schema}"."{meta_table_delete}" {col_drop};'
    _execute(_get_engine(), query)


def data_insert_check(table_obj: Table, values, context):
    with oedb_session() as session:
        query = (
            "SELECT array_agg(column_name::text) as columns, conname, "
            "   contype AS type "
            "FROM pg_constraint AS conkeys "
            "JOIN information_schema.constraint_column_usage AS ccu "
            "   ON ccu.constraint_name = conname "
            "WHERE table_name='{table}' "
            "   AND table_schema='{schema}' "
            "   AND conrelid='{schema}.{table}'::regclass::oid "
            "GROUP BY conname, contype;".format(
                table=table_obj.name, schema=table_obj.oedb_schema
            )
        )
        response = _execute(session, query)

        for constraint in response:
            columns = constraint.columns
            if constraint.type.lower() == "c":
                pass
            elif constraint.type.lower() == "f":
                pass
            elif constraint.type.lower() in ["u", "p"]:
                # Load data selected by the from_select-clause
                # TODO: I guess this should not be done this way.
                #       Use joins instead to avoid piping your results through
                #       python.
                if isinstance(values, Select):
                    values = _execute(_get_engine(), values)
                for row in values:
                    # TODO: This is horribly inefficient!
                    query = {
                        "from": {
                            "type": "table",
                            "table": table_obj.name,
                        },
                        "where": {
                            "type": "operator",
                            "operator": "AND",
                            "operands": [
                                {
                                    "operands": [
                                        {"type": "column", "column": c},
                                        (
                                            {"type": "value", "value": row[c]}
                                            if c in row
                                            else {"type": "value"}
                                        ),
                                    ],
                                    "operator": "=",
                                    "type": "operator",
                                }
                                for c in columns
                            ],
                        },
                        "fields": [{"type": "column", "column": f} for f in columns],
                    }
                    rows = __internal_select(query, context)
                    if rows["data"]:
                        raise APIError(
                            "Action violates constraint {cn}. "
                            "Failing row was {row}".format(
                                cn=constraint.conname,
                                row="("
                                + (
                                    ", ".join(
                                        str(row[c])
                                        for c in row
                                        if not c.startswith("_")
                                    )
                                ),
                            )
                            + ")"
                        )

        for column_name, column in describe_columns(table_obj).items():
            if not column.get("is_nullable", True):
                for row in values:
                    val = row.get(column_name, None)
                    if val is None or (isinstance(val, str) and val.lower() == "null"):
                        if column_name in row or not column.get("column_default", None):
                            # TODO: this error message is not clear to users. It is for
                            # example shown if the user attempts to upload a csv data
                            # and some id values from the csv are already available
                            # in the table.
                            raise APIError(
                                "Action violates not-null constraint on {col}. "
                                "Failing row was {row}. Please check if there are "
                                "id values in your upload data that are already "
                                "exist in the table. Primary key's cant be duplicated".format(  # noqa
                                    col=column_name,
                                    row="("
                                    + (
                                        ", ".join(
                                            str(row[c])
                                            for c in row
                                            if not c.startswith("_")
                                        )
                                    ),
                                )
                                + ")"
                            )


def execute_sqla(query, cursor: AbstractCursor | Session) -> None:
    dialect = _get_engine().dialect
    try:
        compiled = query.compile(dialect=dialect)
    except exc.SQLAlchemyError as e:
        raise APIError(repr(e))
    try:
        params = dict(compiled.params)
        for key, value in params.items():
            if isinstance(value, dict):
                if dialect._json_serializer is None:
                    params[key] = json.dumps(value)
                else:
                    params[key] = dialect._json_serializer(value)
        query = str(compiled)
        _execute(cursor, query, params)
    except exc.IdentifierError as e:
        raise APIError(str(e))
    except psycopg2.Error as e:
        cause = reflectable_cause(e)
        if cause is None:
            # Other DBAPIErrors should not be reflected to the client.
            raise
        raise APIError(cause)
    except Exception:
        raise


def analyze_columns(table_obj: Table):
    result = _execute(
        _get_engine(),
        "select column_name as id, data_type as type from information_schema.columns where table_name = '{table}' and table_schema='{schema}';".format(  # noqa
            schema=table_obj.oedb_schema, table=table_obj.name
        ),
    )
    return [{"id": get_or_403(r, "id"), "type": get_or_403(r, "type")} for r in result]


def clear_dict(d):
    return {
        k.replace(" ", "_"): d[k] if not isinstance(d[k], dict) else clear_dict(d[k])
        for k in d
    }


def move_publish(table_obj: Table, topic, embargo_period):
    """
    The issue about publishing datatables  in the context of the OEP
    is that tables must be moved physically in the postgreSQL database.
    We need to  move the table in the OEDB to update the data & we need
    to update the table registry in the OEP django database to keep the
    display information up to date.
    This function tackales this issue. It implements a procedure in witch
    the order of execturion matter as for example before updating the
    schema / datatopic it shall be published in we need to check if the
    table is already in that schema & if the table holds and open data
    license in its metadata.


    Implementation note:
        Currently we implemented two versions of the move functionality
        this will later be harmonized. See 'move'.

    Args:

    Returns:

    """

    validate_open_data_license = table_obj.validate_open_data_license()

    license_check = validate_open_data_license["status"]
    license_error = validate_open_data_license["error"]

    if not license_check:
        raise APIError(
            f"A issue with the license from the metadata was found: {license_error}"
        )

    if embargo_period in ["6_months", "1_year"]:
        duration_in_weeks = 26 if embargo_period == "6_months" else 52
        embargo, created = Embargo.objects.get_or_create(
            table=table_obj,
            defaults={
                "duration": embargo_period,
                "date_ended": datetime.now() + timedelta(weeks=duration_in_weeks),
            },
        )
        if not created:
            if embargo.date_started:
                embargo.duration = embargo_period
                embargo.date_ended = embargo.date_started + timedelta(
                    weeks=duration_in_weeks
                )
            else:
                embargo.duration = embargo_period
                embargo.date_started = datetime.now()
                embargo.date_ended = embargo.date_started + timedelta(
                    weeks=duration_in_weeks
                )
            embargo.save()
    elif embargo_period == "none":
        if Embargo.objects.filter(table=table_obj).exists():
            reset_embargo = Embargo.objects.get(table=table_obj)
            reset_embargo.delete()

    all_peer_reviews = PeerReview.objects.filter(table=table_obj)

    for peer_review in all_peer_reviews:
        peer_review.update_all_table_peer_reviews_after_table_moved(topic=topic)

    table_obj.set_is_published(topic_name=topic)


def get_table_oid(request: dict, context=None):
    table_obj = table_or_404_from_dict(request)
    engine = _get_engine()
    conn = engine.connect()
    try:
        result = engine.dialect.get_table_oid(
            conn,
            table_name=table_obj.name,
            schema=table_obj.oedb_schema,
        )
    except NoSuchTableError as e:
        raise ConnectionError(str(e))
    finally:
        conn.close()
    return result


def fetchall(context: dict):
    cursor = load_cursor_from_context(context)
    return cursor.fetchall()


def fetchmany(request: dict, context):
    cursor = load_cursor_from_context(context)
    return cursor.fetchmany(int(request["size"]))


def apply_changes(
    table_obj: Table,
    cursor: AbstractCursor | None = None,
    change_types: tuple = ("insert", "update", "delete"),
):
    """Apply changes from the meta tables to the actual table.

    Meta tables are :
    * _<NAME>_insert
    * _<NAME>_update
    * _<NAME>_delete

    Only the meta tables named in `change_types` are scanned, so callers that
    know which operation they just performed (e.g. a pure insert) don't pay
    for scanning the other meta tables.
    """

    def add_type(d, type):
        d["_type"] = type
        return d

    engine = _get_engine()

    artificial_connection = False
    connection: DBAPIConnection = engine.raw_connection()  # type: ignore TODO

    if cursor is None:
        artificial_connection = True
        cursor = cast(AbstractCursor, connection.cursor())  # type: ignore TODO

    try:
        columns = list(describe_columns(table_obj).keys())
        extended_columns = columns + ["_submitted", "_id"]

        # TODO:permission check is still done outside of this function,
        # so we pass user=None
        oedb_table = table_obj.get_oedb_table_proxy(user=None)

        meta_tables = {
            "insert": (oedb_table._insert_table, extended_columns),
            "update": (oedb_table._edit_table, extended_columns),
            "delete": (oedb_table._delete_table, ["_id", "id", "_submitted"]),
        }

        changes = []
        for change_type in change_types:
            meta_table, relevant_columns = meta_tables[change_type]
            meta_sa_table = meta_table.get_sa_table()
            _execute(
                cursor,
                'select * from "{schema}"."{table}" where _applied = FALSE;'.format(
                    schema=meta_sa_table.schema, table=meta_sa_table.name
                ),
            )
            changes += [
                add_type(
                    {
                        c.name: v
                        for c, v in zip(cursor.description, row)
                        if c.name in relevant_columns
                    },
                    change_type,
                )
                for row in cursor.fetchall()
            ]

        sa_table = oedb_table._main_table.get_sa_table()

        # ToDo: This may require some kind of dependency tree resolution
        prev_type = None
        change_batch = []
        for change in sorted(changes, key=lambda x: x["_submitted"]):
            distilled_change = {k: v for k, v in change.items() if k in columns}
            if prev_type and change["_type"] != prev_type:
                _apply_stack(cursor, sa_table, change_batch, prev_type)
                change_batch = []
            change_batch.append((distilled_change, change["_id"]))
            prev_type = change["_type"]
        if change_batch:
            _apply_stack(cursor, sa_table, change_batch, prev_type)
        if artificial_connection:
            connection.commit()
        if changes:
            table_obj.stamp_data_modified()
    except Exception:
        if artificial_connection:
            connection.rollback()
        raise
    finally:
        if artificial_connection:
            cursor.close()
            connection.close()


def _apply_stack(cursor: AbstractCursor, sa_table: "SATable", changes, change_type):
    distilled_change, rids = zip(*changes)
    if change_type == "insert":
        apply_insert(cursor, sa_table, distilled_change, rids)
    elif change_type == "update":
        apply_update(cursor, sa_table, distilled_change, rids)
    elif change_type == "delete":
        apply_deletion(cursor, sa_table, distilled_change, rids)


def set_applied(
    session: AbstractCursor | Session, sa_table: "SATable", rids, mode: int
):
    # TODO:permission check is still done outside of this function,
    # so we pass user=None
    oedb_table = Table.objects.get(name=sa_table.name).get_oedb_table_proxy(user=None)

    if mode == __INSERT:
        meta_sa_table = oedb_table._insert_table.get_sa_table()
    elif mode == __DELETE:
        meta_sa_table = oedb_table._delete_table.get_sa_table()
    elif mode == __UPDATE:
        meta_sa_table = oedb_table._edit_table.get_sa_table()
    else:
        raise NotImplementedError

    # Set-based comparison instead of an N-term OR chain; the extra
    # `_applied = FALSE` condition lets the partial index on unapplied
    # rows serve this update.
    update_query = (
        meta_sa_table.update()
        .where(meta_sa_table.c._id.in_(list(rids)))
        .where(meta_sa_table.c._applied == sql.false())
        .values(_applied=True)
    )
    execute_sqla(update_query, session)


def apply_insert(session: AbstractCursor | Session, sa_table: "SATable", rows, rids):
    logger.debug("apply inserts (%d)", len(rids))
    query = sa_table.insert().values(rows)
    execute_sqla(query, session)
    set_applied(session, sa_table, rids, __INSERT)


def apply_update(session: AbstractCursor | Session, sa_table, rows, rids):
    logger.debug("apply updates (%d)", len(rids))
    for row in rows:
        pks = [c.name for c in sa_table.columns if c.primary_key]
        query = sa_table.update(
            *[getattr(sa_table.c, pk) == row[pk] for pk in pks]
        ).values(row)
        execute_sqla(query, session)
    set_applied(session, sa_table, list(rids), __UPDATE)


def apply_deletion(session: AbstractCursor | Session, sa_table: "SATable", rows, rids):
    logger.debug("apply deletion (%d)", len(rids))
    for row in rows:
        query = sa_table.delete().where(
            *[getattr(sa_table.c, col) == row[col] for col in row]
        )
        execute_sqla(query, session)
    set_applied(session, sa_table, list(rids), __DELETE)


def update_meta_search(table: str) -> None:
    """
    TODO: also update JSONB index fields
    """
    table_obj = Table.objects.get(name=table)
    comment = str(dataedit.metadata.load_metadata_from_db(table=table))
    tags = [t.name for t in table_obj.tags.all()]
    s = " ".join(
        (
            *re.findall(r"\w+", table),
            *re.findall(r"\w+", comment),
            *(tag for tag in tags),
        )
    )

    table_obj.search = Func(Value(s), function="to_tsvector")
    table_obj.save()


def set_table_metadata(table: str, metadata):
    """saves metadata as json string on table comment.

    The one metadata write path: it also recomputes the stored Publish gate
    verdict (``Table.publishable``) and stamps ``Table.metadata_modified``,
    both in the same save.

    Args:
        table(str): name of table
        metadata: OEPMetadata or metadata object (dict) or metadata str
    """

    # ---------------------------------------
    # metadata parsing
    # ---------------------------------------

    # parse the metadata object (various types) into proper OEPMetadata instance
    metadata_oep, err = try_parse_metadata(metadata)
    if err:
        raise APIError(err)
    metadata_oep = metadata_oep or {}
    # compile OEPMetadata instance back into native python object (dict)
    # TODO: we should try to convert to the latest standard in this step?
    metadata_obj, err = try_validate_metadata(metadata_oep)
    if err:
        raise APIError(err)

    # ---------------------------------------
    # update the oemetadata field (JSONB) in django db
    # ---------------------------------------

    django_table_obj = Table.objects.get(name=table)
    django_table_obj.oemetadata = metadata_obj  # type: ignore
    # the Publish gate's verdict on the metadata just written, and when it
    # was written, saved with it
    django_table_obj.publishable = is_publishable(django_table_obj)
    django_table_obj.metadata_modified = timezone.now()
    django_table_obj.save()

    # ---------------------------------------
    # update the table human readable name after oemetadata is available
    # ---------------------------------------

    readable_table_name = django_table_obj.get_readable_table_name()
    django_table_obj.set_human_readable_name(
        current_name=django_table_obj.human_readable_name,
        readable_table_name=readable_table_name,
    )

    # ---------------------------------------
    # update search index
    # ---------------------------------------

    update_meta_search(table=table)


def get_single_table_size(table_obj: Table) -> dict | None:
    """
    Return size details for one table or None if not found.
    """

    sql = text("""
        SELECT
            :schema AS table_schema,
            :table  AS table_name,
            pg_relation_size(format('%I.%I', :schema, :table))                       AS table_bytes,
            pg_indexes_size(format('%I.%I', :schema, :table))                        AS index_bytes,
            pg_total_relation_size(format('%I.%I', :schema, :table))                 AS total_bytes,
            pg_size_pretty(pg_relation_size(format('%I.%I', :schema, :table)))       AS table_pretty,
            pg_size_pretty(pg_indexes_size(format('%I.%I', :schema, :table)))        AS index_pretty,
            pg_size_pretty(pg_total_relation_size(format('%I.%I', :schema, :table))) AS total_pretty
    """)  # noqa: E501

    with oedb_session() as sess:
        res = _execute(
            sess, sql, {"schema": table_obj.oedb_schema, "table": table_obj.name}
        )
        row = res.fetchone()
        if not row:
            return None
        d = dict(row.items())  # RowProxy -> dict
        for k in ("table_bytes", "index_bytes", "total_bytes"):
            d[k] = int(d[k])
        return d


def list_table_sizes() -> list[dict]:
    """
    List table sizes
    """
    oedb_schema = SCHEMA_DATA
    sql = text(f"""
        SELECT
            table_schema,
            table_name,
            pg_relation_size(format('%I.%I', table_schema, table_name))       AS table_bytes,
            pg_indexes_size(format('%I.%I', table_schema, table_name))        AS index_bytes,
            pg_total_relation_size(format('%I.%I', table_schema, table_name)) AS total_bytes,
            pg_size_pretty(pg_total_relation_size(format('%I.%I', table_schema, table_name))) AS total_pretty
        FROM information_schema.tables
        WHERE table_schema='{oedb_schema}'
          AND table_type = 'BASE TABLE'
        ORDER BY pg_total_relation_size(format('%I.%I', table_schema, table_name)) DESC
    """)  # noqa: E501

    with oedb_session() as sess:
        res = _execute(sess, sql)
        rows = res.fetchall() or []
        out = []
        for r in rows:
            m = dict(r.items())  # RowProxy -> dict
            for k in ("table_bytes", "index_bytes", "total_bytes"):
                m[k] = int(m[k])
            out.append(m)
        return out


def table_has_row_with_id(table: Table, id: int | str, id_col: str = "id") -> bool:
    query = text(f"""
        SELECT count(*)
        FROM "{table.oedb_schema}"."{table.name}"
        WHERE {id_col} = :id
        ;
    """)

    engine = _get_engine()
    with engine.connect() as conn:
        resp = _execute(conn, query, id=id)
        row = resp.fetchone()
        row_count = row[0] if row else 0

    return row_count > 0


def table_get_row_count(table: Table) -> int:
    query = text(f"""
        SELECT count(*)
        FROM "{table.oedb_schema}"."{table.name}"
        ;
    """)

    engine = _get_engine()
    with engine.connect() as conn:
        resp = _execute(conn, query)
        row = resp.fetchone()
        row_count = row[0] if row else 0

    return row_count


def table_get_approx_row_count(table: Table, precise_below: int = 0) -> int:
    """Get approximate number of rows quickly.

    Especially for huge tables, count(*) is slow,
    so we use reltuples.
    See https://www.postgresql.org/docs/current/catalog-pg-class.html
    This is useful for data preview in frontend, where its not a problem that actual
    number of rows is different because its paginated anywayss.
    See issue #1531
    """

    engine = _get_engine()
    # NOTE: cannot use :parameter, because we insert
    # table name. but its validated by constraints
    # on django table.name field

    query = text(f"""
        SELECT reltuples::bigint AS approx_row_count
        FROM pg_class
        WHERE oid = '"{table.oedb_schema}"."{table.name}"'::regclass
        ;
    """)

    with engine.connect() as conn:
        resp = _execute(conn, query)
        row = resp.fetchone()
        row_count = row[0] if row else 0

    if row_count >= precise_below:
        return row_count

    return table_get_row_count(table)


# -------------------------------------------------------------------------------------
# advanced api: functions will be wrapped in create_ajax_handler
#
# all functions must accept (request: dict, context: dict), but may have
# additional kwargs
#
# -------------------------------------------------------------------------------------


def get_schema_names(
    request: dict | None = None, context: dict | None = None
) -> list[str]:
    # TODO: can we remove this endpoint?
    return [SCHEMA_DATA, SCHEMA_DEFAULT_TEST_SANDBOX]


def get_table_names(
    request: dict | None = None, context: dict | None = None
) -> list[str]:
    return [t.name for t in Table.objects.all()]


def has_schema(request: dict, context: dict | None = None) -> bool:
    # TODO can we remove this endpoint
    return request.get("schema") in get_schema_names()


def data_search(request: dict, context: dict | None = None) -> dict:
    query = parse_select(request)
    cursor = load_cursor_from_context(context or {})
    execute_sqla(query, cursor)

    description = [
        [
            col.name,
            col.type_code,
            col.display_size,
            col.internal_size,
            col.precision,
            col.scale,
            col.null_ok,
        ]
        for col in cursor.description
    ]
    result = {"description": description, "rowcount": cursor.rowcount}
    return result


# advanced api functions with table in request


def data_insert(request: dict, context: dict) -> dict:
    cursor = load_cursor_from_context(context)
    # If the insert request is not for a meta table, change the request to do so
    table_obj = table_or_404_from_dict(request)

    assert_permission(user=context["user"], table=table_obj, permission=WRITE_PERM)

    # FIXME: permission check is still done outside of this function,
    # so we pass user=None
    table_obj = Table.objects.get(name=table_obj.name)
    insert_sa_table = table_obj.get_oedb_table_proxy()._insert_table.get_sa_table()

    # request["table"] = insert_sa_table.name
    # request["schema"] = insert_sa_table.schema

    query, values = parse_insert(insert_sa_table, request, context)
    data_insert_check(table_obj, values, context)
    execute_sqla(query, cursor)
    description = cursor.description
    response = {}
    if description:
        response["description"] = [
            [
                col.name,
                col.type_code,
                col.display_size,
                col.internal_size,
                col.precision,
                col.scale,
                col.null_ok,
            ]
            for col in description
        ]
    response["rowcount"] = cursor.rowcount

    apply_changes(table_obj, cursor, change_types=("insert",))

    return response


def data_delete(request: dict, context: dict) -> dict:
    table_obj = table_or_404_from_dict(request)

    assert_permission(user=context["user"], table=table_obj, permission=DELETE_PERM)

    # TODO:permission check is still done outside of this function,
    # so we pass user=None
    sa_table_delete = (
        Table.objects.get(name=table_obj.name)
        .get_oedb_table_proxy(user=None)
        ._delete_table.get_sa_table()
    )
    setter = []
    cursor = load_cursor_from_context(context)

    _drop_not_null_constraints_from_delete_meta_table(
        sa_table_delete.name, sa_table_delete.schema
    )

    result = __change_rows(table_obj, request, context, sa_table_delete, setter, ["id"])
    apply_changes(table_obj, cursor, change_types=("delete",))
    return result


def data_update(request: dict, context: dict) -> dict:
    table_obj = table_or_404_from_dict(request)

    assert_permission(user=context["user"], table=table_obj, permission=WRITE_PERM)

    # TODO:permission check is still done outside of this function,
    # so we pass user=None
    sa_table_edit = (
        Table.objects.get(name=table_obj.name)
        .get_oedb_table_proxy(user=None)
        ._edit_table.get_sa_table()
    )
    setter = get_or_403(request, "values")
    if isinstance(setter, list):
        if "fields" not in request:
            raise APIError("values passed in list format without field info")
        field_names = [read_pgid(d["column"]) for d in request["fields"]]
        setter = dict(zip(field_names, setter))
    cursor = load_cursor_from_context(context)  # TODO:
    result = __change_rows(table_obj, request, context, sa_table_edit, setter)
    apply_changes(table_obj, cursor, change_types=("update",))
    return result


BULK_UPLOAD_DELIMITERS = {"comma": ",", "semicolon": ";", "tab": "\t"}
_BULK_UPLOAD_HEADER_CHUNK = 8192
_BULK_UPLOAD_MAX_HEADER_BYTES = 1024 * 1024
# generous sanity bound for explicitly uploaded ids: far above any real
# dataset, far below the bigint maximum - a single upload must not be able
# to exhaust a table's id sequence for every future insert
BULK_UPLOAD_MAX_ID = 2**48


class _BulkUploadTooLarge(Exception):
    """Raised mid-stream when an upload exceeds the decompressed size cap."""


class _ChainedStream:
    """File-like object serving buffered bytes first, then an inner stream.

    Used to hand the request body to COPY FROM STDIN after the CSV header
    line has already been consumed from it. Counts the bytes it serves
    (for the Bulk Load Event audit record) and enforces the decompressed
    size cap - counting AFTER decompression is what neutralises gzip bombs.
    """

    def __init__(
        self,
        head: bytes,
        tail,
        max_bytes=None,
        initial_bytes: int = 0,
        stall_detector=None,
    ):
        self._head = head
        self._tail = tail
        self._max_bytes = max_bytes
        self._initial_bytes = initial_bytes
        self._stall_detector = stall_detector
        self.bytes_served = 0
        # psycopg2 stringifies exceptions raised in read() into a generic
        # "error in .read() call" psycopg2.Error, so the caller checks this
        # flag to recognize a size-cap abort
        self.too_large = False

        # time spent serving reads = client transfer + decompression, i.e.
        # the "transfer" phase of the upload (COPY itself is wall - this)
        self.seconds_serving = 0.0

    def read(self, size: int = -1) -> bytes:
        started = time.perf_counter()
        if size is None or size < 0:
            data, self._head = self._head, b""
            data += self._tail.read() if self._tail else b""
        else:
            data = self._head[:size]
            self._head = self._head[size:]
            if len(data) < size and self._tail:
                data += self._tail.read(size - len(data))
        self.bytes_served += len(data)
        self.seconds_serving += time.perf_counter() - started
        if (
            self._max_bytes is not None
            and self._initial_bytes + self.bytes_served > self._max_bytes
        ):
            self.too_large = True
            raise _BulkUploadTooLarge()
        if self._stall_detector is not None:
            self._stall_detector.check(self._initial_bytes + self.bytes_served)
        return data


def _attach_bulk_error_info(
    error: APIError, error_class: str, bytes_received: int, timings: dict | None = None
):
    if not hasattr(error, "bulk_error_class"):
        error.bulk_error_class = error_class
        error.bulk_bytes_received = bytes_received
        error.bulk_timings = timings or {}
    return error


def _bulk_gzip_error(
    e: Exception, bytes_received: int, timings: dict | None = None
) -> APIError:
    return _attach_bulk_error_info(
        APIError("Request body is not valid gzip: %s" % e, 400),
        BulkLoadEvent.STATUS_VALIDATION_ERROR,
        bytes_received,
        timings=timings,
    )


def _read_csv_header(stream) -> tuple[bytes, bytes, int]:
    """Consume the first line from the stream without buffering the body.

    Returns (header_line_without_newline, remainder_bytes_already_read,
    bytes_consumed_by_the_header_itself).
    """
    buffer = b""
    while b"\n" not in buffer:
        chunk = stream.read(_BULK_UPLOAD_HEADER_CHUNK) if stream else b""
        if not chunk:
            break
        buffer += chunk
        if len(buffer) > _BULK_UPLOAD_MAX_HEADER_BYTES:
            raise _attach_bulk_error_info(
                APIError("CSV header line too long", 400),
                BulkLoadEvent.STATUS_VALIDATION_ERROR,
                len(buffer),
            )
    if not buffer:
        raise APIError("Bulk upload requires a non-empty CSV body", 400)
    if buffer.startswith(b"\xef\xbb\xbf"):  # strip UTF-8 BOM (e.g. Excel exports)
        buffer = buffer[3:]
    header, _sep, remainder = buffer.partition(b"\n")
    header_bytes = len(buffer) - len(remainder)
    return header.rstrip(b"\r"), remainder, header_bytes


def _parse_bulk_upload_columns(
    header_line: bytes, delimiter: str, table_obj: Table
) -> list:
    try:
        header_text = header_line.decode("utf-8")
    except UnicodeDecodeError:
        raise APIError("CSV header is not valid UTF-8", 400)
    columns = next(csv.reader(io.StringIO(header_text), delimiter=delimiter), [])
    columns = [c.strip() for c in columns if c.strip()]
    if not columns:
        raise APIError("CSV header contains no column names", 400)

    duplicates = sorted(c for c, n in Counter(columns).items() if n > 1)
    if duplicates:
        raise APIError(
            "CSV header contains duplicate column names: %s" % ", ".join(duplicates),
            400,
        )

    table_columns = describe_columns(table_obj)
    unknown = [c for c in columns if c not in table_columns]
    if unknown:
        raise APIError(
            "CSV header names columns that do not exist in table '%s': %s"
            % (table_obj.name, ", ".join(unknown)),
            400,
        )

    # NOT NULL columns without a default must be present in the CSV,
    # otherwise the upload is doomed - reject before streaming the body
    missing_required = sorted(
        name
        for name, info in table_columns.items()
        if name not in columns
        and not info.get("is_nullable")
        and not info.get("column_default")
    )
    if missing_required:
        raise APIError(
            "CSV header is missing required columns (NOT NULL without default): %s"
            % ", ".join(missing_required),
            400,
        )
    return columns, table_columns


def bulk_upload_csv(
    table_obj: Table,
    stream,
    delimiter_name: str | None,
    gzipped: bool = False,
    max_bytes: int | None = None,
) -> dict:
    """Bulk Upload (issue #2362): stream a CSV body into the main table.

    Uses COPY FROM STDIN and deliberately bypasses the edit-journal meta
    tables - bulk-loaded rows have no per-row change history. The whole
    upload runs in one transaction: it lands completely or not at all.
    The CSV header (required) maps columns by name; the delimiter must be
    passed explicitly, it is never inferred. A gzipped body is decompressed
    in streaming fashion; `max_bytes` caps the DECOMPRESSED size.

    Returns a stats dict: rows, bytes_received (decompressed), id_min,
    id_max, and phase timings (transfer_s, copy_s, setval_s). On failure
    raises APIError carrying bulk_error_class, bulk_bytes_received and
    bulk_timings for the caller's Bulk Load Event record and log line.
    """
    header_bytes = 0
    remainder = b""
    header_started = time.perf_counter()
    try:
        delimiter = BULK_UPLOAD_DELIMITERS.get(delimiter_name or "")
        if delimiter is None:
            raise APIError(
                "Bulk upload requires a 'delimiter' parameter, one of: %s"
                % ", ".join(sorted(BULK_UPLOAD_DELIMITERS)),
                400,
            )
        if gzipped and stream is not None:
            # streaming decompression: GzipFile.read(n) pulls compressed
            # chunks as needed, never materializing the whole body
            stream = gzip.GzipFile(fileobj=stream, mode="rb")
        header_line, remainder, header_bytes = _read_csv_header(stream)
        columns, table_columns = _parse_bulk_upload_columns(
            header_line, delimiter, table_obj
        )
    except (gzip.BadGzipFile, EOFError, zlib.error) as e:
        raise _bulk_gzip_error(
            e, 0, timings={"transfer_s": time.perf_counter() - header_started}
        )
    except APIError as e:
        # bytes actually received so far: header plus any body bytes that
        # arrived in the same chunks (best-effort abuse-visibility signal)
        raise _attach_bulk_error_info(
            e,
            BulkLoadEvent.STATUS_VALIDATION_ERROR,
            header_bytes + len(remainder),
            timings={"transfer_s": time.perf_counter() - header_started},
        )
    header_seconds = time.perf_counter() - header_started

    # identifiers are safe: whitelisted against the table's actual columns
    column_list = ", ".join('"%s"' % c.replace('"', '""') for c in columns)
    sa_table = table_obj.get_oedb_table_proxy(user=None)._main_table.get_sa_table()
    qualified_table = _quoted_table_name(sa_table)
    # FORCE_NULL on all uploaded columns: an empty field is NULL whether
    # quoted or not. Deliberate deviation from COPY's native CSV rule
    # (quoted "" = empty string) - many writers quote every field and would
    # silently store empty strings instead of NULLs otherwise.
    copy_sql = (
        "COPY %s (%s) FROM STDIN WITH "
        "(FORMAT csv, DELIMITER '%s', FORCE_NULL (%s))"
        % (qualified_table, column_list, delimiter, column_list)
    )

    engine = _get_engine()
    connection = engine.raw_connection()
    stall_detector = default_stall_detector()
    body_stream = _ChainedStream(
        remainder,
        stream,
        max_bytes=max_bytes,
        initial_bytes=header_bytes,
        stall_detector=stall_detector,
    )
    id_min = id_max = None
    copy_wall_seconds = setval_seconds = 0.0

    def snapshot_timings():
        # transfer = header read + time inside stream reads (client I/O and
        # decompression); copy = COPY wall time minus that transfer share
        transfer = header_seconds + body_stream.seconds_serving
        return {
            "transfer_s": transfer,
            "copy_s": max(0.0, copy_wall_seconds - body_stream.seconds_serving),
            "setval_s": setval_seconds,
        }

    try:
        cursor = connection.cursor()
        try:
            _set_bulk_upload_session_timeouts(cursor)
            id_uploaded = ID_COLUMN_NAME in columns
            pre_upload_max_id = None
            if id_uploaded:
                pre_upload_max_id = _bulk_upload_table_max_id(cursor, qualified_table)
            copy_started = time.perf_counter()
            try:
                cursor.copy_expert(copy_sql, body_stream)
            finally:
                # capture wall time even when COPY raises, so failure log
                # lines attribute the time truthfully instead of copy_s=0
                copy_wall_seconds = time.perf_counter() - copy_started
            row_count = cursor.rowcount
            setval_started = time.perf_counter()
            if id_uploaded:
                _enforce_bulk_upload_id_contract(
                    cursor, qualified_table, pre_upload_max_id
                )
            if ID_COLUMN_NAME in table_columns:
                id_min, id_max = _bulk_upload_loaded_id_range(cursor, qualified_table)
            setval_seconds = time.perf_counter() - setval_started
        finally:
            cursor.close()
        connection.commit()
    except (gzip.BadGzipFile, EOFError, zlib.error) as e:
        connection.rollback()
        raise _bulk_gzip_error(
            e, header_bytes + body_stream.bytes_served, timings=snapshot_timings()
        )
    except APIError as e:
        connection.rollback()
        raise _attach_bulk_error_info(
            e,
            BulkLoadEvent.STATUS_VALIDATION_ERROR,
            header_bytes + body_stream.bytes_served,
            timings=snapshot_timings(),
        )
    except (psycopg2.Error, _BulkUploadTooLarge, BulkUploadStalled) as e:
        connection.rollback()
        # aborts raised inside COPY's read() surface as a generic
        # psycopg2.Error, so the flags decide which failure this really is
        if body_stream.too_large:
            raise _attach_bulk_error_info(
                APIError(
                    "Bulk upload exceeds the maximum of %d bytes (decompressed). "
                    "Nothing was inserted - split the dataset into smaller "
                    "uploads." % max_bytes,
                    413,
                ),
                BulkLoadEvent.STATUS_SIZE_CAP,
                header_bytes + body_stream.bytes_served,
                timings=snapshot_timings(),
            )
        if stall_detector.stalled:
            raise _attach_bulk_error_info(
                APIError(
                    "Bulk upload aborted: the transfer rate fell below the "
                    "required minimum. Nothing was inserted - retry on a "
                    "faster connection or split the dataset.",
                    408,
                ),
                BulkLoadEvent.STATUS_STALL,
                header_bytes + body_stream.bytes_served,
                timings=snapshot_timings(),
            )
        raise _attach_bulk_error_info(
            APIError(_bulk_upload_error_message(e), 400),
            BulkLoadEvent.STATUS_COPY_ERROR,
            header_bytes + body_stream.bytes_served,
            timings=snapshot_timings(),
        )
    finally:
        connection.close()
    return {
        "rows": row_count,
        "bytes_received": header_bytes + body_stream.bytes_served,
        "id_min": id_min,
        "id_max": id_max,
        "timings": snapshot_timings(),
    }


def _set_bulk_upload_session_timeouts(cursor) -> None:
    """SET LOCAL both timeouts: scoped to the upload's transaction, so the
    pooled connection is clean for its next user. statement_timeout bounds
    the COPY itself; idle_in_transaction_session_timeout kills the
    transaction if the client goes silent between protocol messages."""
    # fallbacks mirror the settings defaults and must never be 0 (=disabled):
    # a missing setting must fail closed, not remove the guard
    cursor.execute(
        "SET LOCAL statement_timeout = %d; "
        "SET LOCAL idle_in_transaction_session_timeout = %d;"
        % (
            int(
                getattr(
                    django_conf_settings,
                    "BULK_UPLOAD_STATEMENT_TIMEOUT_MS",
                    60 * 60 * 1000,
                )
            ),
            int(
                getattr(
                    django_conf_settings, "BULK_UPLOAD_IDLE_TX_TIMEOUT_MS", 60 * 1000
                )
            ),
        )
    )


def _bulk_upload_loaded_id_range(cursor, qualified_table: str):
    """min/max id of the rows inserted by the current transaction.

    Identified via xmin, so it is exact for both explicit and
    sequence-assigned ids. Costs a scan of the table inside the upload's
    transaction - acceptable for now; revisit if it shows up in the
    per-attempt phase timings.
    """
    cursor.execute(
        'SELECT min("%s"), max("%s") FROM %s WHERE xmin = pg_current_xact_id()::xid'
        % (ID_COLUMN_NAME, ID_COLUMN_NAME, qualified_table)
    )
    return cursor.fetchone()


def _quoted_table_name(sa_table: "SATable") -> str:
    return '"%s"."%s"' % (
        str(sa_table.schema).replace('"', '""'),
        sa_table.name.replace('"', '""'),
    )


def _bulk_upload_table_max_id(cursor, qualified_table: str):
    cursor.execute('SELECT max("%s") FROM %s' % (ID_COLUMN_NAME, qualified_table))
    return cursor.fetchone()[0]


def _enforce_bulk_upload_id_contract(
    cursor, qualified_table: str, pre_upload_max_id
) -> None:
    """After an id-bearing upload: reject absurd ids, then advance the id
    sequence past the loaded ids so subsequent row inserts cannot collide.

    Runs inside the upload's transaction on the table's state including the
    freshly copied rows. The sanity bound only judges ids introduced by THIS
    upload (a pre-existing id above the bound must not block future uploads).
    The sequence never moves backwards.
    """
    cursor.execute(
        "SELECT pg_get_serial_sequence(%s, %s)", (qualified_table, ID_COLUMN_NAME)
    )
    row = cursor.fetchone()
    sequence = row[0] if row else None
    if not sequence:
        return
    max_id = _bulk_upload_table_max_id(cursor, qualified_table)
    if max_id is None:
        return
    upload_raised_max = pre_upload_max_id is None or max_id > pre_upload_max_id
    if max_id > BULK_UPLOAD_MAX_ID and upload_raised_max:
        raise APIError(
            "Bulk upload rejected: id %d exceeds the allowed maximum of %d - "
            "ids this large would exhaust the table's id sequence"
            % (max_id, BULK_UPLOAD_MAX_ID),
            400,
        )
    # serialize concurrent bulk uploads on this sequence: setval is
    # non-transactional, so two racing GREATEST reads could otherwise move
    # the sequence backwards; the advisory lock is released on commit/rollback
    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (sequence,))
    # sequence name comes from postgres itself (pg_get_serial_sequence),
    # safe to interpolate; GREATEST keeps the sequence from moving backwards
    cursor.execute(
        "SELECT setval(%%s, GREATEST(%%s::bigint, (SELECT last_value FROM %s)))"
        % sequence,
        (sequence, max_id),
    )


def _bulk_upload_error_message(e: psycopg2.Error) -> str:
    """Data-level error message with the CSV location - never raw SQL,
    server context dumps, or internal paths."""
    diag = getattr(e, "diag", None)
    primary = getattr(diag, "message_primary", None)
    if not primary:
        # no server diagnostics (e.g. connection lost mid-COPY): str(e) may
        # contain socket paths or other internals - keep it generic instead
        primary = "a database error occurred"
    primary = primary.strip().splitlines()[0]
    context = getattr(diag, "context", None) or ""
    location = ""
    match = re.search(r"COPY [^,]+, line (\d+)(?:, column ([^:]+))?", context)
    if match:
        # +1 because postgres counts data lines and the CSV's line 1 is
        # the header (which never reaches COPY)
        location = " (CSV line %d" % (int(match.group(1)) + 1)
        if match.group(2):
            location += ", column %s" % match.group(2).strip()
        location += ")"
    return "Bulk upload failed, nothing was inserted: %s%s" % (primary, location)


def has_table(request: dict, context: dict | None = None) -> bool:
    table = get_or_403(request, "table")
    return Table.objects.filter(name=table).exists()


def get_view_names(request: dict, context: dict | None = None) -> list[str]:
    return []


def get_view_definition(request: dict, context: dict | None = None) -> None:
    # TODO: can we remove this endpoint?
    # it actually just returns the schema names!
    return None


def get_columns(request: dict, context: dict | None = None) -> dict:
    engine = _get_engine()
    connection: Connection = engine.connect()

    table_obj = table_or_404_from_dict(request)

    # We need to translate the info_cache from a json-friendly format to the
    # conventional one
    info_cache = None
    if request.get("info_cache"):
        info_cache = {
            ("get_columns", tuple(k.split("+")), tuple()): v
            for k, v in request.get("info_cache", {}).items()
        }

    try:
        table_oid = engine.dialect.get_table_oid(
            connection,
            table_name=table_obj.name,
            schema=table_obj.oedb_schema,
            info_cache=info_cache,
        )
    except NoSuchTableError as e:
        raise ConnectionError(str(e))
    SQL_COLS = """
                SELECT a.attname,
                  pg_catalog.format_type(a.atttypid, a.atttypmod),
                  (SELECT pg_catalog.pg_get_expr(d.adbin, d.adrelid)
                    FROM pg_catalog.pg_attrdef d
                   WHERE d.adrelid = a.attrelid AND d.adnum = a.attnum
                   AND a.atthasdef)
                  AS DEFAULT,
                  a.attnotnull, a.attnum, a.attrelid as table_oid
                FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = :table_oid
                AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum
            """
    s = sql.text(
        SQL_COLS,
        bindparams=[sql.bindparam("table_oid", type_=sa_types.Integer)],
        typemap={"attname": sa_types.Unicode, "default": sa_types.Unicode},
    )
    c = _execute(connection, s, table_oid=table_oid)
    rows = c.fetchall() or []

    domains = engine.dialect._load_domains(connection)

    enums = dict(
        (
            (
                "%s.%s" % (rec["schema"], rec["name"])
                if not rec["visible"]
                else rec["name"]
            ),
            rec,
        )
        for rec in engine.dialect._load_enums(connection, schema="*")
    )

    columns = [
        (name, format_type, default, notnull, attnum, table_oid)
        for name, format_type, default, notnull, attnum, table_oid in rows
    ]

    # format columns
    return {"columns": columns, "domains": domains, "enums": enums}


def get_pk_constraint(request: dict, context: dict | None = None) -> dict:
    table_obj = table_or_404_from_dict(request)

    engine = _get_engine()
    conn = engine.connect()

    try:
        result = engine.dialect.get_pk_constraint(
            conn, table_name=table_obj.name, schema=table_obj.oedb_schema
        )
    finally:
        conn.close()
    return result


def get_foreign_keys(request: dict, context: dict | None = None) -> dict:
    engine = _get_engine()
    conn = engine.connect()

    table_obj = table_or_404_from_dict(request)

    try:
        result = engine.dialect.get_foreign_keys(
            conn,
            table_name=table_obj.name,
            schema=table_obj.oedb_schema,
            postgresql_ignore_search_path=request.pop(
                "postgresql_ignore_search_path", False
            ),
        )
    finally:
        conn.close()
    return result


def get_indexes(request: dict, context: dict | None = None) -> dict:
    table_obj = table_or_404_from_dict(request)

    engine = _get_engine()
    conn = engine.connect()
    try:
        result = engine.dialect.get_indexes(
            conn, table_name=table_obj.name, schema=table_obj.oedb_schema
        )
    finally:
        conn.close()
    return result


def get_unique_constraints(request: dict, context: dict | None = None) -> dict:
    table_obj = table_or_404_from_dict(request)
    request["schema"] = table_obj.oedb_schema

    engine = _get_engine()
    conn = engine.connect()
    try:
        result = engine.dialect.get_foreign_keys(
            conn, table_name=table_obj.name, schema=table_obj.oedb_schema
        )
    finally:
        conn.close()
    return result


# advanced api functions without table in request


def get_isolation_level(request: dict, context: dict) -> dict:
    engine = _get_engine()
    cursor = load_cursor_from_context(context)
    result = engine.dialect.get_isolation_level(cursor)
    return result


def set_isolation_level(request: dict, context: dict) -> dict:
    level = request.get("level", None)
    engine = _get_engine()
    cursor = load_cursor_from_context(context)
    try:
        engine.dialect.set_isolation_level(cursor, level)
    except exc.ArgumentError as ae:
        return response_error(str(ae))
    return __response_success()


def do_begin_twophase(request: dict, context: dict) -> dict:
    xid = request.get("xid", None)
    engine = _get_engine()
    cursor = load_cursor_from_context(context)
    engine.dialect.do_begin_twophase(cursor, xid)
    return __response_success()


def do_prepare_twophase(request: dict, context: dict) -> dict:
    xid = request.get("xid", None)
    engine = _get_engine()
    cursor = load_cursor_from_context(context)
    engine.dialect.do_prepare_twophase(cursor, xid)
    return __response_success()


def do_rollback_twophase(request: dict, context: dict) -> dict:
    xid = request.get("xid", None)
    is_prepared = request.get("is_prepared", True)
    recover = request.get("recover", False)
    engine = _get_engine()
    cursor = load_cursor_from_context(context)
    engine.dialect.do_rollback_twophase(
        cursor, xid, is_prepared=is_prepared, recover=recover
    )
    return __response_success()


def do_commit_twophase(request: dict, context: dict) -> dict:
    xid = request.get("xid", None)
    is_prepared = request.get("is_prepared", True)
    recover = request.get("recover", False)
    engine = _get_engine()
    cursor = load_cursor_from_context(context)
    engine.dialect.do_commit_twophase(
        cursor, xid, is_prepared=is_prepared, recover=recover
    )
    return __response_success()


def do_recover_twophase(request: dict, context: dict) -> dict:
    engine = _get_engine()
    cursor = load_cursor_from_context(context)
    return engine.dialect.do_commit_twophase(cursor)


def open_raw_connection(request: dict, context: dict) -> dict:
    session_context = SessionContext(owner=context.get("user"))
    return {"connection_id": session_context.connection._id}


def open_request_connection(context: dict) -> dict:
    """Open a connection for one request that brought none of its own.

    Unlike `open_raw_connection`, which serves `advanced/connection/open`, this
    one is closed when the request ends, so it does not count against the
    connection limits -- see `api/sessions.py` and issue #2492.
    """
    session_context = SessionContext(owner=context.get("user"), counted=False)
    return {"connection_id": session_context.connection._id}


def commit_raw_connection(request: dict, context: dict) -> dict:
    connection = load_session_from_context(context).connection
    connection.commit()
    return __response_success()


# Ending a session this server no longer holds is already done, so neither of
# these rebuilds one: a rebuilt session would take a place in the connection
# limit, and a client at its limit could then free nothing.


def rollback_raw_connection(request: dict, context: dict) -> dict:
    session = load_session_from_context(context, rebuild=False)
    if session:
        session.rollback()
    return __response_success()


def close_raw_connection(request: dict, context: dict) -> dict:
    session = load_session_from_context(context, rebuild=False)
    if session:
        session.close()
    return __response_success()


def open_cursor(request: dict, context: dict, named: bool = False) -> dict:
    session_context = load_session_from_context(context)
    cursor_id = session_context.open_cursor(named=named)
    return {"cursor_id": cursor_id}


def close_cursor(request: dict, context: dict) -> dict:
    session_context = load_session_from_context(context)
    cursor_id = int(context["cursor_id"])
    session_context.close_cursor(cursor_id)
    return {"cursor_id": cursor_id}


def fetchone(request: dict, context: dict) -> list | None:
    cursor = load_cursor_from_context(context)
    row = cursor.fetchone()
    if row:
        row = [translate_fetched_cell(cell) for cell in row]
        return row
    else:
        return row


# -------------------------------------------------------------------------------------
# temporarily extracted functions doing sqlalchemy execute
# -------------------------------------------------------------------------------------


def _execute(
    con: Session | Engine | Connection | AbstractCursor,
    sql: Executable | str,
    *args,
    **kwargs,
) -> ResultProxy:
    response = con.execute(sql, *args, **kwargs)  # type: ignore
    # Note: cast is only for type checking,
    # should disappear once we migrate to sqlalchemy >= 1.4
    response = cast(ResultProxy, response)
    return response
