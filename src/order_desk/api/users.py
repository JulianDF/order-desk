"""User accounts: the admin lists, adds, resets, deactivates and deletes clerks."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from order_desk.accounts import Accounts
from order_desk.api.deps import AdminDep, DepsDep

router = APIRouter(prefix="/users")


class NewUser(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=1024)


class NewPassword(BaseModel):
    password: str = Field(max_length=1024)


class ActiveFlag(BaseModel):
    active: bool


def _get_accounts(request: Request) -> Accounts:
    return request.app.state.auth.accounts


AccountsDep = Annotated[Accounts, Depends(_get_accounts)]


@router.get("")
def list_users(deps: DepsDep, accounts: AccountsDep, _: AdminDep) -> list[dict[str, Any]]:
    with deps.read_session() as session:
        return accounts.list_all(session)


@router.post("", status_code=201)
def create_user(body: NewUser, deps: DepsDep, accounts: AccountsDep, _: AdminDep) -> dict[str, Any]:
    with deps.session() as session:
        return accounts.create(session, deps.clock(), body.username, body.password)


@router.post("/{user_id}/password")
def reset_password(
    user_id: int, body: NewPassword, deps: DepsDep, accounts: AccountsDep, _: AdminDep
) -> dict[str, Any]:
    with deps.session() as session:
        return accounts.reset_password(session, deps.clock(), user_id, body.password)


@router.post("/{user_id}/active")
def set_active(
    user_id: int, body: ActiveFlag, deps: DepsDep, accounts: AccountsDep, _: AdminDep
) -> dict[str, Any]:
    with deps.session() as session:
        return accounts.set_active(session, deps.clock(), user_id, body.active)


@router.delete("/{user_id}")
def delete_user(user_id: int, deps: DepsDep, accounts: AccountsDep, _: AdminDep) -> dict[str, bool]:
    with deps.session() as session:
        accounts.delete(session, deps.clock(), user_id)
    return {"ok": True}
