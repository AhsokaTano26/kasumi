"""A companion's own words are never evidence about someone else."""

from kasumi.config import Settings
from kasumi.core.conversation import Peer


def rooms(cfg: Settings) -> set[str]:
    if not cfg.history.profiles or not (cfg.companion.groups or cfg.companion.owner_private):
        return set()
    from kasumi.management.observer import _rooms

    return {
        r
        for r in _rooms(cfg)
        if (r.startswith("g:") and r[2:] in cfg.companion.groups)
        or (r.startswith("u:") and cfg.companion.owner_private)
    }


def allowed(cfg: Settings, peer: Peer) -> bool:
    from kasumi.management.archive import room

    return peer.bot == cfg.qq.app_id and peer.allowed(cfg.access) and room(peer) in rooms(cfg)


def features(cfg: Settings) -> str:
    scope = rooms(cfg)
    return (
        f"伙伴记忆 {len(scope)} 个聊天 · 首次回看 {cfg.companion.backfill_days} 天"
        f" · 额外行动月预算 {cfg.companion.action_budget_usd:g} 美元"
        if scope
        else "伙伴记忆 关"
    )
