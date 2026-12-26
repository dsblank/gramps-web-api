#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2024      David Straub
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#

"""Database Transaction history endpoints."""

import hashlib
import json
from typing import Dict

from flask import Response
from flask_jwt_extended import get_jwt_identity
from gramps.gen.db.dbconst import KEY_TO_CLASS_MAP, TXNADD, TXNDEL, TXNUPD
from marshmallow import Schema
from webargs import fields, validate

from ...auth import get_all_user_details
from ...auth.const import PERM_ADD_OBJ, PERM_DEL_OBJ, PERM_EDIT_OBJ, PERM_VIEW_PRIVATE
from ...types import ResponseReturnValue
from ..auth import require_permissions
from ..cache import get_user_dict
from ..tasks import (
    AsyncResult,
    make_task_response,
    find_undo_conflicts,
    run_task,
    undo_transaction,
)
from ..util import (
    abort_with_message,
    get_db_handle,
    get_tree_from_jwt_or_fail,
)
from ..blueprint import api_blueprint
from . import ProtectedResource
from .schemas import HistoryUserSchema, ObjectChangeSchema, UndoTransactionSchema
from .util import etag_unchanged

trans_code = {"delete": TXNDEL, "add": TXNADD, "update": TXNUPD}
OBJECT_CLASSES = sorted(set(KEY_TO_CLASS_MAP.values()))


class TransactionsHistoryQueryArgs(Schema):
    """Query arguments for GET /transactions/history/."""

    old = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data before the change."
        },
    )
    new = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data after the change."
        },
    )
    page = fields.Integer(
        load_default=0,
        validate=validate.Range(min=1),
        metadata={
            "description": "Page number of the result subset to return. If omitted, all results are returned."
        },
    )
    pagesize = fields.Integer(
        load_default=20,
        validate=validate.Range(min=1),
        metadata={"description": "Number of items per page when pagination is active."},
    )
    sort = fields.Str(
        validate=validate.Length(min=1),
        metadata={
            "description": "Sort order for transactions. Use 'id' for ascending or '-id' for descending."
        },
    )
    before = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only transactions committed before this time."
        },
    )
    after = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only transactions committed after this time."
        },
    )
    before_id = fields.Integer(
        load_default=None,
        validate=validate.Range(min=0),
        metadata={
            "description": "Transaction ID; if provided, return only transactions with an id strictly less than this value. Unlike the timestamp-based `before`/`after` cursor, this is exact and has no floating-point precision loss."
        },
    )
    after_id = fields.Integer(
        load_default=None,
        validate=validate.Range(min=0),
        metadata={
            "description": "Transaction ID; if provided, return only transactions with an id strictly greater than this value. Unlike the timestamp-based `before`/`after` cursor, this is exact and has no floating-point precision loss. 0 means 'from the beginning'."
        },
    )
    user = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.Length(min=1),
        metadata={
            "description": "Comma-delimited user names; if provided, return only transactions made by these users. Names that are not a user of this tree match nothing."
        },
    )


class TransactionsHistoryResource(ProtectedResource):
    """Resource for database transaction history."""

    @api_blueprint.response(200, UndoTransactionSchema(many=True))
    @api_blueprint.arguments(TransactionsHistoryQueryArgs, location="query")
    def get(self, args: Dict) -> Response:
        """Return a list of transactions."""
        require_permissions([PERM_VIEW_PRIVATE])
        db_handle = get_db_handle()
        undodb = db_handle.undodb

        # the ETag covers the resolved IDs: renaming a user changes what a name
        # matches without necessarily changing the matching count
        user_ids = resolve_user_ids(args.get("user"))
        max_id, count = undodb.get_transactions_state(
            before=args["before"],
            after=args["after"],
            before_id=args["before_id"],
            after_id=args["after_id"],
            user_ids=user_ids,
        )
        etag = transactions_etag({**args, "user_ids": user_ids}, max_id, count)
        if etag_unchanged(etag):
            return transactions_response(None, count=count, etag=etag)

        ascending = args.get("sort") != "-id"
        transactions, count = undodb.get_transactions(
            page=args["page"],
            pagesize=args["pagesize"],
            old_data=args["old"],
            new_data=args["new"],
            ascending=ascending,
            before=args["before"],
            after=args["after"],
            before_id=args["before_id"],
            after_id=args["after_id"],
            user_ids=user_ids,
            known_count=count,
        )

        # replace user IDs by user name
        user_dict = get_user_dict(transaction_user_ids(transactions))
        transactions = [
            fix_transaction_user(transaction, user_dict) for transaction in transactions
        ]
        return transactions_response(json.dumps(transactions), count=count, etag=etag)


