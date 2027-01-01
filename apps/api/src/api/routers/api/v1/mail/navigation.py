"""Browse provider labels and folders in the owner's mail navigation."""

import asyncio
import logging

from db.accessors import mail_account, mail_message, mail_sync_state
from db.models.mail_message import PROVIDER_FOLDER
from fastapi import APIRouter
from pydantic import BaseModel

from api.errors import refuse
from api.mail import action_backends, navigation, providers, state
from api.mail.seed_ids import is_seed_account
from api.routers.api.v1.mail.accounts import discover_provider_folders

router = APIRouter()
logger = logging.getLogger(__name__)


class AccountNavigationOut(BaseModel):
    status: navigation.Discovery
    nodes: list[navigation.NavigationNode]
    unread: int | None = None


class LocalNavigationUnreadOut(BaseModel):
    accounts: dict[str, dict[str, int]]
    app: dict[str, int]


@router.get("", operation_id="mail_navigation_unread", summary="Count unread indexed mail in local navigation views")
async def local_navigation_unread() -> LocalNavigationUnreadOut:
    accounts, app = await mail_message.navigation_local_unread([account.id for account in await mail_account.list_accounts()])
    return LocalNavigationUnreadOut(accounts=accounts, app=app)


@router.get("/{account_id}", operation_id="mail_navigation_account", summary="Browse one account's provider folders or labels")
async def account_navigation(account_id: str) -> AccountNavigationOut:
    account = await mail_account.get_account(account_id)
    if account is None:
        raise refuse(404, "account_not_found", "Das Konto ist nicht mehr da.")
    if not account.is_active or is_seed_account(account_id):
        return AccountNavigationOut(status="unsupported", nodes=[])
    nodes: list[navigation.NavigationNode] = []
    labels = navigation.supports_labels(account)
    try:
        # Bound inventory work even when a provider stalls on a page of a large tree.
        if labels:
            async with asyncio.timeout(30):
                nodes, partial = await navigation.gmail_inventory(account)
        elif (account.provider, account.auth_type) in {
            (providers.MICROSOFT, "oauth2"), (providers.IMAP, "imap_password"),
        }:
            backend = action_backends.folder_backend(account)
            folders, partial = await discover_provider_folders(account_id, account.provider, backend, timeout=30)
            by_id = {folder.id: folder for folder in folders}
            nodes = [
                navigation.NavigationNode(
                    id=folder.key, target=folder.key, kind="folder", path=folder.name,
                    parent_id=PROVIDER_FOLDER + folder.parent_id if folder.parent_id in by_id else None,
                    name=(folder.leaf_name or folder.name) if folder.parent_id in by_id else folder.name,
                )
                for folder in folders
            ]
        else:
            return AccountNavigationOut(status="unsupported", nodes=[])
    except Exception as error:
        logger.warning("Mail navigation discovery failed: %s", type(error).__name__)
        return AccountNavigationOut(status="partial", nodes=nodes)

    sync_state = await mail_sync_state.get_state(account_id)
    sync = state.account_status(account, sync_state, None)
    unread = None
    if not partial and sync.last_sync_at is not None and sync.state == "ok":
        memberships = await mail_message.navigation_unread(account_id, [node.target for node in nodes if node.target], labels=labels)
        unread = navigation.unread_totals(nodes, memberships)
    return AccountNavigationOut(status="partial" if partial else "ready", nodes=nodes, unread=unread)
