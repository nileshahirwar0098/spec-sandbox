"""A made-up accounting API, written for these tests. It mixes the styles real specs use:

- /customers: plain JSON, ids are text, lists page by the id of the last record seen
- /customers/{customer_id}/notes: nested, ids are numbers, the list is a bare array
- /invoices: form-encoded writes, lists page by an opaque token, a field that names a customer
- /vendors: the record travels inside {"Vendors": [...]} both ways, lists page by page number
- /tasks: the record travels inside {"data": {...}}, lists page by offset, a field holds an object for an id
"""

from __future__ import annotations

import copy

ERROR = {"$ref": "#/components/schemas/Error"}


def reply(schema: dict | None, description: str = "ok") -> dict:
    if schema is None:
        return {"description": description}
    return {"description": description, "content": {"application/json": {"schema": schema}}}


def body(schema: dict, kind: str = "application/json") -> dict:
    return {"required": True, "content": {kind: {"schema": schema}}}


def ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def path_param(name: str, kind: str = "string") -> dict:
    return {"name": name, "in": "path", "required": True, "schema": {"type": kind}}


def query(name: str, schema: dict, required: bool = False) -> dict:
    return {"name": name, "in": "query", "required": required, "schema": schema}


SCHEMAS = {
    "Error": {
        "type": "object",
        "required": ["error"],
        "properties": {
            "error": {
                "type": "object",
                "required": ["code", "message"],
                "properties": {
                    "code": {
                        "type": "string",
                        "enum": [
                            "invalid_request",
                            "not_found",
                            "unauthorized",
                            "rate_limited",
                            "conflict",
                            "server_error",
                        ],
                    },
                    "message": {"type": "string"},
                    "field": {"type": "string"},
                },
            }
        },
    },
    "Customer": {
        "type": "object",
        "required": ["id", "object", "name", "email", "balance", "active", "created_at"],
        "properties": {
            "id": {"type": "string"},
            "object": {"type": "string", "enum": ["customer"]},
            "name": {"type": "string"},
            "email": {"type": "string", "nullable": True},
            "balance": {"type": "integer"},
            "active": {"type": "boolean", "default": True},
            "tier": {"type": "string", "enum": ["free", "paid"]},
            "metadata": {"type": "object", "additionalProperties": {"type": "string"}},
            "created_at": {"type": "string", "format": "date-time"},
            "updated_at": {"type": "string", "format": "date-time"},
        },
    },
    "CustomerWrite": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "id": {"type": "string", "minLength": 3},
            "name": {"type": "string", "minLength": 1, "maxLength": 40},
            "email": {"type": "string", "nullable": True},
            "balance": {"type": "integer", "minimum": 0},
            "active": {"type": "boolean"},
            "tier": {"type": "string", "enum": ["free", "paid"]},
            "metadata": {"type": "object", "additionalProperties": {"type": "string"}},
            "coupon": {"type": "string"},
        },
    },
    "CustomerList": {
        "type": "object",
        "required": ["object", "data", "has_more", "url"],
        "properties": {
            "object": {"type": "string", "enum": ["list"]},
            "data": {"type": "array", "items": ref("Customer")},
            "has_more": {"type": "boolean"},
            "url": {"type": "string", "pattern": "^/customers"},
        },
    },
    "Note": {
        "type": "object",
        "required": ["id", "customer_id", "text"],
        "properties": {
            "id": {"type": "integer"},
            "customer_id": {"type": "string"},
            "text": {"type": "string"},
            "created": {"type": "integer"},
        },
    },
    "Invoice": {
        "type": "object",
        "required": ["id", "customer", "amount", "status", "lines", "created"],
        "properties": {
            "id": {"type": "string", "format": "uuid"},
            "customer": {"anyOf": [{"type": "string"}, ref("Customer")]},
            "amount": {"type": "integer"},
            "status": {"type": "string", "enum": ["draft", "open", "paid"]},
            "memo": {"type": "string", "nullable": True},
            "due": {"type": "integer", "nullable": True},
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["description", "quantity"],
                    "properties": {"description": {"type": "string"}, "quantity": {"type": "integer"}},
                },
            },
            "created": {"type": "integer"},
        },
    },
    "InvoiceWrite": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "customer": {"type": "string"},
            "amount": {"type": "integer"},
            "status": {"type": "string", "enum": ["draft", "open", "paid"]},
            "memo": {"type": "string"},
            "due": {"anyOf": [{"type": "string", "enum": ["now"]}, {"type": "integer"}]},
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"description": {"type": "string"}, "quantity": {"type": "integer"}},
                },
            },
        },
    },
    "InvoicePage": {
        "type": "object",
        "required": ["items", "total"],
        "properties": {
            "items": {"type": "array", "items": ref("Invoice")},
            "next_cursor": {"type": "string", "nullable": True},
            "total": {"type": "integer"},
        },
    },
    "Vendor": {
        "type": "object",
        "properties": {
            "VendorID": {"type": "string", "format": "uuid"},
            "Name": {"type": "string"},
            "Status": {"type": "string", "enum": ["ACTIVE", "ARCHIVED"]},
            "UpdatedDateUTC": {"type": "string"},
        },
    },
    "Vendors": {
        "type": "object",
        "properties": {
            "Vendors": {"type": "array", "items": ref("Vendor")},
            "total_count": {"type": "integer"},
        },
    },
    "UserCompact": {
        "type": "object",
        "properties": {
            "gid": {"type": "string"},
            "resource_type": {"type": "string", "enum": ["user"]},
            "name": {"type": "string"},
        },
    },
    "TaskCompact": {
        "type": "object",
        "properties": {"gid": {"type": "string"}, "name": {"type": "string"}},
    },
    "Task": {
        "allOf": [
            ref("TaskCompact"),
            {
                "type": "object",
                "properties": {
                    "resource_type": {"type": "string", "enum": ["task"]},
                    "completed": {"type": "boolean"},
                    "assignee": {"allOf": [ref("UserCompact")], "nullable": True},
                    "followers": {"type": "array", "items": ref("UserCompact")},
                },
            },
        ]
    },
    "TaskWrite": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "completed": {"type": "boolean"},
            "assignee": {"type": "string", "nullable": True},
            "followers": {"type": "array", "items": {"type": "string"}},
        },
    },
    "User": {
        "type": "object",
        "properties": {
            "gid": {"type": "string"},
            "resource_type": {"type": "string", "enum": ["user"]},
            "name": {"type": "string"},
            "email": {"type": "string"},
        },
    },
}

