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
    replay = cfg.companion.replay_through and cfg.companion.backfill_days
    idea_pass = replay and cfg.companion.idea_replay_through
    return (
        f"伙伴记忆 {len(scope)} 个聊天 · 首次回看 {cfg.companion.backfill_days} 天"
        f" · 旧版复盘{'开' if replay else '关'}"
        f" · 想法复盘{'开' if idea_pass else '关'}"
        f" · 联想复盘{'开' if idea_pass and cfg.companion.association_replay_through else '关'}"
        f" · 额外行动月预算 {cfg.companion.action_budget_usd:g} 美元"
        f" · 公开查证{'开' if cfg.companion.action_budget_usd and cfg.companion.public_search else '关'}"
        f" · 主动私聊{'已指定主人' if cfg.companion.contact_owner and 'u:' + cfg.companion.contact_owner in scope else '关'}"
        if scope
        else "伙伴记忆 关"
    )