class ObjectHistoryQueryArgs(Schema):
    """Query arguments for GET /transactions/history/objects/<obj_class>/<obj_handle>/."""

    old = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data before the change."
        },
    )
    new = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data after the change."
        },
    )
    page = fields.Integer(
        load_default=0,
        validate=validate.Range(min=1),
        metadata={
            "description": "Page number of the result subset to return. If omitted, all results are returned."
        },
    )
    pagesize = fields.Integer(
        load_default=20,
        validate=validate.Range(min=1),
        metadata={"description": "Number of items per page when pagination is active."},
    )
    sort = fields.Str(
        validate=validate.Length(min=1),
        metadata={
            "description": "Sort order for changes. Use 'id' for ascending or '-id' for descending (by timestamp)."
        },
    )
    before = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only changes committed before this time."
        },
    )
    after = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only changes committed after this time."
        },
    )
    user = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.Length(min=1),
        metadata={
            "description": "Comma-delimited user names; if provided, return only changes made by these users. Names that are not a user of this tree match nothing."
        },
    )
    change_type = fields.DelimitedList(
        fields.Str(validate=validate.OneOf(sorted(trans_code))),
        validate=validate.Length(min=1),
        metadata={
            "description": "Comma-delimited change types ('add', 'update', 'delete'); if provided, return only changes of these types."
        },
    )


class ObjectHistoryResource(ProtectedResource):
    """Resource for the change history of a single object."""

    @api_blueprint.response(200, ObjectChangeSchema(many=True))
    @api_blueprint.arguments(ObjectHistoryQueryArgs, location="query")
    def get(self, args: Dict, obj_class: str, obj_handle: str) -> Response:
        """Return the change history of a single object as a flat list of changes."""
        require_permissions([PERM_VIEW_PRIVATE])
        if obj_class not in OBJECT_CLASSES:
            abort_with_message(422, f"Unknown object class: {obj_class}")
        db_handle = get_db_handle()
        undodb = db_handle.undodb

        user_ids = resolve_user_ids(args.get("user"))
        trans_types = (
            None
            if args.get("change_type") is None
            else sorted({trans_code[name] for name in args["change_type"]})
        )
        max_ts, count = undodb.get_object_changes_state(
            obj_class=obj_class,
            obj_handle=obj_handle,
            before=args["before"],
            after=args["after"],
            user_ids=user_ids,
            trans_types=trans_types,
        )
        etag = transactions_etag(
            {**args, "user_ids": user_ids},
            max_ts,
            count,
            obj_key=(obj_class, obj_handle),
        )
        if etag_unchanged(etag):
            return transactions_response(None, count=count, etag=etag)

        ascending = args.get("sort") != "-id"
        changes, count = undodb.get_object_changes(
            obj_class=obj_class,
            obj_handle=obj_handle,
            page=args["page"],
            pagesize=args["pagesize"],
            old_data=args["old"],
            new_data=args["new"],
            ascending=ascending,
            before=args["before"],
            after=args["after"],
            user_ids=user_ids,
            trans_types=trans_types,
            known_count=count,
        )

        # replace user IDs by user name
        user_dict = get_user_dict(transaction_user_ids(changes))
        changes = [fix_transaction_user(change, user_dict) for change in changes]
        return transactions_response(json.dumps(changes), count=count, etag=etag)


class TransactionHistoryUsersResource(ProtectedResource):
    """Resource for the users that appear in the transaction history."""

    @api_blueprint.response(200, HistoryUserSchema(many=True))
    def get(self) -> ResponseReturnValue:
        """Return the users with at least one change in this tree's history.

        Only the names already shown in the history are returned, so this is
        available to everyone who may view the history, unlike /users/.
        """
        require_permissions([PERM_VIEW_PRIVATE])
        undodb = get_db_handle().undodb
        user_ids = undodb.get_user_ids()
        user_dict = get_user_dict(user_ids)
        # IDs without an account (deleted users, Gramps desktop) are skipped
        users = [user_dict[user_id] for user_id in user_ids if user_id in user_dict]
        return sorted(users, key=lambda user: user["name"])


class TransactionHistoryQueryArgs(Schema):
    """Query arguments for GET /transactions/history/<id>/."""

    old = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data before the change."
        },
    )
    new = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data after the change."
        },
    )


class TransactionHistoryResource(ProtectedResource):
    """Resource for viewing individual transaction history."""

    @api_blueprint.response(200, UndoTransactionSchema())
    @api_blueprint.arguments(TransactionHistoryQueryArgs, location="query")
    def get(self, args: Dict, transaction_id: int) -> Response:
        """Return a single transaction."""
        require_permissions([PERM_VIEW_PRIVATE])
        db_handle = get_db_handle()
        undodb = db_handle.undodb
        transaction = undodb.get_transaction(
            transaction_id=transaction_id,
            old_data=args["old"],
            new_data=args["new"],
        )
        if not transaction:
            abort_with_message(404, f"Transaction {transaction_id} not found")

        # replace user IDs by user name
        user_dict = get_user_dict(transaction_user_ids([transaction]))
        transaction = fix_transaction_user(transaction, user_dict)

        return transaction


