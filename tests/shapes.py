"""
Response shapes for contract snapshots (tests/test_api_contract.py).

``shape(value)`` keeps the structure of a JSON value and drops the values:

- dict  -> {key: shape(value)} (keys sorted on dump)
- list  -> [] when empty, else [the shapes of all elements merged]: dicts by
  union of keys, differing types as 'int|null'
- str / int / float / bool / None -> 'str' / 'int' / 'float' / 'bool' / 'null'

Below ``max_depth`` a container is written as 'dict' / 'list'. A key present in
only some rows of a list is kept, without saying it is optional.
"""

MAX_DEPTH = 6

_SCALARS = (
    (bool, 'bool'),     # before int: bool is an int subclass
    (int, 'int'),
    (float, 'float'),
    (str, 'str'),
)


def shape(value, max_depth=MAX_DEPTH, _depth=0):
    if value is None:
        return 'null'
    for kind, name in _SCALARS:
        if isinstance(value, kind):
            return name
    if isinstance(value, dict):
        if _depth >= max_depth:
            return 'dict'
        return {str(k): shape(v, max_depth, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if _depth >= max_depth:
            return 'list'
        if not value:
            return []
        merged = shape(value[0], max_depth, _depth + 1)
        for item in value[1:]:
            merged = merge(merged, shape(item, max_depth, _depth + 1))
        return [merged]
    return type(value).__name__


def merge(a, b):
    """One shape covering both: dicts by union of keys, anything else 'x|y'."""
    if a == b:
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: merge(a[k], b[k]) if k in a and k in b else a.get(k, b.get(k))
                for k in sorted(set(a) | set(b))}
    if isinstance(a, list) and isinstance(b, list):
        if not a or not b:
            return a or b
        return [merge(a[0], b[0])]
    names = set()
    for part in (a, b):
        names.update(part.split('|') if isinstance(part, str) else [_kind(part)])
    return '|'.join(sorted(names))


def _kind(shape_value):
    return 'dict' if isinstance(shape_value, dict) else 'list'


def response_shape(response):
    """Shape of a Flask test response: JSON body, or the content type otherwise."""
    if response.is_json:
        return shape(response.get_json(silent=True))
    return {'content_type': response.mimetype}
