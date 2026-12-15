"""Shared platform declaration types and the singleton platform Module registry."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field
from talyx_sdk.declare import Model, Module

module = Module("platform")
Json = Any
WorkspaceRef = Annotated[str, Field(min_length=1, max_length=200)]
WorkspaceOrGlobal = Annotated[str, Field(min_length=1, max_length=200,
                                         description='An open workspace\'s id, or "global"')]


class Empty(Model):
    pass
