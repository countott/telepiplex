"""Shared checks for operation segment receipts across Host versions."""


def segment_sealed(response) -> bool:
    if not isinstance(response, dict):
        return False
    if "segment" in response:
        segment = response["segment"]
        if not isinstance(segment, dict) or segment.get("state") != "sealed":
            return False
    if response.get("state", "sealed") != "sealed":
        return False
    if response.get("accepted") is True:
        return True
    return response.get("duplicate") is True and (
        "segment" in response or response.get("state") == "sealed"
    )