# conflicts described in the answer to an undo check
MAX_LISTED_CONFLICTS = 100


class UndoQueryArgs(Schema):
    """Query arguments for POST /history/transactions/<id>/undo/."""

    force = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, force the undo even if there are conflicts."
        },
    )
    message = fields.String(
        load_default=None,
        metadata={
            "description": "Message to use for the transaction in the undo log. Defaults to 'Undo'."
        },
    )


class TransactionUndoResource(ProtectedResource):
    """Resource for undoing transactions."""

    def get(self, transaction_id: int) -> ResponseReturnValue:
        """Check if a transaction can be undone without conflicts."""
        require_permissions([PERM_VIEW_PRIVATE])
        db_handle = get_db_handle()
        if not db_handle.undodb.has_transaction(transaction_id):
            abort_with_message(404, f"Transaction {transaction_id} not found")
        conflicts: list[dict] = []
        total = conflicts_count = 0
        for total, conflict in find_undo_conflicts(db_handle, transaction_id):
            if conflict is None:
                continue
            if conflicts_count < MAX_LISTED_CONFLICTS:
                conflicts.append({"change_index": conflicts_count, **conflict})
            conflicts_count += 1
        return {
            "transaction_id": transaction_id,
            "can_undo_without_force": conflicts_count == 0,
            "total_changes": total,
            "conflicts_count": conflicts_count,
            "conflicts": conflicts,
        }, 200

    @api_blueprint.arguments(UndoQueryArgs, location="query")
    def post(self, args: Dict, transaction_id: int) -> ResponseReturnValue:
        """Undo a transaction using background processing."""
        require_permissions([PERM_ADD_OBJ, PERM_EDIT_OBJ, PERM_DEL_OBJ])
        if not get_db_handle().undodb.has_transaction(transaction_id):
            abort_with_message(404, f"Transaction {transaction_id} not found")
        task = run_task(
            undo_transaction,
            tree=get_tree_from_jwt_or_fail(),
            user_id=get_jwt_identity(),
            transaction_id=transaction_id,
            force=args["force"],
            message=args["message"] or "Undo",
        )
        if isinstance(task, AsyncResult):
            return make_task_response(task)
        return task, 200


def resolve_user_ids(names: list[str] | None) -> list[str] | None:
    """Map user names to the IDs stored in the history, or None if unfiltered.

    Only users of the current tree are considered, so names from other trees
    match nothing, as do unknown ones.
    """
    if names is None:
        return None
    wanted = set(names)
    # read from the auth DB, not the cached user dict: the cache is only
    # refreshed for unknown IDs, so new or renamed names would go stale
    tree = get_tree_from_jwt_or_fail()
    users = get_all_user_details(tree=tree, include_guid=True)
    return sorted(str(user["user_id"]) for user in users if user["name"] in wanted)


def transaction_user_ids(transactions: list[Dict]) -> set[str]:
    """Get the IDs of the users that committed the given transactions."""
    return {transaction["connection"]["user_id"] for transaction in transactions}


def transactions_etag(
    args: Dict, max_id: int | None, count: int, obj_key: tuple | None = None
) -> str:
    """Build a cache validator for a page of the transaction history.

    `obj_key` (obj_class, obj_handle) scopes the ETag to a single object's
    history so it cannot collide with the ETag of another object's history.

    The user names resolved into the response are not covered: a rename becomes
    visible only once the next transaction is written.
    """
    tree_id = get_tree_from_jwt_or_fail()
    state = json.dumps(
        [tree_id, obj_key, max_id, count, args], sort_keys=True, default=str
    )
    return hashlib.sha256(state.encode()).hexdigest()


def transactions_response(payload: str | None, count: int, etag: str) -> Response:
    """Build the transaction history response, or a 304 if payload is None."""
    res = Response(
        response=payload,
        status=200 if payload is not None else 304,
        mimetype="application/json",
    )
    res.headers.add("X-Total-Count", str(count))
    res.headers.add("ETag", f'"{etag}"')
    # let the client cache the response, but always revalidate it
    res.headers.add("Cache-Control", "no-cache")
    return res


def fix_transaction_user(transaction, user_dict):
    """Replace the user ID by the user name."""

    return {
        **transaction,
        "connection": {
            **{k: v for k, v in transaction["connection"].items() if k != "user_id"},
            "user": user_dict.get(transaction["connection"]["user_id"]),
        },
    }
