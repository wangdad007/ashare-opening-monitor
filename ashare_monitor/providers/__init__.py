from ..common import DataError


def create(cfg, store):
    name = cfg["provider"]
    if name == "kaipanla":
        from .kaipanla import KaipanlaProvider
        return KaipanlaProvider(cfg, store)
    if name == "demo":
        from .demo import DemoProvider
        return DemoProvider(cfg, store)
    if name == "gateway":
        from .gateway import GatewayProvider
        return GatewayProvider(cfg, store)
    if name == "rqsdk":
        from .rqsdk import RqsdkProvider
        return RqsdkProvider(cfg, store)
    if name == "tushare":
        from .tushare import TushareProvider
        return TushareProvider(cfg, store)
    raise DataError("provider 只能是 demo、gateway、tushare、kaipanla、rqsdk")
