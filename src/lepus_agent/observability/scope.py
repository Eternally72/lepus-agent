from hashlib import sha256


def scope_key(value: str) -> str:
    return sha256(value.encode()).hexdigest()
