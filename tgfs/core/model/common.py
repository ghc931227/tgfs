from tgfs.errors import InvalidName


def validate_name(name: str) -> None:
    if not name or name[0] == "-" or "/" in name:
        raise InvalidName(name)
