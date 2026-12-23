class ProviderTimeout(TimeoutError):
    """The simulated upstream exceeded its deadline."""


def reserve(reference: str) -> dict[str, str]:
    if reference == "fixture-timeout":
        raise ProviderTimeout("Simulated upstream timeout")
    return {"reference": reference, "status": "confirmed"}