PATHS = {
    "/customers": {
        "get": {
            "operationId": "listCustomers",
            "parameters": [
                query("limit", {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}),
                query("starting_after", {"type": "string"}),
                query("ending_before", {"type": "string"}),
                query("email", {"type": "string"}),
                query("active", {"type": "boolean"}),
            ],
            "responses": {"200": reply(ref("CustomerList")), "default": reply(ERROR)},
        },
        "post": {
            "operationId": "createCustomer",
            "requestBody": body({"allOf": [ref("CustomerWrite"), {"type": "object", "required": ["name"]}]}),
            "responses": {"201": reply(ref("Customer")), "409": reply(ERROR), "default": reply(ERROR)},
        },
    },
    "/customers/{customer_id}": {
        "parameters": [path_param("customer_id")],
        "get": {"operationId": "getCustomer", "responses": {"200": reply(ref("Customer")), "404": reply(ERROR)}},
        "patch": {
            "operationId": "updateCustomer",
            "requestBody": body(ref("CustomerWrite")),
            "responses": {"200": reply(ref("Customer")), "422": reply(ERROR), "default": reply(ERROR)},
        },
        "delete": {"operationId": "deleteCustomer", "responses": {"204": reply(None), "default": reply(ERROR)}},
    },
    "/customers/{customer_id}/notes": {
        "parameters": [path_param("customer_id")],
        "get": {
            "operationId": "listNotes",
            "responses": {"200": reply({"type": "array", "items": ref("Note")})},
        },
        "post": {
            "operationId": "createNote",
            "requestBody": body({"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}}),
            "responses": {"201": reply(ref("Note")), "default": reply(ERROR)},
        },
    },
    "/customers/{customer_id}/notes/{note_id}": {
        "parameters": [path_param("customer_id"), path_param("note_id", "integer")],
        "get": {"operationId": "getNote", "responses": {"200": reply(ref("Note")), "default": reply(ERROR)}},
        "delete": {"operationId": "deleteNote", "responses": {"204": reply(None)}},
    },
    "/invoices": {
        "get": {
            "operationId": "listInvoices",
            "parameters": [
                query("page_size", {"type": "integer", "default": 2}),
                query("cursor", {"type": "string"}),
                query("customer", {"type": "string"}),
                query("status", {"type": "string"}),
            ],
            "responses": {"200": reply(ref("InvoicePage")), "default": reply(ERROR)},
        },
        "post": {
            "operationId": "createInvoice",
            "requestBody": body(
                {"allOf": [ref("InvoiceWrite"), {"type": "object", "required": ["customer", "amount"]}]},
                "application/x-www-form-urlencoded",
            ),
            "responses": {"200": reply(ref("Invoice")), "default": reply(ERROR)},
        },
    },
    "/invoices/{id}": {
        "parameters": [path_param("id")],
        "get": {"operationId": "getInvoice", "responses": {"200": reply(ref("Invoice")), "default": reply(ERROR)}},
        "put": {
            "operationId": "replaceInvoice",
            "requestBody": body(ref("InvoiceWrite")),
            "responses": {"200": reply(ref("Invoice")), "default": reply(ERROR)},
        },
    },
    "/invoices/{id}/pay": {
        "parameters": [path_param("id")],
        "post": {"operationId": "payInvoice", "responses": {"200": reply(ref("Invoice")), "default": reply(ERROR)}},
    },
    "/invoices/{id}/pdf": {
        "parameters": [path_param("id")],
        "get": {
            "operationId": "invoicePdf",
            "responses": {
                "200": {"description": "the file", "content": {"application/pdf": {"schema": {"type": "string"}}}}
            },
        },
    },
    "/vendors": {
        "get": {
            "operationId": "listVendors",
            "parameters": [
                query("page", {"type": "integer", "default": 1}),
                query("per_page", {"type": "integer", "default": 2}),
            ],
            "responses": {"200": reply(ref("Vendors"))},
        },
        "put": {
            "operationId": "createVendors",
            "requestBody": body(ref("Vendors")),
            "responses": {"200": reply(ref("Vendors"))},
        },
    },
    "/vendors/{VendorID}": {
        "parameters": [path_param("VendorID")],
        "get": {"operationId": "getVendor", "responses": {"200": reply(ref("Vendors"))}},
        "post": {
            "operationId": "updateVendor",
            "requestBody": body(ref("Vendors")),
            "responses": {"200": reply(ref("Vendors"))},
        },
    },
    "/tasks": {
        "get": {
            "operationId": "listTasks",
            "parameters": [
                query("limit", {"type": "integer"}),
                query("offset", {"type": "integer"}),
                query("assignee", {"type": "string"}),
            ],
            "responses": {
                "200": reply({"type": "object", "properties": {"data": {"type": "array", "items": ref("TaskCompact")}}})
            },
        },
        "post": {
            "operationId": "createTask",
            "requestBody": body({"type": "object", "properties": {"data": ref("TaskWrite")}}),
            "responses": {"201": reply({"type": "object", "properties": {"data": ref("Task")}})},
        },
    },
    "/tasks/{task_gid}": {
        "parameters": [path_param("task_gid")],
        "get": {
            "operationId": "getTask",
            "responses": {"200": reply({"type": "object", "properties": {"data": ref("Task")}})},
        },
        "put": {
            "operationId": "updateTask",
            "requestBody": body({"type": "object", "properties": {"data": ref("TaskWrite")}}),
            "responses": {"200": reply({"type": "object", "properties": {"data": ref("Task")}})},
        },
        "delete": {
            "operationId": "deleteTask",
            "responses": {"200": reply({"type": "object", "properties": {"data": {"type": "object"}}})},
        },
    },
    "/users/{user_gid}": {
        "parameters": [path_param("user_gid")],
        "get": {
            "operationId": "getUser",
            "responses": {"200": reply({"type": "object", "properties": {"data": ref("User")}})},
        },
    },
    "/reports/summary": {
        "get": {
            "operationId": "summary",
            "responses": {
                "200": {
                    "description": "ok",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["open"],
                                "properties": {"open": {"type": "integer"}},
                            },
                            "example": {"open": 3},
                        }
                    },
                }
            },
        }
    },
    "/ping": {
        "get": {
            "operationId": "ping",
            "security": [],
            "responses": {
                "200": reply(
                    {
                        "type": "object",
                        "required": ["ok", "region"],
                        "properties": {"ok": {"type": "boolean"}, "region": {"type": "string", "enum": ["eu"]}},
                    }
                )
            },
        }
    },
}


def document() -> dict:
    return copy.deepcopy(
        {
            "openapi": "3.0.3",
            "info": {"title": "Ledgerly", "version": "2.4"},
            "servers": [{"url": "https://api.ledgerly.example/v2"}],
            "security": [{"bearer": []}, {"key": []}, {"oauth": ["write"]}],
            "paths": PATHS,
            "components": {
                "schemas": SCHEMAS,
                "securitySchemes": {
                    "bearer": {"type": "http", "scheme": "bearer"},
                    "key": {"type": "apiKey", "in": "header", "name": "X-Api-Key"},
                    "oauth": {
                        "type": "oauth2",
                        "flows": {
                            "clientCredentials": {
                                "tokenUrl": "https://auth.ledgerly.example/oauth/token",
                                "scopes": {"write": "write"},
                            },
                            "authorizationCode": {
                                "authorizationUrl": "https://auth.ledgerly.example/oauth/authorize",
                                "tokenUrl": "https://auth.ledgerly.example/oauth/token",
                                "scopes": {"write": "write"},
                            },
                        },
                    },
                },
            },
        }
    )
