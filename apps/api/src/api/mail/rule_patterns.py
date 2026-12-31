"""Case-insensitive sender conditions with a single placeholder character."""


def valid_sender_address_pattern(pattern: str) -> bool:
    return "*" not in pattern or bool(pattern.strip("*@"))


def valid_sender_domain_pattern(pattern: str) -> bool:
    return "*" not in pattern or (pattern.startswith("*.") and len(pattern) > 2 and "*" not in pattern[2:])


def matches_sender_address(address: str, pattern: str) -> bool:
    pattern = pattern.strip().casefold()
    if "*" not in pattern or not valid_sender_address_pattern(pattern):
        return address == pattern

    prefix, *parts, suffix = pattern.split("*")
    start = len(prefix)
    end = len(address) - len(suffix)
    if start > end or not address.startswith(prefix) or not address.endswith(suffix):
        return False
    # Find each literal segment at its earliest possible position. The suffix is already
    # anchored, so no search needs to revisit a previous segment.
    for part in filter(None, parts):
        index = address.find(part, start, end)
        if index == -1:
            return False
        start = index + len(part)
    return True


def matches_sender_domain(domain: str, pattern: str) -> bool:
    pattern = pattern.strip().lstrip("@").casefold()
    if pattern.startswith("*.") and valid_sender_domain_pattern(pattern):
        suffix = pattern[1:]
        return len(domain) > len(suffix) and domain.endswith(suffix)
    return domain == pattern
