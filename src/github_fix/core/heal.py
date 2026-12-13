from __future__ import annotations

import datetime as _dt
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable

from .hosts import is_admin, read_hosts
from .probe import probe_ip


# github.com 必须可用；其余核心域名只作为健康度的参考。
HEALTH_CORE = ("github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com")
SSH_HOST = "ssh.github.com"


@dataclass
class HostsHealth:
    """Result of checking the IPs currently written into our managed block."""

    checked_at: str
    managed: bool = False
    entries: dict[str, str] = field(default_factory=dict)
    reachable: list[str] = field(default_factory=list)
    dead: list[str] = field(default_factory=list)
    ok: bool = False
    detail: list[str] = field(default_factory=list)

    @property
    def stale(self) -> bool:
        """Managed block exists but github.com is dead: the exact failure users see."""
        return self.managed and "github.com" in self.dead

    def to_dict(self) -> dict:
        return {
            "checked_at": self.checked_at,
            "managed": self.managed,
            "entries": self.entries,
            "reachable": self.reachable,
            "dead": self.dead,
            "ok": self.ok,
            "stale": self.stale,
            "detail": self.detail,
        }


@dataclass
class HealOutcome:
    checked: bool = False
    healthy: bool = False
    healed: bool = False
    message: str = ""
    health: HostsHealth | None = None
    report: object | None = None
    repair: object | None = None

    def to_dict(self) -> dict:
        return {
            "checked": self.checked,
            "healthy": self.healthy,
            "healed": self.healed,
            "message": self.message,
            "health": self.health.to_dict() if self.health else None,
        }


def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def check_hosts_health(
    *,
    timeout: float = 4.0,
    progress: Callable[[str], None] | None = None,
) -> HostsHealth:
    """Probe the IPs written in the managed block, bypassing DNS.

    This is the cheap watchdog used between repairs: one TCP + TLS + HTTP round
    per written domain, no candidate sweeping.
    """
    health = HostsHealth(checked_at=_now())
    try:
        snapshot = read_hosts()
    except Exception as exc:
        health.detail.append(f"读取 hosts 失败: {exc}")
        return health

    health.managed = snapshot.managed_count > 0
    if not health.managed:
        health.detail.append("hosts 中没有 GitHubFix 管理的配置块。")
        return health

    entries = {
        host: ips[0]
        for host, ips in snapshot.entries.items()
        if ips and host != SSH_HOST
    }
    health.entries = entries
    if not entries:
        health.detail.append("托管配置块为空。")
        return health

    if progress:
        progress(f"检查 hosts 中 {len(entries)} 条记录的连通性…")

    with ThreadPoolExecutor(max_workers=min(5, len(entries))) as pool:
        futures = {pool.submit(probe_ip, host, ip, timeout=timeout): host for host, ip in entries.items()}
        for future in as_completed(futures):
            host = futures[future]
            try:
                result = future.result()
                ok = bool(result.ok)
                error = result.error
                status = result.status
            except Exception as exc:  # pragma: no cover - defensive
                ok, error, status = False, str(exc), None
            if ok:
                health.reachable.append(host)
                health.detail.append(f"{host} → {entries[host]}  可用 (HTTP {status})")
            else:
                health.dead.append(host)
                health.detail.append(f"{host} → {entries[host]}  失效（{error or '不可达'}）")

    health.reachable.sort()
    health.dead.sort()
    health.ok = bool(health.reachable) and "github.com" in health.reachable
    core_alive = [host for host in HEALTH_CORE if host in health.reachable]
    health.detail.append(f"核心域名可用 {len(core_alive)}/{len(HEALTH_CORE)}。")
    return health


def heal(
    *,
    progress: Callable[[str], None] | None = None,
    check_only: bool = False,
) -> HealOutcome:
    """Check the written IPs and re-repair them when they have gone stale."""
    def log(message: str) -> None:
        if progress:
            progress(message)

    health = check_hosts_health(progress=progress)
    outcome = HealOutcome(checked=True, healthy=health.ok, health=health)

    if not health.managed:
        outcome.message = "没有可修复的 hosts 配置，请先执行一键修复。"
        return outcome
    if health.ok:
        outcome.message = (
            f"hosts 正常：{len(health.reachable)} 个域名直连可用（{', '.join(health.reachable[:3])}…）。"
            if len(health.reachable) > 3
            else f"hosts 正常：{len(health.reachable)} 个域名直连可用。"
        )
        return outcome
    if check_only:
        outcome.message = "hosts 中以下域名已失效: " + ", ".join(health.dead)
        return outcome
    if not is_admin():
        outcome.message = "hosts 中的 IP 已失效，但修复需要管理员权限，请以管理员身份重新打开本程序。"
        return outcome

    log("hosts 中的 IP 已失效，重新测速并修复…")
    from .diagnostics import diagnose
    from .service import repair

    try:
        report = diagnose(progress=progress, include_mirrors=False, quick=True)
        result = repair(report, progress=progress)
    except Exception as exc:
        outcome.message = f"自动修复失败: {exc}"
        return outcome

    outcome.report = report
    outcome.repair = result
    if result.applied:
        outcome.healed = True
        outcome.health = check_hosts_health(progress=progress)
        outcome.healthy = outcome.health.ok
        outcome.message = "已用最新可用 IP 重写 hosts。" + ("验证通过。" if outcome.healthy else "写入成功但验证仍未通过。")
    else:
        outcome.message = result.message
    return outcome


__all__ = ["HEALTH_CORE", "HostsHealth", "HealOutcome", "check_hosts_health", "heal"]
