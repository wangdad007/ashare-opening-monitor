from ..common import DataError


def create(cfg, store):
    name = cfg["provider"]
    if name == "rqsdk":
        from .rqsdk import RqsdkProvider
        return RqsdkProvider(cfg, store)
    if name == "demo":
        from .demo import DemoProvider
        return DemoProvider(cfg, store)
    raise DataError("provider 只能是 rqsdk 或 demo")
