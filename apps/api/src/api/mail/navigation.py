"""Read-only provider inventory and subtree counts from the accessible mail index."""

import re
from collections import Counter
from typing import Literal

from db.models.mail_account import MailAccount, gmail_studio, inbox_only
from pydantic import BaseModel

from api.mail import action_backends, connector_mailbox, connectors, providers

GMAIL_USER_LABEL = re.compile(r"Label_[0-9]+")
Discovery = Literal["ready", "partial", "unsupported"]


class NavigationNode(BaseModel):
    id: str
    parent_id: str | None = None
    name: str
    path: str
    kind: Literal["folder", "label", "group"]
    target: str | None = None
    unread: int | None = None


def supports_labels(account: MailAccount) -> bool:
    return account.is_active and (
        (account.provider, account.auth_type) == (providers.GOOGLE, "oauth2")
        or (gmail_studio(account) and not inbox_only(account))
    )


async def gmail_inventory(account: MailAccount) -> tuple[list[NavigationNode], bool]:
    if gmail_studio(account):
        async with connector_mailbox.bound_mailbox(account, check_after=True, record_failure=False):
            data = await connectors.call_read_tool_json(account.provider, "list_labels", {})
    else:
        data = await action_backends.LabelBackend(account).label_inventory()
    return gmail_nodes(data)


def gmail_nodes(data: object) -> tuple[list[NavigationNode], bool]:
    if not isinstance(data, dict) or not isinstance(data.get("labels"), list):
        return [], True
    partial = bool(data.get("nextPageToken") or data.get("partial"))
    labels: dict[str, str] = {}
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for label in data["labels"]:
        if not isinstance(label, dict) or label.get("type") not in ("system", "user"):
            partial = True
            continue
        if label["type"] == "system":
            continue
        key, name = label.get("id"), label.get("name")
        if (not isinstance(key, str) or len(key) > 128 or not GMAIL_USER_LABEL.fullmatch(key) or not isinstance(name, str)
                or not name or key in seen_ids or name in seen_paths):
            partial = True
            continue
        seen_ids.add(key)
        seen_paths.add(name)
        if label.get("labelListVisibility") != "labelHide":
            labels[name] = key

    nodes: dict[str, NavigationNode] = {}
    for path in labels:
        # Even when the parent label is absent or hidden, keep the visible child in its path.
        current = path
        while current and current not in nodes:
            parent, _, name = current.rpartition("/")
            key = labels.get(current)
            parent_id = (labels.get(parent) or "path:" + parent) if parent else None
            nodes[current] = NavigationNode(
                id=key or "path:" + current, parent_id=parent_id, name=name or current, path=current,
                kind="label" if key else "group", target=key,
            )
            current = parent
    return list(nodes.values()), partial


def unread_totals(nodes: list[NavigationNode], rows: list[tuple[list[str], int]]) -> int:
    """Add each group of messages once per ancestor, even when it matches several labels."""
    parents = {node.id: node.parent_id for node in nodes}
    ancestors: dict[str, set[str]] = {}
    for node in nodes:
        if node.target is None:
            continue
        chain = {node.id}
        parent = node.parent_id
        while parent in parents and parent not in chain:
            chain.add(parent)
            parent = parents[parent]
        ancestors[node.target] = chain
    counts: Counter[str] = Counter()
    total = 0
    for keys, count in rows:
        matched: set[str] = set()
        for key in keys:
            if isinstance(key, str):
                matched.update(ancestors.get(key, ()))
        if matched:
            total += count
            for node_id in matched:
                counts[node_id] += count
    for node in nodes:
        node.unread = counts[node.id]
    return total
