"""Validate end-of-life rebase chains in an OCI Flatpak index."""

import base64

# flatpak build-bundle --oci writes each commit metadata key as a label with
# this prefix; the value is the base64 of a serialized GVariant of type "v".
EOL_REBASE = "org.flatpak.commit-metadata.ostree.endoflife-rebase"


def rebase_target(labels):
    """The ref that an end-of-life image rebases to; None when it has no rebase.

    Flatpak decodes the label as the base64 of a GVariant of type "v" that holds
    a string: the string's bytes, a NUL, then a NUL and the type "s". Raise
    ValueError when the label is there but is not that.
    """
    if EOL_REBASE not in labels:
        return None
    value = labels[EOL_REBASE]
    if not isinstance(value, str):
        raise ValueError(f"{EOL_REBASE} is not a string")
    try:
        data = base64.b64decode(value, validate=True)
    except ValueError as e:  # binascii.Error, or a character that is not ASCII
        raise ValueError(f"{EOL_REBASE} is not base64: {e}") from e
    if not data.endswith(b"\0\0s") or b"\0" in data[:-3]:
        raise ValueError(f"{EOL_REBASE} is not a serialized GVariant string")
    try:
        target = data[:-3].decode()
    except UnicodeDecodeError as e:
        raise ValueError(f"{EOL_REBASE} is not UTF-8: {e}") from e
    if not target:
        raise ValueError(f"{EOL_REBASE} is empty")
    return target


def rebase_errors(results):
    """Yield (result, image, reason) for rebases that cannot end at a listed ref."""
    targets = {}  # ref -> set of rebase targets across its images
    rebases = []
    for result in results:
        for image in result["Images"]:
            labels = image["Labels"]
            try:
                target = rebase_target(labels)
            except ValueError as e:
                yield result, image, str(e)
                continue
            outgoing = targets.setdefault(labels["org.flatpak.ref"], set())
            if target is not None:
                outgoing.add(target)
                rebases.append((result, image, target))

    # Work back from refs with no outgoing rebases. A cycle never reaches
    # this set. If more than one image lists a ref, all its targets must end.
    resolved = set()
    while ready := {ref for ref, outgoing in targets.items() if ref not in resolved and outgoing <= resolved}:
        resolved.update(ready)

    for result, image, target in rebases:
        if target not in targets:
            yield result, image, f"rebases to {target}, which the index does not list"
        elif target not in resolved:
            yield result, image, f"rebases to {target}, which has no listed end (missing target or circular chain)"
