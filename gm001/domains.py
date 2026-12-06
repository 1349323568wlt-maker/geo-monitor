"""域名一级切分（02 第 7.2.1 节）。自写小表，不装公共后缀库（R1）。"""

import ipaddress
from urllib.parse import urlsplit

TWO_LEVEL = frozenset("""
com.cn net.cn org.cn gov.cn edu.cn ac.cn mil.cn
com.hk org.hk edu.hk gov.hk net.hk com.mo com.tw org.tw edu.tw gov.tw net.tw
co.uk org.uk ac.uk gov.uk co.jp ne.jp or.jp go.jp ac.jp com.au net.au org.au edu.au gov.au
com.sg edu.sg gov.sg co.kr com.br co.in co.nz
""".split())
# 认识的一级后缀（单段）。不在这里、也不在两级表里的视为「未知后缀」，按取最后两段处理并计数告警。
KNOWN_TLD = frozenset("""
com net org gov edu mil int info biz io co ai app dev cn hk mo tw uk jp au sg kr br in nz de fr us ca ru me tv cc xyz top site online
""".split())


class Domain1:
    __slots__ = ("value", "needs_review", "unknown_suffix")

    def __init__(self, value, needs_review=False, unknown_suffix=False):
        self.value, self.needs_review, self.unknown_suffix = value, needs_review, unknown_suffix

    def __repr__(self):
        return f"Domain1({self.value!r}, needs_review={self.needs_review}, unknown_suffix={self.unknown_suffix})"


def host_of(url: str) -> str | None:
    s = (url or "").strip()
    if not s:
        return None
    if "://" not in s:
        s = "//" + s
    try:
        h = urlsplit(s).hostname  # 已去掉 user:pw@ 和端口，并转小写
    except ValueError:
        return None
    if not h or " " in h or "." not in h and not h.replace(":", "").isalnum():
        return None
    return h.rstrip(".")


def domain1(url: str) -> Domain1:
    h = host_of(url)
    if not h or "." not in h and ":" not in h:
        return Domain1(None, needs_review=True)
    try:
        ipaddress.ip_address(h)
        return Domain1(h, needs_review=True)
    except ValueError:
        pass
    labels = [x for x in h.split(".") if x]
    if len(labels) < 2:
        return Domain1(None, needs_review=True)
    last2 = ".".join(labels[-2:])
    if last2 in TWO_LEVEL:
        return Domain1(".".join(labels[-3:]))
    unknown = labels[-1] not in KNOWN_TLD
    return Domain1(last2, unknown_suffix=unknown)
